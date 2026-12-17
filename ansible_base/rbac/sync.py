"""
Module is a parallel to resource_registry

ansible_base.resource_registry.utils.sync_to_resource_server.sync_to_resource_server

This module handles RBAC-specific reverse-sync scenarios:
1. Role assignments - which have key differences:
   - totally immutable model
   - have very weird way of referencing related objects
   - must run various internal RBAC logic for rebuilding RoleEvaluation entries
2. RoleDefinition sync timing - which has timing issues:
   - post_save fires before many-to-many relations are saved
   - permissions need to be attached before syncing
3. Object deletion cleanup - cross-service sync for orphaned assignments
4. Role assignment sync policy - assignments targeting models the resource
   server does not track (registered without a managed serializer, or opted
   out with the class-level _skip_reverse_resource_sync flag) are not synced.
   Remote stand-in classes keep syncing by object_id, as they always have.
   Failed announcements are logged with a traceback before re-raising, so
   sync failures are searchable in service logs.
"""

import logging

logger = logging.getLogger('ansible_base.rbac.sync')


def reverse_sync_enabled_all_conditions(instance):
    """This checks for basically all cases we do not reverse sync
    1. global reverse sync enabled flag (including context manager)
    2. RESOURCE_SERVER setting not actually set
    3. environment variable to skip sync
    4. object level flag for skipping the sync
    """
    from ansible_base.resource_registry.apps import _should_reverse_sync
    from ansible_base.resource_registry.signals.handlers import reverse_sync_enabled
    from ansible_base.resource_registry.utils.sync_to_resource_server import should_skip_reverse_sync

    if not reverse_sync_enabled.enabled:
        return False

    if not _should_reverse_sync():
        return False

    if should_skip_reverse_sync(instance):
        return False

    return True


def _object_model_is_shared(model):
    """Report whether the resource server tracks objects of this model.

    The resource server only knows about models registered in the resource registry
    with a managed (shared) serializer. Models registered without one are local to
    this service and normally also carry the class-level _skip_reverse_resource_sync
    flag, the same opt-out the resource push signals honor. The registry check here
    extends that protection to assignments on models that are missing the flag.

    Returns:
        True - the model is a shared resource type; assignments to it can be synced
        False - the model is registered but not shared; assignments must not be synced
        None - the model is not registered in the resource registry, or it has no
              _meta.label (remote stand-ins); callers keep previous behavior
    """
    from ansible_base.resource_registry.registry import get_registry

    label = getattr(getattr(model, '_meta', None), 'label', None)
    if label is None:
        return None
    registry = get_registry()
    if registry is None:
        return None
    resource_config = registry.get_resources().get(label)
    if resource_config is None:
        return None
    return resource_config.managed_serializer is not None


def _should_skip_model_sync(model) -> bool:
    """One skip predicate shared by assignment sync and unassignment sync.

    A model is skipped when the resource server does not track it: it is
    registered without a shared serializer, or, if it is not registered at
    all, it opts out with the class-level _skip_reverse_resource_sync flag,
    the same opt-out the resource push signals honor.

    Shared models are never skipped, even if they carry the flag. The resource
    server tracks their grants, so suppressing their announcements would orphan
    previously created grants and break their revocation. Remote stand-in
    classes have no _meta.label, so they are never skipped and keep syncing
    by object_id, as before this module existed.
    """
    shared = _object_model_is_shared(model)
    if shared is True:
        return False
    if shared is False:
        return True
    return getattr(model, '_skip_reverse_resource_sync', False)


def _assignment_should_skip_sync(assignment):
    """Whether an object-scoped assignment targets a model the resource server does not track.

    This must never raise: an exception here would fail an API request whose local
    write has already committed, the very failure this module exists to prevent.
    Any doubt fails open to sync.
    """
    content_type = getattr(assignment, 'content_type', None)
    if content_type is None or not getattr(assignment, 'object_id', None):
        return False  # global assignment, nothing object-scoped to check
    if getattr(content_type, 'is_remote', False):
        return False  # remote objects are announced by object_id, as before
    try:
        model = content_type.model_class()
    except LookupError:
        logger.warning(f'Skipping shared-model check for {assignment}: its content type model is missing locally')
        return False
    if _should_skip_model_sync(model):
        logger.info(
            'Skipping reverse sync of %s because %s is not a shared resource type',
            assignment,
            model._meta.label,
        )
        return True
    return False


