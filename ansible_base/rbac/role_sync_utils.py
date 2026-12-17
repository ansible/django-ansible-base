from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db.models import Q

from ansible_base.lib.utils.apps import is_rbac_installed
from ansible_base.rbac.remote import object_id_fallback_allowed_for_content_type, resolve_object_identifier
from ansible_base.resource_registry.models import Resource

logger = logging.getLogger('ansible_base.rbac.role_sync_utils')

__all__ = [
    'AssignmentTuple',
    'create_local_assignment',
    'delete_local_assignment',
    'get_ansible_id_or_pk',
    'get_content_object',
    'get_local_assignments',
]


@dataclass
class AssignmentTuple:
    """Represents an assignment as a 4-tuple for set comparison."""

    actor_ansible_id: str  # user_ansible_id or team_ansible_id
    ansible_id_or_pk: str | None  # object_id or object_ansible_id (None for global)
    role_definition_name: str
    assignment_type: str  # 'user' or 'team'

    def __hash__(self):
        return hash((self.actor_ansible_id, self.ansible_id_or_pk, self.role_definition_name, self.assignment_type))

    def __eq__(self, other):
        if not isinstance(other, AssignmentTuple):
            return False
        return (
            self.actor_ansible_id == other.actor_ansible_id
            and self.ansible_id_or_pk == other.ansible_id_or_pk
            and self.role_definition_name == other.role_definition_name
            and self.assignment_type == other.assignment_type
        )


def get_ansible_id_or_pk(assignment) -> str | None:
    """Read the stored identifier using the target type's synchronization rules."""
    if not is_rbac_installed():
        raise RuntimeError("get_ansible_id_or_pk requires ansible_base.rbac to be installed")
    try:
        return resolve_object_identifier(assignment.content_type, assignment.object_id, assignment.object_ansible_id)
    except (TypeError, ValueError, ValidationError) as exc:
        raise RuntimeError(str(exc)) from exc


def get_content_object(role_definition, assignment_tuple: AssignmentTuple) -> Any:
    """Resolve the Django model instance for an assignment tuple's target object."""
    if not is_rbac_installed():
        raise RuntimeError("get_content_object requires ansible_base.rbac to be installed")
    if role_definition.content_type is None:
        raise ValueError("get_content_object requires a role_definition with a content_type")
    identifier = assignment_tuple.ansible_id_or_pk
    expected_ct = role_definition.content_type
    if expected_ct.is_remote:
        raise ValueError(f"Cannot resolve remote type {expected_ct.model} to a local object")
    model = expected_ct.model_class()
    # The type selects the namespace. A failed UUID lookup must never select
    # an unrelated object whose local primary key happens to match the input.
    if not object_id_fallback_allowed_for_content_type(expected_ct):
        obj = Resource.objects.get(
            ansible_id=identifier,
            content_type__app_label=expected_ct.app_label,
            content_type__model=expected_ct.model,
        ).content_object
        if obj is None:
            raise ValueError(f"Resource {identifier!r} has no target object")
        return obj

    if identifier in (None, ''):
        raise ValueError(f"{expected_ct.model} requires an object identifier")
    object_pk = model._meta.pk.to_python(identifier)

    return model.objects.get(pk=object_pk)


def _bulk_resolve_actor_ansible_ids(assignments: list, actor_attr: str) -> dict[str, str]:
    """Build a ``{str(pk): str(ansible_id)}`` map for all actors in a single query.

    *actor_attr* is ``'user'`` or ``'team'`` — the FK attribute name on the
    assignment model.
    """
    if not assignments:
        return {}

    actor_pks = {str(getattr(a, f'{actor_attr}_id')) for a in assignments}
    first_actor = getattr(assignments[0], actor_attr)
    actor_ct_id = ContentType.objects.get_for_model(first_actor).pk

    return {
        str(obj_id): str(ansible_id)
        for obj_id, ansible_id in Resource.objects.filter(
            object_id__in=actor_pks,
            content_type_id=actor_ct_id,
        ).values_list('object_id', 'ansible_id')
    }


_SKIP = object()


def _resolve_object_ansible_id(assignment):
    """Read the stored object ID, skipping missing IDs on synchronized types.

    Global assignments have no object identifier. Only known local, unregistered
    types may fall back to their primary key when no stored ID is available.
    """
    try:
        return resolve_object_identifier(assignment.content_type, assignment.object_id, assignment.object_ansible_id)
    except (TypeError, ValueError, ValidationError) as exc:
        logger.error("%s, skipping assignment.", exc)
        return _SKIP


