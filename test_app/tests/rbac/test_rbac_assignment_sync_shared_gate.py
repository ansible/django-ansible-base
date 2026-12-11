"""
Regression tests for the assignment reverse-sync shared-resource gate.

The resource server only tracks shared resource types (models registered in the
resource registry with a managed serializer). Models registered without one -
like test_app's Authenticator, or galaxy_ng's Namespace (AAP-89166/AAP-77392) -
are local to this service. Reverse-syncing assignments that target them makes
the resource server reject the unknown ansible_id, and the unhandled error
fails the local API request with a 500.
"""

from unittest.mock import MagicMock, patch

import pytest
from django.test.utils import override_settings

from ansible_base.authentication.models import Authenticator
from ansible_base.lib.utils.response import get_relative_url
from ansible_base.rbac import permission_registry
from ansible_base.rbac.models import RoleDefinition
from ansible_base.rbac.models.content_type import DABContentType
from ansible_base.rbac.remote import RemoteObject, get_remote_standin_class
from ansible_base.rbac.sync import (
    _assignment_should_skip_sync,
    _should_skip_model_sync,
    maybe_reverse_sync_assignment,
    maybe_reverse_sync_assignments,
    maybe_reverse_sync_unassignment,
)
from test_app.models import Organization, Team
from test_app.tests.resource_registry.conftest import enable_reverse_sync  # noqa: F401


def _make_authenticator_rd():
    return RoleDefinition.objects.create_from_permissions(
        permissions=['view_authenticator'],
        name='auth-viewer',
        content_type=permission_registry.content_type_model.objects.get_for_model(Authenticator),
    )


def _make_organization_rd():
    return RoleDefinition.objects.create_from_permissions(
        permissions=['view_organization'],
        name='org-viewer',
        content_type=permission_registry.content_type_model.objects.get_for_model(Organization),
    )


@pytest.mark.django_db
def test_assignment_sync_skips_non_shared_resource_type(rando, enable_reverse_sync):  # noqa: F811
    """An assignment targeting a registered-but-not-shared model must not be synced."""
    rd = _make_authenticator_rd()
    authenticator = Authenticator.objects.create(name='auth-1', type='ansible_base.authentication.authenticator_plugins.local', order=0)
    assignment = rd.give_permission(rando, authenticator)

    with enable_reverse_sync():
        with override_settings(RESOURCE_SERVER={'URL': 'http://gateway.example.com', 'SECRET_KEY': 'test-secret'}):
            with patch('ansible_base.resource_registry.utils.sync_to_resource_server.get_current_user_resource_client') as mock_client:
                maybe_reverse_sync_assignment(assignment)

    mock_client.assert_not_called()


@pytest.mark.django_db
def test_assignment_sync_runs_for_shared_resource_type(rando, enable_reverse_sync):  # noqa: F811
    """An assignment targeting a shared model still syncs to the resource server."""
    rd = _make_organization_rd()
    organization = Organization.objects.create(name='org-1')
    assignment = rd.give_permission(rando, organization)

    with enable_reverse_sync():
        with override_settings(RESOURCE_SERVER={'URL': 'http://gateway.example.com', 'SECRET_KEY': 'test-secret'}):
            with patch('ansible_base.resource_registry.utils.sync_to_resource_server.get_current_user_resource_client') as mock_client:
                mock_client.return_value = MagicMock()
                maybe_reverse_sync_assignment(assignment)

    mock_client.assert_called_once()
    mock_client.return_value.sync_assignment.assert_called_once_with(assignment)


