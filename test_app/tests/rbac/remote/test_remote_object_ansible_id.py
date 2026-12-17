"""The pattern a service's data-import code should follow for remote objects.

A service that mirrors role assignments from another service (for example, the gateway
importing assignments whose target objects live in AWX, EDA, or Hub) only has the target
object's resource UUID (ansible_id) -- the object itself does not exist locally, so DAB
cannot look its UUID up in the local Resource registry. The service passes that UUID on a
``RemoteObject`` and DAB stores it verbatim on the assignment's ``object_ansible_id``.

The whole point: the importer builds plain ``(role_definition, actor, content_object)`` triples
and calls ``bulk_give_permissions`` ONCE. It does NOT resolve objects by UUID itself, and it does
NOT patch ``object_ansible_id`` onto the rows after the fact -- DAB does both. These tests pin
that contract so the importer can stay a thin triple-builder.
"""

from unittest import mock
from uuid import uuid4

import pytest
from django.contrib.contenttypes.models import ContentType

from ansible_base.rbac.models import DABContentType, RoleTeamAssignment, RoleUserAssignment
from ansible_base.rbac.pipeline import ResolvedAssignment, _fill_object_ansible_ids, bulk_give_permissions
from ansible_base.rbac.remote import UNRESOLVED, GenericObject, RemoteObject, object_ansible_id_expected_for_content_type
from ansible_base.resource_registry.models import Resource


@pytest.mark.django_db
def test_bulk_give_stores_remote_object_ansible_id(foo_type, foo_rd, rando, team, organization):
    """The gateway pattern: one bulk call, DAB stores the caller-supplied UUIDs.

    This is exactly the shape the importer should produce -- a user triple and a team triple for
    remote objects, each carrying the object's ansible_id, handed to bulk_give_permissions in a
    single call. No per-object UUID resolution, no post-write patching.
    """
    user_object_aid = str(uuid4())
    team_object_aid = str(uuid4())

    user_remote = RemoteObject(content_type=foo_type, object_id=42, parent_reference=organization.pk, ansible_id=user_object_aid)
    team_remote = RemoteObject(content_type=foo_type, object_id=99, parent_reference=organization.pk, ansible_id=team_object_aid)

    created = bulk_give_permissions(
        user_permissions=[(foo_rd, rando, user_remote)],
        team_permissions=[(foo_rd, team, team_remote)],
    )
    assert len(created) == 2

    # Read the end state back from the database, not the returned instances.
    user_assignment = RoleUserAssignment.objects.get(user=rando, role_definition=foo_rd, object_id='42')
    assert str(user_assignment.object_ansible_id) == user_object_aid

    team_assignment = RoleTeamAssignment.objects.get(team=team, role_definition=foo_rd, object_id='99')
    assert str(team_assignment.object_ansible_id) == team_object_aid


@pytest.mark.django_db
def test_give_permission_single_remote_object_ansible_id(foo_type, foo_rd, rando):
    """The single-grant path (give_permission) stores the ansible_id too.

    give_permission flows through the same pipeline, so a RemoteObject carrying an ansible_id
    is stored the same way without any special handling.
    """
    object_aid = str(uuid4())
    remote = RemoteObject(content_type=foo_type, object_id=7, ansible_id=object_aid)

    assignment = foo_rd.give_permission(rando, remote)

    assignment.refresh_from_db()
    assert str(assignment.object_ansible_id) == object_aid


@pytest.mark.django_db
def test_remote_object_without_ansible_id_is_null(foo_type, foo_rd, rando):
    """Backward compatible: a RemoteObject with no ansible_id leaves object_ansible_id NULL.

    A remote object is not in the local Resource registry, so there is nothing to fall back to.
    This is the pre-patch behavior and the reason the importer had to patch it afterward; now it
    simply passes the UUID instead.
    """
    remote = RemoteObject(content_type=foo_type, object_id=13)

    assignment = foo_rd.give_permission(rando, remote)

    assignment.refresh_from_db()
    assert assignment.object_ansible_id is None


