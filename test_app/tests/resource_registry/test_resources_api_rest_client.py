import uuid
from unittest.mock import MagicMock, patch

import pytest
from crum import impersonate
from requests.exceptions import HTTPError

from ansible_base.authentication.models import AuthenticatorUser
from ansible_base.rbac import permission_registry
from ansible_base.rbac.models import RoleDefinition
from ansible_base.resource_registry.models import Resource, service_id
from ansible_base.resource_registry.rest_client import ResourceAPIClient, ResourceRequestBody
from test_app.models import Inventory


@pytest.fixture
def resource_client(system_user, admin_user, live_server, local_authenticator, transactional_db) -> ResourceAPIClient:
    """
    Okay, there's a lot going on with this fixture, so let me explain.

    The `live_server` fixture is a weird one. The tests run in a separate thread from the
    django instance[1], so migration data doesn't exist. Because of that, we don't get
    the `_system user`, which comes from migrations[2], so that has to be created explicitly here
    because without the _system user, the system throws "ValueError: Unable to save model
    without user!" any time any model that inherits from CommonModel is saved. Theoretically
    the `django_db_serialized_rollback` should solve this problem, but when I added it
    everything completely breaks.

    The `transactional_db`[1] fixture is used to rollback tests when the django server is
    running in a different thread. It's slower than the `db`, but using the `db` fixture
    causes weird failures in other tests.

    [1] https://pytest-django.readthedocs.io/en/latest/helpers.html#live-server
    [2] test_app/migrations/0003_create_system_user.py
    """
    return ResourceAPIClient(live_server.url, "/api/v1/service-index/", jwt_user_id=admin_user.resource.ansible_id)


@pytest.fixture
def inv_rd():
    return RoleDefinition.objects.create_from_permissions(
        permissions=['change_inventory', 'view_inventory'],
        name='change-inv',
        content_type=permission_registry.content_type_model.objects.get_for_model(Inventory),
    )


@pytest.mark.django_db
def test_service_metadata(resource_client):
    """Test that the resource list is working."""
    resp = resource_client.get_service_metadata()

    assert resp.status_code == 200
    assert resp.json()["service_id"] == str(service_id())


@pytest.mark.django_db
def test_create_resource(resource_client):
    data = ResourceRequestBody(resource_type="shared.user", resource_data={"username": "mr_dab"})
    resp = resource_client.create_resource(data)

    assert resp.status_code == 201
    assert resp.json()["name"] == "mr_dab"

    new_service_id = str(uuid.uuid4())
    new_ansible_id = str(uuid.uuid4())

    data = ResourceRequestBody(
        ansible_id=new_ansible_id,
        service_id=new_service_id,
        resource_type="shared.user",
        resource_data={"username": "mrs_dab"},
    )
    resp = resource_client.create_resource(data)

    assert resp.status_code == 201
    assert resp.json()["name"] == "mrs_dab"
    assert resp.json()["ansible_id"] == new_ansible_id
    assert resp.json()["service_id"] == new_service_id
    assert resp.json()["is_partially_migrated"] is False


@pytest.mark.django_db
def test_get_resource(resource_client, organization):
    ansible_id = str(Resource.get_resource_for_object(organization).ansible_id)
    resp = resource_client.get_resource(ansible_id)

    assert resp.status_code == 200
    assert resp.json()["name"] == organization.name


