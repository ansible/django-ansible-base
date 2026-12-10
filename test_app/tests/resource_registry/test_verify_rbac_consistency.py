"""
Tests for the verify_rbac_consistency management command.

These cover the Phase 1 (local-only) invariants: N1 (NULL object_ansible_id
on org/team-scoped assignments), N3 (duplicate ansible_id across Resource
rows), and N7a/N7b/N7c (assignment targets that do not resolve cleanly in
the local resource registry).
"""

import json
import uuid

import pytest
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.management import CommandError, call_command
from django.db import connection

from ansible_base.rbac.models import DABContentType, DABPermission, RoleDefinition, RoleUserAssignment
from ansible_base.resource_registry.models import Resource
from test_app.models import Inventory, Organization


@pytest.fixture
def rando():
    return get_user_model().objects.create(username='rando')


@pytest.fixture
def org_view_role():
    org_ct = DABContentType.objects.get_for_model(Organization)
    perm = DABPermission.objects.get_or_create(codename='view_organization', content_type=org_ct)[0]
    role = RoleDefinition.objects.create(name='test-org-view', description='', content_type=org_ct)
    role.permissions.add(perm)
    return role


def _insert_resource(content_type, object_id, name, ansible_id):
    """Insert a Resource row via raw SQL, bundled with vendor-specific UUID handling."""
    # Resource rows carry a service_id; reuse an existing one when present
    existing = Resource.objects.values_list('service_id', flat=True).first()
    if existing is None:
        existing = uuid.uuid4()
    if connection.vendor == 'postgresql':
        ansible_id_value = str(ansible_id)
    else:
        # sqlite (UUIDField stores hex without dashes) and mssql (char(32) hex)
        ansible_id_value = ansible_id.hex if isinstance(ansible_id, uuid.UUID) else str(ansible_id).replace('-', '')
    if connection.vendor == 'microsoft':
        service_id = existing.hex if isinstance(existing, uuid.UUID) else existing
    else:
        # sqlite has no UUID binding adapter; postgres handles the native type
        service_id = str(existing) if (connection.vendor == 'sqlite' and isinstance(existing, uuid.UUID)) else existing
        # sqlite has no UUID binding adapter; postgres/mssql handle the native type
        service_id = str(existing) if (connection.vendor == 'sqlite' and isinstance(existing, uuid.UUID)) else existing
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO dab_resource_registry_resource "
            "(ansible_id, content_type_id, object_id, name, service_id, is_partially_migrated) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            [ansible_id_value, content_type.pk, str(object_id), name, service_id, False],
        )


