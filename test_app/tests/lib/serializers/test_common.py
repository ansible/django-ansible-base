from unittest import mock

import pytest
from crum import impersonate
from django.test import RequestFactory, override_settings
from rest_framework.exceptions import PermissionDenied
from rest_framework.serializers import ValidationError

from ansible_base.authentication.models import AuthenticatorMap
from ansible_base.lib.serializers.common import CommonModelSerializer, CommonUserSerializer
from ansible_base.lib.utils import models
from ansible_base.lib.utils.encryption import ENCRYPTED_STRING
from test_app.models import EncryptionModel, ImmutableLogEntry, ResourceMigrationTestModel, Team
from test_app.serializers import EncryptionModelSerializer, ImmutableLogEntrySerializer, ResourceMigrationTestModelSerializer, TeamSerializer, UserSerializer


@pytest.mark.django_db
def test_representation_of_encrypted_fields():
    model = EncryptionModel.objects.create()
    serializer = EncryptionModelSerializer()
    response = serializer.to_representation(model)
    assert response['testing1'] == ENCRYPTED_STRING
    assert response['testing2'] == ENCRYPTED_STRING


@pytest.mark.django_db
def test_update_of_encrypted_fields():
    model = EncryptionModel.objects.create()
    updated_data = {'testing1': 'c', 'testing2': ENCRYPTED_STRING}
    serializer = EncryptionModelSerializer()
    serializer.update(model, updated_data)
    updated_model = EncryptionModel.objects.first()
    assert updated_model.testing1 == 'c'
    assert updated_model.testing2 == EncryptionModel.testing2.field.default


def test_related_of_none():
    serializer = CommonModelSerializer()
    assert serializer._get_related(None) == {}


@pytest.mark.django_db
def test_related_of_model_with_related(ldap_authenticator):
    model = AuthenticatorMap.objects.create(
        authenticator=ldap_authenticator,
        map_type='always',
    )
    serializer = CommonModelSerializer()
    related = serializer._get_related(model)
    assert 'authenticator' in related and related['authenticator'] == f'/api/v1/authenticators/{ldap_authenticator.id}/'


@pytest.mark.django_db
def test_related_of_model_with_no_related(ldap_authenticator):
    model = EncryptionModel()
    serializer = CommonModelSerializer()
    assert serializer._get_related(model) == {}


@pytest.mark.django_db
def test_no_reverse_url_name():
    model = ResourceMigrationTestModel.objects.create()
    serializer = ResourceMigrationTestModelSerializer()
    assert serializer.get_url(model) == ''


@pytest.mark.django_db
def test_no_modify_system_user():
    sysuser = models.get_system_user()
    update = {}
    update["email"] = "noworky@gmail.com"
    serializer = CommonUserSerializer(sysuser)
    with pytest.raises(ValidationError):
        serializer.validate(update)

    # Verify lack of system user does not break validation
    with override_settings(SYSTEM_USERNAME=None):
        serializer.validate(update)


@pytest.mark.django_db
def test_encrypted_model_reverse_url_name():
    model = EncryptionModel.objects.create()
    serializer = EncryptionModelSerializer()
    assert serializer.get_url(model) == f'/api/v1/encrypted_models/{model.pk}/'


def test_summary_of_none():
    serializer = CommonModelSerializer()
    assert serializer._get_summary_fields(None) == {}


@pytest.mark.django_db
def test_summary_of_model_with_no_summary(ldap_authenticator):
    model = EncryptionModel()
    serializer = CommonModelSerializer()
    assert serializer._get_summary_fields(model) == {}


@pytest.mark.django_db
def test_summary_of_model_with_summary(ldap_authenticator):
    model = AuthenticatorMap.objects.create(
        authenticator=ldap_authenticator,
        map_type='always',
    )
    serializer = CommonModelSerializer()
    summary = serializer._get_summary_fields(model)
    assert 'authenticator' in summary and summary['authenticator'] == {'id': ldap_authenticator.id, 'name': ldap_authenticator.name}


