import re
from collections import defaultdict
from typing import Optional, Type, Union

from django.conf import settings
from django.db.models import Model
from rest_framework.exceptions import ValidationError

from ansible_base.lib.utils.models import is_add_perm
from ansible_base.rbac.permission_registry import permission_registry

from .remote import RemoteObject, get_resource_prefix


def system_roles_enabled():
    return bool(
        settings.ANSIBLE_BASE_ALLOW_SINGLETON_ROLES_API
        and (settings.ANSIBLE_BASE_ALLOW_SINGLETON_USER_ROLES or settings.ANSIBLE_BASE_ALLOW_SINGLETON_TEAM_ROLES)
    )


def prnt_model_name(model: Optional[Union[Type[Model], Type[RemoteObject]]]) -> str:
    return model._meta.model_name if model else 'global role'  # type: ignore[return-value]


def prnt_codenames(codename_set: set[str]) -> str:
    return ', '.join(codename_set)


def codenames_for_content_type(ct: Model):
    return [permission.codename for permission in ct.dab_permissions.all()]


def permissions_allowed_for_system_role() -> dict[Type[Model], list[str]]:
    "Permission codenames useable in system-wide roles, which have content_type set to None"
    permissions_by_model = defaultdict(list)
    for ct in permission_registry.content_type_model.objects.all():
        is_team = bool(ct.model == 'team')
        cls = ct.model_class()
        for codename in codenames_for_content_type(ct):
            if is_team and (not codename.startswith('view')):
                continue  # special exclusion of team object permissions from system-wide roles
            permissions_by_model[cls].append(codename)
    return permissions_by_model


def get_descendent_models_from_db(main_ct: Model):
    """For a given content type, get all content types from the database that reference them as a parent

    Including any content types that reference a content type that reference this content type as a parent.
    """
    seen_ids = set()
    result = []
    queue = [main_ct]

    while queue:
        current = queue.pop(0)
        for child in current.child_content_types.all():
            if child.pk not in seen_ids:
                seen_ids.add(child.pk)
                result.append(child)
                queue.append(child)

    return result


def permissions_allowed_for_role(cls) -> dict[Union[Type[Model], Type[RemoteObject]], list[str]]:
    "Permission codenames valid for a RoleDefinition of given class, organized by permission class"
    if cls is None:
        return permissions_allowed_for_system_role()  # type: ignore[return-value]

    if not permission_registry.is_registered(cls):
        raise ValidationError(f'Django-ansible-base RBAC does not track permissions for model {cls._meta.model_name}')

    permissions_by_model = defaultdict(list)

    # Warm cache to load all types and related permissions
    permission_registry.content_type_model.objects.warm_cache(permission_registry.content_type_model.objects.prefetch_related('dab_permissions'))

    # Add direct model permissions
    cls_ct = permission_registry.content_type_model.objects.get_for_model(cls)
    for permission in cls_ct.dab_permissions.all():
        if not is_add_perm(permission.codename):
            permissions_by_model[cls].append(permission.codename)

    # Add permissions for all child types
    for ct in get_descendent_models_from_db(cls_ct):
        for child_permission in ct.dab_permissions.all():
            # Include add permissions for child models
            permissions_by_model[ct.model_class()].append(child_permission.codename)

    return permissions_by_model


def combine_values(data: dict[Union[Type[Model], Type[RemoteObject]], list[str]]) -> set[str]:
    "Utility method to merge everything in .values() into a single set"
    ret = set()
    for this_list in data.values():
        ret |= set(this_list)
    return ret


def validate_role_definition_enabled(permissions, content_type) -> None:
    """Called by API and managers, raises exception if settings allow this role type

    Like the similar method for assignments, this policies the ANSIBLE_BASE_ALLOW_ settings
    """
    if not settings.ANSIBLE_BASE_ALLOW_CUSTOM_ROLES:
        raise ValidationError('Creating custom roles is disabled')

    if content_type is None and (not system_roles_enabled()):
        raise ValidationError({'content_type': 'System-wide roles are not enabled'})

    if not settings.ANSIBLE_BASE_ALLOW_CUSTOM_TEAM_ROLES and content_type:
        if content_type.id == permission_registry.team_ct_id:
            raise ValidationError('Creating custom roles for teams is disabled')
        for perm in permissions:
            if perm.content_type_id == permission_registry.team_ct_id:
                raise ValidationError('Creating custom roles that include team permissions is disabled')


