import pytest
from django.db import IntegrityError, connection
from django.db.migrations.executor import MigrationExecutor


def test_app_model_constraint_rejects_existing_duplicates_without_merging(django_db_setup, django_db_blocker):
    # Schema migrations own their transactions. Restore our rows and schema
    # explicitly rather than flushing other apps' migration-seeded data.
    previous = [('dab_rbac', '0011_assignment_object_ansible_id')]
    target = [('dab_rbac', '0012_dabcontenttype_app_model_unique')]
    with django_db_blocker.unblock():
        executor = MigrationExecutor(connection)
        executor.migrate(previous)
        executor = MigrationExecutor(connection)
        content_types = executor.loader.project_state(previous).apps.get_model('dab_rbac', 'DABContentType')
        try:
            first = content_types.objects.create(service='controller', app_label='migration_test', model='credential')
            second = content_types.objects.create(service='eda', app_label='migration_test', model='credential')
            with pytest.raises(IntegrityError):
                executor.migrate(target)
            assert content_types.objects.filter(pk__in=[first.pk, second.pk]).count() == 2
            second.delete()
            MigrationExecutor(connection).migrate(target)
            assert content_types.objects.filter(pk=first.pk).exists()
            with pytest.raises(IntegrityError):
                content_types.objects.create(service='eda', app_label='migration_test', model='credential')
        finally:
            content_types.objects.filter(app_label='migration_test', model='credential').delete()
            MigrationExecutor(connection).migrate(target)
