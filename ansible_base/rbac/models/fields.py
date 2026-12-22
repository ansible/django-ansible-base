from django.contrib.contenttypes.fields import GenericForeignKey as DjangoGenericForeignKey
from django.core import checks
from django.core.exceptions import FieldDoesNotExist, ObjectDoesNotExist
from django.db import models

from ..remote import GenericObject
from .content_type import DABContentType


class FederatedForeignKey(DjangoGenericForeignKey):
    """Resolve local rows, missing local references, and remote references.

    Missing local rows return GenericObject; remote types return RemoteObject.
    Only a target without a content type (a global assignment) returns None.
    """

    def __init__(
        self,
        ct_field="content_type",
        fk_field="object_id",
        for_concrete_model=True,
    ):
        super().__init__(ct_field=ct_field, fk_field=fk_field, for_concrete_model=for_concrete_model)

    def _check_content_type_field(self):
        try:
            field = self.model._meta.get_field(self.ct_field)
        except FieldDoesNotExist:
            return [
                checks.Error(
                    "The GenericForeignKey content type references the nonexistent field '%s.%s'." % (self.model._meta.object_name, self.ct_field),
                    obj=self,
                    id="contenttypes.E002",
                )
            ]
        else:
            if not isinstance(field, models.ForeignKey):
                return [
                    checks.Error(
                        "'%s.%s' is not a ForeignKey." % (self.model._meta.object_name, self.ct_field),
                        hint=("GenericForeignKeys must use a ForeignKey to 'federated_foreign_key.DABContentType' as the 'content_type' field."),
                        obj=self,
                        id="contenttypes.E003",
                    )
                ]
            elif field.remote_field.model != DABContentType:
                return [
                    checks.Error(
                        "'%s.%s' is not a ForeignKey to 'federated_foreign_key.DABContentType'." % (self.model._meta.object_name, self.ct_field),
                        hint=("GenericForeignKeys must use a ForeignKey to 'federated_foreign_key.DABContentType' as the 'content_type' field."),
                        obj=self,
                        id="contenttypes.E004",
                    )
                ]
            else:
                return []

    def get_content_type(self, obj=None, id=None, using=None, model=None):
        if obj is not None:
            if isinstance(obj, GenericObject):
                return obj.content_type
            return DABContentType.objects.db_manager(obj._state.db).get_for_model(
                obj.__class__,
            )
        elif id is not None:
            return DABContentType.objects.db_manager(using).get_for_id(id)
        elif model is not None:
            return DABContentType.objects.db_manager(using).get_for_model(model)
        else:
            raise RuntimeError("Impossible arguments to get_content_type")

    def __get__(self, instance, cls=None):
        if instance is None:
            return self

        ct_id, pk_val = self._get_field_values(instance)
        if ct_id is None:
            return None

        rel_obj = self.get_cached_value(instance, default=None)
        if self._is_cached_object_valid(rel_obj, ct_id, pk_val):
            if not isinstance(rel_obj, GenericObject) or not hasattr(instance, 'object_ansible_id'):
                return rel_obj
            value = instance.object_ansible_id
            if rel_obj.ansible_id == (str(value) if value is not None else None):
                return rel_obj

        rel_obj = self._fetch_related_object(ct_id, pk_val, instance)
        self.set_cached_value(instance, rel_obj)
        return rel_obj

    def _get_field_values(self, instance):
        """Extract content type ID and primary key values from instance."""
        f = instance._meta.get_field(self.ct_field)
        ct_id = getattr(instance, f.attname, None)
        pk_val = getattr(instance, self.fk_field)
        return ct_id, pk_val

    def _is_cached_object_valid(self, rel_obj, ct_id, pk_val):
        """Check if the cached object matches the current field values."""
        if rel_obj is None:
            return False

        ct_match = ct_id == self.get_content_type(obj=rel_obj).id
        pk_match = ct_match and rel_obj._meta.pk.to_python(rel_obj.pk) == rel_obj._meta.pk.to_python(pk_val)
        return pk_match

    def _fetch_related_object(self, ct_id, pk_val, instance):
        """Load the target row, falling back to a reference when it is unavailable."""
        ct = self.get_content_type(id=ct_id)
        if not ct.is_remote:
            # Prefetch already looked for this row when it cached None.
            if not (self.is_cached(instance) and self.get_cached_value(instance) is None):
                try:
                    return ct.get_object_for_this_type(pk=pk_val)
                except (ObjectDoesNotExist, LookupError):
                    pass
        parent_reference = getattr(instance, 'parent_reference', None)
        if not ct.is_remote and parent_reference is None and getattr(instance, 'object_role_id', None) is not None:
            parent_reference = instance.object_role.parent_reference
        reference_class = ct.model_class() if ct.is_remote else GenericObject
        return reference_class(
            content_type=ct,
            object_id=pk_val,
            parent_reference=parent_reference,
            ansible_id=getattr(instance, 'object_ansible_id', None),
        )
