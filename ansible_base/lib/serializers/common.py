import logging

from django.apps import apps
from django.contrib.auth.hashers import identify_hasher
from django.db.models.fields import NOT_PROVIDED
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.fields import empty
from rest_framework.serializers import ValidationError

from ansible_base.lib.abstract_models.common import get_url_for_object
from ansible_base.lib.serializers.mixins import EmailAdminOnlyMixin, UsernameAdminOnlyMixin
from ansible_base.lib.serializers.validation import ValidationSerializerMixin
from ansible_base.lib.utils import models
from ansible_base.lib.utils.encryption import ENCRYPTED_STRING

logger = logging.getLogger('ansible_base.lib.serializers.common')


class AbstractCommonModelSerializer(ValidationSerializerMixin, serializers.ModelSerializer):
    url = serializers.SerializerMethodField()
    related = serializers.SerializerMethodField('_get_related')
    summary_fields = serializers.SerializerMethodField('_get_summary_fields')

    class Meta:
        fields = ['id', 'url', 'related', 'summary_fields']

    def __init__(self, instance=None, data=empty, **kwargs):
        # pre-populate the form with the defaults from the model
        model = getattr(self.Meta, 'model', None)
        if model:
            extra_kwargs = getattr(self.Meta, 'extra_kwargs', {})
            for field in model._meta.concrete_fields:
                if field.name not in extra_kwargs:
                    extra_kwargs[field.name] = {}
                if not extra_kwargs[field.name].get('initial', None):
                    if field.default and field.default is not NOT_PROVIDED:
                        extra_kwargs[field.name]['initial'] = field.default
            setattr(self.Meta, 'extra_kwargs', extra_kwargs)
        super().__init__(instance, data, **kwargs)

    def get_url(self, obj) -> str:
        return get_url_for_object(obj)

    @property
    def is_list_view(self) -> bool:
        view = self.context.get('view')
        if view is None:
            raise ValueError("View not found in context")
        return view.action == 'list'

    # Type hints are used by OpenAPI
    def _get_related(self, obj) -> dict[str, str]:
        if obj is None:
            return {}
        related_fields = {}
        view = self.context.get('view')
        if view is not None and hasattr(view, 'extra_related_fields'):
            related_fields.update(view.extra_related_fields(obj))
        if not hasattr(obj, 'related_fields'):
            logger.warning(f"Object {obj.__class__} has no related_fields method")
        else:
            related_fields.update(obj.related_fields(self.context.get('request')))

        return related_fields

    def _get_summary_fields(self, obj) -> dict[str, dict]:
        if obj is None:
            return {}
        if not hasattr(obj, 'get_summary_fields'):
            logger.warning(f"Object {obj.__class__} has no get_summary_fields method")
            return {}
        return obj.get_summary_fields()

    def to_representation(self, obj):
        ret = super().to_representation(obj)

        for key in obj.encrypted_fields:
            if key in ret:
                ret[key] = ENCRYPTED_STRING

        return ret

    def update(self, instance, validated_data):
        # We don't want the $encrypted$ fields going back to the model
        for key in self.Meta.model.encrypted_fields:
            new_field = validated_data.get(key, None)
            if new_field and new_field == ENCRYPTED_STRING:
                validated_data.pop(key, None)

        return super().update(instance, validated_data)


class CommonModelSerializer(AbstractCommonModelSerializer):
    class Meta(AbstractCommonModelSerializer.Meta):
        fields = AbstractCommonModelSerializer.Meta.fields + ['created', 'created_by', 'modified', 'modified_by']


class NamedCommonModelSerializer(CommonModelSerializer):
    class Meta(CommonModelSerializer.Meta):
        fields = CommonModelSerializer.Meta.fields + ['name']


class ImmutableCommonModelSerializer(AbstractCommonModelSerializer):
    class Meta(AbstractCommonModelSerializer.Meta):
        fields = AbstractCommonModelSerializer.Meta.fields + ['created', 'created_by']


