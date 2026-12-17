from unittest import mock

import pytest
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings

from ansible_base.rbac.remote import get_resource_registry, has_ansible_id, object_id_fallback_allowed_for_content_type, resolve_object_identifier
from ansible_base.resource_registry.registry import ResourceConfig, ResourceRegistry, get_registry
from test_app.models import Inventory, Organization, Original1, Original2, Proxy1, Proxy2, ProxyInventory


@pytest.mark.django_db
@pytest.mark.parametrize(
    'model,expected',
    [(Organization, True), (Original1, True), (Proxy1, True), (Original2, True), (Proxy2, True), (Inventory, False), (ProxyInventory, False)],
)
def test_registration_uses_local_models_without_queries(model, expected, django_assert_num_queries):
    with django_assert_num_queries(0):
        assert has_ansible_id(model) is expected


@pytest.mark.django_db
def test_explicit_appconfig_installation(settings, django_assert_num_queries):
    installed = [
        'ansible_base.resource_registry.apps.ResourceRegistryConfig' if app == 'ansible_base.resource_registry' else app for app in settings.INSTALLED_APPS
    ]
    with override_settings(INSTALLED_APPS=installed):
        assert apps.is_installed('ansible_base.resource_registry')
        with django_assert_num_queries(0):
            assert get_resource_registry() is not None
            assert has_ansible_id(Organization)


def test_missing_registry_configuration_does_not_allow_pk_fallback(settings):
    del settings.ANSIBLE_BASE_RESOURCE_CONFIG_MODULE
    ct = mock.Mock(is_remote=False)
    ct.model_class.return_value = Inventory
    with pytest.raises(ImproperlyConfigured, match='ANSIBLE_BASE_RESOURCE_CONFIG_MODULE'):
        has_ansible_id(Inventory)
    with pytest.raises(ImproperlyConfigured, match='ANSIBLE_BASE_RESOURCE_CONFIG_MODULE'):
        object_id_fallback_allowed_for_content_type(ct)


def test_registry_instances_do_not_share_registrations():
    registered = ResourceRegistry([ResourceConfig(Organization)])
    empty = ResourceRegistry([])
    assert registered.get_config_for_model(model=Organization).model is Organization
    assert empty.get_resources() == {}
    with pytest.raises(KeyError):
        empty.get_config_for_model(model=Organization)
    assert Organization._meta.label in registered.get_resources()


def test_configured_resource_list_changes_do_not_retain_old_types(monkeypatch):
    from test_app import resource_api

    assert get_registry().get_config_for_model(model=Organization).model is Organization
    monkeypatch.setattr(resource_api, 'RESOURCE_LIST', [])
    assert get_registry().get_resources() == {}
    assert has_ansible_id(Organization) is False


@pytest.mark.parametrize('model', [Proxy1, Proxy2])
def test_registry_normalizes_proxy_classes_and_labels(model):
    registry = get_registry()
    assert registry.get_config_for_model(model=model).model is model._meta.concrete_model
    assert registry.get_config_for_model(model_label=model._meta.label).model is model._meta.concrete_model


def test_source_uuid_does_not_consult_local_registration(settings):
    del settings.ANSIBLE_BASE_RESOURCE_CONFIG_MODULE
    ct = mock.Mock(is_remote=True)
    with mock.patch('ansible_base.rbac.remote.has_ansible_id', side_effect=AssertionError('must trust supplied UUID')):
        assert resolve_object_identifier(ct, '42', '00000000-0000-0000-0000-000000000042') == '00000000-0000-0000-0000-000000000042'


def test_has_ansible_id_rejects_remote_standins():
    from ansible_base.rbac.remote import RemoteObject

    with pytest.raises(TypeError, match='local Django model class'):
        has_ansible_id(RemoteObject)
