import logging
from unittest import mock

import pytest
from django.db import IntegrityError, connection, models
from django.db.models.expressions import DatabaseDefault
from django.db.models.functions import Now
from django.test.utils import isolate_apps

from ansible_base.lib.mssql.vendor import is_mssql
from ansible_base.lib.utils import bulk
from ansible_base.lib.utils.bulk import bulk_create_ignoring_conflicts
from test_app.models import User

pytestmark = pytest.mark.django_db

# The generic _insert_batch path does not run on SQL Server: bulk_create_ignoring_conflicts
# delegates to the MSSQLSafeQuerySet adapter there (see _insert_mssql and
# test_mssql_adapter_receives_alias_and_batch_size). These two tests drive the generic
# batching/rollback mechanics, which cannot be exercised on a live SQL Server connection.
skip_on_mssql = pytest.mark.skipif(is_mssql(connection), reason='generic _insert_batch path is bypassed on SQL Server (delegates to MSSQLSafeQuerySet)')


def insert(objs, **kwargs):
    return bulk_create_ignoring_conflicts(User, objs, identity_fields=['username'], **kwargs)


def test_empty():
    assert insert([]) == []


@pytest.mark.parametrize('size', [1, 2, 100])
def test_conflicts_and_repeated_identity(size):
    User.objects.create(username='existing')
    objs = [User(username=name) for name in ['existing', 'new', 'new', 'other', 'existing']]
    created = insert(objs, batch_size=size)
    assert [id(obj) for obj in created] == [id(objs[1]), id(objs[3])]
    for obj in created:
        assert obj.pk == User.objects.get(username=obj.username).pk
        assert obj._state.adding is False
        assert obj._state.db == 'default'
    assert all(objs[i].pk is None for i in [0, 2, 4])


@pytest.mark.parametrize('count', [1, 3])
def test_all_conflict(count):
    User.objects.create(username='existing')
    assert insert([User(username='existing') for _ in range(count)]) == []


