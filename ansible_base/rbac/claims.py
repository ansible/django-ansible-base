import hashlib
import json
import logging
from collections import defaultdict
from collections.abc import Collection
from typing import Any, Optional, Tuple, Union

from django.apps import apps
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import F, Model, QuerySet
from django.db.utils import IntegrityError

from ansible_base.lib.utils.auth import get_organization_model, get_team_model
from ansible_base.rbac.resource_queries import assignment_resource_annotation
from ansible_base.resource_registry.models import Resource

from .models.content_type import DABContentType
from .models.role import RoleDefinition, RoleUserAssignment
from .pipeline import bulk_give_permissions, remove_assignments

logger = logging.getLogger(__name__)


# ---- for claims serialization ----


def get_user_object_roles(user: Model) -> QuerySet:
    """Get all object-scoped role assignments for a user with resource metadata.

    This function retrieves role assignments that are scoped to specific objects
    (not global roles) and joins them with resource registry data to include
    ansible_id and name values. Only JWT-managed roles are included.

    Args:
        user: Django user model instance

    Returns:
        QuerySet of role assignments annotated with:
        - aid: ansible_id from the resource registry
        - resource_name: name from the resource registry
        - rd_name: role definition name
        - content_type_id: Integer ID of the content type for the assigned object

    The queryset is filtered to:
        - Object-scoped assignments only (content_type is not null)
        - JWT-managed roles only (as defined in settings)

    Example usage:
        assignments = get_user_object_roles(user)
        for assignment in assignments:
            print(assignment.rd_name, assignment.aid, assignment.resource_name, assignment.content_type_id)
    """
    # Create subqueries for resource data
    resource_name_subquery = assignment_resource_annotation('name')

    return (
        user.role_assignments.filter(content_type__isnull=False)
        .annotate(aid=F('object_ansible_id'), resource_name=resource_name_subquery, rd_name=F('role_definition__name'))
        .filter(rd_name__in=settings.ANSIBLE_BASE_JWT_MANAGED_ROLES)
    )


def _resolve_team_organization_references(
    object_arrays: dict[str, list],
    org_ansible_id_to_index: dict[str, int],
) -> None:
    """Resolve team organization references by converting ansible_ids to array positions.

    This method queries the team model to get organization mappings for teams,
    then updates team objects to reference their organizations by array position
    instead of ansible_id. If a team's organization is not already in the object
    arrays, it will be added.

    Args:
        object_arrays: Dictionary with model_type -> list of objects (will be modified)
        org_ansible_id_to_index: Maps organization ansible_id -> array_position (will be modified)

    The method modifies object_arrays and org_ansible_id_to_index in place:
    - Updates team objects' 'org' field from ansible_id to array position
    - Adds missing organizations to object_arrays['organization'] if needed
    - Updates org_ansible_id_to_index mappings for any added organizations
    """
    # Extract team ansible_ids from the team objects
    team_ansible_ids = {team_data['ansible_id'] for team_data in object_arrays['team']}

    if not team_ansible_ids:
        return

    # Query team model to get team -> organization mappings with organization names
    team_cls = get_team_model()
    team_org_mapping = {}
    for team in team_cls.objects.filter(resource__ansible_id__in=team_ansible_ids).values(
        'resource__ansible_id', 'organization__resource__ansible_id', 'organization__name'
    ):
        if team['organization__resource__ansible_id'] is None:
            continue
        team_ansible_id = str(team['resource__ansible_id'])
        org_ansible_id = str(team['organization__resource__ansible_id'])
        org_name = team['organization__name']
        team_org_mapping[team_ansible_id] = {'ansible_id': org_ansible_id, 'name': org_name}

    # Update team objects with organization references
    for team_data in object_arrays['team']:
        team_ansible_id = team_data['ansible_id']
        org_info = team_org_mapping.get(team_ansible_id)

        if org_info:
            org_ansible_id = org_info['ansible_id']
            org_name = org_info['name']

            # Ensure the organization is in our arrays
            if org_ansible_id not in org_ansible_id_to_index:
                # Add missing organization using data from the query
                if 'organization' not in object_arrays:
                    object_arrays['organization'] = []
                org_index = len(object_arrays['organization'])
                org_ansible_id_to_index[org_ansible_id] = org_index
                org_data = {'ansible_id': org_ansible_id, 'name': org_name}
                object_arrays['organization'].append(org_data)

            # Set the organization reference to the array position
            team_data['org'] = org_ansible_id_to_index[org_ansible_id]


