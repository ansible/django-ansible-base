from crum import impersonate
from django.core.exceptions import ObjectDoesNotExist
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from ..api.fields import ActorAnsibleIdField
from ..models import DABContentType, DABPermission, RoleDefinition, RoleTeamAssignment, RoleUserAssignment
from ..policies import check_content_obj_permission
from ..remote import UNRESOLVED


class ObjectAnsibleIdField(serializers.Field):
    """
    Field for the cached assignment object_ansible_id.

    For writes, retain the UUID until the role determines its object type.
    """

    def to_representation(self, obj):
        """Return the persisted assignment Resource ID."""
        return str(obj.object_ansible_id) if obj.object_ansible_id else None

    def get_attribute(self, instance):
        """Override to return the full instance instead of a specific attribute"""
        return instance

    def to_internal_value(self, value):
        return serializers.UUIDField(allow_null=True).to_internal_value(value) if value else None


def resolve_assignment_object(role_definition, data):
    """Resolve local UUIDs by type; preserve a remote service's PK and UUID together."""
    ct = role_definition.content_type
    if ct is None:
        return None
    object_id = data.get('object_id')
    ansible_id = data.get('object_ansible_id')
    model = ct.model_class()
    if ct.is_remote:
        if object_id in (None, ''):
            raise serializers.ValidationError({'object_id': 'A remote object requires its source primary key, even when a UUID is supplied.'})
        try:
            return model(
                content_type=ct,
                object_id=object_id,
                parent_reference=data.get('parent_reference') or None,
                ansible_id=ansible_id if ansible_id is not None else UNRESOLVED,
            )
        except (ValueError, TypeError, DjangoValidationError) as exc:
            raise serializers.ValidationError({'object_id': 'Invalid primary key for this object type.'}) from exc

    if ansible_id is not None:
        from ansible_base.resource_registry.models import Resource

        # A sender's PK belongs to the sender. Only the UUID selects a local target.
        try:
            resource = Resource.objects.get(
                ansible_id=ansible_id,
                content_type__app_label=model._meta.concrete_model._meta.app_label,
                content_type__model=model._meta.concrete_model._meta.model_name,
            )
        except Resource.DoesNotExist:
            raise serializers.ValidationError({'object_ansible_id': 'Resource with this ansible_id and object type does not exist.'})
        object_id = resource.object_id
    try:
        return model.objects.get(pk=object_id)
    except (model.DoesNotExist, ValueError, TypeError, DjangoValidationError) as exc:
        raise serializers.ValidationError({'object_id': 'Object does not exist for this object type.'}) from exc


class DABContentTypeSerializer(serializers.ModelSerializer):
    parent_content_type = serializers.SlugRelatedField(read_only=True, slug_field='api_slug')

    class Meta:
        model = DABContentType
        fields = ['api_slug', 'service', 'app_label', 'model', 'parent_content_type', 'pk_field_type']


class DABPermissionSerializer(serializers.ModelSerializer):
    content_type = serializers.SlugRelatedField(read_only=True, slug_field='api_slug')

    class Meta:
        model = DABPermission
        fields = ['api_slug', 'codename', 'content_type', 'name']


# 'id' is included so consumers can implement cursor-based pagination
# (e.g. id__gt=<last_pk>&order_by=id) for efficient resume after
# crashes and skip-on-reinstall in migrate_service_data.
assignment_common_fields = (
    'id',
    'created',
    'created_by_ansible_id',
    'object_id',
    'object_ansible_id',
    'content_type',
    'role_definition',
    'parent_reference',
    'from_service',
)