@pytest.mark.django_db
def test_unassignment_sync_skips_non_shared_resource_type(rando, enable_reverse_sync):  # noqa: F811
    """Revoking an assignment on a non-shared model must not be synced either, or delete calls would also 500."""
    rd = _make_authenticator_rd()
    authenticator = Authenticator.objects.create(name='auth-2', type='ansible_base.authentication.authenticator_plugins.local', order=0)
    rd.give_permission(rando, authenticator)

    with enable_reverse_sync():
        with override_settings(RESOURCE_SERVER={'URL': 'http://gateway.example.com', 'SECRET_KEY': 'test-secret'}):
            with patch('ansible_base.resource_registry.utils.sync_to_resource_server.get_current_user_resource_client') as mock_client:
                maybe_reverse_sync_unassignment(rd, rando, authenticator)

    mock_client.assert_not_called()


@pytest.mark.django_db
def test_unassignment_sync_runs_for_shared_resource_type(rando, enable_reverse_sync):  # noqa: F811
    rd = _make_organization_rd()
    organization = Organization.objects.create(name='org-2')
    rd.give_permission(rando, organization)

    with enable_reverse_sync():
        with override_settings(RESOURCE_SERVER={'URL': 'http://gateway.example.com', 'SECRET_KEY': 'test-secret'}):
            with patch('ansible_base.resource_registry.utils.sync_to_resource_server.get_current_user_resource_client') as mock_client:
                mock_client.return_value = MagicMock()
                maybe_reverse_sync_unassignment(rd, rando, organization)

    mock_client.assert_called_once()
    mock_client.return_value.sync_unassignment.assert_called_once_with(rd, rando, organization)


@pytest.mark.django_db
def test_batch_assignment_sync_filters_non_shared_targets(rando, enable_reverse_sync):  # noqa: F811
    """The claims-driven batch sync must drop assignments the resource server can not resolve."""
    auth_rd = _make_authenticator_rd()
    authenticator = Authenticator.objects.create(name='auth-3', type='ansible_base.authentication.authenticator_plugins.local', order=0)
    auth_assignment = auth_rd.give_permission(rando, authenticator)

    org_rd = _make_organization_rd()
    organization = Organization.objects.create(name='org-3')
    org_assignment = org_rd.give_permission(rando, organization)

    with enable_reverse_sync():
        with override_settings(RESOURCE_SERVER={'URL': 'http://gateway.example.com', 'SECRET_KEY': 'test-secret'}):
            with patch('ansible_base.resource_registry.utils.sync_to_resource_server.get_current_user_resource_client') as mock_client:
                mock_client.return_value = MagicMock()
                maybe_reverse_sync_assignments([auth_assignment, org_assignment])

    mock_client.assert_called_once()
    mock_client.return_value.sync_assignments.assert_called_once_with([org_assignment])


@pytest.mark.django_db
def test_assignment_sync_unregistered_model_unchanged(rando, enable_reverse_sync):  # noqa: F811
    """Models absent from the resource registry keep the pre-existing behavior of syncing by object_id."""
    from test_app.models import Cow

    rd = RoleDefinition.objects.create_from_permissions(
        permissions=['view_cow'],
        name='cow-viewer',
        content_type=permission_registry.content_type_model.objects.get_for_model(Cow),
    )
    cow = Cow.objects.create(organization=Organization.objects.create(name='org-4'))
    assignment = rd.give_permission(rando, cow)

    with enable_reverse_sync():
        with override_settings(RESOURCE_SERVER={'URL': 'http://gateway.example.com', 'SECRET_KEY': 'test-secret'}):
            with patch('ansible_base.resource_registry.utils.sync_to_resource_server.get_current_user_resource_client') as mock_client:
                mock_client.return_value = MagicMock()
                maybe_reverse_sync_assignment(assignment)

    mock_client.assert_called_once()