def _build_objects_and_roles(
    user: Model,
) -> tuple[dict[str, list], dict[str, dict[str, Union[str, list[int]]]]]:
    """Process user's object-scoped role assignments and return objects and roles data.

    Args:
        user: User model instance

    Returns:
        Tuple containing:
        - object_arrays: Dictionary with model_type -> list of objects
        - object_roles: Dictionary mapping role names to role data

    Example:
        (
            {'organization': [{'ansible_id': 'uuid1', 'name': 'Org1'}], 'team': []},
            {'Organization Admin': {'content_type': 'organization', 'objects': [0]}}
        )
    """
    # Initialize empty object arrays and roles with expected keys
    object_arrays = {'organization': [], 'team': []}
    object_roles = {}

    # Internal tracking for ansible_id to array position mapping
    ansible_id_to_index = defaultdict(dict)  # { <model_type>: {<ansible_id>: <array_position> } }

    # Single loop: build object_arrays and object_roles
    for assignment in get_user_object_roles(user):
        if assignment.aid is None or assignment.resource_name is None:
            continue

        role_name = assignment.rd_name
        ansible_id = str(assignment.aid)
        resource_name = str(assignment.resource_name)
        content_type_id = assignment.content_type_id
        model_type = DABContentType.objects.get_for_id(content_type_id).model

        # Ensure the model_type exists in object_arrays (for non-standard types)
        if model_type not in object_arrays:
            object_arrays[model_type] = []

        # If the ansible_id is not yet indexed
        if ansible_id not in ansible_id_to_index[model_type]:
            # Cache the array position (current len will be the next index when we append)
            ansible_id_to_index[model_type][ansible_id] = len(object_arrays[model_type])
            # Add the object to the array
            object_data = {'ansible_id': ansible_id, 'name': resource_name}
            object_arrays[model_type].append(object_data)

        # Get the array position from the cache
        array_position = ansible_id_to_index[model_type][ansible_id]

        # If the role is not in object_roles, initialize it
        if role_name not in object_roles:
            object_roles[role_name] = {'content_type': model_type, 'objects': []}

        # Add the array position to the role
        object_roles[role_name]['objects'].append(array_position)

    # Resolve team organization references
    _resolve_team_organization_references(object_arrays, ansible_id_to_index['organization'])

    return object_arrays, object_roles


def _get_user_global_roles(user: Model) -> list[str]:
    """Get user's global role assignments.

    Args:
        user: User model instance

    Returns:
        List of global role names assigned to the user

    Example:
        ['Platform Auditor', 'System Administrator']
    """
    global_roles_query = RoleDefinition.objects.filter(content_type=None, user_assignments__user=user.pk, name__in=settings.ANSIBLE_BASE_JWT_MANAGED_ROLES)

    return [role_definition.name for role_definition in global_roles_query]


def get_user_claims(user: Model) -> dict[str, Union[list[str], dict[str, Union[str, list[dict[str, str]]]]]]:
    """Generate comprehensive claims data for a user including roles and object access.

    This function builds a complete picture of a user's permissions by gathering:
    - Global roles (system-wide permissions)
    - Object roles (permissions on specific resources)
    - Object metadata (organizations and teams the user has access to)

    Args:
        user: Django user model instance

    Returns:
        Dictionary containing:
        - objects: Nested dict with arrays of organization/team objects user has access to
        - object_roles: Dict mapping role names to content types and object indexes
        - global_roles: List of global role names assigned to the user

    Example:
        {
            'objects': {
                'organization': [{'ansible_id': 'uuid1', 'name': 'Org1'}],
                'team': [{'ansible_id': 'uuid2', 'name': 'Team1', 'org': 0}]
            },
            'object_roles': {
                'Organization Admin': {'content_type': 'organization', 'objects': [0]}
            },
            'global_roles': ['Platform Auditor']
        }
    """
    # Warm the DABContentType cache for efficient lookups
    DABContentType.objects.warm_cache()

    # Build object arrays and roles from user's assignments
    object_arrays, object_roles = _build_objects_and_roles(user)

    # Get global roles
    global_roles = _get_user_global_roles(user)

    # Build final claims structure
    return {'objects': object_arrays, 'object_roles': object_roles, 'global_roles': global_roles}  # type: ignore[dict-item]


# ---- for claims saving ----


def get_role_definition(name: str) -> Optional[Model]:
    """Simply get the RoleDefinition from the database if it exists and handler corner cases

    If this is the name of a managed role for which we have a corresponding definition in code,
    and that role can not be found in the database, it may be created here
    """
    try:
        return RoleDefinition.objects.get(name=name)
    except RoleDefinition.DoesNotExist:

        # Delayed import just in case of initialization problems
        from .permission_registry import permission_registry

        constructor = permission_registry.get_managed_role_constructor_by_name(name)
        if constructor:
            rd, _ = constructor.get_or_create(apps)
            return rd
    return None


