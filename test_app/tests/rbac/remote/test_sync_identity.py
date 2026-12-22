"""Identity survives service transport and reloading without guessing remote registration."""

from unittest.mock import patch
from uuid import uuid4

import pytest
from django.test import override_settings
from rest_framework.exceptions import PermissionDenied

from ansible_base.lib.utils.response import get_relative_url
from ansible_base.rbac.models import ObjectRole, RoleEvaluation, RoleTeamAssignment, RoleUserAssignment
from ansible_base.rbac.policies import check_content_obj_permission
from ansible_base.rbac.remote import GenericObject, RemoteObject
from ansible_base.resource_registry.rest_client import ResourceAPIClient
from test_app.tests.resource_registry.conftest import enable_reverse_sync  # noqa: F401


@pytest.mark.django_db
def test_local_reference_preserves_local_permissions(rando, inv_rd):
    obj = GenericObject(inv_rd.content_type, 99999999)
    with override_settings(ANSIBLE_BASE_ENFORCE_REMOTE_OBJECT_PERMISSIONS=False):
        with pytest.raises(PermissionDenied):
            check_content_obj_permission(rando, obj)
        inv_rd.give_permission(rando, obj)
        check_content_obj_permission(rando, obj)


@pytest.mark.django_db
@pytest.mark.parametrize('bulk', [False, True])
def test_local_uuid_must_match_role_type(admin_api_client, rando, team, org_inv_rd, bulk):
    item = {
        'role_definition': org_inv_rd.name,
        'user_ansible_id': str(rando.resource.ansible_id),
        'object_ansible_id': str(team.resource.ansible_id),
    }
    action = 'bulk-assign' if bulk else 'assign'
    payload = {'from_service': str(uuid4()), 'assignments': [item]} if bulk else item
    response = admin_api_client.post(get_relative_url(f'serviceuserassignment-{action}'), payload, format='json')
    assert response.status_code == 400, response.data
    assert not RoleUserAssignment.objects.filter(role_definition=org_inv_rd).exists()


@pytest.mark.django_db
@pytest.mark.parametrize('team_actor', [False, True])
def test_delete_orphaned_local_assignment(admin_api_client, rando, team, inv_rd, team_actor):
    actor = team if team_actor else rando
    assignment = inv_rd.give_permission(actor, GenericObject(inv_rd.content_type, 99999999))
    model = type(assignment)
    role_id = assignment.object_role_id
    assert RoleEvaluation.objects.filter(role_id=role_id).exists()

    route = 'roleteamassignment-detail' if team_actor else 'roleuserassignment-detail'
    response = admin_api_client.delete(get_relative_url(route, kwargs={'pk': assignment.pk}))
    assert response.status_code == 204, response.data
    assert not model.objects.filter(pk=assignment.pk).exists()
    assert not ObjectRole.objects.filter(pk=role_id).exists()
    assert not RoleEvaluation.objects.filter(role_id=role_id).exists()


@pytest.mark.django_db
@pytest.mark.parametrize('bulk', [False, True])
@pytest.mark.parametrize('actor_type', ['user', 'team'])
@pytest.mark.parametrize('role_fixture, target_fixture', [('inv_rd', 'inventory'), ('org_inv_rd', 'organization')])
def test_assign_missing_local_target_is_rejected(admin_api_client, rando, team, request, role_fixture, target_fixture, actor_type, bulk):
    role = request.getfixturevalue(role_fixture)
    actor = rando if actor_type == 'user' else team
    item = {
        'role_definition': role.name,
        f'{actor_type}_ansible_id': str(actor.resource.ansible_id),
        'object_id': '99999999',
    }
    action = 'bulk-assign' if bulk else 'assign'
    if bulk:
        target = request.getfixturevalue(target_fixture)
        payload = {'from_service': str(uuid4()), 'assignments': [dict(item, object_id=str(target.pk)), item]}
    else:
        payload = item
    response = admin_api_client.post(get_relative_url(f'service{actor_type}assignment-{action}'), payload, format='json')
    assert response.status_code == 400, response.data
    errors = response.data['assignments'][1] if bulk else response.data
    assert errors['object_id'] == ['Object does not exist.']
    assert not RoleUserAssignment.objects.filter(role_definition=role).exists()
    assert not RoleTeamAssignment.objects.filter(role_definition=role).exists()
    assert not ObjectRole.objects.filter(role_definition=role).exists()


