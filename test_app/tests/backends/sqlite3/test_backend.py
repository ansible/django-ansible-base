import pytest
from django.db import IntegrityError, connection, models
from django.db.models.constants import OnConflict
from django.test.utils import CaptureQueriesContext, isolate_apps

from ansible_base.backends.sqlite3.base import DatabaseOperations

pytestmark = pytest.mark.skipif(connection.vendor != 'sqlite', reason='SQLite backend tests')


def test_test_app_uses_dab_sqlite_engine():
    assert isinstance(connection.ops, DatabaseOperations)


def test_ignored_conflicts_compile_to_on_conflict_do_nothing():
    assert connection.ops.insert_statement(on_conflict=OnConflict.IGNORE) == 'INSERT INTO'
    assert connection.ops.on_conflict_suffix_sql([], OnConflict.IGNORE, None, None) == 'ON CONFLICT DO NOTHING'


def test_other_insert_statements_unchanged():
    assert connection.ops.insert_statement() == 'INSERT INTO'
    assert connection.ops.on_conflict_suffix_sql([], None, None, None) == ''


@pytest.fixture(scope="module")
def checked_row_model(django_db_setup, django_db_blocker):
    """A unique name plus a PositiveIntegerField, which adds a CHECK (count >= 0)."""
    with isolate_apps():

        class CheckedRow(models.Model):
            name = models.CharField(max_length=50, unique=True)
            count = models.PositiveIntegerField()

            class Meta:
                app_label = 'dab_sqlite_backend_test'

        with django_db_blocker.unblock(), connection.schema_editor() as editor:
            editor.create_model(CheckedRow)
        try:
            yield CheckedRow
        finally:
            with django_db_blocker.unblock(), connection.schema_editor() as editor:
                editor.delete_model(CheckedRow)


@pytest.mark.django_db
def test_bulk_create_ignore_conflicts_skips_only_uniqueness_conflicts(checked_row_model):
    checked_row_model.objects.create(name='existing', count=1)
    with CaptureQueriesContext(connection) as ctx:
        checked_row_model.objects.bulk_create([checked_row_model(name='existing', count=2), checked_row_model(name='new', count=1)], ignore_conflicts=True)
    assert sorted(checked_row_model.objects.values_list('name', 'count')) == [('existing', 1), ('new', 1)]
    inserts = [q['sql'] for q in ctx.captured_queries if q['sql'].startswith('INSERT')]
    assert len(inserts) == 1
    assert inserts[0].startswith('INSERT INTO ')
    assert inserts[0].endswith(' ON CONFLICT DO NOTHING')


@pytest.mark.django_db
@pytest.mark.parametrize('bad_values', [{'name': 'bad', 'count': -1}, {'name': None, 'count': 1}], ids=['check', 'not_null'])
def test_bulk_create_ignore_conflicts_raises_other_integrity_errors(checked_row_model, bad_values):
    with pytest.raises(IntegrityError):
        checked_row_model.objects.bulk_create([checked_row_model(**bad_values)], ignore_conflicts=True)