def _recover_resource_by_natural_key(resource_cls, model_cls, name, object_ansible_id, resource_type_name, extra_model_kwargs=None):
    """Recovery path when create_resource() fails with IntegrityError.

    Looks up the object by natural key, finds or creates the Resource entry,
    and corrects a stale ansible_id if needed so subsequent calls take the fast path.
    Returns (None, None) if the natural-key lookup finds nothing.
    """
    model_kwargs = {"name": name, **(extra_model_kwargs or {})}
    existing_obj = model_cls.objects.filter(**model_kwargs).first()
    if existing_obj is None:
        return None, None
    ct = ContentType.objects.get_for_model(existing_obj)
    resource, created = resource_cls.objects.get_or_create(
        content_type=ct,
        object_id=existing_obj.pk,
        defaults={'name': name, 'ansible_id': object_ansible_id},
    )
    if created:
        logger.warning(f"Created missing resource entry for existing {resource_type_name} '{name}'")
    elif str(resource.ansible_id) != str(object_ansible_id):
        old_id = resource.ansible_id
        resource.ansible_id = object_ansible_id
        resource.save(update_fields=['ansible_id'])
        logger.warning(f"Corrected ansible_id for {resource_type_name} '{name}' from {old_id} to {object_ansible_id}")
    else:
        logger.info(f"Found existing {resource_type_name} '{name}' by natural key with matching ansible_id")
    return resource, existing_obj


def _create_resource_with_recovery(resource_cls, resource_type_name, name, ansible_id, model_cls, extra_resource_kwargs=None, extra_model_kwargs=None):
    """Create a resource via create_resource(), recovering via natural key on IntegrityError."""
    resource_type_cls = apps.get_model('dab_resource_registry', 'ResourceType')
    resource_kwargs = {"name": name, **(extra_resource_kwargs or {})}
    try:
        with transaction.atomic():
            resource = resource_cls.create_resource(
                resource_type_cls.objects.get(name=resource_type_name),
                resource_kwargs,
                ansible_id=ansible_id,
            )
        return resource, resource.content_object
    except IntegrityError:
        resource, obj = _recover_resource_by_natural_key(resource_cls, model_cls, name, ansible_id, resource_type_name, extra_model_kwargs=extra_model_kwargs)
        if resource is None:
            raise
        return resource, obj


def get_or_create_resource(objects: dict, content_type: str, data: dict) -> Tuple[Optional[Model], Optional[Model]]:
    """
    Gets or creates a resource from a content type and its default data

    This can only build or get organizations or teams
    """
    object_ansible_id = data['ansible_id']
    resource_cls = apps.get_model('dab_resource_registry', 'Resource')
    try:
        resource = resource_cls.objects.get(ansible_id=object_ansible_id)
        logger.debug(f"Resource {object_ansible_id} already exists")
        return resource, resource.content_object
    except resource_cls.DoesNotExist:
        pass

    # The resource was missing so we need to create its stub
    if content_type == 'team':
        # For a team we first have to make sure the org is there
        org_id = data.get('org')
        if org_id is None:
            # Claims for a team whose organization could not be resolved (e.g. missing Resource entry) carry no org reference
            logger.warning(f"Team {object_ansible_id} has no organization reference in claims, skipping")
            return None, None
        organization_data = objects["organization"][org_id]

        # Now that we have the org we can build a team
        org_resource, org_obj = get_or_create_resource(objects, "organization", organization_data)

        return _create_resource_with_recovery(
            resource_cls,
            "shared.team",
            data["name"],
            object_ansible_id,
            get_team_model(),
            extra_resource_kwargs={"organization": org_resource.ansible_id},
            extra_model_kwargs={"organization": org_obj},
        )

    elif content_type == 'organization':
        return _create_resource_with_recovery(
            resource_cls,
            "shared.organization",
            data["name"],
            object_ansible_id,
            get_organization_model(),
        )
    else:
        logger.error(f"build_resource_stub does not know how to build an object of type {type}")
        return None, None