@pytest.mark.django_db
@pytest.mark.parametrize('bulk', [False, True])
def test_assign_uuid_with_missing_local_row_is_rejected(admin_api_client, rando, organization, org_inv_rd, bulk):
    from ansible_base.resource_registry.models import Resource

    resource = organization.resource
    Resource.objects.filter(pk=resource.pk).update(object_id='99999999')
    item = {
        'role_definition': org_inv_rd.name,
        'user_ansible_id': str(rando.resource.ansible_id),
        'object_ansible_id': str(resource.ansible_id),
    }
    action = 'bulk-assign' if bulk else 'assign'
    payload = {'from_service': str(uuid4()), 'assignments': [item]} if bulk else item
    response = admin_api_client.post(get_relative_url(f'serviceuserassignment-{action}'), payload, format='json')
    assert response.status_code == 400, response.data
    errors = response.data['assignments'][0] if bulk else response.data
    assert errors['object_id'] == ['Object does not exist.']
    assert not RoleUserAssignment.objects.filter(role_definition=org_inv_rd).exists()


@pytest.mark.django_db
@pytest.mark.parametrize('bulk', [False, True])
@pytest.mark.parametrize('actor_type', ['user', 'team'])
@pytest.mark.parametrize('role_fixture', ['inv_rd', 'org_inv_rd'])
def test_service_unassign_missing_local_target_preserves_identity(admin_api_client, rando, team, request, role_fixture, bulk, actor_type):
    from ansible_base.rbac.service_api.views import BaseSerivceRoleAssignmentViewSet

    role = request.getfixturevalue(role_fixture)
    actor = rando if actor_type == 'user' else team
    ansible_id = str(uuid4())
    assignment = role.give_permission(actor, GenericObject(role.content_type, 99999999, ansible_id=ansible_id))
    role_id = assignment.object_role_id
    item = {
        'role_definition': role.name,
        f'{actor_type}_ansible_id': str(actor.resource.ansible_id),
        'object_id': '99999999',
    }
    action = 'bulk-unassign' if bulk else 'unassign'
    payload = {'from_service': str(uuid4()), 'assignments': [item]} if bulk else item
    with patch.object(BaseSerivceRoleAssignmentViewSet, 'remote_secondary_sync_unassignment') as sync:
        response = admin_api_client.post(get_relative_url(f'service{actor_type}assignment-{action}'), payload, format='json')
    assert response.status_code == (200 if bulk else 204), response.data
    assert not type(assignment).objects.filter(pk=assignment.pk).exists()
    assert not ObjectRole.objects.filter(pk=role_id).exists()
    assert not RoleEvaluation.objects.filter(role_id=role_id).exists()
    sync.assert_called_once()
    target = sync.call_args.args[2]
    assert type(target) is GenericObject
    assert target.content_type == role.content_type
    assert target.pk == 99999999
    assert target.ansible_id == ansible_id


