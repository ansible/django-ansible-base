import enum
import inspect
import uuid
from typing import Type, Union

from django.apps import apps
from django.conf import settings
from django.db import models
from django.utils.functional import cached_property
from django.utils.module_loading import import_string


class _Unresolved(enum.Enum):
    """Sentinel type: an ansible_id that has not been determined yet.

    This is deliberately distinct from ``None``. ``None`` is a positive statement -- "this object
    has no ansible_id" (its type is not a synchronized resource type). ``UNRESOLVED`` means "nobody
    has said yet," which lets resolution be deferred and then answered from the type: resolve it for
    a synchronized type, or settle on ``None`` for a type that never has one. Keeping the two apart
    is what stops a stored NULL from being ambiguous (see GenericObject.object_ansible_id_expected).

    An ``enum`` member is used so static typing narrows ``x is UNRESOLVED`` / ``x is not UNRESOLVED``.
    """

    token = 0

    def __repr__(self) -> str:
        return 'UNRESOLVED'

    def __bool__(self) -> bool:
        return False


UNRESOLVED = _Unresolved.token

# A resolved ansible_id (a UUID string), a positive "no ansible_id" (None), or the not-yet-known
# sentinel. Used wherever an ansible_id is carried before it has been resolved to a concrete value.
ObjectAnsibleId = Union[str, None, _Unresolved]


def object_ansible_id_expected_for_content_type(content_type) -> bool:
    """Whether an assignment on this content type is expected to carry an object_ansible_id.

    This is a property of the TYPE, derived from the resource registry -- never from any individual
    object, and never by asking "does this object happen to have a Resource row." A NULL
    object_ansible_id is then interpretable from the type alone:

        expected=True  + NULL -> not resolved yet (a local synchronized resource; backfill fills it)
        expected=False + NULL -> no local Resource resolution is expected

    Remote types (no local model, foreign service) are not synchronized into this service, so they
    are never expected to resolve locally. Local models are expected only when registered as a
    resource -- registration is what gives them a Resource and thus an ansible_id.
    False does not authorize primary-key fallback: remote types may have UUIDs
    that only their owning service can supply.
    """
    if content_type is None or content_type.is_remote:
        return False
    registry = get_resource_registry()
    if registry is None:
        return False
    try:
        model = content_type.model_class()
    except LookupError:
        return False
    try:
        registry.get_config_for_model(model=model)
    except KeyError:
        return False
    return True


def object_id_fallback_allowed_for_content_type(content_type) -> bool:
    """Only known local, unregistered types can use PKs for synchronization.

    Remote registration is unknown here, so absence from the local registry
    cannot authorize using a remote primary key as an identifier.
    """
    if content_type is None or content_type.is_remote:
        return False
    # Do not classify a missing local model as an unregistered type.
    try:
        if content_type.model_class() is None:
            return False
    except LookupError:
        return False
    return not object_ansible_id_expected_for_content_type(content_type)


def resolve_object_identifier(content_type, object_id, object_ansible_id=None) -> str | None:
    """Choose a synchronization identifier without guessing from available data.

    Registered local types and remote types require a resource UUID. Only
    known local, unregistered types may use a validated primary key.
    Remote UUIDs supplied by the owning service are preserved.
    """
    if content_type is None:
        return None
    if object_ansible_id not in (None, ''):
        return str(object_ansible_id)
    if not object_id_fallback_allowed_for_content_type(content_type):
        raise ValueError(f"{content_type.model} {object_id} is missing its required object_ansible_id")
    if object_id in (None, ''):
        raise ValueError(f"{content_type.model} requires an object identifier")
    content_type.model_class()._meta.pk.to_python(object_id)
    return str(object_id)


"""
This module has utilities related to processing of remote objects.
Those are, objects that exist on other systems,
but permissions for objects in that system are tracked here.
In this case, the objects do not exist locally,
and the users and teams are assumed to be synchronized.

Even if this feature is not being used, this code will still be used.
Because for consistency, in every case the project name will need to be set.
This module will be the source of truth for things like the projet name.
"""