def build_resource_cache(resource_ansible_ids_and_content_types: Collection[tuple[str, str]]) -> dict[tuple[str, str], tuple[Resource, Any]]:
    """
    Get a mapping of ansible_id to Resource for the given list of resource_ansible_ids_and_content_types.

    Args:
        resource_ansible_ids_and_content_types: set of tuples that contain (ansible_id, content_type) pairs

    Returns:
        A dictionary mapping (ansible_id, content_type) to (Resource instance, content object instance)
    """
    resource_cls = apps.get_model('dab_resource_registry', 'Resource')
    org_cls = get_organization_model()
    team_cls = get_team_model()

    all_ids = {ansible_id for ansible_id, _ in resource_ansible_ids_and_content_types}
    org_ids = set()
    team_ids = set()

    # Separate the ansible_ids by content_type to query organizations and teams separately
    for ansible_id, content_type in resource_ansible_ids_and_content_types:
        if content_type == 'organization':
            org_ids.add(ansible_id)
        elif content_type == 'team':
            team_ids.add(ansible_id)

    # Query the database for each resource type
    resources = {str(resource.ansible_id): resource for resource in resource_cls.objects.filter(ansible_id__in=all_ids)}
    orgs = {str(org.resource.ansible_id): org for org in org_cls.objects.select_related('resource').filter(resource__ansible_id__in=org_ids)}
    teams = {str(team.resource.ansible_id): team for team in team_cls.objects.select_related('resource').filter(resource__ansible_id__in=team_ids)}

    # Build a mapping of (ansible_id, content_type) to (Resource, content object) for all found resources
    # ex: {('uuid1', 'organization'): (Resource, Organization), ('uuid2', 'team'): (Resource, Team)}

    resolved_resources = {}
    for ansible_id, content_type in resource_ansible_ids_and_content_types:
        resource = resources.get(ansible_id)
        obj = None
        if content_type == 'organization':
            obj = orgs.get(ansible_id)
        elif content_type == 'team':
            obj = teams.get(ansible_id)

        if resource is not None and obj is not None:
            resolved_resources[(ansible_id, content_type)] = (resource, obj)
    return resolved_resources


def _iter_claim_objects(objects: dict, role_data: dict):
    if not isinstance(role_data, dict):
        return
    content_type = role_data.get("content_type")
    object_indexes = role_data.get("objects")
    object_list = objects.get(content_type) if content_type else None
    if not isinstance(object_indexes, (list, tuple)) or not isinstance(object_list, (list, tuple)):
        return

    for index in object_indexes:
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(object_list):
            continue
        object_data = object_list[index]
        if isinstance(object_data, dict) and object_data.get("ansible_id"):
            yield content_type, object_data


def parse_ansible_ids_from_claims(
    objects: dict,
    object_roles: dict,
) -> set[tuple[str, Any | None]]:
    ansible_ids_and_content_type_pairs = set()
    for role_data in object_roles.values():
        for content_type, object_data in _iter_claim_objects(objects, role_data):
            ansible_ids_and_content_type_pairs.add((str(object_data["ansible_id"]), content_type))
    return ansible_ids_and_content_type_pairs


