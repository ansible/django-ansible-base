from unittest import mock

import pytest
from django.db import IntegrityError, connection
from django.db.models.query import QuerySet

from ansible_base.lib.utils.bulk import bulk_create_ignoring_conflicts
from test_app.models import User

pytestmark = pytest.mark.django_db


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


def test_later_batch_failure_rolls_back_without_mutating_objects():
    objs = [User(username='first'), User(username='second')]
    original = QuerySet._insert
    calls = 0

    def fail_second(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise IntegrityError('later batch failed')
        return original(self, *args, **kwargs)

    with mock.patch.object(QuerySet, '_insert', fail_second), pytest.raises(IntegrityError):
        insert(objs, batch_size=1)
    assert not User.objects.filter(username__in=['first', 'second']).exists()
    assert all(obj.pk is None and obj._state.adding and obj._state.db is None for obj in objs)


def test_write_routing_and_backend_batch_limit():
    objs = [User(username=f'routed-{i}') for i in range(3)]
    with mock.patch('ansible_base.lib.utils.bulk.router.db_for_write', return_value='default') as route:
        with mock.patch.object(connection.ops, 'bulk_batch_size', return_value=1):
            with mock.patch.object(QuerySet, '_insert', autospec=True, side_effect=QuerySet._insert) as statement:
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


def test_postgres_check_failure_rolls_back_previous_batch():
    if connection.vendor != 'postgresql':
        pytest.skip('SQLite INSERT OR IGNORE also ignores CHECK violations')
    # User PKs are generated, and a negative PositiveIntegerField value fails a CHECK.
    from django.db import models
    from django.test.utils import isolate_apps

    with isolate_apps():

        class CheckedRow(models.Model):
            name = models.CharField(max_length=50, unique=True)
            count = models.PositiveIntegerField()

            class Meta:
                app_label = 'bulk_test'

        with connection.schema_editor() as editor:
            editor.create_model(CheckedRow)
        try:
            objs = [CheckedRow(name='good', count=1), CheckedRow(name='bad', count=-1)]
            with pytest.raises(IntegrityError):
                bulk_create_ignoring_conflicts(CheckedRow, objs, identity_fields=['name'], batch_size=1)
            assert not CheckedRow.objects.exists()
            assert all(obj.pk is None and obj._state.adding for obj in objs)
        finally:
            with connection.schema_editor() as editor:
                editor.delete_model(CheckedRow)