def maybe_reverse_sync_assignment(assignment):
    if not reverse_sync_enabled_all_conditions(assignment):
        return

    if _assignment_should_skip_sync(assignment):
        return

    from ansible_base.resource_registry.utils.sync_to_resource_server import get_current_user_resource_client

    try:
        client = get_current_user_resource_client()
        client.sync_assignment(assignment)
    except Exception:
        # Do not swallow this: the request fails exactly as it would without this
        # try block. The point is to leave a labeled, searchable log entry with the
        # full traceback and context so the next 500 can be triaged from logs
        # instead of reproducing the whole deployment.
        logger.exception(f'Failed to sync {assignment} to the resource server')
        raise


def maybe_reverse_sync_assignments(assignments):
    """Reverse-sync eligible assignments together in one resource-client call."""
    assignments = [assignment for assignment in assignments if reverse_sync_enabled_all_conditions(assignment) and not _assignment_should_skip_sync(assignment)]
    if not assignments:
        return

    from ansible_base.resource_registry.utils.sync_to_resource_server import get_current_user_resource_client

    try:
        client = get_current_user_resource_client()
        client.sync_assignments(assignments)
    except Exception:
        logger.exception(f'Failed to sync {len(assignments)} assignments to the resource server')
        raise


def maybe_reverse_sync_unassignment(role_definition, actor, content_object):
    if not reverse_sync_enabled_all_conditions(role_definition):
        return

    # Remote objects are announced by object_id and are not subject to the shared
    # model check; only local content objects can be opted out of the sync.
    if content_object is not None:
        from ansible_base.rbac.remote import RemoteObject

        if not isinstance(content_object, RemoteObject) and _should_skip_model_sync(type(content_object)):
            logger.info(
                'Skipping reverse sync unassignment of %s because %s is not a shared resource type',
                role_definition,
                type(content_object)._meta.label,
            )
            return

    from ansible_base.resource_registry.utils.sync_to_resource_server import get_current_user_resource_client

    try:
        client = get_current_user_resource_client()
        client.sync_unassignment(role_definition, actor, content_object)
    except Exception:
        logger.exception(f'Failed to sync unassignment of {role_definition.name} to the resource server')
        raise


def maybe_reverse_sync_unassignments(operations):
    """Reverse-sync removals using the objects captured before local deletion."""
    operations = [operation for operation in operations if reverse_sync_enabled_all_conditions(operation[0])]
    if not operations:
        return
    from ansible_base.resource_registry.utils.sync_to_resource_server import get_current_user_resource_client

    get_current_user_resource_client().sync_unassignments(operations)


def maybe_reverse_sync_object_deletion(content_object):
    """Trigger reverse-sync for object deletion to clean up orphaned role assignments.
    This is called when a resource with object-level role assignments is deleted.

    Args:
        content_object: The deleted resource instance to clean up assignments for
    """
    if not reverse_sync_enabled_all_conditions(content_object):
        logger.debug(f"Skipping reverse-sync object deletion for {content_object}")
        return

    logger.debug(f"Performing reverse-sync object deletion for {content_object}")

    try:
        from ansible_base.resource_registry.utils.sync_to_resource_server import get_current_user_resource_client

        client = get_current_user_resource_client()
        client.sync_object_deletion(content_object)
        logger.debug(f"Successfully synced object deletion for {content_object}")
    except Exception as e:
        # Log the error but don't let sync failures break local deletion
        logger.warning(f"Failed to sync object deletion for {content_object}: {e}")
        return


def maybe_reverse_sync_role_definition(instance, action="update"):
    """Manually trigger reverse-sync for a RoleDefinition if appropriate.

    This should be called after the instance is fully constructed with
    all many-to-many relationships saved.

    Args:
        instance: The RoleDefinition instance to sync
        action: The action type ("create" or "update")
    """
    if not reverse_sync_enabled_all_conditions(instance):
        logger.debug(f"Skipping reverse-sync for {instance} (action: {action})")
        return

    logger.debug(f"Performing reverse-sync for {instance} (action: {action})")

    # Use the same logic as the post_save signal handler
    from ansible_base.resource_registry.signals.handlers import sync_to_resource_server_post_save

    created = action == "create"
    sync_to_resource_server_post_save(sender=type(instance), instance=instance, created=created, update_fields=None)