@pytest.mark.django_db
def test_update_resource(resource_client, organization):
    ansible_id = str(Resource.get_resource_for_object(organization).ansible_id)
    data = ResourceRequestBody(resource_data={"name": "my_new_org"})
    resp = resource_client.update_resource(ansible_id, data)

    assert resp.status_code == 200
    assert resp.json()["name"] == "my_new_org"

    data = ResourceRequestBody(resource_data={"name": "my_new_org2"})
    resp = resource_client.update_resource(ansible_id, data, partial=True)

    assert resp.status_code == 200
    assert resp.json()["name"] == "my_new_org2"

    new_service_id = str(uuid.uuid4())
    new_ansible_id = str(uuid.uuid4())

    data = ResourceRequestBody(ansible_id=new_ansible_id, service_id=new_service_id)
    resp = resource_client.update_resource(ansible_id, data, partial=True)

    assert resp.status_code == 200
    assert resp.json()["name"] == "my_new_org2"
    assert resp.json()["ansible_id"] == new_ansible_id
    assert resp.json()["service_id"] == new_service_id

    data = ResourceRequestBody(is_partially_migrated=True)
    resp = resource_client.update_resource(new_ansible_id, data, partial=True)

    assert resp.status_code == 200
    assert resp.json()["is_partially_migrated"] is True


@pytest.mark.django_db
def test_delete_resource(resource_client, organization):
    ansible_id = str(Resource.get_resource_for_object(organization).ansible_id)
    resp = resource_client.delete_resource(ansible_id)

    assert resp.status_code == 204

    resp = resource_client.get_resource(ansible_id)
    assert resp.status_code == 404


@pytest.mark.django_db
def test_list_resources(resource_client, organization):
    ansible_id = str(Resource.get_resource_for_object(organization).ansible_id)
    resp = resource_client.list_resources()
    assert resp.status_code == 200

    resp = resource_client.list_resources(filters={"ansible_id": ansible_id})

    assert resp.status_code == 200
    assert resp.json()["count"] == 1
    assert resp.json()["results"][0]["ansible_id"] == ansible_id
    assert resp.json()["results"][0]["is_partially_migrated"] is False
    assert "additional_data" not in resp.json()["results"][0]


@pytest.mark.django_db
def test_bulk_update_resources(resource_client, organization):
    """Test bulk_update_resources client method."""
    resource = Resource.get_resource_for_object(organization)
    ansible_id = str(resource.ansible_id)
    new_service_id = str(uuid.uuid4())
    items = [{"ansible_id": ansible_id, "new_service_id": new_service_id}]

    resp = resource_client.bulk_update_resources(items)
    assert resp.status_code == 200
    assert resp.json()["updated"] == 1
    assert resp.json()["errors"] == []

    resource.refresh_from_db()
    assert str(resource.service_id) == new_service_id


@pytest.mark.django_db
def test_get_resource_type(resource_client):
    resp = resource_client.get_resource_type("shared.organization")

    assert resp.status_code == 200
    assert resp.json()["name"] == "shared.organization"


@pytest.mark.django_db
def test_list_resource_types(resource_client):
    resp = resource_client.list_resource_types()
    assert resp.status_code == 200

    resp = resource_client.list_resource_types(filters={"name": "shared.organization"})

    assert resp.status_code == 200
    assert resp.json()["count"] == 1
    assert resp.json()["results"][0]["name"] == "shared.organization"


@pytest.mark.django_db
def test_list_role_types(resource_client):
    resp = resource_client.list_role_types(filters={"api_slug": "shared.organization"})
    assert resp.status_code == 200
    assert resp.json()["count"] == 1
    assert resp.json()["results"][0]["api_slug"] == "shared.organization"


@pytest.mark.django_db
def test_list_role_permissions(resource_client):
    resp = resource_client.list_role_permissions(filters={"api_slug": "shared.view_organization"})
    assert resp.status_code == 200
    assert resp.json()["count"] == 1
    assert resp.json()["results"][0]["api_slug"] == "shared.view_organization"


@pytest.mark.django_db
def test_list_role_permissions_all_pages(resource_client):
    resp = resource_client.list_role_permissions()
    assert resp.status_code == 200
    assert resp.json()["next"] is not None
    assert resp.json()["count"] > 25


