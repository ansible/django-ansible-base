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
@pytest.mark.parametrize('service', [None, 'foo', 'other'])
def test_object_deletion_requires_service_identity(admin_api_client, rando, foo_type, foo_rd, service):
    other_type = DABContentType.objects.create(service='other', app_label=foo_type.app_label, model=foo_type.model)
    permission = DABPermission.objects.create(codename='foo_foo', content_type=other_type)
    other_rd = RoleDefinition.objects.create_from_permissions(name='Other foo', permissions=[permission.api_slug], content_type=other_type)
    ansible_id = str(uuid4())
    first = foo_rd.give_permission(rando, RemoteObject(foo_type, 42, ansible_id=ansible_id))
    second = other_rd.give_permission(rando, RemoteObject(other_type, 42, ansible_id=ansible_id))
    data = {'resource_type': f'{foo_type.app_label}.{foo_type.model}', 'resource_pk': '42', 'object_ansible_id': ansible_id}
    if service is not None:
        data['resource_service'] = service
    response = admin_api_client.post(get_relative_url('serviceobjectdelete-list'), data, format='json')
    assert response.status_code == (400 if service is None else 200)
    assert RoleUserAssignment.objects.filter(pk=first.pk).exists() is (service != 'foo')
    assert RoleUserAssignment.objects.filter(pk=second.pk).exists() is (service != 'other')


@pytest.mark.django_db
def test_reconciliation_publishes_removals(rando, organization, org_member_rd):
    from ansible_base.authentication.utils.claims import ReconcileUser

    assignment = org_member_rd.give_permission(rando, organization)
    reconciler = ReconcileUser({}, rando, Mock())
    reconciler.permissions_cache.cache_existing([assignment])
    reconciler.permissions_cache.add_or_remove(org_member_rd.name, False, organization=organization)
    client = Mock()
    with (
        patch('ansible_base.rbac.sync.reverse_sync_enabled_all_conditions', return_value=True),
        patch('ansible_base.resource_registry.utils.sync_to_resource_server.get_current_user_resource_client', return_value=client),
    ):
        reconciler.apply_permissions()
    client.sync_unassignments.assert_called_once_with([(org_member_rd, rando, organization)])
    assert not RoleUserAssignment.objects.filter(pk=assignment.pk).exists()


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
@pytest.mark.parametrize('supplied_uuid', ['correct', 'unknown', 'missing'])
def test_registered_cleanup_never_uses_sender_pk(admin_api_client, rando, organization, org_member_rd, supplied_uuid):
    from test_app.models import Organization

    other = Organization.objects.create(name='Another cleanup target')
    first = org_member_rd.give_permission(rando, organization)
    second = org_member_rd.give_permission(rando, other)
    ct = DABContentType.objects.get_for_model(organization)
    data = {'resource_service': ct.service, 'resource_type': f'{ct.app_label}.{ct.model}', 'resource_pk': str(other.pk)}
    if supplied_uuid != 'missing':
        data['object_ansible_id'] = str(organization.resource.ansible_id) if supplied_uuid == 'correct' else str(uuid4())
    response = admin_api_client.post(get_relative_url('serviceobjectdelete-list'), data, format='json')
    assert response.status_code == (400 if supplied_uuid == 'missing' else 200)
    assert RoleUserAssignment.objects.filter(pk=first.pk).exists() is (supplied_uuid != 'correct')
    assert RoleUserAssignment.objects.filter(pk=second.pk).exists()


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
    assert data['resource_service'] == 'shared'


@pytest.mark.django_db
def test_remote_cleanup_missing_uuid_does_not_use_pk(admin_api_client, rando, foo_type, foo_rd):
    assignment = foo_rd.give_permission(rando, RemoteObject(foo_type, 42))
    response = admin_api_client.post(
        get_relative_url('serviceobjectdelete-list'),
        {
            'resource_service': foo_type.service,
            'resource_type': f'{foo_type.app_label}.{foo_type.model}',
            'resource_pk': '42',
        },
        format='json',
    )
    assert response.status_code == 400
    assert RoleUserAssignment.objects.filter(pk=assignment.pk).exists()
