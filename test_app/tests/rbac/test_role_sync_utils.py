from unittest import mock

import pytest

from ansible_base.rbac.role_sync_utils import (
    _SKIP,
    AssignmentTuple,
    _collect_assignment_tuples,
    _resolve_object_ansible_id,
    get_ansible_id_or_pk,
    get_content_object,
    get_local_assignments,
)
from ansible_base.resource_registry.models import Resource

# ---------------------------------------------------------------------------
# AssignmentTuple
# ---------------------------------------------------------------------------


def test_assignment_tuple_hashing():
    t1 = AssignmentTuple('user1', 'obj1', 'Admin', 'user')
    t2 = AssignmentTuple('user1', 'obj1', 'Admin', 'user')
    assert hash(t1) == hash(t2)
    assert {t1, t2} == {t1}


def test_assignment_tuple_equality():
    t1 = AssignmentTuple('user1', 'obj1', 'Admin', 'user')
    t2 = AssignmentTuple('user1', 'obj1', 'Admin', 'user')
    t3 = AssignmentTuple('user2', 'obj1', 'Admin', 'user')
    assert t1 == t2
    assert t1 != t3
    assert t1 != "not a tuple"
    assert t1 != 42


def test_assignment_tuple_global_vs_scoped():
    global_t = AssignmentTuple('user1', None, 'Admin', 'user')
    scoped_t = AssignmentTuple('user1', 'obj1', 'Admin', 'user')
    assert global_t != scoped_t


# ---------------------------------------------------------------------------
# get_content_object — ValueError guard
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_get_content_object_rejects_none_content_type():
    """get_content_object raises ValueError when role_definition.content_type is None."""
    rd = mock.Mock(content_type=None)
    at = AssignmentTuple('user1', 'obj1', 'Admin', 'user')
    with pytest.raises(ValueError, match="content_type"):
        get_content_object(rd, at)


@pytest.mark.django_db
def test_get_content_object_resolves_uuid_via_resource_table():
    """get_content_object resolves a UUID ansible_id through the Resource
    table for non-org/team content types instead of crashing with
    'Field id expected a number'."""
    from ansible_base.authentication.models import Authenticator
    from ansible_base.rbac.models import DABContentType, RoleDefinition

    authenticator = Authenticator.objects.create(
        name='UUID Test Auth',
        type='ansible_base.authentication.authenticator_plugins.local',
    )

    auth_ct = DABContentType.objects.get_for_model(Authenticator)
    rd = RoleDefinition.objects.create(name='Auth Read', content_type=auth_ct, managed=True)

    auth_resource = Resource.get_resource_for_object(authenticator)
    at = AssignmentTuple(
        actor_ansible_id='unused',
        ansible_id_or_pk=str(auth_resource.ansible_id),
        role_definition_name='Auth Read',
        assignment_type='user',
    )

    result = get_content_object(rd, at)
    assert result == authenticator


@pytest.mark.django_db
def test_get_content_object_falls_back_to_pk_lookup():
    """get_content_object falls back to direct PK lookup when the value
    is not a UUID in the Resource table."""
    from ansible_base.rbac.models import DABContentType, RoleDefinition
    from test_app.models import Inventory

    inventory = Inventory.objects.create(name='PK Fallback Inventory')
    inv_ct = DABContentType.objects.get_for_model(Inventory)
    rd = RoleDefinition.objects.create(name='Inventory PK Read', content_type=inv_ct, managed=True)

    at = AssignmentTuple(
        actor_ansible_id='unused',
        ansible_id_or_pk=str(inventory.pk),
        role_definition_name='Inventory PK Read',
        assignment_type='user',
    )

    result = get_content_object(rd, at)
    assert result == inventory