def _assert_assignment_matches_data(assignment, data, obj, actor):
    assert 'created' in data, data
    # assert DateTimeField().to_representation(assignment.created) == data['created']  # TODO
    assert str(assignment.created_by.resource.ansible_id) == data['created_by_ansible_id']
    assert assignment.object_id == str(obj.id)
    assert str(assignment.object_id) == str(data['object_id'])
    if hasattr(obj, 'resource'):
        assert str(obj.resource.ansible_id) == data['object_ansible_id']
        assert 'shared.organization' == data['content_type']
        assert 'Organization Admin' == data['role_definition']
    else:
        assert 'aap.inventory' == data['content_type']
        assert 'change-inv' == data['role_definition']
    if 'user_ansible_id' in data:
        assert str(actor.resource.ansible_id) == data['user_ansible_id']
    elif 'team_ansible_id' in data:
        assert str(actor.resource.ansible_id) == data['team_ansible_id']


@pytest.mark.django_db
def test_sync_org_assignment(resource_client, org_admin_rd, user, organization):
    assignment = org_admin_rd.give_permission(user, organization)
    resp = resource_client.sync_assignment(assignment)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    # Existing assignment should be this current assignment
    _assert_assignment_matches_data(assignment, data, organization, user)

    org_admin_rd.remove_permission(user, organization)
    resp = resource_client.sync_assignment(assignment)  # assignment not actually here locally
    assert resp.status_code == 201, resp.text  # created
    data = resp.json()
    # All the data, on the remote system, should match our original assignment
    _assert_assignment_matches_data(assignment, data, organization, user)


@pytest.mark.django_db
def test_sync_obj_assignment(resource_client, user, inventory, inv_rd):
    assignment = inv_rd.give_permission(user, inventory)
    resp = resource_client.sync_assignment(assignment)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    # Existing assignment should be this current assignment
    _assert_assignment_matches_data(assignment, data, inventory, user)

    inv_rd.remove_permission(user, inventory)
    resp = resource_client.sync_assignment(assignment)  # assignment not actually here locally
    assert resp.status_code == 201, resp.text  # created
    data = resp.json()
    # All the data, on the remote system, should match our original assignment
    _assert_assignment_matches_data(assignment, data, inventory, user)


@pytest.mark.django_db
def test_sync_assignments_lifts_shared_metadata_and_separates_actor_types(
    resource_client, system_user, user, team, organization, inventory, org_admin_rd, inv_rd
):
    with impersonate(system_user):
        user_assignment = org_admin_rd.give_permission(user, organization)
        team_assignment = inv_rd.give_permission(team, inventory)

    with patch.object(resource_client, '_make_request', return_value=MagicMock()) as make_request:
        resource_client.sync_assignments([user_assignment, team_assignment])

    requests_by_path = {call.args[1]: call.kwargs['data'] for call in make_request.call_args_list}
    assert set(requests_by_path) == {'role-user-assignments/bulk-assign/', 'role-team-assignments/bulk-assign/'}
    for payload in requests_by_path.values():
        assert payload['from_service'] == str(service_id())
        assert 'created_by_ansible_id' not in payload
        assert len(payload['assignments']) == 1
        assignment_data = payload['assignments'][0]
        assert 'from_service' not in assignment_data
        assert 'created_by_ansible_id' not in assignment_data


@pytest.mark.django_db
def test_sync_assignment_batches_skip_empty_inputs(resource_client):
    with patch.object(resource_client, '_make_request') as make_request:
        assert resource_client.sync_assignments([]) == []
        assert resource_client.sync_unassignments([]) == []

    make_request.assert_not_called()


@pytest.mark.django_db
def test_sync_assignments_sends_common_creator_once(resource_client, admin_user, user, organization, org_admin_rd):
    with impersonate(admin_user):
        assignment = org_admin_rd.give_permission(user, organization)

    with patch.object(resource_client, '_make_request', return_value=MagicMock()) as make_request:
        resource_client.sync_assignments([assignment])

    make_request.assert_called_once()
    payload = make_request.call_args.kwargs['data']
    assert payload['created_by_ansible_id'] == str(admin_user.resource.ansible_id)
    assert 'created_by_ansible_id' not in payload['assignments'][0]