@pytest.mark.django_db
def test_summary_of_model_with_created_user(user, ldap_authenticator):
    with impersonate(user):
        model = AuthenticatorMap.objects.create(
            authenticator=ldap_authenticator,
            map_type='always',
        )
    assert model.created_by == user
    serializer = CommonModelSerializer()

    summary_fields = serializer._get_summary_fields(model)
    expected_summary = {'username': user.username, 'first_name': user.first_name, 'last_name': user.last_name, 'id': user.id}
    assert summary_fields['created_by'] == expected_summary
    assert summary_fields['modified_by'] == expected_summary

    assert serializer._get_related(model) == {
        'authenticator': f'/api/v1/authenticators/{ldap_authenticator.pk}/',
        'created_by': f'/api/v1/users/{user.pk}/',
        'modified_by': f'/api/v1/users/{user.pk}/',
    }


@pytest.mark.django_db
def test_summary_of_model_with_custom_reverse(user, organization):
    team = Team.objects.create(
        name='foo-team', encryptioner=EncryptionModel.objects.create(name='iamencrypted', testing1='foo', testing2='bar'), organization=organization
    )
    serializer = TeamSerializer()

    assert serializer._get_summary_fields(team)['encryptioner'] == {'id': team.encryptioner_id, 'name': 'iamencrypted'}

    assert serializer._get_related(team)['encryptioner'] == f'/api/v1/encrypted_models/{team.encryptioner_id}/'


@pytest.mark.django_db
def test_common_serializer_schema(openapi_schema):
    rd_schema = openapi_schema['components']['schemas']['RoleDefinitionDetail']
    for field_name in ('related', 'summary_fields'):
        assert rd_schema['properties'][field_name]['type'] == 'object'
        assert rd_schema['properties'][field_name]['readOnly'] is True

    for field_name in ('url', 'created'):
        assert rd_schema['properties'][field_name]['type'] == 'string'
        assert rd_schema['properties'][field_name]['readOnly'] is True
    assert rd_schema['properties']['created']['format'] == 'date-time'

    assert rd_schema['properties']['id']['type'] == 'integer'
    assert rd_schema['properties']['id']['readOnly'] is True


def test_common_model_serializer_has_common_model_fields(user):
    """
    Ensure that CommonModelSerializer has fields that CommonModel provides.
    We use the user fixture to test, since it is a CommonModel.
    UserSerializer extends CommonModelSerializer.
    """
    serializer = UserSerializer()
    serialized = serializer.to_representation(user)
    for field in ('id', 'url', 'related', 'summary_fields', 'created', 'created_by', 'modified', 'modified_by'):
        assert field in serialized, f'{field} not found in serialized data'


def test_immutable_common_model_serializer_has_immutable_common_model_fields():
    """
    Ensure that ImmutableCommonModelSerializer has fields that ImmutableCommonModel provides.
    In particular, it should have no modified_by/modified fields, but should still have created_by/created fields.
    """
    log_entry = ImmutableLogEntry(message='test')
    serializer = ImmutableLogEntrySerializer()
    serialized = serializer.to_representation(log_entry)
    for field in ('id', 'url', 'related', 'summary_fields', 'created', 'created_by'):
        assert field in serialized, f'{field} not found in serialized data'

    for field in ('modified', 'modified_by'):
        assert field not in serialized, f'{field} found in serialized data, but should not be present'


def test_named_common_model_serializer_has_named_common_model_fields():
    """
    Ensure that NamedCommonModelSerializer has fields that NamedCommonModel provides.
    It should have all the CommonModel fields and a 'name' field.
    """
    instance = EncryptionModel(name='test')
    serializer = EncryptionModelSerializer()
    serialized = serializer.to_representation(instance)
    for field in ('id', 'url', 'related', 'summary_fields', 'created', 'created_by', 'modified', 'modified_by', 'name'):
        assert field in serialized, f'{field} not found in serialized data'