@pytest.mark.django_db
@pytest.mark.parametrize('identifier_kind', ['pk', 'missing_uuid', 'none'])
def test_get_content_object_never_uses_pk_for_registered_model(organization, identifier_kind):
    from uuid import uuid4

    from django.core.exceptions import ValidationError

    from ansible_base.rbac.models import DABContentType, RoleDefinition

    ct = DABContentType.objects.get_for_model(organization)
    rd = RoleDefinition.objects.create(name='Strict Org Read', content_type=ct, managed=True)
    identifier = {'pk': str(organization.pk), 'missing_uuid': str(uuid4()), 'none': None}[identifier_kind]
    at = AssignmentTuple('user1', identifier, rd.name, 'user')

    with mock.patch.object(type(organization).objects, 'get', side_effect=AssertionError('must not look up a local PK')):
        with pytest.raises((Resource.DoesNotExist, ValidationError)):
            get_content_object(rd, at)


# ---------------------------------------------------------------------------
# _resolve_object_ansible_id
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('object_id,content_type', [(None, None), ('42', None)])
def test_resolve_object_ansible_id_global_assignment(object_id, content_type):
    assignment = mock.Mock(object_id=object_id, content_type=content_type, object_ansible_id='ignored')
    assert _resolve_object_ansible_id(assignment) is None


@pytest.mark.django_db
@pytest.mark.parametrize('model_name', ['inventory', 'organization', 'team', 'authenticator'])
@pytest.mark.parametrize('stored_id', [None, 'stored-uuid'])
def test_resolve_object_ansible_id(model_name, stored_id, django_assert_num_queries, caplog):
    from ansible_base.authentication.models import Authenticator
    from ansible_base.rbac.models import DABContentType
    from test_app.models import Inventory, Organization, Team

    model = {'inventory': Inventory, 'organization': Organization, 'team': Team, 'authenticator': Authenticator}[model_name]
    ct = DABContentType.objects.get_for_model(model)
    assignment = mock.Mock(object_id='999', content_type=ct, object_ansible_id=stored_id)
    with django_assert_num_queries(0):
        result = _resolve_object_ansible_id(assignment)
    if stored_id is not None:
        assert result == stored_id
    elif model_name == 'inventory':
        assert result == '999'
    else:
        assert result is _SKIP
        assert f'{model_name} 999 is missing its required object_ansible_id, skipping assignment.' in caplog.text


@pytest.mark.parametrize('stored_id,expected', [(None, _SKIP), ('', _SKIP), ('remote-uuid', 'remote-uuid')])
def test_resolve_object_ansible_id_remote(stored_id, expected):
    ct = mock.Mock(is_remote=True)
    assignment = mock.Mock(object_id='42', content_type=ct, object_ansible_id=stored_id)
    assert _resolve_object_ansible_id(assignment) == expected


# ---------------------------------------------------------------------------
# _collect_assignment_tuples
# ---------------------------------------------------------------------------


def test_collect_assignment_tuples_empty_list():
    """Empty input returns an empty set."""
    assert _collect_assignment_tuples([], 'user', 'user') == set()


@pytest.mark.django_db
def test_collect_assignment_tuples_skips_missing_actors():
    """Assignments whose actor has no Resource entry are skipped."""
    from ansible_base.rbac.models import RoleDefinition
    from test_app.models import User

    user = User.objects.create(username='collect_user', email='collect@test.com')
    rd = RoleDefinition.objects.create(name='Collect Role', managed=True)
    rd.give_global_permission(user)

    from ansible_base.rbac.models.role import RoleUserAssignment

    assignment_list = list(RoleUserAssignment.objects.select_related('user', 'role_definition', 'content_type').filter(role_definition=rd))

    Resource.get_resource_for_object(user).delete()

    result = _collect_assignment_tuples(assignment_list, 'user', 'user')
    assert not any(a.role_definition_name == 'Collect Role' for a in result)


@pytest.mark.django_db
def test_collect_assignment_tuples_skips_missing_object_ansible_id():
    """Expected object IDs must be stored even when a Resource exists."""
    from ansible_base.rbac.models import DABContentType, RoleDefinition
    from test_app.models import Organization, User

    user = User.objects.create(username='objskip_user', email='objskip@test.com')
    org = Organization.objects.create(name='ObjSkip Org')
    org_ct = DABContentType.objects.get_for_model(Organization)

    rd = RoleDefinition.objects.create(name='ObjSkip Role', content_type=org_ct, managed=True)
    rd.give_permission(user, org)

    from ansible_base.rbac.models.role import RoleUserAssignment

    assignment_list = list(RoleUserAssignment.objects.select_related('user', 'role_definition', 'content_type').filter(role_definition=rd))

    assignment_list[0].object_ansible_id = None

    result = _collect_assignment_tuples(assignment_list, 'user', 'user')
    assert not any(a.role_definition_name == 'ObjSkip Role' for a in result)