@pytest.mark.django_db
def test_sync_assignments_serializes_supplied_assignment_missing_from_database(resource_client, user, organization, org_admin_rd):
    assignment = org_admin_rd.give_permission(user, organization)
    org_admin_rd.remove_permission(user, organization)

    with patch.object(resource_client, '_make_request', return_value=MagicMock()) as make_request:
        resource_client.sync_assignments([assignment])

    payload = make_request.call_args.kwargs['data']
    assert payload['assignments'][0]['role_definition'] == org_admin_rd.name
    assert payload['assignments'][0]['user_ansible_id'] == str(user.resource.ansible_id)
    assert payload['assignments'][0]['object_ansible_id'] == str(organization.resource.ansible_id)


@pytest.mark.django_db
def test_sync_unassignments_groups_user_and_team_routes(resource_client, user, team, organization, org_admin_rd):
    operations = [
        (org_admin_rd, user, organization),
        (org_admin_rd, team, organization),
    ]

    with patch.object(resource_client, '_make_request', return_value=MagicMock()) as make_request:
        resource_client.sync_unassignments(operations)

    requests_by_path = {call.args[1]: call.kwargs['data'] for call in make_request.call_args_list}
    assert set(requests_by_path) == {'role-user-assignments/bulk-unassign/', 'role-team-assignments/bulk-unassign/'}
    for payload in requests_by_path.values():
        assert payload['from_service'] == str(service_id())
        assert len(payload['assignments']) == 1
        assert 'from_service' not in payload['assignments'][0]


@pytest.mark.django_db
def test_sync_unassignments_serializes_local_and_global_targets(resource_client, user, inventory, inv_rd):
    global_role = RoleDefinition.objects.managed.sys_auditor
    operations = [(inv_rd, user, inventory), (global_role, user, None)]

    with patch.object(resource_client, '_make_request', return_value=MagicMock()) as make_request:
        resource_client.sync_unassignments(operations)

    make_request.assert_called_once()
    method, path = make_request.call_args.args[:2]
    payload = make_request.call_args.kwargs['data']
    assert method == 'post'
    assert path == 'role-user-assignments/bulk-unassign/'
    assert payload['from_service'] == str(service_id())
    assert {item['role_definition'] for item in payload['assignments']} == {inv_rd.name, global_role.name}
    local_target = next(item for item in payload['assignments'] if item['role_definition'] == inv_rd.name)
    global_target = next(item for item in payload['assignments'] if item['role_definition'] == global_role.name)
    assert local_target['object_id'] == str(inventory.pk)
    assert 'object_ansible_id' not in local_target
    assert global_target['object_id'] is None


@pytest.mark.django_db
def test_get_resource_404(resource_client):
    resource_client.raise_if_bad_request = True

    with pytest.raises(HTTPError):
        resp = resource_client.get_resource(str(uuid.uuid4))
        assert resp.status_code == 404


@pytest.mark.django_db
def test_additional_data_read(resource_client, django_user_model, github_authenticator):
    user = django_user_model.objects.create(username="lisan_al_gaib")

    AuthenticatorUser.objects.create(provider=github_authenticator, user=user, uid="different_uid")

    ansible_id = str(Resource.get_resource_for_object(user).ansible_id)
    resp = resource_client.get_resource(ansible_id)

    assert resp.status_code == 200
    additional = resp.json()["additional_data"]

    assert "social_auth" in additional
    assert len(additional["social_auth"]) == 1
    assert additional["social_auth"][0]["uid"] == "different_uid"
    assert additional["social_auth"][0]["backend_type"] == github_authenticator.type
    assert additional["social_auth"][0]["sso_server"] == "https://github.com/login/oauth/authorize"