@pytest.mark.django_db
def test_flag_on_shared_model_never_skips_assignment_sync(rando, enable_reverse_sync):  # noqa: F811
    """A shared model keeps syncing even if it carries the class-level flag.

    The resource server tracks shared models, so their grants must always be
    announced. Suppressing them would orphan grants announced before the flag
    was set, and no later revocation could clean them up.
    """
    rd = _make_organization_rd()
    organization = Organization.objects.create(name='org-skipflag')
    assignment = rd.give_permission(rando, organization)

    with enable_reverse_sync():
        with override_settings(RESOURCE_SERVER={'URL': 'http://gateway.example.com', 'SECRET_KEY': 'test-secret'}):
            with (
                patch.object(Organization, '_skip_reverse_resource_sync', True, create=True),
                patch('ansible_base.resource_registry.utils.sync_to_resource_server.get_current_user_resource_client') as mock_client,
            ):
                mock_client.return_value = MagicMock()
                maybe_reverse_sync_assignment(assignment)

    mock_client.return_value.sync_assignment.assert_called_once_with(assignment)


def _make_remote_content_type():
    """Mirror how the claims tests construct a remote (non-local) content type."""
    return DABContentType.objects.create(service='foo', model='thing', app_label='foo')


@pytest.mark.django_db
def test_remote_content_type_gate_fails_open(rando, enable_reverse_sync):  # noqa: F811
    """Assignments on remote content types must keep syncing, and the gate must not crash on stand-in classes.

    A remote content type's model_class() is a stand-in whose _meta has no label.
    The previously shipped gate raised AttributeError on it, failing API requests
    whose local write had already committed.
    """
    ct = _make_remote_content_type()
    assert ct.is_remote

    assignment = MagicMock(content_type=ct, object_id=57)
    assert _assignment_should_skip_sync(assignment) is False

    standin = get_remote_standin_class(ct)
    assert _should_skip_model_sync(standin) is False

    rd = _make_organization_rd()
    organization = Organization.objects.create(name='org-remote-1')
    real_assignment = rd.give_permission(rando, organization)
    with enable_reverse_sync():
        with override_settings(RESOURCE_SERVER={'URL': 'http://gateway.example.com', 'SECRET_KEY': 'test-secret'}):
            with patch('ansible_base.resource_registry.utils.sync_to_resource_server.get_current_user_resource_client') as mock_client:
                mock_client.return_value = MagicMock()
                maybe_reverse_sync_assignment(real_assignment)
    mock_client.assert_called_once()


@pytest.mark.django_db
def test_remote_object_unassignment_still_syncs(rando, enable_reverse_sync):  # noqa: F811
    """Remote objects are announced by object_id, so unassignment must reach the client."""
    ct = _make_remote_content_type()
    remote_object = RemoteObject(ct, 57)
    rd = _make_organization_rd()

    with enable_reverse_sync():
        with override_settings(RESOURCE_SERVER={'URL': 'http://gateway.example.com', 'SECRET_KEY': 'test-secret'}):
            with patch('ansible_base.resource_registry.utils.sync_to_resource_server.get_current_user_resource_client') as mock_client:
                mock_client.return_value = MagicMock()
                maybe_reverse_sync_unassignment(rd, rando, remote_object)

    mock_client.assert_called_once()


@pytest.mark.django_db
def test_flag_on_shared_model_never_skips_unassignment_sync(rando, enable_reverse_sync):  # noqa: F811
    """Revocation for a shared model is announced even if it carries the class-level flag.

    Skipping it would leave the remote grant alive, and a later assignment
    reconciliation could resurrect local access from that stale remote grant.
    """
    rd = _make_organization_rd()
    organization = Organization.objects.create(name='org-flagskip')
    rd.give_permission(rando, organization)

    with enable_reverse_sync():
        with override_settings(RESOURCE_SERVER={'URL': 'http://gateway.example.com', 'SECRET_KEY': 'test-secret'}):
            with (
                patch.object(Organization, '_skip_reverse_resource_sync', True, create=True),
                patch('ansible_base.resource_registry.utils.sync_to_resource_server.get_current_user_resource_client') as mock_client,
            ):
                mock_client.return_value = MagicMock()
                maybe_reverse_sync_unassignment(rd, rando, organization)

    mock_client.return_value.sync_unassignment.assert_called_once_with(rd, rando, organization)