class StandInPK:
    UUID_FIELD_TYPES = {'uuid', 'uniqueidentifier', 'char(32)'}
    # Logical primary-key type strings (as stored in DABContentType.pk_field_type)
    # that StandInPK represents with an integer field, covering the PostgreSQL,
    # SQLite and SQL Server spellings of integer primary keys.
    INTEGER_FIELD_TYPES = {'int', 'integer', 'integer unsigned', 'bigint', 'smallint'}

    def __init__(self, ct: models.Model):
        self.pk_field_type = ct.pk_field_type

    def _is_uuid_type(self) -> bool:
        return str(self.pk_field_type).strip().lower() in self.UUID_FIELD_TYPES

    def get_prep_value(self, value: Union[str, int, uuid.UUID]) -> Union[str, int]:
        if self._is_uuid_type():
            if isinstance(value, uuid.UUID):
                return str(value)
            return str(uuid.UUID(value))
        return int(value)

    def to_python(self, value: Union[str, int, uuid.UUID]) -> Union[int, uuid.UUID]:
        if self._is_uuid_type():
            if isinstance(value, uuid.UUID):
                return value
            return uuid.UUID(value)
        return int(value)

    def django_field(self):
        "This gives a mock Django field like what it mimics"
        if self._is_uuid_type():
            return models.UUIDField()
        return models.IntegerField()

    def db_type(self, connection):
        """Return the database-specific type for this primary key field.

        This method is used by get_evaluation_model() to determine which
        RoleEvaluation model to use (RoleEvaluation for integer PKs,
        RoleEvaluationUUID for UUID PKs).
        """
        return self.django_field().db_type(connection)


class StandinMeta:
    def __init__(self, ct: models.Model, abstract=False):
        self.service = ct.service
        self.model_name = ct.model
        self.app_label = ct.app_label
        self.abstract = abstract

        # Provide Django-like labels for error messaging and display
        # e.g., "inventory" -> "inventory" (or title-cased if preferred)
        human_label = self.model_name.replace('_', ' ')
        self.verbose_name = human_label
        self.verbose_name_plural = f"{human_label}s"

        self.pk = StandInPK(ct)


class GenericObject:
    """A reference to one object by its content type id and primary key, without loading the object.

    object_id must be the model's own primary key type (int or UUID), as given by instance.pk,
    because callers compare it with evaluation rows and pick the evaluation table by its type.

    In RBAC recompute this names the look-ahead object: the object whose creation started
    the recompute, which narrows the work to evaluations on that one object.
    """

    def __init__(self, content_type_id: int, object_id: int | uuid.UUID | str):
        self.content_type_id = content_type_id
        self.object_id = object_id

    @property
    def pk(self):
        return self.object_id

    def __repr__(self):
        return f"<{type(self).__name__} ct={self.content_type_id} id={self.object_id}>"

    def __eq__(self, value):
        if isinstance(value, GenericObject):
            return bool(self.content_type_id == value.content_type_id and self.pk == value.pk)
        return super().__eq__(value)

    def __hash__(self):
        return hash((self.content_type_id, self.pk))

    @cached_property
    def object_ansible_id_expected(self) -> bool:
        """Whether an assignment on this object's type is expected to carry an object_ansible_id.

        This lives on GenericObject (not RemoteObject) because it applies equally to a local object
        reference and a remote one. It caches the local Resource resolution expectation without
        querying individual resources. A False result does not authorize primary-key fallback;
        that is a separate policy, especially for remote types.
        """
        content_type = getattr(self, 'content_type', None)
        if content_type is None:
            ct_model = apps.get_model('dab_rbac', 'DABContentType')
            try:
                content_type = ct_model.objects.get(id=self.content_type_id)
            except ct_model.DoesNotExist:
                return False
        return object_ansible_id_expected_for_content_type(content_type)