@pytest.mark.django_db
@pytest.mark.parametrize('partial', [True, False])
def test_additional_data_write(resource_client, partial):
    "Will remove a permission from a role definition."
    rd = RoleDefinition.objects.create_from_permissions(
        permissions=['aap.change_inventory', 'aap.view_inventory'],
        name='change-inv-for-now',
        content_type=permission_registry.content_type_model.objects.get_for_model(Inventory),
    )
    ansible_id = str(rd.resource.ansible_id)

    # Need this to make a coherent PUT
    resp = resource_client.get_resource(ansible_id)
    assert resp.status_code == 200
    ref = resp.json()

    res_data = ref['resource_data']
    res_data['permissions'] = ['aap.view_inventory', 'fooland.action_unicorns']

    data = ResourceRequestBody(resource_data=res_data)
    resp = resource_client.update_resource(ansible_id, data, partial=partial)
    assert resp.status_code == 200, resp.__dict__

    # Removed the change permission
    assert {perm.api_slug for perm in rd.permissions.all()} == {'aap.view_inventory'}


@pytest.mark.django_db
def test_list_user_assignments(resource_client, org_admin_rd, user, organization):
    """Test listing user role assignments."""
    # Create an assignment for the user
    assignment = org_admin_rd.give_permission(user, organization)

    # Call the list_user_assignments method (doesn't exist yet)
    resp = resource_client.list_user_assignments(user_ansible_id=str(user.resource.ansible_id))

    assert resp.status_code == 200
    data = resp.json()
    assert data["count"] >= 1

    # Find our assignment in the results
    assignment_found = False
    for result in data["results"]:
        if result["user_ansible_id"] == str(user.resource.ansible_id):
            _assert_assignment_matches_data(assignment, result, organization, user)
            assignment_found = True
            break

    assert assignment_found, "User assignment not found in list results"


@pytest.mark.django_db
def test_list_team_assignments(resource_client, inv_rd, team, inventory):
    """Test listing team role assignments."""
    # Create an assignment for the team
    assignment = inv_rd.give_permission(team, inventory)

    # Call the list_team_assignments method (doesn't exist yet)
    resp = resource_client.list_team_assignments(team_ansible_id=str(team.resource.ansible_id))

    assert resp.status_code == 200
    data = resp.json()
    assert data["count"] >= 1

    # Find our assignment in the results
    assignment_found = False
    for result in data["results"]:
        if result["team_ansible_id"] == str(team.resource.ansible_id):
            _assert_assignment_matches_data(assignment, result, inventory, team)
            assignment_found = True
            break

    assert assignment_found, "Team assignment not found in list results"


@pytest.mark.django_db
@pytest.mark.parametrize('bulk', [False, True])
def test_sync_assignment_rejects_missing_required_uuid(resource_client, user, organization, org_admin_rd, bulk):
    assignment = org_admin_rd.give_permission(user, organization)
    type(assignment).objects.filter(pk=assignment.pk).update(object_ansible_id=None)
    assignment.object_ansible_id = None
    with patch.object(resource_client, '_make_request') as request:
        with pytest.raises(ValueError, match='required object_ansible_id'):
            if bulk:
                resource_client.sync_assignments([assignment])
            else:
                resource_client.sync_assignment(assignment)
    request.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize('bulk', [False, True])
def test_sync_unassignment_registered_nonshared_type_uses_uuid(resource_client, user, bulk):
    from ansible_base.authentication.models import Authenticator
    from ansible_base.rbac.models import DABContentType, RoleDefinition

    obj = Authenticator.objects.create(name='Unassign Auth', type='ansible_base.authentication.authenticator_plugins.local')
    ct = DABContentType.objects.get_for_model(obj)
    assert ct.service != 'shared'
    rd = RoleDefinition.objects.create(name='Unassign Auth', content_type=ct, managed=True)
    with patch.object(resource_client, '_make_request') as request:
        if bulk:
            resource_client.sync_unassignments([(rd, user, obj)])
        else:
            resource_client.sync_unassignment(rd, user, obj)
    data = request.call_args.kwargs['data']
    item = data['assignments'][0] if bulk else data
    assert item['object_ansible_id'] == str(Resource.get_resource_for_object(obj).ansible_id)
    assert item['object_id'] == str(obj.pk)