class BaseAssignmentSerializer(serializers.ModelSerializer):
    content_type = serializers.SlugRelatedField(read_only=True, slug_field='api_slug')
    role_definition = serializers.SlugRelatedField(slug_field='name', queryset=RoleDefinition.objects.all())
    created_by_ansible_id = ActorAnsibleIdField(source='created_by', required=False, allow_null=True)
    object_ansible_id = ObjectAnsibleIdField(required=False, allow_null=True)
    object_id = serializers.CharField(allow_blank=True, required=False, allow_null=True)
    parent_reference = serializers.SerializerMethodField()
    from_service = serializers.CharField(write_only=True, required=False)

    def get_parent_reference(self, instance) -> str:
        """Read parent_reference from the prefetched object_role relation."""
        try:
            object_role = instance.object_role
        except ObjectDoesNotExist:
            object_role = None
        if object_role and object_role.parent_reference:
            return str(object_role.parent_reference)
        return ''

    def validate(self, attrs):
        """Resolve the role's target while retaining the source UUID and remote PK."""
        parent_reference = self._current_input_data.get('parent_reference', '')
        if parent_reference is None:
            parent_reference = ''
        if not isinstance(parent_reference, str):
            raise serializers.ValidationError({'parent_reference': 'Must be a string.'})
        attrs['parent_reference'] = parent_reference
        attrs['_content_object'] = None
        rd = attrs['role_definition']
        has_object_id = 'object_id' in attrs and attrs['object_id']
        has_object_ansible_id = 'object_ansible_id' in attrs and attrs['object_ansible_id']

        if rd.content_type_id:
            if not self.partial and not has_object_id and not has_object_ansible_id:
                raise serializers.ValidationError("You must provide either 'object_id' or 'object_ansible_id'.")
            obj = resolve_assignment_object(rd, attrs)
            attrs['object_id'] = str(obj.pk)
            attrs['_content_object'] = obj
        else:
            if has_object_id or has_object_ansible_id:
                raise serializers.ValidationError("Can not provide either 'object_id' or 'object_ansible_id' for system role")

        return super().validate(attrs)

    def to_internal_value(self, data):
        """Retain each nested item's input for per-item field validation."""
        # DRF's ListSerializer reuses its child serializer without setting
        # child.initial_data. Retain each item's input so nested batch
        # validation handles parent_reference the same way as single writes.
        self._current_input_data = data
        return super().to_internal_value(data)

    def find_existing_assignment(self, queryset):
        actor = self.validated_data[self.actor_field]
        role_definition = self.validated_data['role_definition']
        filter_kwargs = {self.actor_field: actor, 'role_definition': role_definition}
        if role_definition.content_type_id:
            filter_kwargs['object_id'] = self.validated_data['object_id']
        else:
            filter_kwargs['object_id'] = None
        return queryset.filter(**filter_kwargs).first()

    def create(self, validated_data):
        rd = validated_data['role_definition']
        actor = validated_data[self.actor_field]
        requesting_user = self.context['view'].request.user

        as_user = None
        if 'created_by' in validated_data:
            as_user = validated_data['created_by']

        # Unlike the public view, the action is attributed to the specified user in data
        with impersonate(as_user):

            obj = validated_data.get('_content_object')

            if rd.content_type:
                # Object role assignment
                if not obj:
                    raise serializers.ValidationError({'object_id': _('Object must be specified for this role assignment')})

                check_content_obj_permission(requesting_user, obj)

                with transaction.atomic():
                    assignment = rd.give_permission(actor, obj)
            else:
                with transaction.atomic():
                    assignment = rd.give_global_permission(actor)

            return assignment


class ServiceRoleUserAssignmentSerializer(BaseAssignmentSerializer):
    user_ansible_id = ActorAnsibleIdField(source='user', required=True)
    actor_field = 'user'

    class Meta:
        model = RoleUserAssignment
        fields = assignment_common_fields + ('user_ansible_id',)
        validators = []  # DRF can't auto-generate validators for partial UniqueConstraints with aliased fields


class ServiceRoleTeamAssignmentSerializer(BaseAssignmentSerializer):
    team_ansible_id = ActorAnsibleIdField(source='team', required=True)
    actor_field = 'team'

    class Meta:
        model = RoleTeamAssignment
        fields = assignment_common_fields + ('team_ansible_id',)
        validators = []  # DRF can't auto-generate validators for partial UniqueConstraints with aliased fields


class ServiceRoleUserAssignmentRequestSerializer(serializers.Serializer):
    """OpenAPI request contract for service-index user assignment actions."""

    role_definition = serializers.CharField()
    user_ansible_id = serializers.UUIDField()
    created_by_ansible_id = serializers.UUIDField(required=False, allow_null=True)
    object_id = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    object_ansible_id = serializers.UUIDField(required=False, allow_null=True)
    parent_reference = serializers.CharField(required=False, allow_blank=True, allow_null=True)


