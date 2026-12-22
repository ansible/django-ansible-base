from unittest import mock
from uuid import uuid4

import pytest

from ansible_base.rbac import triggers
from ansible_base.rbac.models import DABContentType, RoleDefinition, RoleUserAssignment
from ansible_base.rbac.permission_registry import permission_registry
from ansible_base.rbac.remote import GenericObject, RemoteObject
from test_app.models import CollectionImport, Inventory, Namespace, Organization, UUIDModel


@pytest.mark.django_db
@pytest.mark.parametrize('prefetch', [False, True])
@pytest.mark.parametrize('model', [Inventory, UUIDModel])
def test_missing_local_content_object_is_cached_reference(rando, organization, model, prefetch, django_assert_num_queries):
    ct = DABContentType.objects.get_for_model(model)
    rd = RoleDefinition.objects.create_from_permissions(name='local-target', permissions=[f'view_{ct.model}'], content_type=ct)
    pk = uuid4() if model is UUIDModel else 99999999
    ansible_id = str(uuid4())
    original = rd.give_permission(rando, GenericObject(ct, str(pk), parent_reference=organization.pk, ansible_id=ansible_id))
    qs = RoleUserAssignment.objects.select_related('object_role')
    if prefetch:
        qs = qs.prefetch_related('content_object')
    assignment = qs.get(pk=original.pk)
    with django_assert_num_queries(0 if prefetch else 1):
        reference = assignment.content_object
    assert type(reference) is GenericObject
    assert reference.pk == pk
    assert reference.content_type == ct
    assert reference.ansible_id == ansible_id
    assert reference.parent_reference == str(organization.pk)
    with django_assert_num_queries(0):
        assert assignment.content_object is reference

    # Cached references must not retain another assignment identity or target.
    assignment.object_ansible_id = uuid4()
    assert assignment.content_object.ansible_id == str(assignment.object_ansible_id)
    replacement_pk = uuid4() if model is UUIDModel else 99999998
    assignment.object_id = str(replacement_pk)
    assert assignment.content_object.pk == replacement_pk


@pytest.mark.django_db
@pytest.mark.parametrize('prefetch', [False, True])
def test_content_object_preserves_existing_and_global_targets(rando, inv_rd, inventory, global_inv_rd, prefetch):
    local = inv_rd.give_permission(rando, inventory)
    global_assignment = global_inv_rd.give_global_permission(rando)
    qs = RoleUserAssignment.objects.all()
    if prefetch:
        qs = qs.prefetch_related('content_object')
    assert qs.get(pk=local.pk).content_object == inventory
    assert qs.get(pk=global_assignment.pk).content_object is None


@pytest.mark.django_db
@pytest.mark.parametrize('other_id, equal', [(42, True), (43, False)])
def test_remote_object_compares_as_generic_object(foo_type, other_id, equal):
    remote = RemoteObject(content_type=foo_type, object_id=42)
    generic = GenericObject(foo_type, other_id)
    assert (remote == generic) is equal
    assert (generic == remote) is equal
    assert (hash(remote) == hash(generic)) is equal


@pytest.mark.django_db
def test_created_object_look_ahead_passes_parent_chain(rando, organization, org_inv_rd):
    org_inv_rd.give_permission(rando, organization)
    with mock.patch.object(triggers, 'recompute_role_evaluations_for_created', wraps=triggers.recompute_role_evaluations_for_created) as spy:
        inv = Inventory.objects.create(name='look-ahead', organization=organization)
    content_types = permission_registry.content_type_model.objects
    assert spy.call_args.kwargs['look_ahead'] == GenericObject(content_types.get_for_model(Inventory), inv.pk)
    assert spy.call_args.kwargs['target_parents'] == [GenericObject(content_types.get_for_model(Organization), organization.pk)]


@pytest.mark.django_db
def test_parent_ids_are_generic_objects_nearest_first(organization):
    content_types = permission_registry.content_type_model.objects
    namespace = Namespace.objects.create(name='ns', organization=organization)
    collection = CollectionImport.objects.create(name='col', namespace=namespace)
    assert triggers.get_parent_ids(collection) == [
        GenericObject(content_types.get_for_model(Namespace), namespace.pk),
        GenericObject(content_types.get_for_model(Organization), organization.pk),
    ]
    assert triggers.get_parent_ids(organization) == []