@skip_on_mssql
def test_later_batch_failure_rolls_back_without_mutating_objects():
    objs = [User(username='first'), User(username='second')]
    original = bulk._insert_batch
    calls = 0

    def fail_second(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise IntegrityError('later batch failed')
        return original(*args, **kwargs)

    with mock.patch.object(bulk, '_insert_batch', fail_second), pytest.raises(IntegrityError):
        insert(objs, batch_size=1)
    assert not User.objects.filter(username__in=['first', 'second']).exists()
    assert all(obj.pk is None and obj._state.adding and obj._state.db is None for obj in objs)


@skip_on_mssql
def test_write_routing_and_backend_batch_limit():
    objs = [User(username=f'routed-{i}') for i in range(3)]
    with mock.patch('ansible_base.lib.utils.bulk.router.db_for_write', return_value='default') as route:
        with mock.patch.object(connection.ops, 'bulk_batch_size', return_value=1):
            with mock.patch.object(bulk, '_insert_batch', wraps=bulk._insert_batch) as statement:
                assert len(insert(objs)) == 3
                assert statement.call_count == 3
    route.assert_called_once_with(User)


def test_explicit_alias_bypasses_router():
    with mock.patch('ansible_base.lib.utils.bulk.router.db_for_write') as route:
        assert len(insert([User(username='explicit')], using='default')) == 1
    route.assert_not_called()


@pytest.mark.parametrize('kwargs', [{'batch_size': 0}, {'batch_size': -1}])
def test_invalid_batch_size(kwargs):
    with pytest.raises(ValueError):
        insert([User(username='bad-size')], **kwargs)


def test_preassigned_pk_rejected():
    with pytest.raises(ValueError, match='Preassigned'):
        insert([User(pk=123, username='explicit-pk')])


def test_mssql_adapter_receives_alias_and_batch_size():
    obj = User(username='sql-server')
    with mock.patch.object(connection, 'vendor', 'microsoft'):
        with mock.patch('ansible_base.lib.utils.bulk.MSSQLSafeQuerySet.bulk_create', return_value=[obj]) as adapter:
            assert insert([obj], using='default', batch_size=7) == [obj]
    adapter.assert_called_once_with([obj], batch_size=7, ignore_conflicts=True)


def test_mssql_adapter_failure_restores_primary_key_and_state():
    obj = User(username='sql-server-failure')

    def fail(objs, **kwargs):
        obj.pk = 123
        obj._state.adding = False
        obj._state.db = 'default'
        raise IntegrityError('later row failed')

    with mock.patch.object(connection, 'vendor', 'microsoft'):
        with mock.patch('ansible_base.lib.utils.bulk.MSSQLSafeQuerySet.bulk_create', side_effect=fail):
            with pytest.raises(IntegrityError):
                insert([obj])
    assert obj.pk is None
    assert obj._state.adding
    assert obj._state.db is None


@pytest.mark.parametrize('fields', [[], ['id'], ['groups']])
def test_invalid_identity_fields(fields):
    with pytest.raises(ValueError, match='Identity fields'):
        bulk_create_ignoring_conflicts(User, [User(username='invalid-identity')], identity_fields=fields)


@pytest.fixture(scope="module")
def checked_row_model(django_db_setup, django_db_blocker):
    """A unique name plus a PositiveIntegerField, which adds a CHECK (count >= 0)."""
    with isolate_apps():

        class CheckedRow(models.Model):
            name = models.CharField(max_length=50, unique=True)
            count = models.PositiveIntegerField()

            class Meta:
                app_label = 'bulk_test'

        with django_db_blocker.unblock(), connection.schema_editor() as editor:
            editor.create_model(CheckedRow)
        try:
            yield CheckedRow
        finally:
            with django_db_blocker.unblock(), connection.schema_editor() as editor:
                editor.delete_model(CheckedRow)


@skip_on_mssql
@pytest.mark.parametrize('bad_values', [{'name': 'bad', 'count': -1}, {'name': None, 'count': 1}], ids=['check', 'not_null'])
def test_integrity_failure_raises_and_rolls_back_previous_batch(checked_row_model, bad_values):
    """Only uniqueness conflicts are skipped; other integrity errors raise on PostgreSQL and SQLite."""
    objs = [checked_row_model(name='good', count=1), checked_row_model(**bad_values)]
    with pytest.raises(IntegrityError):
        bulk_create_ignoring_conflicts(checked_row_model, objs, identity_fields=['name'], batch_size=1)
    assert not checked_row_model.objects.exists()
    assert all(obj.pk is None and obj._state.adding for obj in objs)


def test_insert_or_ignore_backend_warns_once(caplog):
    objs = [User(username='or-ignore-1'), User(username='or-ignore-2')]
    with (
        mock.patch.object(connection.ops, 'insert_statement', return_value='INSERT OR IGNORE INTO'),
        mock.patch.object(bulk, '_warned_insert_or_ignore_aliases', set()),
        mock.patch.object(bulk, '_insert_batch', return_value=[]),
        caplog.at_level(logging.WARNING, logger=bulk.logger.name),
    ):
        insert(objs[:1])
        insert(objs[1:])
    warnings = [r for r in caplog.records if r.name == bulk.logger.name]
    assert len(warnings) == 1
    assert 'ansible_base.backends.sqlite3' in warnings[0].getMessage()


@pytest.fixture(scope="module")
def event_model(django_db_setup, django_db_blocker):
    """An event identity includes a foreign key, counter, and partition timestamp."""

    with isolate_apps():

        class Event(models.Model):
            job = models.ForeignKey(User, on_delete=models.CASCADE)
            counter = models.PositiveIntegerField()
            job_created = models.DateTimeField()
            uuid = models.UUIDField()
            stdout = models.TextField(default='')

            class Meta:
                app_label = 'bulk_test'
                constraints = [models.UniqueConstraint(fields=['job', 'counter', 'job_created'], name='bulk_test_event_identity')]

        # Create the test-only table outside each test's rollback transaction.
        with django_db_blocker.unblock(), connection.schema_editor() as editor:
            editor.create_model(Event)
        try:
            yield Event
        finally:
            with django_db_blocker.unblock(), connection.schema_editor() as editor:
                editor.delete_model(Event)


@pytest.mark.parametrize('batch_size', [1, 2, 100])
@pytest.mark.parametrize('include_uuid', [False, True])
def test_serialized_event_identities(event_model, batch_size, include_uuid):
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4

    job = User.objects.create(username='event-job')
    created = datetime(2032, 1, 1, tzinfo=timezone.utc)
    event_uuid = uuid4()
    fields = dict(job_id=job.pk, job_created=created, uuid=event_uuid)
    event_model.objects.create(counter=1, **fields)
    # Input values may be JSON strings while RETURNING supplies ints, datetimes, and UUIDs.
    serialized = dict(job_id=str(job.pk), job_created=created.isoformat(), uuid=str(event_uuid))
    events = [event_model(counter=str(counter), **serialized) for counter in (1, 2, 2)]
    # An equivalent timestamp in another time zone must still match the same identity.
    events[2].job_created = created.astimezone(timezone(timedelta(hours=-5))).isoformat()
    events.append(event_model(counter='2', **{**serialized, 'job_created': (created + timedelta(days=1)).isoformat()}))
    identity = ['job_id', 'counter', 'job_created'] + (['uuid'] if include_uuid else [])
    inserted = bulk_create_ignoring_conflicts(event_model, events, identity_fields=identity, batch_size=batch_size)
    assert [id(event) for event in inserted] == [id(events[1]), id(events[3])]
    assert event_model.objects.count() == 3
    for event in inserted:
        assert event.pk is not None
        assert event._state.adding is False
        assert event._state.db == 'default'
        assert event_model.objects.get(pk=event.pk).counter == 2
    assert events[0].pk is None and events[2].pk is None
    # Matching must not rewrite the caller's field values.
    assert events[1].job_created == serialized['job_created']
    assert events[1].counter == '2'
    assert events[1].uuid == str(event_uuid)


@skip_on_mssql
def test_unmatched_returned_identity_rolls_back_all_batches():
    events = [User(username='first'), User(username='second')]
    original = bulk._insert_batch

    def change_returned_identity(*args, **kwargs):
        rows = original(*args, **kwargs)
        if args[1][0].username == 'second':
            return [(rows[0][0], 'unexpected-identity')]
        return rows

    with mock.patch.object(bulk, '_insert_batch', side_effect=change_returned_identity):
        with pytest.raises(ValueError, match='could not be matched'):
            insert(events, batch_size=1)
    assert not User.objects.filter(username__in=['first', 'second']).exists()
    assert all(e.pk is None and e._state.adding and e._state.db is None for e in events)


@pytest.fixture(scope="module")
def db_default_model(django_db_setup, django_db_blocker):
    """A model with database-computed values: db_default fields and a stored GeneratedField."""
    with isolate_apps():

        class Computed(models.Model):
            name = models.CharField(max_length=64)
            counter = models.IntegerField(db_default=0)
            created = models.DateTimeField(db_default=Now())
            doubled = models.GeneratedField(expression=models.F('counter') * 2, output_field=models.IntegerField(), db_persist=True)

            class Meta:
                app_label = 'bulk_test'
                constraints = [models.UniqueConstraint(fields=['name', 'counter'], name='bulk_test_computed_identity')]

        with django_db_blocker.unblock(), connection.schema_editor() as editor:
            editor.create_model(Computed)
        try:
            yield Computed
        finally:
            with django_db_blocker.unblock(), connection.schema_editor() as editor:
                editor.delete_model(Computed)


def test_unset_db_default_identity_rejected(db_default_model):
    objs = [db_default_model(name='a', counter=1), db_default_model(name='b')]
    with pytest.raises(ValueError, match="Identity field 'counter' must be set on every object"):
        bulk_create_ignoring_conflicts(db_default_model, objs, identity_fields=['name', 'counter'])
    assert not db_default_model.objects.exists()
    assert all(obj.pk is None for obj in objs)


@skip_on_mssql
@pytest.mark.parametrize('batch_size', [1, 100])
def test_returned_objects_hold_database_computed_values(db_default_model, batch_size):
    db_default_model.objects.create(name='dup', counter=5)
    objs = [db_default_model(name='a'), db_default_model(name='dup', counter=5), db_default_model(name='b', counter=3)]

    created = bulk_create_ignoring_conflicts(db_default_model, objs, identity_fields=['name'], batch_size=batch_size)

    assert created == [objs[0], objs[2]]
    for obj in created:
        assert not isinstance(obj.counter, DatabaseDefault)
        assert not isinstance(obj.created, DatabaseDefault)
        stored = db_default_model.objects.values_list('counter', 'created', 'doubled').get(pk=obj.pk)
        assert (obj.counter, obj.created, obj.doubled) == stored
    assert (objs[0].counter, objs[0].doubled) == (0, 0)
    assert (objs[2].counter, objs[2].doubled) == (3, 6)
    assert objs[1].pk is None
    assert isinstance(objs[1].created, DatabaseDefault)
