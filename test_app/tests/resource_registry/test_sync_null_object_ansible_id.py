"""Reproducers for AAP-105402: role assignment sync with a NULL remote ``object_ansible_id``.

After a 2.4 -> 2.6 upgrade the gateway's ``migrate_service_data`` import bulk-creates
organization/team role assignments without populating ``object_ansible_id``.  The
gateway's organization/team primary keys differ from the service's local ones, yet
``RemoteAssignmentFetcher._process_page`` falls back to the remote ``object_id`` and
``create_local_assignment`` resolves it as a *local* primary key.

Local assignments are keyed by the target's Resource ``ansible_id`` while the remote
ones are keyed by the gateway integer pk, so they never match.  Every periodic sync
then deletes the valid local grant and either:

* fails to re-create it (``DoesNotExist``) when no local row has the remote pk, or
* re-creates it on whatever unrelated local object happens to have the remote pk.

These tests describe the correct behavior and are expected to fail until fixed.
"""

from unittest import mock

import pytest

from ansible_base.rbac.models import RoleTeamAssignment, RoleUserAssignment
from ansible_base.resource_registry.models import Resource
from ansible_base.resource_registry.tasks.sync import SyncExecutor
from test_app.models import Organization, Team, User

AAP_105402 = (
    "AAP-105402: remote assignment with object_ansible_id=None falls back to the gateway object_id, "
    "which is treated as a local pk; the valid local grant is deleted and re-created on the wrong object or fails"
)

REMOTE_PK_WITH_NO_LOCAL_ROW = 901

SCENARIOS = [
    pytest.param('user', 'org_admin_rd', Organization, id='user-organization_admin'),
    pytest.param('user', 'org_member_rd', Organization, id='user-organization_member'),
    pytest.param('user', 'member_rd', Team, id='user-team_member'),
    pytest.param('team', 'member_rd', Team, id='team-team_member'),
]


def _make_target(model, name):
    """Create a local organization or team named *name*."""
    if model is Team:
        return Team.objects.create(name=name, organization=Organization.objects.create(name=f'{name} parent org'))
    return Organization.objects.create(name=name)


def _make_actor(actor_type):
    """Create a local user or team that has a Resource, like a gateway-synced actor."""
    if actor_type == 'team':
        return Team.objects.create(name='actor team', organization=Organization.objects.create(name='actor team org'))
    return User.objects.create(username='aap-105402-user')


def _assignment_model(actor_type):
    return RoleTeamAssignment if actor_type == 'team' else RoleUserAssignment


def _has_grant(actor_type, actor, role_definition, obj):
    """Return True if *actor* holds *role_definition* on *obj* locally."""
    return (
        _assignment_model(actor_type)
        .objects.filter(**{actor_type: actor}, role_definition=role_definition, object_id=str(obj.pk), content_type__model=obj._meta.model_name)
        .exists()
    )


def _remote_api_client(actor_type, actor, role_definition, remote_object_id):
    """Mock a gateway that reports the grant with ``object_ansible_id=None`` and its own pk.

    This is what ``/service-index/role-{user,team}-assignments/`` returns for rows that
    ``migrate_service_data`` bulk-created without ``object_ansible_id``.
    """
    remote_row = {
        f'{actor_type}_ansible_id': str(Resource.get_resource_for_object(actor).ansible_id),
        'role_definition': role_definition.name,
        'object_id': str(remote_object_id),
        'object_ansible_id': None,
    }

    def _page(results):
        resp = mock.Mock()
        resp.status_code = 200
        resp.json.return_value = {'results': results, 'next': None}
        return resp

    api_client = mock.Mock(spec=['list_user_assignments', 'list_team_assignments'])
    api_client.list_user_assignments.return_value = _page([remote_row] if actor_type == 'user' else [])
    api_client.list_team_assignments.return_value = _page([remote_row] if actor_type == 'team' else [])
    return api_client


def _run_assignment_sync(api_client):
    executor = SyncExecutor(api_client=api_client, sync_assignments=True)
    executor._sync_assignments()
    return executor.results


@pytest.mark.xfail(strict=True, reason=AAP_105402)
@pytest.mark.django_db
@pytest.mark.parametrize('actor_type,rd_fixture,target_model', SCENARIOS)
def test_sync_keeps_local_grant_when_remote_object_id_has_no_local_row(request, caplog, actor_type, rd_fixture, target_model):
    """A remote row without object_ansible_id must not revoke the matching local grant.

    The gateway and this service both hold the same grant on the same shared object
    (same Resource ansible_id), but the gateway row's ``object_ansible_id`` is NULL and
    its ``object_id`` is the gateway's pk, which does not exist locally.  The correct
    outcome is a no-op: the local grant survives and no errors are reported.

    Currently the local grant is deleted and re-creation fails with ``DoesNotExist``
    ("Failed to create assignment ... ansible_id_or_pk='901'"), every sync cycle.
    """
    role_definition = request.getfixturevalue(rd_fixture)
    actor = _make_actor(actor_type)
    target = _make_target(target_model, 'shared target')
    role_definition.give_permission(actor, target)
    assert not target_model.objects.filter(pk=REMOTE_PK_WITH_NO_LOCAL_ROW).exists()
    assert _has_grant(actor_type, actor, role_definition, target)

    results = _run_assignment_sync(_remote_api_client(actor_type, actor, role_definition, REMOTE_PK_WITH_NO_LOCAL_ROW))

    observed = {
        'local grant on shared target kept': _has_grant(actor_type, actor, role_definition, target),
        'created/deleted/errors': (results['assignments_created'], results['assignments_deleted'], results['assignment_errors']),
        'DoesNotExist logged': 'DoesNotExist' in caplog.text,
    }
    assert observed == {
        'local grant on shared target kept': True,
        'created/deleted/errors': ([0], [0], [0]),
        'DoesNotExist logged': False,
    }


@pytest.mark.xfail(strict=True, reason=AAP_105402)
@pytest.mark.django_db
@pytest.mark.parametrize('actor_type,rd_fixture,target_model', SCENARIOS)
def test_sync_does_not_grant_role_on_unrelated_object_with_colliding_pk(request, actor_type, rd_fixture, target_model):
    """A gateway pk that collides with an unrelated local object must not grant a role on it.

    The local service holds the grant on the shared object.  The gateway reports the same
    grant with ``object_ansible_id=None`` and an ``object_id`` that, locally, belongs to a
    different organization/team (the decoy).  The actor must not gain any role on the
    decoy, and the real grant must survive.

    Currently the real grant is deleted and the role is given on the decoy: a privilege
    escalation that is deleted and re-created on every sync cycle.
    """
    role_definition = request.getfixturevalue(rd_fixture)
    actor = _make_actor(actor_type)
    target = _make_target(target_model, 'shared target')
    decoy = _make_target(target_model, 'unrelated decoy')
    role_definition.give_permission(actor, target)
    assert not _has_grant(actor_type, actor, role_definition, decoy)

    _run_assignment_sync(_remote_api_client(actor_type, actor, role_definition, decoy.pk))

    observed = {
        'local grant on shared target kept': _has_grant(actor_type, actor, role_definition, target),
        'role granted on unrelated decoy': _has_grant(actor_type, actor, role_definition, decoy),
    }
    assert observed == {
        'local grant on shared target kept': True,
        'role granted on unrelated decoy': False,
    }