def check_view_permission_criteria(codename_set: set[str], permissions_by_model: dict[Union[Type[Model], Type[RemoteObject]], list[str]]) -> None:
    """Given a codename_set to be used in a role definition, enforce that view permission is included

    For example, a role can not give change permission to a thing without also giving view permission,
    because being able to change a thing without the ability to see it makes no sense.
    """
    for cls, valid_model_permissions in permissions_by_model.items():
        # NOTE: there is some concern about using valid_model_permissions here, as opposed to all model permissions
        # however, no specific issue has yet been identified for this
        if any('view' in codename for codename in valid_model_permissions):
            model_permissions = set(valid_model_permissions) & codename_set
            local_codenames = {codename for codename in model_permissions if not is_add_perm(codename)}
            if local_codenames and not any('view' in codename for codename in local_codenames):
                model_label = getattr(cls._meta, 'verbose_name', getattr(cls._meta, 'model_name', 'model'))
                raise ValidationError({'permissions': f'Permissions for model {model_label} needs to include view, got: {prnt_codenames(local_codenames)}'})


def check_has_change_with_delete(codename_set: set[str], permissions_by_model: dict[Union[Type[Model], Type[RemoteObject]], list[str]]):
    """Given a codename_set to be used in a role definition, include change if including delete

    We would like to get rid of this criteria eventually, but no harm in making it configurable.
    This requires that listing a delete permission in a RoleDefinition, like delete_credential,
    also includes the respective change permission like change_credential.
    If it has delete permission without change permission, throw an error.
    """
    for cls, valid_model_permissions in permissions_by_model.items():
        if any('delete' in codename for codename in valid_model_permissions) and any('change' in codename for codename in valid_model_permissions):
            # if 'delete' in cls._meta.default_permissions and 'change' in cls._meta.default_permissions:
            model_permissions = set(valid_model_permissions) & codename_set
            local_codenames = {codename for codename in model_permissions if not is_add_perm(codename)}
            if any('delete' in codename for codename in local_codenames) and not any('change' in codename for codename in local_codenames):
                raise ValidationError(
                    {'permissions': f'Permissions for model {cls._meta.verbose_name} needs to include change, got: {prnt_codenames(local_codenames)}'}
                )


def check_manage_permission_completeness(codename_set: set[str], permissions_by_model: dict[Union[Type[Model], Type[RemoteObject]], list[str]]):
    """If a role includes the manage-permission action, it must include all other permissions for that model.

    Having the manage permission is effectively admin-equivalent (it lets you assign any role),
    so the role must contain all other permissions for consistency.
    Controlled by ANSIBLE_BASE_MANAGE_PERMISSION_ACTION setting; skipped if falsy.
    """
    manage_action = getattr(settings, 'ANSIBLE_BASE_MANAGE_PERMISSION_ACTION', 'change')
    if not manage_action:
        return

    for cls, valid_model_permissions in permissions_by_model.items():
        manage_codename = f'{manage_action}_{cls._meta.model_name}'
        if manage_codename not in valid_model_permissions:
            continue
        model_permissions = set(valid_model_permissions) & codename_set
        local_codenames = {codename for codename in model_permissions if not is_add_perm(codename)}
        if manage_codename in local_codenames:
            all_non_add = {codename for codename in valid_model_permissions if not is_add_perm(codename)}
            missing = all_non_add - local_codenames
            if missing:
                model_label = getattr(cls._meta, 'verbose_name', cls._meta.model_name)
                raise ValidationError(
                    {
                        'permissions': f'The {manage_codename} permission for {model_label} is used to manage role assignments '
                        f'and requires all other permissions, missing: {prnt_codenames(missing)}'
                    }
                )


