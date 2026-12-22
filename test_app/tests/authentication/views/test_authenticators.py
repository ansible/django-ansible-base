import pytest
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from ansible_base.authentication.models import Authenticator
from ansible_base.authentication.views import AuthenticatorViewSet
from ansible_base.lib.utils.response import get_relative_url
from ansible_base.rest_pagination import DefaultPaginator


@pytest.mark.django_db
def test_authenticators_view_denies_delete_last_enabled_authenticator(admin_api_client, system_user, local_authenticator):
    """
    Test that the admin can't delete the last enabled authenticator.
    """

    url = get_relative_url("authenticator-detail", kwargs={'pk': local_authenticator.pk})
    response = admin_api_client.delete(url)
    assert response.status_code == 400
    assert response.data['details'] == "Authenticator cannot be deleted, as no authenticators would be enabled"


@pytest.mark.django_db
def test_authenticators_metadata_not_instanced_on_create(admin_api_client, local_authenticator):
    url = get_relative_url("authenticator-list")
    response = admin_api_client.options(url)
    assert response.status_code == 200
    assert response.data['actions']['POST']['slug']["read_only"] is False


def test_authenticators_metadata_instanced_on_update(admin_api_client, local_authenticator):
    url = get_relative_url("authenticator-detail", kwargs={'pk': local_authenticator.pk})
    response = admin_api_client.options(url)
    assert response.status_code == 200
    assert response.data['actions']['PUT']['slug']["read_only"] is True


@pytest.mark.django_db
def test_patch_authenticator_with_empty_configuration(admin_api_client, ldap_authenticator, ldap_configuration):
    """
    Test that PATCHing an authenticator with an empty configuration dict
    succeeds without requiring all configuration fields to be re-sent.
    Regression test for AAP-45971.
    """
    url = get_relative_url("authenticator-detail", kwargs={'pk': ldap_authenticator.pk})
    response = admin_api_client.patch(url, data={"configuration": {}}, format='json')
    assert response.status_code == 200
    ldap_authenticator.refresh_from_db()
    assert ldap_authenticator.configuration['SERVER_URI'] == ldap_configuration['SERVER_URI']
    assert ldap_authenticator.configuration['USER_ATTR_MAP'] == ldap_configuration['USER_ATTR_MAP']
    assert ldap_authenticator.configuration['GROUP_TYPE'] == ldap_configuration['GROUP_TYPE']


@pytest.mark.django_db
def test_patch_authenticator_without_configuration(admin_api_client, ldap_authenticator, ldap_configuration):
    """
    Test that PATCHing an authenticator with only `enabled` (no configuration
    field at all) succeeds and preserves existing configuration.
    """
    url = get_relative_url("authenticator-detail", kwargs={'pk': ldap_authenticator.pk})
    response = admin_api_client.patch(url, data={"enabled": True}, format='json')
    assert response.status_code == 200
    ldap_authenticator.refresh_from_db()
    assert ldap_authenticator.configuration['SERVER_URI'] == ldap_configuration['SERVER_URI']


@pytest.mark.django_db
@pytest.mark.filterwarnings("error::django.core.paginator.UnorderedObjectListWarning")
def test_authenticators_list_pagination(admin_api_client, local_authenticator):
    """Test that authenticator list pagination returns complete, non-duplicated results without unordered queryset warnings."""
    second_auth = Authenticator.objects.create(
        name="Second Local Authenticator",
        enabled=False,
        create_objects=True,
        remove_users=False,
        type="ansible_base.authentication.authenticator_plugins.local",
        configuration={},
    )
    url = get_relative_url("authenticator-list")
    collected_ids = []
    next_url = f"{url}?page_size=1"
    while next_url:
        response = admin_api_client.get(next_url)
        assert response.status_code == 200
        collected_ids.extend(item["id"] for item in response.data["results"])
        next_url = response.data["next"]

    assert collected_ids == sorted([local_authenticator.id, second_auth.id])


@pytest.mark.django_db
@pytest.mark.filterwarnings("error::django.core.paginator.UnorderedObjectListWarning")
def test_authenticator_queryset_ordered_for_pagination(local_authenticator):
    """Paginating AuthenticatorViewSet's queryset directly must not trigger UnorderedObjectListWarning."""
    request = Request(APIRequestFactory().get("/"))
    view = AuthenticatorViewSet()
    view.request = request
    view.format_kwarg = None
    view.action = "list"

    page = DefaultPaginator().paginate_queryset(view.get_queryset(), request, view=view)
    assert [item.pk for item in page] == [local_authenticator.pk]