class RemoteObject(GenericObject):
    """Placeholder for objects that live in another project."""

    def __init__(self, content_type: models.Model, object_id: Union[int, str], parent_reference=None, ansible_id: ObjectAnsibleId = UNRESOLVED):
        super().__init__(content_type.id, object_id)
        self.content_type = content_type
        # Since object is remote, we do not have its properties here, so a pointer to the parent can be specified here
        self.parent_reference = parent_reference
        # The resource UUID (ansible_id) of this remote object. A remote object does not exist in the
        # local Resource registry, so DAB cannot look its ansible_id up -- the caller, which received
        # the object from the owning service, is the only source of truth for it. Three states:
        #   a UUID    -- the known value, stored verbatim on the assignment's object_ansible_id
        #   None      -- a positive assertion that this object has no ansible_id
        #   UNRESOLVED -- the default: not supplied; the type decides (see object_ansible_id_expected)
        self.ansible_id = str(ansible_id) if ansible_id not in (None, UNRESOLVED) else ansible_id
        if not hasattr(self, '_meta'):
            # If object is created without a type-specific subclass, do the best we can
            self._meta = StandinMeta(content_type, abstract=True)
        else:
            if content_type.model != self._meta.model_name:
                raise RuntimeError(f'RemoteObject created with type {content_type} but with type for {self._meta.model_name}')

        # Raise an early error if the primary key is obviously not valid for the model type
        try:
            self._meta.pk.to_python(object_id)
        except (ValueError, TypeError, AttributeError) as e:
            raise ValueError(f"Invalid primary key value {object_id} for type {content_type.pk_field_type}, error: {e}")

    def __repr__(self):
        return f"<RemoteObject {self.content_type} id={self.object_id}>"

    @classmethod
    def get_ct_from_type(cls):
        if not hasattr(cls, '_meta'):
            raise ValueError('Generalized RemoteObject can not obtain content_type from its class')
        ct_model = apps.get_model('dab_rbac', 'DABContentType')
        return ct_model.objects.get_by_natural_key(cls._meta.service, cls._meta.app_label, cls._meta.model_name)

    @classmethod
    def access_ids_qs(cls, actor, codename: str = 'view', content_types=None, cast_field=None):
        """Returns a values_list type queryset of ids

        Remote objects do not exist locally, so we can not get a queryset of them,
        but we can still do this, giving a queryset of ids.
        You could use the materialized list to filter API endpoints on the remote server?
        """
        from .evaluations import remote_obj_id_qs

        return remote_obj_id_qs(actor, remote_cls=cls, codename=codename, content_types=content_types, cast_field=cast_field)

    @property
    def pk(self):
        """Alias to :attr:`object_id` for compatibility with Django. Also, handles type."""
        return self._meta.pk.to_python(self.object_id)

    def summary_fields(self):
        """This gives a placeholder, planned to introduce a summary_fields shared endpoint.

        This placeholder should be cleary identifable by a client or by the RBAC resource server.
        Then, the idea, is that it can make a request to the remote server to get the summary data.
        """
        pk_val = self.pk
        if not isinstance(pk_val, int):
            pk_val = str(pk_val)
        return {'<remote_object_placeholder>': True, 'model_name': self._meta.model_name, 'service': self._meta.service, 'pk': pk_val}


def get_remote_base_class() -> Type[RemoteObject]:
    """Return the class which represents remote objects.

    This is for further ORM-level customization of remote object handling.
    More specifically, if you use the DAB RBAC objects, but create your own view.
    This would add properties to the assignment.content_object in the case of remote objects.
    """
    remote_cls = getattr(settings, 'RBAC_REMOTE_OBJECT_CLASS', None)
    if remote_cls:
        return import_string(remote_cls)
    return RemoteObject


def get_resource_registry():
    """Resource registry is another DAB app, and this returns its registry."""
    if 'ansible_base.resource_registry' not in settings.INSTALLED_APPS:
        return None

    # Extremely risky situation around circular imports
    from ansible_base.resource_registry.registry import get_registry

    return get_registry()


def get_local_resource_prefix() -> str:
    """The API project designator for unshared objects local to this service.

    Unless otherwise defined by the resource registry config,
    this is the project field & API prefix that all Django models should set.
    """
    if registry := get_resource_registry():
        return registry.api_config.service_type
    return 'local'


def get_local_resource_services() -> tuple[str, str]:
    """Return service names whose objects exist in this Django process."""
    return ('shared', get_local_resource_prefix())


def get_resource_prefix(model: Union[Type[models.Model], models.Model, Type[RemoteObject], RemoteObject]) -> str:
    """The API project designator for given cls, according to the resource registry

    This is used for related slug references, like "awx.inventory" to reference
    The inventory model under the service known as awx.
    """
    if isinstance(model, RemoteObject) or (inspect.isclass(model) and issubclass(model, RemoteObject)):
        # If it is a remote object, it was only ever created from this to begin with
        return model._meta.service

    if registry := get_resource_registry():
        # duplicates logic in ansible_base/resource_registry/apps.py
        try:
            resource_config = registry.get_config_for_model(model)
            if resource_config.managed_serializer:
                return "shared"  # shared model
        except KeyError:
            pass  # unregistered model

        # Fallback for unregistered and non-shared models
        return registry.api_config.service_type
    else:
        return 'local'


_REMOTE_STANDIN_CACHE: dict[tuple[str, str], Type[models.Model]] = {}


def get_remote_standin_class(content_type: models.Model) -> Type:
    """Return a class for a remote model, given its content type."""
    key = (content_type.service, content_type.model)
    standin = _REMOTE_STANDIN_CACHE.get(key)
    if standin is None:
        base = get_remote_base_class()
        name = f"Remote[{content_type.service}:{content_type.app_label}.{content_type.model}]"

        standin = type(
            name,
            (base,),
            {"_meta": StandinMeta(content_type)},
        )
        _REMOTE_STANDIN_CACHE[key] = standin
    return standin