def validate_permissions_for_model(permissions, content_type: Optional[Model], managed: bool = False) -> None:
    """Validation for creating a RoleDefinition, called by serializer for public API

    It is also called by manager helper methods like RoleDefinition.objects.create_from_permissions
    which is done as an aid to tests and other apps integrating this library.
    """
    if not managed:
        validate_role_definition_enabled(permissions, content_type)

    codename_set = {perm.codename for perm in permissions}
    if content_type is None and permission_registry.team_permission in codename_set:
        # Special validation case, global team permissions are not allowed in any scenario
        raise ValidationError({'permissions': f'The {permission_registry.team_permission} permission can not be used in global roles'})

    role_model = None
    if content_type:
        role_model = content_type.model_class()
    permissions_by_model = permissions_allowed_for_role(role_model)

    invalid_codenames = codename_set - combine_values(permissions_by_model)
    if invalid_codenames:
        print_codenames = ', '.join(f'"{codename}"' for codename in invalid_codenames)
        raise ValidationError({'permissions': f'Permissions {print_codenames} are not valid for {prnt_model_name(role_model)} roles'})

    # Check that view permission is given for every model that has update/delete/special actions listed
    if settings.ANSIBLE_BASE_ROLES_REQUIRE_VIEW:
        check_view_permission_criteria(codename_set, permissions_by_model)

    # Check requires change and role_model is a system-wide role (None means it is), skip this validation.
    if settings.ANSIBLE_BASE_DELETE_REQUIRE_CHANGE and role_model is not None:
        check_has_change_with_delete(codename_set, permissions_by_model)

    if role_model is not None and not managed:
        check_manage_permission_completeness(codename_set, permissions_by_model)

    if (not managed) and (not settings.ALLOW_SHARED_RESOURCE_CUSTOM_ROLES):
        for perm in permissions:
            # View permission for shared objects is interpreted as permission to view
            # the resource locally, which is needed to be able to view parent objects
            # For system roles, this exception is not allowed
            if content_type and perm.codename.startswith('view'):
                continue
            model = perm.content_type.model_class()
            if get_resource_prefix(model) == 'shared':
                raise ValidationError({'permissions', 'Local custom roles can only include view permission for shared models'})


def validate_codename_for_model(codename: str, model: Union[Model, Type[Model], Type[RemoteObject], RemoteObject]) -> str:
    """Shortcut method and validation to allow action name, codename, or app_name.codename

    This institutes a shortcut for easier use of the evaluation methods
    so that user.has_obj_perm(obj, 'change') is the same as user.has_obj_perm(obj, 'change_inventory')
    assuming obj is an inventory.
    It also tries to protect the user by throwing an error if the permission does not work.
    """
    # Calls to get_for_model should be efficient, if problem caller should call warm_cache
    model_ct = permission_registry.content_type_model.objects.get_for_model(model)
    valid_codenames = codenames_for_content_type(model_ct)
    if (not codename.startswith('add')) and codename in valid_codenames:
        return codename
    if re.match(r'^[a-z]+$', codename):
        # convience to call JobTemplate.accessible_objects(u, 'execute')
        name = f'{codename}_{model._meta.model_name}'
    else:
        # sometimes permissions are referred to with the app name, like test_app.say_cow
        if '.' in codename:
            name = codename.split('.')[-1]
        else:
            name = codename
    if name in valid_codenames:
        if name.startswith('add'):
            raise RuntimeError(f'Add permissions only valid for parent models, received for {model._meta.model_name}')
        return name

    for rel, child_cls in permission_registry.get_child_models(model):
        child_ct = permission_registry.content_type_model.objects.get_for_model(child_cls)
        if name in codenames_for_content_type(child_ct):
            return name
    raise RuntimeError(f'The permission {name} is not valid for model {model._meta.model_name}')


def validate_team_assignment_enabled(content_type: Optional[Model], has_team_perm: bool = False, has_org_member: bool = False) -> None:
    """Called in role assignment logic, inside RoleDefinition.give_permission

    Raises error if a setting disables the kind of permission being given.
    This mostly deals with team permissions.
    """
    team_team_allowed = settings.ANSIBLE_BASE_ALLOW_TEAM_PARENTS
    team_org_allowed = settings.ANSIBLE_BASE_ALLOW_TEAM_ORG_PERMS
    team_org_member_allowed = settings.ANSIBLE_BASE_ALLOW_TEAM_ORG_MEMBER
    team_org_team_allowed = settings.ANSIBLE_BASE_ALLOW_TEAM_ORG_ADMIN

    if all([team_team_allowed, team_org_allowed, team_org_member_allowed, team_org_team_allowed]):
        return  # Everything is allowed
    team_model_name = permission_registry.team_model._meta.model_name

    if not team_team_allowed and content_type.model == team_model_name:
        raise ValidationError('Assigning team permissions to other teams is not allowed')

    team_parent_model = permission_registry.get_parent_model(permission_registry.team_model)
    if team_parent_model is not None:
        team_parent_model_name = team_parent_model._meta.model_name
        if not team_org_allowed and content_type.model == team_parent_model_name:
            raise ValidationError(f'Assigning {team_parent_model_name} permissions to teams is not allowed')

        if (not team_org_member_allowed) and has_org_member:
            raise ValidationError(f'Assigning {team_parent_model_name} member permission to teams is not allowed')

        if not team_org_team_allowed and content_type.model == team_parent_model_name and has_team_perm:
            raise ValidationError(f'Assigning {team_parent_model_name} permissions that manage other teams is not allowed')