def save_user_claims(user: Model, objects: dict, object_roles: dict, global_roles: list) -> None:
    """Apply RBAC permissions from claims data.

    1. Resolve every desired grant into a (role_definition, user, content_object) triple.
       Global roles use a None content object, so they need no separate pass (AAP-90170).
    2. Grant all desired permissions, global and object, in one bulk_give_permissions call.
    3. Remove stale managed-role assignments not in the desired set. The user already held
       is attached to those rows so signal handlers reading assignment.user do not refetch it.
    """

    managed_roles = settings.ANSIBLE_BASE_JWT_MANAGED_ROLES

    desired_permissions = []

    for system_role_name in global_roles:
        rd = get_role_definition(system_role_name)
        if rd is None:
            logger.error(f"Unable to grant {user.username} system level role {system_role_name} because it does not exist")
            continue

        if rd.name not in managed_roles:
            logger.error(f"Unable to grant {user.username} system level role {system_role_name} because it is not a JWT managed role")
            continue
        desired_permissions.append((rd, user, None))
        logger.info(f"Granting user {user.username} global role {system_role_name}")

    # Resolve each resource once and reuse it for repeated role references.
    # The set deduplicates repeated claims before the batched resource queries.
    managed_object_roles = {role_name: role_data for role_name, role_data in object_roles.items() if role_name in managed_roles}
    resource_ansible_ids_and_content_types = parse_ansible_ids_from_claims(objects, managed_object_roles)
    resources_by_ansible_id = build_resource_cache(resource_ansible_ids_and_content_types)

    resolved_resources = {}
    failed_resource_keys = set()

    for object_role_name, role_data in object_roles.items():
        rd = get_role_definition(object_role_name)
        if rd is None:
            logger.error(f"Unable to grant {user.username} object role {object_role_name} because it does not exist")
            continue

        if rd.name not in managed_roles:
            logger.error(f"Unable to grant {user.username} object role {object_role_name} because it is not a JWT managed role")
            continue

        for object_type, object_data in _iter_claim_objects(objects, role_data):
            resource_key = (str(object_data["ansible_id"]), object_type)
            if resource_key in failed_resource_keys:
                continue
            if resource_key not in resolved_resources:
                (resource, content_object) = resources_by_ansible_id.get((str(object_data["ansible_id"]), object_type), (None, None))
                if resource is not None:
                    resolved_resources[resource_key] = (resource, content_object)
                else:
                    try:
                        resolved_resources[resource_key] = get_or_create_resource(
                            objects,
                            object_type,
                            object_data,
                        )
                    except IntegrityError as e:
                        failed_resource_keys.add(resource_key)
                        logger.warning(
                            f"Got integrity error ({e}) on {object_data}. "
                            f"Skipping {object_type} assignment. "
                            "Please make sure the sync task is running to prevent "
                            "this warning in the future."
                        )
                        continue

            resource, obj = resolved_resources[resource_key]

            if resource is not None:
                desired_permissions.append((rd, user, obj))
                logger.info(f"Granting user {user.username} role {object_role_name} to object {obj.name} with ansible_id {object_data['ansible_id']}")

    if desired_permissions:
        bulk_give_permissions(user_permissions=desired_permissions)

    desired_keys = {(rd.pk, obj.pk if obj is not None else None) for rd, _user, obj in desired_permissions}
    stale_user_assignments = [
        assignment
        for assignment in RoleUserAssignment.objects.filter(user=user, role_definition__name__in=managed_roles).select_related('role_definition')
        if (assignment.role_definition_id, assignment.cache_id) not in desired_keys
    ]
    for assignment in stale_user_assignments:
        assignment.user = user
    if stale_user_assignments:
        logger.info(f"Removing {len(stale_user_assignments)} stale role assignments for user {user.username}")
        remove_assignments(user_assignments=stale_user_assignments)


# ---- for claims hashing ----


def get_user_claims_hashable_form(claims: dict) -> dict[str, Union[list[str], dict[str, list[str]]]]:
    """Convert user claims to hashable form suitable for generating deterministic hashes.

    Args:
        claims: Claims dictionary from get_user_claims()

    The hashable form:
    - Removes the 'objects' section entirely
    - Converts object role references from array indexes to ansible_id values
    - Sorts all collections for deterministic ordering
    - Uses ansible_id for object references (or id if no ansible_id, for future use)

    Returns:
        {
            'global_roles': ['Platform Auditor', 'System Admin'],  # sorted
            'object_roles': {
                'Organization Admin': ['uuid1', 'uuid2'],  # sorted ansible_ids
                'Team Member': ['uuid3', 'uuid4']         # sorted ansible_ids
            }
        }
    """

    hashable_claims = {'global_roles': sorted(claims['global_roles']), 'object_roles': {}}

    # Convert object_roles from indexes to ansible_ids
    for role_name, role_data in claims['object_roles'].items():
        content_type = role_data['content_type']
        object_indexes = role_data['objects']

        # Get the objects array for this content type
        objects_array = claims['objects'].get(content_type, [])

        # Convert indexes to ansible_ids
        ansible_ids = []
        for index in object_indexes:
            if index < len(objects_array):
                obj_data = objects_array[index]
                # Use ansible_id if available, otherwise fall back to id (for future use)
                ansible_id = obj_data.get('ansible_id') or str(obj_data.get('id', ''))
                if ansible_id:
                    ansible_ids.append(ansible_id)

        # Sort ansible_ids for deterministic ordering
        hashable_claims['object_roles'][role_name] = sorted(ansible_ids)  # type: ignore[index]

    return hashable_claims  # type: ignore[return-value]


def get_claims_hash(hashable_claims: dict) -> str:
    """Generate a deterministic SHA-256 hash from hashable claims data.

    Args:
        hashable_claims: Output from get_user_claims_hashable_form()

    Returns:
        64-character hex string representing the SHA-256 hash of the claims

    The hash is generated by:
    1. Serializing the hashable claims to JSON with sorted keys
    2. Encoding to UTF-8 bytes
    3. Computing SHA-256 hash
    4. Returning as hexadecimal string
    """
    # Serialize to JSON with sorted keys for deterministic output
    json_str = json.dumps(hashable_claims, sort_keys=True, separators=(',', ':'))

    # Encode to bytes and compute SHA-256 hash
    json_bytes = json_str.encode('utf-8')
    hash_digest = hashlib.sha256(json_bytes).hexdigest()

    return hash_digest