# ---------------------------------------------------------------------------
# get_local_assignments — service parameter
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_get_local_assignments_returns_all_when_no_service():
    from ansible_base.rbac.models import DABContentType, RoleDefinition
    from test_app.models import Organization, User

    user = User.objects.create(username='testuser', email='test@test.com')
    org = Organization.objects.create(name='Test Org')
    org_ct = DABContentType.objects.get_for_model(Organization)

    rd = RoleDefinition.objects.create(name='Org Admin', content_type=org_ct, managed=True)
    rd.give_permission(user, org)

    assignments = get_local_assignments()
    user_assignments = [a for a in assignments if a.assignment_type == 'user']
    assert len(user_assignments) >= 1


@pytest.mark.django_db
def test_get_local_assignments_filters_by_service():
    from ansible_base.rbac.models import DABContentType, RoleDefinition
    from test_app.models import Organization, User

    user = User.objects.create(username='svc_user', email='svc@test.com')
    org = Organization.objects.create(name='Svc Org')
    org_ct = DABContentType.objects.get_for_model(Organization)

    rd = RoleDefinition.objects.create(name='Svc Role', content_type=org_ct, managed=True)
    rd.give_permission(user, org)

    service_name = org_ct.service

    matching = get_local_assignments(service=service_name)
    assert any(a.role_definition_name == 'Svc Role' for a in matching)

    non_matching = get_local_assignments(service='nonexistent_service')
    assert not any(a.role_definition_name == 'Svc Role' for a in non_matching)


@pytest.mark.django_db
def test_get_local_assignments_includes_global_for_any_service():
    from ansible_base.rbac.models import RoleDefinition
    from test_app.models import User

    user = User.objects.create(username='globaluser', email='global@test.com')
    rd = RoleDefinition.objects.create(name='Global Role', managed=True)
    rd.give_global_permission(user)

    assignments = get_local_assignments(service='controller')
    assert any(a.role_definition_name == 'Global Role' for a in assignments)


@pytest.mark.django_db
def test_get_local_assignments_skips_users_without_resources():
    from ansible_base.rbac.models import RoleDefinition
    from test_app.models import User

    user = User.objects.create(username='orphanuser', email='orphan@test.com')
    user_resource = Resource.get_resource_for_object(user)

    rd = RoleDefinition.objects.create(name='Orphan Role', managed=True)
    rd.give_global_permission(user)

    user_resource.delete()

    assignments = get_local_assignments()
    assert not any(a.role_definition_name == 'Orphan Role' for a in assignments)


@pytest.mark.django_db
def test_get_local_assignments_skips_teams_without_resources():
    from ansible_base.rbac.models import RoleDefinition
    from test_app.models import Organization, Team

    org = Organization.objects.create(name='Team Org')
    team = Team.objects.create(name='Orphan Team', organization=org)
    team_resource = Resource.get_resource_for_object(team)

    rd = RoleDefinition.objects.create(name='Team Orphan Role', managed=True)
    rd.give_global_permission(team)

    team_resource.delete()

    assignments = get_local_assignments()
    assert not any(a.role_definition_name == 'Team Orphan Role' for a in assignments)


@pytest.mark.django_db
def test_get_local_assignments_object_scoped_user():
    from ansible_base.rbac.models import DABContentType, RoleDefinition
    from test_app.models import Organization, User

    user = User.objects.create(username='scopeduser', email='scoped@test.com')
    user_resource = Resource.get_resource_for_object(user)
    org = Organization.objects.create(name='Scoped Org')
    org_resource = Resource.get_resource_for_object(org)
    org_ct = DABContentType.objects.get_for_model(Organization)

    rd = RoleDefinition.objects.create(name='Scoped Admin', content_type=org_ct, managed=True)
    rd.give_permission(user, org)

    assignments = get_local_assignments()
    user_assignments = [a for a in assignments if a.role_definition_name == 'Scoped Admin']

    assert len(user_assignments) == 1
    assert user_assignments[0].actor_ansible_id == str(user_resource.ansible_id)
    assert user_assignments[0].ansible_id_or_pk == str(org_resource.ansible_id)