@pytest.mark.django_db
def test_object_ansible_id_expected_is_a_type_level_fact(foo_type, organization, inventory):
    """Whether object_ansible_id is expected is decided by the type, never by probing an object.

    Organization is a registered (synchronized) resource -> expected. Inventory is a local model
    that is not registered as a resource -> not expected. A remote type has no local model -> not
    expected. This is what lets a NULL be read as "not resolved yet" vs "has none" from the type.
    """
    org_ct = DABContentType.objects.get_for_model(organization)
    inv_ct = DABContentType.objects.get_for_model(inventory)

    assert object_ansible_id_expected_for_content_type(org_ct) is True
    assert object_ansible_id_expected_for_content_type(inv_ct) is False
    assert object_ansible_id_expected_for_content_type(foo_type) is False  # remote

    # The same answer is reachable from the object reference (GenericObject), cached per instance.
    assert GenericObject(org_ct.id, organization.pk).object_ansible_id_expected is True
    assert GenericObject(inv_ct.id, inventory.pk).object_ansible_id_expected is False
    assert RemoteObject(content_type=foo_type, object_id=5).object_ansible_id_expected is False


@pytest.mark.django_db
def test_unresolved_default_and_explicit_none_both_store_null_for_remote(foo_type, foo_rd, rando):
    """The UNRESOLVED default and an explicit ansible_id=None both persist NULL for a remote object.

    The distinction between them is intent (not-supplied vs known-absent), not stored value: a
    remote type is never expected to resolve locally, so either way the field is NULL and the type
    says so. The stored NULL stays interpretable via the object's object_ansible_id_expected.
    """
    unresolved = foo_rd.give_permission(rando, RemoteObject(content_type=foo_type, object_id=21))  # UNRESOLVED default
    explicit_none = foo_rd.give_permission(rando, RemoteObject(content_type=foo_type, object_id=22, ansible_id=None))

    for assignment in (unresolved, explicit_none):
        assignment.refresh_from_db()
        assert assignment.object_ansible_id is None
        # the NULL is not ambiguous: the type tells us it was never expected to have one
        assert assignment.content_object.object_ansible_id_expected is False


@pytest.mark.django_db
def test_local_object_ansible_id_still_from_registry(org_inv_rd, rando, organization):
    """Regression: a local object still gets its object_ansible_id from the Resource registry.

    The caller-supplied-UUID path must not disturb local objects. A local object carries no
    RemoteObject.ansible_id, so DAB resolves it from the registry exactly as before. Organization
    is a registered shared resource, so it has a Resource row with an ansible_id.
    """
    resource = Resource.objects.get(object_id=organization.pk, content_type=ContentType.objects.get_for_model(organization).pk)

    created = bulk_give_permissions(user_permissions=[(org_inv_rd, rando, organization)])
    assert len(created) == 1

    assignment = RoleUserAssignment.objects.get(user=rando, role_definition=org_inv_rd, object_id=str(organization.pk))
    assert str(assignment.object_ansible_id) == str(resource.ansible_id)


@pytest.mark.parametrize(
    'global_assignment,supplied,batch_id,expected',
    [
        (True, 'ignored', 'batch-uuid', None),
        (True, UNRESOLVED, None, None),
        (False, 'explicit-uuid', 'batch-uuid', 'explicit-uuid'),
        (False, None, 'batch-uuid', None),
        (False, UNRESOLVED, 'batch-uuid', 'batch-uuid'),
        (False, UNRESOLVED, None, None),
    ],
)
def test_fill_object_ansible_ids_preserves_assignment_identity(global_assignment, supplied, batch_id, expected):
    ct = None if global_assignment else mock.Mock(pk=3, app_label='test_app', model='organization')
    original = ResolvedAssignment(mock.Mock(pk=1), mock.Mock(pk=2), ct, None if global_assignment else '42', '', supplied)
    batch = {('test_app', 'organization', '42'): batch_id} if batch_id is not None else {}

    [filled] = _fill_object_ansible_ids([original], batch)

    assert filled.object_ansible_id == expected
    assert filled.object_ansible_id is not UNRESOLVED
    assert filled == original
    assert hash(filled) == hash(original)
    assert original.object_ansible_id is supplied


@pytest.mark.django_db
def test_pk_fallback_requires_known_local_unregistered_type(foo_type, organization, inventory):
    from ansible_base.rbac.remote import object_id_fallback_allowed_for_content_type

    assert not object_id_fallback_allowed_for_content_type(foo_type)
    assert not object_id_fallback_allowed_for_content_type(DABContentType.objects.get_for_model(organization))
    assert object_id_fallback_allowed_for_content_type(DABContentType.objects.get_for_model(inventory))
    assert not object_id_fallback_allowed_for_content_type(None)
    missing = mock.Mock(is_remote=False)
    missing.model_class.side_effect = LookupError('missing model')
    assert not object_id_fallback_allowed_for_content_type(missing)
