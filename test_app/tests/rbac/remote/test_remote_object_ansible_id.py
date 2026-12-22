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

from dataclasses import FrozenInstanceError
from unittest import mock
from uuid import uuid4

import pytest
from django.contrib.contenttypes.models import ContentType

from ansible_base.rbac.models import DABContentType, RoleTeamAssignment, RoleUserAssignment
from ansible_base.rbac.pipeline import (
    ResolvedAssignment,
    _local_object_ansible_ids,
    _resolve_triples,
    bulk_give_permissions,
    bulk_remove_permissions,
    give_assignments,
)
from ansible_base.rbac.remote import GenericObject, RemoteObject, has_ansible_id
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

    with mock.patch('ansible_base.rbac.pipeline.has_ansible_id', side_effect=AssertionError('must trust supplied UUID')):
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
def test_has_ansible_id_is_a_type_level_fact(organization, inventory, django_assert_num_queries):
    """Model registration is authoritative even when its Resource row is missing."""
    model = type(organization)
    Resource.get_resource_for_object(organization).delete()
    with django_assert_num_queries(0):
        assert has_ansible_id(model) is True
        assert has_ansible_id(type(inventory)) is False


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


@pytest.mark.django_db
def test_local_ids_are_batched_before_assignment_construction(organization, inventory, rando, team, foo_type, django_assert_num_queries):
    org_ct = DABContentType.objects.get_for_model(organization)
    DABContentType.objects.get_for_model(inventory)
    ansible_id = str(Resource.get_resource_for_object(organization).ansible_id)
    remote = RemoteObject(foo_type, 42, ansible_id='source-uuid')
    missing_remote = RemoteObject(foo_type, 43)
    rd = mock.Mock(pk=1)
    triples = [(rd, rando, organization), (rd, team, organization), (rd, rando, inventory), (rd, rando, remote), (rd, rando, missing_remote), (rd, rando, None)]
    with django_assert_num_queries(1):
        resource_ids = _local_object_ansible_ids(obj for _, _, obj in triples)
    assert resource_ids == {(org_ct.app_label, org_ct.model, str(organization.pk)): ansible_id}
    with django_assert_num_queries(0):
        resolved, _ = _resolve_triples(triples, resource_ids)
    assert [assignment.object_ansible_id for assignment in resolved] == [ansible_id, ansible_id, None, 'source-uuid', None, None]
    assert remote.ansible_id == 'source-uuid'
    assert missing_remote.ansible_id is None


@pytest.mark.django_db
def test_give_assignments_preserves_iterator_inputs(foo_type, foo_rd, rando, team):
    user_uuid, team_uuid = str(uuid4()), str(uuid4())
    created = give_assignments(
        user_resolved=iter([ResolvedAssignment(foo_rd, rando, foo_type, '42', '', user_uuid)]),
        team_resolved=iter([ResolvedAssignment(foo_rd, team, foo_type, '43', '', team_uuid)]),
    )
    assert len(created) == 2
    assert str(RoleUserAssignment.objects.get(user=rando, role_definition=foo_rd, object_id='42').object_ansible_id) == user_uuid
    assert str(RoleTeamAssignment.objects.get(team=team, role_definition=foo_rd, object_id='43').object_ansible_id) == team_uuid


@pytest.mark.django_db
@pytest.mark.parametrize('ansible_id', [None, 'source-uuid'])
def test_remote_reference_never_triggers_local_resolution(foo_type, ansible_id, django_assert_num_queries):
    obj = RemoteObject(foo_type, 42, ansible_id=ansible_id)
    with (
        mock.patch('ansible_base.rbac.pipeline.has_ansible_id', side_effect=AssertionError('remote registration is not local')),
        django_assert_num_queries(0),
    ):
        assert _local_object_ansible_ids([obj]) == {}
    assert obj.ansible_id == ansible_id


@pytest.mark.django_db
def test_resolved_writes_do_not_reinterpret_none(organization, org_inv_rd, rando):
    ct = DABContentType.objects.get_for_model(organization)
    assignment = ResolvedAssignment(org_inv_rd, rando, ct, str(organization.pk), '', None)
    with mock.patch('ansible_base.rbac.pipeline._local_object_ansible_ids', side_effect=AssertionError('already resolved')):
        [created] = give_assignments(user_resolved=[assignment])
    created.refresh_from_db()
    assert created.object_ansible_id is None


@pytest.mark.django_db
def test_removal_needs_no_uuid_lookup(organization, org_inv_rd, rando):
    org_inv_rd.give_permission(rando, organization)
    with mock.patch('ansible_base.rbac.pipeline.resolve_resource_ids', side_effect=AssertionError('removal only needs identity')):
        removed = bulk_remove_permissions(user_permissions=iter([(org_inv_rd, rando, organization)]))
    assert len(removed) == 1


@pytest.mark.django_db
@pytest.mark.parametrize('attribute', ['content_type_id', 'object_id', 'content_type', 'parent_reference', 'ansible_id', '_meta'])
@pytest.mark.parametrize('dynamic', [False, True])
def test_remote_reference_fields_are_immutable(foo_type, attribute, dynamic):
    cls = foo_type.model_class() if dynamic else RemoteObject
    obj = cls(foo_type, 42, ansible_id='source-uuid')
    with pytest.raises(FrozenInstanceError):
        setattr(obj, attribute, None)
    with pytest.raises(FrozenInstanceError):
        delattr(obj, attribute)


@pytest.mark.parametrize('attribute', ['content_type', 'content_type_id', 'object_id', 'parent_reference', 'ansible_id', '_meta'])
def test_generic_reference_is_immutable(attribute):
    obj = GenericObject(DABContentType(id=1, app_label='test_app', model='inventory'), 42)
    with pytest.raises(FrozenInstanceError):
        setattr(obj, attribute, 43)
    with pytest.raises(FrozenInstanceError):
        delattr(obj, attribute)


@pytest.mark.django_db
def test_reference_equality_ignores_uuid_and_parent(foo_type):
    first = RemoteObject(foo_type, 42, parent_reference='one', ansible_id='first')
    second = RemoteObject(foo_type, '42', parent_reference='two', ansible_id='second')
    generic = GenericObject(foo_type, 42)
    assert first == second == generic
    assert len({first, second, generic}) == 1


class CustomRemoteObject(RemoteObject):
    def source_identity(self):
        return self.content_type.service, self.pk, self.ansible_id


@pytest.mark.django_db
def test_custom_remote_class_survives_reload(foo_type, foo_rd, rando, settings, monkeypatch):
    from ansible_base.rbac import remote

    settings.RBAC_REMOTE_OBJECT_CLASS = __name__ + '.CustomRemoteObject'
    monkeypatch.setattr(remote, '_REMOTE_STANDIN_CACHE', {})
    obj = foo_type.model_class()(foo_type, 42, ansible_id=str(uuid4()))
    assignment = foo_rd.give_permission(rando, obj)
    loaded = RoleUserAssignment.objects.prefetch_related('content_object').get(pk=assignment.pk)
    assert isinstance(loaded.content_object, CustomRemoteObject)
    assert loaded.content_object.source_identity() == obj.source_identity()
    assert loaded.content_object is loaded.content_object