class ServiceRoleTeamAssignmentRequestSerializer(serializers.Serializer):
    """OpenAPI request contract for service-index team assignment actions."""

    role_definition = serializers.CharField()
    team_ansible_id = serializers.UUIDField()
    created_by_ansible_id = serializers.UUIDField(required=False, allow_null=True)
    object_id = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    object_ansible_id = serializers.UUIDField(required=False, allow_null=True)
    parent_reference = serializers.CharField(required=False, allow_blank=True, allow_null=True)


class ServiceRoleUserAssignmentBatchItemSerializer(ServiceRoleUserAssignmentSerializer):
    """Serialize a user assignment without batch-level metadata."""

    created_by_ansible_id = None
    from_service = None
    parent_reference = serializers.CharField(required=False, allow_blank=True, allow_null=True)

    class Meta(ServiceRoleUserAssignmentSerializer.Meta):
        fields = tuple(field for field in ServiceRoleUserAssignmentSerializer.Meta.fields if field not in ('created_by_ansible_id', 'from_service'))


class ServiceRoleTeamAssignmentBatchItemSerializer(ServiceRoleTeamAssignmentSerializer):
    """Serialize a team assignment without batch-level metadata."""

    created_by_ansible_id = None
    from_service = None
    parent_reference = serializers.CharField(required=False, allow_blank=True, allow_null=True)

    class Meta(ServiceRoleTeamAssignmentSerializer.Meta):
        fields = tuple(field for field in ServiceRoleTeamAssignmentSerializer.Meta.fields if field not in ('created_by_ansible_id', 'from_service'))


class BaseAssignmentBatchSerializer(serializers.Serializer):
    """Validate shared metadata and the actor-specific assignment items in a batch."""

    from_service = serializers.UUIDField()
    created_by_ansible_id = ActorAnsibleIdField(source='created_by', required=False, allow_null=True)
    assignment_serializer_class = None

    def get_fields(self):
        """Use the configured actor-specific serializer for each assignment item."""
        fields = super().get_fields()
        fields['assignments'] = self.assignment_serializer_class(many=True, allow_empty=False)
        return fields

    def validate(self, attrs):
        """Reject wrapper-only metadata repeated inside assignment items."""
        item_errors = {}
        for index, assignment in enumerate(self.initial_data.get('assignments', [])):
            if not isinstance(assignment, dict):
                continue
            for field in ('from_service', 'created_by_ansible_id'):
                if field in assignment:
                    item_errors.setdefault(index, {})[field] = 'Provide this value once on the batch request.'
        if item_errors:
            raise serializers.ValidationError({'assignments': item_errors})
        return attrs


class ServiceRoleUserAssignmentBatchSerializer(BaseAssignmentBatchSerializer):
    """Validate bulk requests containing user role assignments."""

    assignment_serializer_class = ServiceRoleUserAssignmentBatchItemSerializer


class ServiceRoleTeamAssignmentBatchSerializer(BaseAssignmentBatchSerializer):
    """Validate bulk requests containing team role assignments."""

    assignment_serializer_class = ServiceRoleTeamAssignmentBatchItemSerializer


class BulkRoleAssignmentResponseSerializer(serializers.Serializer):
    """Document the created and already-existing assignment counts."""

    created = serializers.IntegerField()
    existing = serializers.IntegerField()


class BulkRoleUnassignmentResponseSerializer(serializers.Serializer):
    """Document the deleted and missing assignment counts."""

    deleted = serializers.IntegerField()
    missing = serializers.IntegerField()


class ServiceObjectDeleteRequestSerializer(serializers.Serializer):
    """A source PK is meaningful only within an explicit service and model."""

    resource_service = serializers.CharField(help_text='Service namespace of the object, as recorded on its DAB content type.')
    resource_type = serializers.CharField(help_text='Object model as app_label.model.')
    resource_pk = serializers.CharField(help_text='Primary key in the specified service and model.')
    object_ansible_id = serializers.UUIDField(
        required=False, allow_null=True, help_text='Required for registered or remote targets; takes precedence over resource_pk.'
    )