class CommonUserSerializer(EmailAdminOnlyMixin, UsernameAdminOnlyMixin, CommonModelSerializer):
    """
    Disallows editing of system user and enforces superuser requirement.
    Restricts email and username changes to admins via dedicated mixins.
    """

    def create(self, validated_data):
        # Peek rather than pop: subclasses (e.g. downstream User serializers) may
        # read validated_data['password'] themselves after calling super().create(),
        # so the dict they passed in must come back unmodified.
        password_submitted = 'password' in validated_data
        password = validated_data.get('password')
        instance = super().create({key: value for key, value in validated_data.items() if key != 'password'})
        if password_submitted:
            self._apply_password(instance, password)
        return instance

    def update(self, instance, validated_data):
        # Peek rather than pop (see create() above).
        password_submitted = 'password' in validated_data
        password = validated_data.get('password')
        instance = super().update(instance, {key: value for key, value in validated_data.items() if key != 'password'})
        if password_submitted:
            self._apply_password(instance, password)
        return instance

    @staticmethod
    def _apply_password(instance, password):
        # An omitted password key is handled by the caller (nothing to apply here).
        # A resubmission of the masked placeholder (e.g. a downstream consumer that
        # lists 'password' in encrypted_fields, like the AAP Gateway, shows this
        # instead of the real hash) means unchanged -- same convention
        # AbstractCommonModelSerializer.update() uses for every other masked field.
        if password == ENCRYPTED_STRING:
            return
        # A submitted-but-blank/whitespace password is an explicit request to disable
        # local login, distinct from omitting the field entirely. No-op if login is
        # already disabled, to avoid a wasted write on every repeat resubmission.
        if not password or not password.strip():
            if instance.has_usable_password():
                instance.set_unusable_password()
                instance.save(update_fields=['password'])
            return
        # If the submitted value matches the current hash, it's an unmodified
        # resubmission (e.g. a client fetching and PUTting back the full object)
        # rather than a real password change -- hashing it again would corrupt login.
        if password == instance.password:
            return
        # A value that matches a recognized encoded-hash format (per the configured
        # PASSWORD_HASHERS) but isn't the current hash is a stale or foreign hash --
        # e.g. a client resubmitting a representation cached from before the password
        # was last changed elsewhere -- not a real chosen password. Hashing it as
        # literal plaintext would silently replace the account's password with the
        # hash string itself. Reject it instead of storing it.
        try:
            identify_hasher(password)
        except ValueError:
            pass
        else:
            raise ValidationError(_('Password does not appear to be a valid plaintext password.'))
        instance.set_password(password)
        instance.save(update_fields=['password'])

    def validate(self, data):
        if models.get_system_user() is None:
            return data
        if hasattr(self, 'instance') and hasattr(self.instance, 'id') and self.instance.id == models.get_system_user().id:
            raise ValidationError(_('System users cannot be modified'))
        return data

    def validate_is_superuser(self, value):
        if value is True:
            if not self.context['request'].user.is_superuser:
                raise PermissionDenied
        return value

    def validate_password(self, value):
        # A blank/whitespace password (disable login), a resubmitted masked
        # placeholder, or a resubmission of the currently-stored hash (e.g. a
        # client PUTting back an unmodified representation while editing an
        # unrelated field, since 'password' isn't write_only) are all no-ops
        # handled by _apply_password() -- none of them grant an
        # externally-authenticated user a new working credential, so none
        # need the can_user_change_password() check below.
        if not value or not value.strip() or value == ENCRYPTED_STRING:
            return value
        # self.instance is None on create: a brand-new user has no AuthenticatorUser
        # rows yet, so can_user_change_password() would trivially return True anyway.
        if self.instance is not None and value != self.instance.password:
            # ansible_base.authentication is an optional DAB app (see the
            # installed-app guards in ansible_base/lib/utils/views/ansible_base.py
            # for the same pattern); a consumer that doesn't install it has no
            # external-identity concept to protect against, so fail open.
            # apps.is_installed() (not a literal INSTALLED_APPS string check) is used
            # here specifically because this guards a security control: a consumer
            # that lists the app via its full AppConfig path (a valid Django form
            # settings_logic.py's own checks don't need to worry about, since those
            # only skip an optimization on a false negative, not a security check)
            # would otherwise silently fail open and lose this protection.
            if apps.is_installed('ansible_base.authentication'):
                from ansible_base.authentication.utils.user import can_user_change_password

                if not can_user_change_password(self.instance):
                    raise PermissionDenied(_("Password changes are not allowed for users authenticated through an external identity provider."))
        return value