@pytest.mark.django_db
@pytest.mark.parametrize('team_actor', [False, True])
@pytest.mark.parametrize('has_uuid', [False, True])
def test_orphaned_local_delete_sync_preserves_identity(admin_api_client, rando, team, org_inv_rd, enable_reverse_sync, team_actor, has_uuid):  # noqa: F811
    actor = team if team_actor else rando
    ansible_id = str(uuid4()) if has_uuid else None
    assignment = org_inv_rd.give_permission(actor, GenericObject(org_inv_rd.content_type, 99999999, ansible_id=ansible_id))
    model = type(assignment)
    role_id = assignment.object_role_id
    client = ResourceAPIClient('https://unused.example', '/service-index/')
    route = 'roleteamassignment-detail' if team_actor else 'roleuserassignment-detail'
    with (
        enable_reverse_sync(),
        override_settings(RESOURCE_SERVER={'URL': 'http://gateway.example.com', 'SECRET_KEY': 'test-secret'}),
        patch('ansible_base.resource_registry.utils.sync_to_resource_server.get_current_user_resource_client', return_value=client),
        patch.object(client, '_make_request') as request,
    ):
        if has_uuid:
            response = admin_api_client.delete(get_relative_url(route, kwargs={'pk': assignment.pk}))
            assert response.status_code == 204, response.data
        else:
            with pytest.raises(ValueError, match='required object_ansible_id'):
                admin_api_client.delete(get_relative_url(route, kwargs={'pk': assignment.pk}))
    if has_uuid:
        sent = request.call_args.kwargs['data']
        assert sent['object_id'] == '99999999'
        assert sent['object_ansible_id'] == ansible_id
        assert not model.objects.filter(pk=assignment.pk).exists()
    else:
        request.assert_not_called()
        assert model.objects.filter(pk=assignment.pk).exists()
        assert ObjectRole.objects.filter(pk=role_id).exists()
        assert RoleEvaluation.objects.filter(role_id=role_id).exists()


@pytest.mark.django_db
@pytest.mark.parametrize('bulk', [False, True])
@pytest.mark.parametrize('actor_type', ['user', 'team'])
def test_remote_assignment_transport_round_trip(admin_api_client, rando, team, foo_rd, foo_type, bulk, actor_type):
    actor = rando if actor_type == 'user' else team
    model = RoleUserAssignment if actor_type == 'user' else RoleTeamAssignment
    ansible_id = str(uuid4())  # Deliberately absent from the receiving service's Resource table.
    item = {
        'role_definition': foo_rd.name,
        f'{actor_type}_ansible_id': str(actor.resource.ansible_id),
        'object_id': '42',
        'object_ansible_id': ansible_id,
        'parent_reference': '17',
    }
    action = 'bulk-assign' if bulk else 'assign'
    payload = {'from_service': str(uuid4()), 'assignments': [item]} if bulk else item
    response = admin_api_client.post(get_relative_url(f'service{actor_type}assignment-{action}'), payload, format='json')
    assert response.status_code in (200, 201), response.data
    assignment = model.objects.prefetch_related('content_object').get(role_definition=foo_rd)
    assert str(assignment.object_ansible_id) == ansible_id
    assert assignment.content_object.ansible_id == ansible_id
    assert assignment.object_role.parent_reference == '17'

    client = ResourceAPIClient('https://unused.example', '/service-index/')
    with patch.object(client, '_make_request') as request:
        if bulk:
            client.sync_assignments([assignment])
        else:
            client.sync_assignment(assignment)
        outgoing = request.call_args.kwargs['data']
        sent = outgoing['assignments'][0] if bulk else outgoing
        assert sent['object_id'] == '42'
        assert sent['object_ansible_id'] == ansible_id

    # Removal uses a freshly loaded stand-in, not the originally supplied object.
    with patch.object(client, '_make_request') as request:
        if bulk:
            client.sync_unassignments([(foo_rd, actor, assignment.content_object)])
        else:
            client.sync_unassignment(foo_rd, actor, assignment.content_object)
        outgoing = request.call_args.kwargs['data']
    action = 'bulk-unassign' if bulk else 'unassign'
    response = admin_api_client.post(get_relative_url(f'service{actor_type}assignment-{action}'), outgoing, format='json')
    assert response.status_code in (200, 204), response.data
    assert not model.objects.filter(role_definition=foo_rd).exists()