@pytest.mark.django_db
def test_get_local_assignments_object_scoped_team():
    from ansible_base.rbac.models import DABContentType, RoleDefinition
    from test_app.models import Organization, Team

    org = Organization.objects.create(name='Team Parent Org')
    team = Team.objects.create(name='Scoped Team', organization=org)
    team_resource = Resource.get_resource_for_object(team)
    target_org = Organization.objects.create(name='Target Org')
    target_resource = Resource.get_resource_for_object(target_org)
    org_ct = DABContentType.objects.get_for_model(Organization)

    rd = RoleDefinition.objects.create(name='Team Scoped Admin', content_type=org_ct, managed=True)
    rd.give_permission(team, target_org)

    assignments = get_local_assignments()
    team_assignments = [a for a in assignments if a.role_definition_name == 'Team Scoped Admin']

    assert len(team_assignments) == 1
    assert team_assignments[0].actor_ansible_id == str(team_resource.ansible_id)
    assert team_assignments[0].ansible_id_or_pk == str(target_resource.ansible_id)


# ---------------------------------------------------------------------------
# get_local_assignments — bulk query optimization
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_get_local_assignments_bounded_query_count():
    """Verify that get_local_assignments uses a bounded number of queries
    regardless of assignment count (bulk resolution, not N+1).
    """
    from django.test.utils import CaptureQueriesContext

    from ansible_base.rbac.models import DABContentType, RoleDefinition
    from test_app.models import Organization, User

    org_ct = DABContentType.objects.get_for_model(Organization)
    rd = RoleDefinition.objects.create(name='Bulk Test Role', content_type=org_ct, managed=True)

    for i in range(10):
        u = User.objects.create(username=f'bulkuser{i}', email=f'bulk{i}@test.com')
        o = Organization.objects.create(name=f'Bulk Org {i}')
        rd.give_permission(u, o)

    from django.db import connection

    with CaptureQueriesContext(connection) as ctx:
        assignments = get_local_assignments()

    assert any(a.role_definition_name == 'Bulk Test Role' for a in assignments)
    assert len(ctx.captured_queries) < 15, f"Expected bounded queries but got {len(ctx.captured_queries)}. " "This suggests N+1 query regression."


# ---------------------------------------------------------------------------
# Backward compatibility — imports from sync.py still work
# ---------------------------------------------------------------------------


def test_backward_compat_imports():
    from ansible_base.resource_registry.tasks.sync import (  # noqa: F401
        AssignmentTuple,
        RemoteAssignmentFetcher,
        RemoteAssignmentResult,
        create_local_assignment,
        delete_local_assignment,
        get_ansible_id_or_pk,
        get_content_object,
        get_local_assignments,
        get_remote_assignments,
    )


@pytest.mark.django_db
def test_collect_assignment_tuples_uses_stored_id_without_object_resource(organization, rando, django_assert_num_queries):
    from ansible_base.rbac.models import DABContentType, RoleDefinition, RoleUserAssignment

    ct = DABContentType.objects.get_for_model(organization)
    rd = RoleDefinition.objects.create(name='Stored Object ID', content_type=ct, managed=True)
    rd.give_permission(rando, organization)
    assignments = list(RoleUserAssignment.objects.select_related('user', 'role_definition', 'content_type').filter(role_definition=rd))
    expected = AssignmentTuple(str(Resource.get_resource_for_object(rando).ansible_id), str(assignments[0].object_ansible_id), rd.name, 'user')
    Resource.get_resource_for_object(organization).delete()
    # Warm the actor content type cache; the only remaining query resolves actors.
    from django.contrib.contenttypes.models import ContentType

    ContentType.objects.get_for_model(rando)
    with django_assert_num_queries(1):
        assert _collect_assignment_tuples(assignments, 'user', 'user') == {expected}


