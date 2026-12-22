from typing import Optional, Union

from django.db.models import Model

from ..models import DABContentType, ObjectRole, get_evaluation_model
from ..permission_registry import permission_registry
from ..remote import RemoteObject


def global_team_assignment_qs(actor: Model, ct: DABContentType, permission: Optional[Model] = None):
    """Queryset of the actor's membership assignments that grant global permission via a team.

    An actor (user or team) can hold a global permission without a direct global
    assignment: by being a member of a team that holds a global role for ``ct`` or
    ``permission``. The assignment that conveys this is the actor's membership in
    such a team. This mirrors the team->global traversal in
    RoleDefinition.user_global_permissions so the drill-down agrees with the
    access list.
    """
    team_model = permission_registry.team_model
    team_assignment_cls = team_model._meta.get_field('role_assignments').related_model
    if permission is not None:
        global_team_ids = team_assignment_cls.objects.filter(content_type=None, role_definition__permissions=permission).values_list('team_id', flat=True)
    else:
        global_team_ids = team_assignment_cls.objects.filter(content_type=None, role_definition__permissions__content_type=ct).values_list('team_id', flat=True)
    # Object roles whose holders obtain membership in those global teams
    member_object_role_ids = ObjectRole.objects.filter(provides_teams__in=global_team_ids).values_list('id', flat=True)
    return actor.role_assignments.filter(object_role_id__in=member_object_role_ids)


def assignment_qs_user_to_obj(actor: Model, obj: Union[Model, RemoteObject]):
    """Queryset of assignments (team or user) that grants the actor any form of permission to obj"""
    evaluation_cls = get_evaluation_model(obj)
    ct = DABContentType.objects.get_for_model(obj)
    reverse_name = evaluation_cls._meta.get_field('role').remote_field.name

    # All relevant assignments for the object
    obj_eval_qs = evaluation_cls.objects.filter(object_id=obj.pk, content_type_id=ct.id)
    obj_assignment_qs = actor.role_assignments.filter(**{f'object_role__{reverse_name}__in': obj_eval_qs})

    global_assignment_qs = actor.role_assignments.filter(content_type=None, role_definition__permissions__content_type=ct)

    member_assignment_qs = global_team_assignment_qs(actor, ct)

    return (global_assignment_qs | obj_assignment_qs | member_assignment_qs).distinct()


def assignment_qs_user_to_obj_perm(actor: Model, obj: Union[Model, RemoteObject], permission: Model):
    """Queryset of assignments that grants this specific permission to this specific object"""
    evaluation_cls = get_evaluation_model(obj)
    ct = DABContentType.objects.get_for_model(obj)
    reverse_name = evaluation_cls._meta.get_field('role').remote_field.name

    obj_eval_qs = evaluation_cls.objects.filter(codename=permission.codename, object_id=obj.pk, content_type_id=ct.id)
    obj_assignment_qs = actor.role_assignments.filter(**{f'object_role__{reverse_name}__in': obj_eval_qs})

    global_assignment_qs = actor.role_assignments.filter(content_type=None, role_definition__permissions=permission)

    member_assignment_qs = global_team_assignment_qs(actor, ct, permission=permission)

    return (global_assignment_qs | obj_assignment_qs | member_assignment_qs).distinct()