def validate_assignment_actor(actor) -> None:
    """Validate that a role can be assigned to this actor -- it must be a user or team.

    This is a per-actor concern (deliberately kept separate from validate_assignment, whose
    rd<->object check is shared across every actor assigned the same object and is deduped by
    the caller). Every actor must be checked individually.
    """
    if actor._meta.model_name not in ('user', 'team'):
        raise ValidationError(f'Cannot give permission to {actor}, must be a user or team')


def validate_assignment(rd, obj) -> None:
    """Validate the role-definition/object pairing for an object-scoped assignment.

    Only the rd<->object content-type match is checked here; the actor is validated separately
    (validate_assignment_actor) because it is per-actor, whereas this check depends solely on
    (role_definition, object content type) and so can be safely validated once per such pair.

    This is called programatically in the give_permission method. Some of this is covered by
    serializers as well, by basic field validation and param gathering.
    """
    obj_ct = permission_registry.content_type_model.objects.get_for_model(obj)
    if obj_ct.id != rd.content_type_id:
        rd_model = getattr(rd.content_type, "model", "global")
        raise ValidationError(f'Role type {rd_model} does not match object {obj_ct.model}')


def validate_global_assignment(rd, actor) -> None:
    """Validate a single global (singleton) role assignment (the give path).

    Mirrors validate_assignment for object assignments: it is called per (rd, actor) from
    the pipeline's _resolve_assignments, so a bulk caller passing a list of global triples
    (rd, actor, None) cannot bypass the content-type / enablement gates.

    Only the give path validates. Removal is intentionally not gated -- you must always be
    able to clean up a global assignment regardless of the current enablement settings or the
    role definition's content type (which may have changed after the grant).
    """
    validate_assignment_actor(actor)
    if rd.content_type_id is not None:
        raise ValidationError('Role definition content type must be null to assign globally')
    if actor._meta.model_name == 'user' and not settings.ANSIBLE_BASE_ALLOW_SINGLETON_USER_ROLES:
        raise ValidationError('Global roles are not enabled for users')
    if actor._meta.model_name == 'team' and not settings.ANSIBLE_BASE_ALLOW_SINGLETON_TEAM_ROLES:
        raise ValidationError('Global roles are not enabled for teams')


def check_locally_managed(rd: Model) -> None:
    """Can the given role definition be managed here, or is it externally managed

    This rule is a bridge solution until the RoleDefinition model declares
    explicitly whether it is managed locally or by a remote system.
    """
    if not (('ansible_base.jwt_consumer' in settings.INSTALLED_APPS) and (not settings.ALLOW_LOCAL_ASSIGNING_JWT_ROLES)):
        return
    if rd.name in settings.ANSIBLE_BASE_JWT_MANAGED_ROLES:
        raise ValidationError('Not managed locally, use the resource server instead')


class LocalValidators:
    """This keeps functioning validators that use model data from permission_registry as opposed to DB

    These are only valid if you do not track permissions for remote models,
    but they can still be used in those cases.
    """

    @staticmethod
    def codenames_for_cls(cls: Union[Model, Type[Model]]) -> list[str]:
        "Helper method that gives the Django permission codenames for a given class"
        return [t[0] for t in cls._meta.permissions] + [f'{act}_{cls._meta.model_name}' for act in cls._meta.default_permissions]

    @staticmethod
    def permissions_allowed_for_role(cls) -> dict[Type[Model], list[str]]:
        "Permission codenames valid for a RoleDefinition of given class, organized by permission class"
        if cls is None:
            return permissions_allowed_for_system_role()

        if not permission_registry.is_registered(cls):
            raise ValidationError(f'Django-ansible-base RBAC does not track permissions for model {cls._meta.model_name}')

        # Include direct model permissions (except for add permission)
        permissions_by_model = defaultdict(list)
        permissions_by_model[cls] = [codename for codename in LocalValidators.codenames_for_cls(cls) if not is_add_perm(codename)]

        # Include model permissions for all child models, including the add permission
        for rel, child_cls in permission_registry.get_child_models(cls):
            permissions_by_model[child_cls] += LocalValidators.codenames_for_cls(child_cls)

        return permissions_by_model