def _collect_assignment_tuples(
    assignment_list: list,
    actor_attr: str,
    assignment_type: str,
) -> set[AssignmentTuple]:
    """Convert a list of Django assignment model instances into AssignmentTuples.

    Resolves actor ansible_ids in bulk and reads stored object ansible_ids.
    Skips assignments with missing actor resources or expected object IDs.
    """
    actor_map = _bulk_resolve_actor_ansible_ids(assignment_list, actor_attr)
    result: set[AssignmentTuple] = set()

    for a in assignment_list:
        actor_pk = str(getattr(a, f'{actor_attr}_id'))
        actor_ansible_id = actor_map.get(actor_pk)
        if actor_ansible_id is None:
            continue

        ansible_id_or_pk = _resolve_object_ansible_id(a)
        if ansible_id_or_pk is _SKIP:
            continue

        result.add(
            AssignmentTuple(
                actor_ansible_id=actor_ansible_id,
                ansible_id_or_pk=ansible_id_or_pk,
                role_definition_name=a.role_definition.name,
                assignment_type=assignment_type,
            )
        )

    return result


def get_local_assignments(service: str | None = None) -> set[AssignmentTuple]:
    """Get local role assignments as a set of tuples for set-diff comparison.

    Args:
        service: Optional service name (e.g. ``"controller"``, ``"hub"``,
            ``"eda"``) to filter assignments by ``content_type__service``.
            Global assignments (``content_type=None``) are always included.
            When ``None`` (default), all assignments are returned.

    Returns:
        A set of ``AssignmentTuple`` instances representing the local
        role assignments.  Assignments whose actor (user/team) lacks a
        corresponding ``Resource`` entry are silently skipped.
    """
    if not is_rbac_installed():
        raise RuntimeError("get_local_assignments requires ansible_base.rbac to be installed")
    from ansible_base.rbac.models.role import RoleTeamAssignment, RoleUserAssignment

    service_filter = Q()
    if service:
        service_filter = Q(content_type__service=service) | Q(content_type__isnull=True)

    assignments: set[AssignmentTuple] = set()
    for model, actor_attr, assignment_type in (
        (RoleUserAssignment, 'user', 'user'),
        (RoleTeamAssignment, 'team', 'team'),
    ):
        qs = model.objects.select_related(actor_attr, 'role_definition', 'content_type')
        if service:
            qs = qs.filter(service_filter)
        assignments |= _collect_assignment_tuples(list(qs), actor_attr, assignment_type)

    return assignments


def delete_local_assignment(assignment_tuple: AssignmentTuple) -> bool:
    """Delete a local assignment based on the tuple."""
    if not is_rbac_installed():
        raise RuntimeError("delete_local_assignment requires ansible_base.rbac to be installed")
    from ansible_base.rbac.models.role import RoleDefinition

    try:
        role_definition = RoleDefinition.objects.get(name=assignment_tuple.role_definition_name)

        resource = Resource.objects.get(ansible_id=assignment_tuple.actor_ansible_id)
        actor = resource.content_object

        if role_definition.content_type_id is not None:
            content_object = get_content_object(role_definition, assignment_tuple)
            role_definition.remove_permission(actor, content_object)
        else:
            role_definition.remove_global_permission(actor)

        return True

    except Exception:
        logger.exception(f"Failed to delete assignment {assignment_tuple}")
        return False


def create_local_assignment(assignment_tuple: AssignmentTuple) -> bool:
    """Create a local assignment based on the tuple."""
    if not is_rbac_installed():
        raise RuntimeError("create_local_assignment requires ansible_base.rbac to be installed")
    from ansible_base.rbac.models.role import RoleDefinition

    try:
        role_definition = RoleDefinition.objects.get(name=assignment_tuple.role_definition_name)

        resource = Resource.objects.get(ansible_id=assignment_tuple.actor_ansible_id)
        actor = resource.content_object

        if role_definition.content_type_id is not None:
            content_object = get_content_object(role_definition, assignment_tuple)
            role_definition.give_permission(actor, content_object)
        else:
            role_definition.give_global_permission(actor)

        return True

    except Exception:
        logger.exception(f"Failed to create assignment {assignment_tuple}")
        return False