@pytest.mark.django_db
@pytest.mark.parametrize('bulk', [False, True])
def test_sync_unassignment_preserves_supplied_remote_uuid(resource_client, user, foo_type, bulk):
    from ansible_base.rbac.remote import RemoteObject

    foo_rd = RoleDefinition.objects.create(name='Remote UUID removal', content_type=foo_type, managed=True)
    ansible_id = str(uuid.uuid4())
    obj = RemoteObject(foo_type, 42, ansible_id=ansible_id)
    with (
        patch.object(resource_client, '_make_request') as request,
        patch('ansible_base.rbac.remote.has_ansible_id', side_effect=AssertionError('must trust supplied UUID')),
    ):
        if bulk:
            resource_client.sync_unassignments([(foo_rd, user, obj)])
        else:
            resource_client.sync_unassignment(foo_rd, user, obj)
    data = request.call_args.kwargs['data']
    item = data['assignments'][0] if bulk else data
    assert item['object_ansible_id'] == ansible_id
    assert item['object_id'] == str(obj.pk)


@pytest.mark.django_db
def test_bulk_identifier_validation_reuses_loaded_content_types(resource_client, user, organization, org_admin_rd):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from ansible_base.rbac.models import DABContentType, RoleUserAssignment

    assignment = org_admin_rd.give_permission(user, organization)
    assignments = list(RoleUserAssignment.objects.filter(pk=assignment.pk))
    with patch.object(resource_client, '_make_request'), CaptureQueriesContext(connection) as queries:
        resource_client.sync_assignments(assignments)
    # The bulk loader joins content types; validation must not reload them per row.
    assert not any(f'FROM "{DABContentType._meta.db_table}"' in query['sql'] for query in queries)


@pytest.mark.django_db
@pytest.mark.parametrize('bulk', [False, True])
def test_sync_unassignment_missing_registered_resource_never_uses_pk(resource_client, user, bulk):
    from ansible_base.authentication.models import Authenticator
    from ansible_base.rbac.models import DABContentType

    obj = Authenticator.objects.create(name='Missing Resource Auth', type='ansible_base.authentication.authenticator_plugins.local')
    rd = RoleDefinition.objects.create(name='Missing Resource Auth', content_type=DABContentType.objects.get_for_model(obj), managed=True)
    Resource.get_resource_for_object(obj).delete()
    with patch.object(resource_client, '_make_request') as request:
        with pytest.raises(Resource.DoesNotExist):
            if bulk:
                resource_client.sync_unassignments([(rd, user, obj)])
            else:
                resource_client.sync_unassignment(rd, user, obj)
    request.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize('bulk', [False, True])
@pytest.mark.parametrize('operation', ['give', 'remove'])
def test_remote_sync_requires_supplied_uuid(resource_client, user, foo_type, bulk, operation):
    from ansible_base.rbac.remote import RemoteObject

    rd = RoleDefinition.objects.create(name='Remote Missing UUID', content_type=foo_type, managed=True)
    obj = RemoteObject(foo_type, 42)
    assignment = rd.give_permission(user, obj)
    with patch.object(resource_client, '_make_request') as request:
        with pytest.raises(ValueError, match='required object_ansible_id'):
            if operation == 'give':
                if bulk:
                    resource_client.sync_assignments([assignment])
                else:
                    resource_client.sync_assignment(assignment)
            elif bulk:
                resource_client.sync_unassignments([(rd, user, obj)])
            else:
                resource_client.sync_unassignment(rd, user, obj)
    request.assert_not_called()