@pytest.mark.django_db
class TestVerifyRbacConsistency:
    def test_clean_state_passes(self, rando, organization, org_view_role, capsys):
        assignment = org_view_role.give_permission(rando, organization)

        # a healthy assignment of a registered shared model carries its cached ansible_id
        assert assignment.object_ansible_id is not None

        call_command('verify_rbac_consistency')
        out = capsys.readouterr().out
        assert 'All 4 invariant checks passed' in out

    def test_exit_code_nonzero_when_dirty(self, rando, organization, org_view_role):
        org_view_role.give_permission(rando, organization)
        RoleUserAssignment.objects.update(object_ansible_id=None)
        with pytest.raises(CommandError):
            call_command('verify_rbac_consistency')

    # NOTE: duplicate ansible_id within one database is schema-enforced
    # (UNIQUE constraint on Resource.ansible_id), so no N3 test is possible
    # without DDL surgery; the cross-service identity-drift variant lands
    # with the Phase 2 manifest checks.

    def test_n1_detects_null_object_ansible_id(self, rando, organization, org_view_role, capsys):
        org_view_role.give_permission(rando, organization)
        RoleUserAssignment.objects.update(object_ansible_id=None)

        with pytest.raises(CommandError, match='N1'):
            call_command('verify_rbac_consistency')
        out = capsys.readouterr().out
        assert 'N1: FAIL' in out
        assert 'NULL object_ansible_id' in out
        # the sample line names the offending assignment
        assert 'RoleUserAssignment' in out

    def test_n1_scoped_to_shared_models(self, rando, inventory, capsys):
        """A NULL object_ansible_id on a service-local object target is not N1's business yet."""
        # inventory is an organization-scoped resource but not organization/team itself
        inv_ct = DABContentType.objects.get_for_model(Inventory)
        perm = DABPermission.objects.get_or_create(codename='view_inventory', content_type=inv_ct)[0]
        role = RoleDefinition.objects.create(name='test-inventory-view', description='', content_type=inv_ct)
        role.permissions.add(perm)
        role.give_permission(rando, inventory)
        RoleUserAssignment.objects.update(object_ansible_id=None)

        call_command('verify_rbac_consistency')
        out = capsys.readouterr().out
        # N1 only counts organization/team content types, so it must not fire here
        assert 'N1: FAIL' not in out
        assert 'All 4 invariant checks passed' in out

    def test_n7a_detects_missing_target_resource(self, rando, organization, org_view_role, capsys):
        assignment = org_view_role.give_permission(rando, organization)
        Resource.objects.filter(ansible_id=assignment.object_ansible_id).delete()

        with pytest.raises(CommandError, match='N7a'):
            call_command('verify_rbac_consistency')
        out = capsys.readouterr().out
        assert 'N7a: FAIL' in out
        assert 'no Resource row' in out

    def test_n7b_detects_wrong_content_type(self, rando, organization, team, org_view_role, capsys):
        assignment = org_view_role.give_permission(rando, organization)
        real_resource = Resource.objects.get(ansible_id=assignment.object_ansible_id)
        Resource.objects.filter(pk=real_resource.pk).delete()
        _insert_resource(
            content_type=ContentType.objects.get_for_model(team),
            object_id='777777',
            name='hijacked_identity',
            ansible_id=assignment.object_ansible_id,
        )

        with pytest.raises(CommandError, match='N7b'):
            call_command('verify_rbac_consistency')
        out = capsys.readouterr().out
        assert 'N7b: FAIL' in out
        assert 'wrong content type' in out

    def test_n7c_detects_uuid_object_id_on_non_uuid_pk_model(self, rando, organization, org_view_role, capsys):
        assignment = org_view_role.give_permission(rando, organization)
        RoleUserAssignment.objects.filter(pk=assignment.pk).update(object_id=str(uuid.uuid4()), object_ansible_id=None)

        with pytest.raises(CommandError, match='N7c'):
            call_command('verify_rbac_consistency')
        out = capsys.readouterr().out
        assert 'N7c: FAIL' in out

    def test_json_output(self, rando, organization, org_view_role, capsys):
        org_view_role.give_permission(rando, organization)
        RoleUserAssignment.objects.update(object_ansible_id=None)

        with pytest.raises(CommandError):
            call_command('verify_rbac_consistency', as_json=True)
        out = capsys.readouterr().out
        report, _ = json.JSONDecoder().raw_decode(out)
        assert report['passed'] is False
        results = {r['invariant']: r for r in report['results']}
        assert results['N1']['passed'] is False
        assert results['N1']['total_violations'] == 1
        assert results['N7a']['passed'] is True

    def test_sample_bounding_in_report(self, rando, organization, org_view_role, capsys):
        """More than SAMPLE_LIMIT violations are summarized, not all printed."""
        orgs = [Organization.objects.create(name=f'overflow_org_{i}') for i in range(12)]
        for org in orgs:
            org_view_role.give_permission(rando, org)
        RoleUserAssignment.objects.update(object_ansible_id=None)

        with pytest.raises(CommandError, match='N1'):
            call_command('verify_rbac_consistency')
        out = capsys.readouterr().out
        assert 'N1: FAIL - 12 violation(s)' in out
        # 10 samples are printed, the remaining 2 are summarized
        assert out.count('RoleUserAssignment id=') == 10
        assert '... and 2 more' in out

    def test_unknown_content_type_treated_as_safe(self, rando, organization, org_view_role, capsys):
        """A content type whose model cannot be resolved must not crash N7c or false-positive."""
        from unittest.mock import patch

        from ansible_base.resource_registry.management.commands import verify_rbac_consistency as command_module

        command_module._uuid_pk_cache.clear()
        org_view_role.give_permission(rando, organization)

        with patch.object(command_module.apps, 'get_model', side_effect=LookupError):
            call_command('verify_rbac_consistency')
        out = capsys.readouterr().out
        # unknown models are conservatively treated as UUID-pk (skipped), never flagged
        assert 'N7c: FAIL' not in out
        assert 'All 4 invariant checks passed' in out
        # do not leak the poisoned cache entry into other tests
        command_module._uuid_pk_cache.clear()