@pytest.mark.django_db
def test_team_assignment_sync_skips_non_shared_resource_type(rando, enable_reverse_sync):  # noqa: F811
    """Team assignments and user assignments share the same gate."""
    organization = Organization.objects.create(name='org-team-1')
    team = Team.objects.create(name='team-1', organization=organization)
    rd = _make_authenticator_rd()
    authenticator = Authenticator.objects.create(name='auth-team-1', type='ansible_base.authentication.authenticator_plugins.local', order=0)
    assignment = rd.give_permission(team, authenticator)

    with enable_reverse_sync():
        with override_settings(RESOURCE_SERVER={'URL': 'http://gateway.example.com', 'SECRET_KEY': 'test-secret'}):
            with patch('ansible_base.resource_registry.utils.sync_to_resource_server.get_current_user_resource_client') as mock_client:
                maybe_reverse_sync_assignment(assignment)

    mock_client.assert_not_called()


@pytest.mark.django_db
def test_view_create_returns_201_when_sync_is_skipped(admin_api_client, rando, enable_reverse_sync):  # noqa: F811
    """The reported bug: creating an assignment on a non-shared model through the API must not fail on the reject upstream."""
    rd = _make_authenticator_rd()
    authenticator = Authenticator.objects.create(name='auth-view-1', type='ansible_base.authentication.authenticator_plugins.local', order=0)

    with enable_reverse_sync():
        with override_settings(RESOURCE_SERVER={'URL': 'http://gateway.example.com', 'SECRET_KEY': 'test-secret'}):
            with patch('ansible_base.resource_registry.utils.sync_to_resource_server.get_current_user_resource_client') as mock_client:
                mock_client.return_value = MagicMock()
                response = admin_api_client.post(
                    get_relative_url('roleuserassignment-list'),
                    data=dict(user=rando.pk, role_definition=rd.pk, object_id=str(authenticator.pk)),
                    format='json',
                )

    assert response.status_code == 201, getattr(response, 'data', response.content)
    mock_client.return_value.sync_assignment.assert_not_called()


@pytest.mark.django_db
@pytest.mark.django_db
@pytest.mark.django_db
@pytest.mark.django_db
def test_assignment_sync_noop_when_sync_disabled(rando):  # noqa: F811
    """With reverse sync off (the default deployment), nothing must reach a resource server client."""
    rd = _make_organization_rd()
    organization = Organization.objects.create(name='org-off-1')
    assignment = rd.give_permission(rando, organization)

    with patch('ansible_base.resource_registry.utils.sync_to_resource_server.get_current_user_resource_client') as mock_client:
        maybe_reverse_sync_assignment(assignment)

    mock_client.assert_not_called()


@pytest.mark.django_db
def test_assignment_sync_respects_env_toggle(rando, monkeypatch, enable_reverse_sync):  # noqa: F811
    """ANSIBLE_REVERSE_RESOURCE_SYNC=false must stop the sync even when enabled in settings."""
    monkeypatch.setenv('ANSIBLE_REVERSE_RESOURCE_SYNC', 'false')
    rd = _make_organization_rd()
    organization = Organization.objects.create(name='org-env-1')
    assignment = rd.give_permission(rando, organization)

    with enable_reverse_sync():
        with override_settings(RESOURCE_SERVER={'URL': 'http://gateway.example.com', 'SECRET_KEY': 'test-secret'}):
            with patch('ansible_base.resource_registry.utils.sync_to_resource_server.get_current_user_resource_client') as mock_client:
                maybe_reverse_sync_assignment(assignment)

    mock_client.assert_not_called()