def _make_request():
    request = RequestFactory().patch('/api/v1/users/')
    request.query_params = request.GET
    return request


@pytest.mark.django_db
def test_user_serializer_hashes_password_on_create():
    serializer = UserSerializer(data={'username': 'newbie', 'password': 'NewSecurePass1!'}, context={'request': _make_request()})
    assert serializer.is_valid(raise_exception=True)
    instance = serializer.save()
    assert instance.password != 'NewSecurePass1!'
    assert instance.check_password('NewSecurePass1!')


@pytest.mark.django_db
def test_user_serializer_hashes_password_on_update(user):
    original_hash = user.password
    serializer = UserSerializer(user, data={'password': 'NewSecurePass1!'}, partial=True, context={'request': _make_request()})
    assert serializer.is_valid(raise_exception=True)
    instance = serializer.save()
    assert instance.password != 'NewSecurePass1!'
    assert instance.password != original_hash
    assert instance.check_password('NewSecurePass1!')


@pytest.mark.django_db
def test_user_serializer_blocks_password_change_for_externally_authenticated_user(user):
    """A user whose account has no 'local' authenticator link at all (pure
    SSO/LDAP identity) must not be able to mint a working local password for
    themselves -- that would create a persistent login path the external
    identity provider has no visibility into or ability to revoke.

    validate_password raises PermissionDenied (matching validate_is_superuser's
    existing convention in this class), so it surfaces during is_valid() itself,
    not save() -- same place DRF surfaces any field-level validate_<field> error."""
    original_hash = user.password

    with mock.patch('ansible_base.authentication.utils.user.can_user_change_password', return_value=False):
        serializer = UserSerializer(user, data={'password': 'NewSecurePass1!'}, partial=True, context={'request': _make_request()})
        with pytest.raises(PermissionDenied):
            serializer.is_valid(raise_exception=True)

    user.refresh_from_db()
    assert user.password == original_hash


@pytest.mark.django_db
def test_user_serializer_allows_unchanged_password_resubmission_for_externally_authenticated_user(user):
    """A client that fetches an externally-authenticated user's representation
    and PATCHes it back unmodified -- e.g. while editing an unrelated field,
    since 'password' isn't write_only and so round-trips through GET/PATCH --
    must not be blocked just because the account can't set a *new* password.
    Nothing is actually changing, so can_user_change_password() must not even
    be consulted (mirrors test_user_serializer_resubmitting_representation_does_not_rehash_password,
    but for an account that would otherwise be denied a real password change)."""
    original_hash = user.password
    serializer = UserSerializer(user)
    serialized = serializer.to_representation(user)

    with mock.patch('ansible_base.authentication.utils.user.can_user_change_password', return_value=False) as mocked:
        update_serializer = UserSerializer(user, data=serialized, partial=True, context={'request': _make_request()})
        assert update_serializer.is_valid(raise_exception=True)
        instance = update_serializer.save()
        mocked.assert_not_called()

    assert instance.password == original_hash


@pytest.mark.django_db
def test_user_serializer_allows_password_change_when_authentication_app_not_installed(user):
    """ansible_base.authentication is an optional DAB app (see the
    installed-app guards in ansible_base/lib/utils/views/ansible_base.py for
    the same pattern) -- a consumer that doesn't install it has no
    external-identity concept to protect against, so validate_password must
    not import from it or block on its absence.

    apps.is_installed() (not a literal INSTALLED_APPS string match) is what
    validate_password calls, specifically so a consumer listing the app via
    its full AppConfig dotted path (a valid Django form) is still detected --
    a literal string check would miss that form and silently fail open on a
    security control. The Django app registry is built once at startup and
    doesn't react to mutating settings.INSTALLED_APPS at runtime, so
    apps.is_installed() itself is mocked directly here to simulate either
    "not installed" case.
    """
    with mock.patch('django.apps.apps.is_installed', return_value=False):
        serializer = UserSerializer(user, data={'password': 'NewSecurePass1!'}, partial=True, context={'request': _make_request()})
        assert serializer.is_valid(raise_exception=True)
        instance = serializer.save()

    assert instance.check_password('NewSecurePass1!')