@pytest.mark.django_db
@pytest.mark.parametrize('prefetch', [False, True])
def test_reloaded_remote_identity_is_per_assignment(rando, team, foo_rd, foo_type, prefetch):
    first_id, second_id = str(uuid4()), str(uuid4())
    first = foo_rd.give_permission(rando, RemoteObject(foo_type, 42, ansible_id=first_id))
    second = foo_rd.give_permission(team, RemoteObject(foo_type, 42, ansible_id=second_id))
    first_qs = RoleUserAssignment.objects.all()
    second_qs = RoleTeamAssignment.objects.all()
    if prefetch:
        first_qs = first_qs.prefetch_related('content_object')
        second_qs = second_qs.prefetch_related('content_object')
    assert first_qs.get(pk=first.pk).content_object.ansible_id == first_id
    assert second_qs.get(pk=second.pk).content_object.ansible_id == second_id


@pytest.mark.django_db
def test_local_uuid_overrides_sender_pk(admin_api_client, rando, org_member_rd, organization):
    response = admin_api_client.post(
        get_relative_url('serviceuserassignment-assign'),
        {
            'role_definition': org_member_rd.name,
            'user_ansible_id': str(rando.resource.ansible_id),
            'object_id': '99999999',
            'object_ansible_id': str(organization.resource.ansible_id),
        },
        format='json',
    )
    assert response.status_code == 201, response.data
    assert response.data['object_id'] == str(organization.pk)


@pytest.mark.django_db
def test_remote_uuid_requires_source_pk(admin_api_client, rando, foo_rd):
    response = admin_api_client.post(
        get_relative_url('serviceuserassignment-assign'),
        {
            'role_definition': foo_rd.name,
            'user_ansible_id': str(rando.resource.ansible_id),
            'object_ansible_id': str(uuid4()),
        },
        format='json',
    )
    assert response.status_code == 400
    assert 'object_id' in response.data


@pytest.mark.django_db
def test_role_relations_use_configured_registry(settings, org_member_rd):
    installed = [
        'ansible_base.resource_registry.apps.ResourceRegistryConfig' if app == 'ansible_base.resource_registry' else app for app in settings.INSTALLED_APPS
    ]
    with override_settings(INSTALLED_APPS=installed), patch('ansible_base.rbac.models.role.has_ansible_id', return_value=False) as predicate:
        assert 'resource' in org_member_rd.ignore_relations
        predicate.assert_called_with(type(org_member_rd))


@pytest.mark.django_db
@pytest.mark.parametrize('team_actor', [False, True])
def test_missing_remote_uuid_does_not_delete(admin_api_client, rando, team, foo_rd, foo_type, enable_reverse_sync, team_actor):  # noqa: F811
    actor = team if team_actor else rando
    assignment = foo_rd.give_permission(actor, RemoteObject(foo_type, 42))
    model = type(assignment)
    role_id = assignment.object_role_id
    evaluations = set(RoleEvaluation.objects.filter(role_id=role_id).values_list('codename', 'content_type_id', 'object_id'))
    client = ResourceAPIClient('https://unused.example', '/service-index/')
    route = 'roleteamassignment-detail' if team_actor else 'roleuserassignment-detail'
    with (
        enable_reverse_sync(),
        override_settings(RESOURCE_SERVER={'URL': 'http://gateway.example.com', 'SECRET_KEY': 'test-secret'}),
        patch('ansible_base.resource_registry.utils.sync_to_resource_server.get_current_user_resource_client', return_value=client),
        patch.object(client, '_make_request') as request,
    ):
        with pytest.raises(ValueError, match='required object_ansible_id'):
            admin_api_client.delete(get_relative_url(route, kwargs={'pk': assignment.pk}))
    request.assert_not_called()
    assert model.objects.filter(pk=assignment.pk).exists()
    assert ObjectRole.objects.filter(pk=role_id).exists()
    assert set(RoleEvaluation.objects.filter(role_id=role_id).values_list('codename', 'content_type_id', 'object_id')) == evaluations