@pytest.mark.django_db
@pytest.mark.django_db
def test_gate_fails_open_on_dangling_content_type(caplog, enable_reverse_sync):  # noqa: F811
    """A content type whose local model is gone must not crash the gate; it skips the check with a warning."""
    ct = DABContentType.objects.create(service='aap', app_label='test_app', model='nonexistent_model')
    assert not ct.is_remote

    assignment = MagicMock(content_type=ct, object_id=1)

    with caplog.at_level('WARNING', logger='ansible_base.rbac.sync'):
        assert _assignment_should_skip_sync(assignment) is False

    assert any('content type model is missing locally' in record.message for record in caplog.records)


@pytest.mark.django_db
def test_skip_is_logged_for_non_shared_assignment(rando, caplog):  # noqa: F811
    """The skipped sync is observable in logs, for drift investigations."""
    rd = _make_authenticator_rd()
    authenticator = Authenticator.objects.create(name='auth-log-1', type='ansible_base.authentication.authenticator_plugins.local', order=0)
    assignment = rd.give_permission(rando, authenticator)

    with caplog.at_level('INFO', logger='ansible_base.rbac.sync'):
        assert _assignment_should_skip_sync(assignment) is True

    assert any('not a shared resource type' in record.message for record in caplog.records)


@pytest.mark.django_db
def test_view_delete_returns_204_when_sync_is_skipped(admin_api_client, rando, enable_reverse_sync):  # noqa: F811
    """Deleting an assignment on a non-shared model must not fail on the rejected upstream unassign."""
    rd = _make_authenticator_rd()
    authenticator = Authenticator.objects.create(name='auth-view-2', type='ansible_base.authentication.authenticator_plugins.local', order=0)
    assignment = rd.give_permission(rando, authenticator)

    with enable_reverse_sync():
        with override_settings(RESOURCE_SERVER={'URL': 'http://gateway.example.com', 'SECRET_KEY': 'test-secret'}):
            with patch('ansible_base.resource_registry.utils.sync_to_resource_server.get_current_user_resource_client') as mock_client:
                mock_client.return_value = MagicMock()
                response = admin_api_client.delete(get_relative_url('roleuserassignment-detail', kwargs={'pk': assignment.pk}))

    assert response.status_code == 204, getattr(response, 'data', response.content)
    mock_client.return_value.sync_unassignment.assert_not_called()


@pytest.mark.django_db
def test_sync_failure_is_logged_and_reraised(rando, caplog, enable_reverse_sync):  # noqa: F811
    """A failed outbound sync must raise exactly as before, but leave a labeled, searchable log entry with the traceback."""
    import requests

    rd = _make_organization_rd()
    organization = Organization.objects.create(name='org-lograise')
    assignment = rd.give_permission(rando, organization)

    with enable_reverse_sync():
        with override_settings(RESOURCE_SERVER={'URL': 'http://gateway.example.com', 'SECRET_KEY': 'test-secret'}):
            with patch('ansible_base.resource_registry.utils.sync_to_resource_server.get_current_user_resource_client') as mock_client:
                mock_client.return_value.sync_assignment.side_effect = requests.exceptions.HTTPError(
                    '400 Client Error: Bad Request for url: http://gateway.example.com/assign/'
                )
                with caplog.at_level('ERROR', logger='ansible_base.rbac.sync'):
                    with pytest.raises(requests.exceptions.HTTPError):
                        maybe_reverse_sync_assignment(assignment)

    assert any(record.message.startswith('Failed to sync ') and record.exc_info is not None for record in caplog.records)


@pytest.mark.django_db
def test_flag_on_unregistered_model_skips_assignment_sync(rando, enable_reverse_sync):  # noqa: F811
    """The class-level flag still opts unregistered models out, matching the push signals."""
    from test_app.models import Cow

    rd = RoleDefinition.objects.create_from_permissions(
        permissions=['view_cow'],
        name='cow-viewer-2',
        content_type=permission_registry.content_type_model.objects.get_for_model(Cow),
    )
    cow = Cow.objects.create(organization=Organization.objects.create(name='org-cowflag'))
    assignment = rd.give_permission(rando, cow)

    with enable_reverse_sync():
        with override_settings(RESOURCE_SERVER={'URL': 'http://gateway.example.com', 'SECRET_KEY': 'test-secret'}):
            with (
                patch.object(Cow, '_skip_reverse_resource_sync', True, create=True),
                patch('ansible_base.resource_registry.utils.sync_to_resource_server.get_current_user_resource_client') as mock_client,
            ):
                maybe_reverse_sync_assignment(assignment)

    mock_client.assert_not_called()