def test_validate_password_disable_short_circuits_before_external_auth_check():
    """A blank/whitespace password (disable login) must not even query
    can_user_change_password() -- _apply_password's own no-op branch already
    covers the full disable behavior regardless of authentication type (see
    test_user_serializer_blank_password_update_disables_login), so this is a
    pure no-op for every account type."""
    serializer = UserSerializer()
    with mock.patch('ansible_base.authentication.utils.user.can_user_change_password', return_value=False) as mocked:
        assert serializer.validate_password('') == ''
        assert serializer.validate_password('   ') == '   '
        mocked.assert_not_called()


def test_validate_password_masked_placeholder_short_circuits_before_external_auth_check():
    """Resubmitting the masked placeholder must not even query
    can_user_change_password() -- it's never an attempted real password
    change, regardless of authentication type."""
    serializer = UserSerializer()
    with mock.patch('ansible_base.authentication.utils.user.can_user_change_password', return_value=False) as mocked:
        assert serializer.validate_password(ENCRYPTED_STRING) == ENCRYPTED_STRING
        mocked.assert_not_called()


@pytest.mark.django_db
def test_user_serializer_hashes_password_on_update_for_externally_authenticated_user_allowed_local(user):
    """The legitimate hybrid case: an account that has a 'local' authenticator
    link in addition to (or instead of) any external ones is still allowed to
    set a real password -- can_user_change_password() returning True must not
    be second-guessed by validate_password."""
    with mock.patch('ansible_base.authentication.utils.user.can_user_change_password', return_value=True):
        serializer = UserSerializer(user, data={'password': 'NewSecurePass1!'}, partial=True, context={'request': _make_request()})
        assert serializer.is_valid(raise_exception=True)
        instance = serializer.save()

    assert instance.check_password('NewSecurePass1!')


@pytest.mark.django_db
def test_user_serializer_hashes_password_on_create_for_new_user_with_no_authenticator_links():
    """A brand-new user has no AuthenticatorUser rows yet, so
    can_user_change_password() trivially allows setting an initial password
    regardless of what authenticators exist in the system."""
    serializer = UserSerializer(data={'username': 'brandnewbie', 'password': 'NewSecurePass1!'}, context={'request': _make_request()})
    assert serializer.is_valid(raise_exception=True)
    instance = serializer.save()
    assert instance.check_password('NewSecurePass1!')


@pytest.mark.django_db
def test_user_serializer_omitted_password_update_is_a_no_op(user):
    """Omitting 'password' entirely from the payload must leave it untouched."""
    original_hash = user.password
    serializer = UserSerializer()
    instance = serializer.update(user, {'first_name': 'Updated'})
    assert instance.password == original_hash


@pytest.mark.django_db
@pytest.mark.parametrize('blank_password', ['', ' ', '\t'])
def test_user_serializer_blank_password_update_disables_login(user, blank_password):
    """Exercises CommonUserSerializer.update() directly (bypassing field-level
    validation) since UserSerializer's own password field does not allow_blank
    -- downstream consumers that configure allow_blank=True still rely on this.
    A *submitted* blank/whitespace password is a distinct, explicit request to
    disable local login (matching downstream consumers like the AAP Gateway),
    not the same as omitting the field."""
    assert user.has_usable_password()
    serializer = UserSerializer()
    instance = serializer.update(user, {'password': blank_password})
    assert instance.has_usable_password() is False