@pytest.mark.django_db
def test_get_local_assignments_registered_non_org_team(rando):
    """Registered types beyond org/team use stored UUIDs and skip missing ones."""
    from ansible_base.authentication.models import Authenticator
    from ansible_base.rbac.models import DABContentType, RoleDefinition, RoleUserAssignment

    obj = Authenticator.objects.create(name='Synced Authenticator', type='ansible_base.authentication.authenticator_plugins.local')
    ct = DABContentType.objects.get_for_model(obj)
    rd = RoleDefinition.objects.create(name='Synced Authenticator Read', content_type=ct, managed=True)
    assignment = rd.give_permission(rando, obj)
    expected = AssignmentTuple(
        str(Resource.get_resource_for_object(rando).ansible_id),
        str(Resource.get_resource_for_object(obj).ansible_id),
        rd.name,
        'user',
    )
    assert expected in get_local_assignments()
    assert get_content_object(rd, expected) == obj

    RoleUserAssignment.objects.filter(pk=assignment.pk).update(object_ansible_id=None)
    assert not any(a.role_definition_name == rd.name for a in get_local_assignments())


@pytest.mark.django_db
@pytest.mark.parametrize('operation', ['create_local_assignment', 'delete_local_assignment'])
@pytest.mark.parametrize('identifier', [None, '', '1'])
def test_scoped_sync_never_becomes_global_or_uses_pk(operation, identifier, organization, rando):
    from ansible_base.rbac import role_sync_utils
    from ansible_base.rbac.models import DABContentType, RoleDefinition

    rd = RoleDefinition.objects.create(name='Strict Scoped Role', content_type=DABContentType.objects.get_for_model(organization), managed=True)
    at = AssignmentTuple(str(rando.resource.ansible_id), identifier, rd.name, 'user')
    with mock.patch.object(RoleDefinition, 'give_global_permission') as give, mock.patch.object(RoleDefinition, 'remove_global_permission') as remove:
        assert getattr(role_sync_utils, operation)(at) is False
    give.assert_not_called()
    remove.assert_not_called()


@pytest.mark.django_db
def test_legacy_identifier_helper_uses_stored_id_and_type(organization, rando, django_assert_num_queries):
    from ansible_base.rbac.models import DABContentType, RoleDefinition

    rd = RoleDefinition.objects.create(name='Strict Identifier', content_type=DABContentType.objects.get_for_model(organization), managed=True)
    assignment = rd.give_permission(rando, organization)
    expected = str(assignment.object_ansible_id)
    with django_assert_num_queries(0):
        assert get_ansible_id_or_pk(assignment) == expected
        assignment.object_ansible_id = None
        with pytest.raises(RuntimeError, match='required object_ansible_id'):
            get_ansible_id_or_pk(assignment)


@pytest.mark.django_db
def test_registered_uuid_pk_is_not_a_resource_uuid(organization):
    """Even a valid UUID PK cannot rescue a failed Resource lookup."""
    from ansible_base.rbac.models import DABContentType, RoleDefinition
    from test_app.models import UUIDModel

    obj = UUIDModel.objects.create(organization=organization)
    rd = RoleDefinition.objects.create(name='Registered UUID role', content_type=DABContentType.objects.get_for_model(obj), managed=True)
    at = AssignmentTuple('unused', str(obj.pk), rd.name, 'user')
    # Model a registered type with a UUID primary key distinct from its Resource UUID.
    with mock.patch('ansible_base.rbac.role_sync_utils.object_id_fallback_allowed_for_content_type', return_value=False):
        with pytest.raises(Resource.DoesNotExist):
            get_content_object(rd, at)


@pytest.mark.django_db
@pytest.mark.parametrize('identifier', ['42', '00000000-0000-0000-0000-000000000042'])
def test_remote_identifier_never_resolves_to_local_object(identifier, django_assert_num_queries):
    from ansible_base.rbac.models import DABContentType

    ct = DABContentType.objects.create(service='remote', app_label='remote', model='target', pk_field_type='integer')
    rd = mock.Mock(content_type=ct)
    at = AssignmentTuple('unused', identifier, 'remote role', 'user')
    with django_assert_num_queries(0), pytest.raises(ValueError, match='Cannot resolve remote type'):
        get_content_object(rd, at)