@pytest.mark.django_db
def test_batch_sync_failure_is_logged_and_reraised(rando, caplog, enable_reverse_sync):  # noqa: F811
    """A failed batch announcement must raise exactly as before, with a labeled log entry."""
    import requests

    rd = _make_organization_rd()
    organization = Organization.objects.create(name='org-batchfail')
    assignment = rd.give_permission(rando, organization)

    with enable_reverse_sync():
        with override_settings(RESOURCE_SERVER={'URL': 'http://gateway.example.com', 'SECRET_KEY': 'test-secret'}):
            with patch('ansible_base.resource_registry.utils.sync_to_resource_server.get_current_user_resource_client') as mock_client:
                mock_client.return_value.sync_assignments.side_effect = requests.exceptions.HTTPError(
                    '400 Client Error: Bad Request for url: http://gateway.example.com/assign/'
                )
                with caplog.at_level('ERROR', logger='ansible_base.rbac.sync'):
                    with pytest.raises(requests.exceptions.HTTPError):
                        maybe_reverse_sync_assignments([assignment])

    assert any(record.message.startswith('Failed to sync ') and record.exc_info is not None for record in caplog.records)


@pytest.mark.django_db
def test_unassignment_sync_failure_is_logged_and_reraised(rando, caplog, enable_reverse_sync):  # noqa: F811
    """A failed revocation announcement must raise exactly as before, with a labeled log entry."""
    import requests

    rd = _make_organization_rd()
    organization = Organization.objects.create(name='org-unassignfail')
    rd.give_permission(rando, organization)

    with enable_reverse_sync():
        with override_settings(RESOURCE_SERVER={'URL': 'http://gateway.example.com', 'SECRET_KEY': 'test-secret'}):
            with patch('ansible_base.resource_registry.utils.sync_to_resource_server.get_current_user_resource_client') as mock_client:
                mock_client.return_value.sync_unassignment.side_effect = requests.exceptions.HTTPError(
                    '400 Client Error: Bad Request for url: http://gateway.example.com/unassign/'
                )
                with caplog.at_level('ERROR', logger='ansible_base.rbac.sync'):
                    with pytest.raises(requests.exceptions.HTTPError):
                        maybe_reverse_sync_unassignment(rd, rando, organization)

    assert any(record.message.startswith('Failed to sync unassignment') and record.exc_info is not None for record in caplog.records)


@pytest.mark.django_db
def test_gate_fails_open_when_registry_unavailable(rando, enable_reverse_sync):  # noqa: F811
    """Without a resource registry the shared check can not classify a model, so it fails open.

    The class-level flag remains the only opt out, the same rule the push signals use.
    """
    from ansible_base.rbac.sync import _should_skip_model_sync

    rd = _make_organization_rd()
    organization = Organization.objects.create(name='org-noreg')
    assignment = rd.give_permission(rando, organization)

    with patch('ansible_base.resource_registry.registry.get_registry', return_value=None):
        assert _should_skip_model_sync(type(organization)) is False
        with enable_reverse_sync():
            with override_settings(RESOURCE_SERVER={'URL': 'http://gateway.example.com', 'SECRET_KEY': 'test-secret'}):
                with patch('ansible_base.resource_registry.utils.sync_to_resource_server.get_current_user_resource_client') as mock_client:
                    mock_client.return_value = MagicMock()
                    maybe_reverse_sync_assignment(assignment)

    mock_client.assert_called_once()
