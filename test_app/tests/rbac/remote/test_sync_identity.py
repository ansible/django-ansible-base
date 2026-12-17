"""Identity survives service transport and reloading without guessing remote registration."""

from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from django.test import override_settings

from ansible_base.lib.utils.response import get_relative_url
from ansible_base.rbac.models import DABContentType, DABPermission, RoleDefinition, RoleTeamAssignment, RoleUserAssignment
from ansible_base.rbac.remote import RemoteObject
from ansible_base.resource_registry.rest_client import ResourceAPIClient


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
@pytest.mark.parametrize('bulk', [False, True])
def test_uuid_must_match_local_role_type(admin_api_client, rando, inv_rd, inventory, organization, bulk):
    item = {
        'role_definition': inv_rd.name,
        'user_ansible_id': str(rando.resource.ansible_id),
        'object_id': str(inventory.pk),
        'object_ansible_id': str(organization.resource.ansible_id),
    }
    payload = {'from_service': str(uuid4()), 'assignments': [item]} if bulk else item
    action = 'bulk-assign' if bulk else 'assign'
    response = admin_api_client.post(get_relative_url(f'serviceuserassignment-{action}'), payload, format='json')
    assert response.status_code == 400
    assert not RoleUserAssignment.objects.filter(role_definition=inv_rd).exists()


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
def test_object_deletion_selects_app_and_model(admin_api_client, rando, foo_type, foo_rd):
    other_type = DABContentType.objects.create(service='other', app_label='other_app', model=foo_type.model)
    permission = DABPermission.objects.create(codename='foo_foo', content_type=other_type)
    other_rd = RoleDefinition.objects.create_from_permissions(name='Other foo', permissions=[permission.api_slug], content_type=other_type)
    ansible_id = str(uuid4())
    first = foo_rd.give_permission(rando, RemoteObject(foo_type, 42, ansible_id=ansible_id))
    second = other_rd.give_permission(rando, RemoteObject(other_type, 42, ansible_id=ansible_id))
    data = {'resource_type': f'{foo_type.app_label}.{foo_type.model}', 'resource_pk': '42', 'object_ansible_id': ansible_id}
    response = admin_api_client.post(get_relative_url('serviceobjectdelete-list'), data, format='json')
    assert response.status_code == 200
    assert not RoleUserAssignment.objects.filter(pk=first.pk).exists()
    assert RoleUserAssignment.objects.filter(pk=second.pk).exists()


@pytest.mark.django_db
def test_role_relations_use_configured_registry(settings, org_member_rd):
    installed = [
        'ansible_base.resource_registry.apps.ResourceRegistryConfig' if app == 'ansible_base.resource_registry' else app for app in settings.INSTALLED_APPS
    ]
    with override_settings(INSTALLED_APPS=installed), patch('ansible_base.rbac.models.role.has_ansible_id', return_value=False) as predicate:
        assert 'resource' in org_member_rd.ignore_relations
        predicate.assert_called_with(type(org_member_rd))


def test_signal_models_follow_current_registry(monkeypatch):
    from ansible_base.resource_registry.signals.handlers import get_resource_models
    from test_app import resource_api

    assert get_resource_models()
    monkeypatch.setattr(resource_api, 'RESOURCE_LIST', [])
    assert get_resource_models() == set()


@pytest.mark.django_db
@pytest.mark.parametrize('actor_type', ['user', 'team'])
@pytest.mark.parametrize('supplied_uuid', ['correct', 'unknown', 'missing', 'null'])
def test_registered_cleanup_matches_pk_or_uuid(admin_api_client, rando, team, organization, org_member_rd, supplied_uuid, actor_type, settings):
    from test_app.models import Organization

    settings.ANSIBLE_BASE_ALLOW_TEAM_ORG_PERMS = True
    settings.ANSIBLE_BASE_ALLOW_TEAM_ORG_MEMBER = True
    actor = rando if actor_type == 'user' else team
    assignment_model = RoleUserAssignment if actor_type == 'user' else RoleTeamAssignment
    other = Organization.objects.create(name='Another cleanup target')
    unrelated = Organization.objects.create(name='Unrelated cleanup target')
    first = org_member_rd.give_permission(actor, organization)
    second = org_member_rd.give_permission(actor, other)
    untouched = org_member_rd.give_permission(actor, unrelated)
    assignment_model.objects.filter(pk=untouched.pk).update(object_ansible_id=None)
    ct = DABContentType.objects.get_for_model(organization)
    data = {'resource_type': f'{ct.app_label}.{ct.model}', 'resource_pk': str(other.pk)}
    if supplied_uuid != 'missing':
        data['object_ansible_id'] = None if supplied_uuid == 'null' else str(organization.resource.ansible_id) if supplied_uuid == 'correct' else str(uuid4())
    response = admin_api_client.post(get_relative_url('serviceobjectdelete-list'), data, format='json')
    assert response.status_code == 200
    assert assignment_model.objects.filter(pk=first.pk).exists() is (supplied_uuid != 'correct')
    assert not assignment_model.objects.filter(pk=second.pk).exists()
    assert assignment_model.objects.filter(pk=untouched.pk).exists()


@pytest.mark.django_db
@pytest.mark.parametrize('resource_already_removed', [False, True])
def test_registered_cleanup_sends_uuid_after_resource_deletion(organization, resource_already_removed):
    from ansible_base.resource_registry.signals.handlers import remove_resource

    ansible_id = str(organization.resource.ansible_id)
    if resource_already_removed:
        remove_resource(type(organization), organization)
    client = ResourceAPIClient('https://unused.example', '/service-index/')
    with patch.object(client, '_make_request', return_value=Mock(status_code=200)) as request:
        client.sync_object_deletion(organization)
    data = request.call_args.kwargs['data']
    assert data['object_ansible_id'] == ansible_id
    assert 'resource_service' not in data


@pytest.mark.django_db
def test_remote_cleanup_accepts_pk_only(admin_api_client, rando, foo_type, foo_rd):
    assignment = foo_rd.give_permission(rando, RemoteObject(foo_type, 42))
    response = admin_api_client.post(
        get_relative_url('serviceobjectdelete-list'),
        {
            'resource_type': f'{foo_type.app_label}.{foo_type.model}',
            'resource_pk': '42',
        },
        format='json',
    )
    assert response.status_code == 200
    assert not RoleUserAssignment.objects.filter(pk=assignment.pk).exists()


@pytest.mark.django_db
@pytest.mark.parametrize('remote', [False, True])
def test_cleanup_client_sends_pk_without_uuid(organization, foo_type, remote):
    from ansible_base.resource_registry.models import Resource

    obj = RemoteObject(foo_type, 42) if remote else organization
    if not remote:
        Resource.get_resource_for_object(obj).delete()
    client = ResourceAPIClient('https://unused.example', '/service-index/')
    with patch.object(client, '_make_request', return_value=Mock(status_code=200)) as request:
        client.sync_object_deletion(obj)
    data = request.call_args.kwargs['data']
    assert data['resource_pk'] == str(obj.pk)
    assert 'object_ansible_id' not in data