@pytest.mark.django_db
def test_user_serializer_blank_password_update_is_a_no_op_write_when_already_disabled(user):
    """Resubmitting a blank/disabled password on an account that already has no
    usable password must not perform a redundant set_unusable_password()+save()
    on every repeat resubmission."""
    user.set_unusable_password()
    user.save(update_fields=['password'])
    disabled_hash = user.password

    serializer = UserSerializer()
    instance = serializer.update(user, {'password': ''})

    assert instance.has_usable_password() is False
    # The underlying unusable-password marker must be untouched (set_unusable_password()
    # generates a new random marker each call, so an unchanged value proves no write happened).
    assert instance.password == disabled_hash


@pytest.mark.django_db
def test_user_serializer_resubmitting_masked_placeholder_does_not_rehash_password(user):
    """Downstream consumers (e.g. the AAP Gateway) list 'password' in their User
    model's encrypted_fields, so AbstractCommonModelSerializer.to_representation()
    shows ENCRYPTED_STRING ("$encrypted$") instead of the real hash. A client that
    fetches that representation and PATCHes/PUTs it back unmodified resubmits that
    literal placeholder -- it must never be hashed as a new real password, or the
    user is locked out of their real one."""
    original_hash = user.password
    assert user.check_password('password')

    serializer = UserSerializer()
    instance = serializer.update(user, {'password': ENCRYPTED_STRING})

    assert instance.password == original_hash
    assert instance.check_password('password')
    assert not instance.check_password(ENCRYPTED_STRING)


@pytest.mark.django_db
def test_user_serializer_rejects_stale_password_hash_instead_of_hashing_it_as_plaintext(user):
    """A submitted value that matches a recognized encoded-hash format (per
    the configured PASSWORD_HASHERS) but isn't the current hash is a stale or
    foreign hash -- e.g. a client resubmitting a representation cached from
    before the password was last changed elsewhere -- not a real chosen
    password. It must be rejected rather than silently hashed as literal
    plaintext, which would replace the account's real password with the hash
    string itself and lock the user out."""
    from django.contrib.auth.hashers import make_password

    original_hash = user.password
    stale_hash = make_password('SomeOtherPasswordEntirely1!')
    assert stale_hash != original_hash

    serializer = UserSerializer()
    with pytest.raises(ValidationError):
        serializer.update(user, {'password': stale_hash})

    user.refresh_from_db()
    assert user.password == original_hash


@pytest.mark.django_db
def test_user_serializer_resubmitting_representation_does_not_rehash_password(user):
    """A client that fetches the representation and PATCHes it back unmodified
    must not corrupt the user's password: the resubmitted value equals the
    current hash, so update() must treat it as unchanged rather than hashing
    the hash itself as a new plaintext password.
    """
    original_hash = user.password
    serializer = UserSerializer(user)
    serialized = serializer.to_representation(user)

    update_serializer = UserSerializer(user, data=serialized, partial=True, context={'request': _make_request()})
    assert update_serializer.is_valid(raise_exception=True)
    instance = update_serializer.save()
    assert instance.password == original_hash


class _DownstreamUserSerializer(UserSerializer):
    """Mirrors how a real downstream consumer (e.g. the AAP Gateway) subclasses
    CommonUserSerializer: it reads validated_data['password'] itself after
    calling super().update(), and reads ret['password'] itself after calling
    super().to_representation(). CommonUserSerializer must not consume either
    key before delegating, or it breaks every subclass built this way."""

    session_reset_seen = False

    def update(self, instance, validated_data):
        instance = super().update(instance, validated_data)
        if validated_data.get('password'):
            self.session_reset_seen = True
        return instance

    def to_representation(self, obj):
        ret = super().to_representation(obj)
        ret['password'] = ret['password']  # would KeyError if the key were missing
        return ret


@pytest.mark.django_db
def test_downstream_subclass_can_still_read_password_after_super_calls(user):
    serializer = _DownstreamUserSerializer(user, data={'password': 'NewSecurePass1!'}, partial=True, context={'request': _make_request()})
    assert serializer.is_valid(raise_exception=True)
    instance = serializer.save()

    assert instance.check_password('NewSecurePass1!')
    assert serializer.session_reset_seen is True
    assert 'password' in serializer.to_representation(instance)
