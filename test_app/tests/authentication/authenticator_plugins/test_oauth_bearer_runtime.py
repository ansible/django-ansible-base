import logging
import warnings
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import jwt
import pytest
import requests
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from django.conf import settings
from django.core.cache import cache
from django.test import override_settings
from urllib3.exceptions import InsecureRequestWarning

from ansible_base.authentication.authenticator_plugins.oauth_bearer import AuthenticatorPlugin
from ansible_base.authentication.bearer_authentication import BearerTokenValidationError
from ansible_base.authentication.jwk_client import CachedJWKClient, JWKSFetchTimeoutError


def _claims(configuration, **overrides):
    claims = {
        "iss": configuration["ISSUER_URL"],
        "aud": configuration["AUDIENCE"],
        "sub": "subject",
        "email": "user@example.com",
        "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
    }
    claims.update(overrides)
    return claims


def _routing_claims(configuration):
    """Return the unverified claims used to select this configured provider."""
    return {"iss": configuration["ISSUER_URL"], "aud": configuration["AUDIENCE"]}


def _social_auth_settings():
    return {"SOCIAL_AUTH_USERNAME_IS_FULL_EMAIL": settings.SOCIAL_AUTH_USERNAME_IS_FULL_EMAIL}


def test_oauth_bearer_plugin_invalidates_previous_jwks_namespace_on_save():
    plugin = AuthenticatorPlugin()
    previous_modified = datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)

    with patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient.invalidate_cache_namespace") as invalidate:
        plugin.authenticator_updated(authenticator_id=7, previous_modified=previous_modified)

    invalidate.assert_called_once_with("authenticator:7:2026-11-06T12:00:00+00:00")


def test_oauth_bearer_plugin_invalidates_uri_scoped_jwks_entries_on_save():
    previous_modified = datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)
    family = f"authenticator:7:{previous_modified.isoformat()}"
    jwks_uri = "https://old-idp.example.com/keys"
    client = CachedJWKClient(jwks_uri, cache_namespace=f"{family}:{jwks_uri}", cache_family=family)
    jwk = {"kty": "oct", "k": "c2VjcmV0", "kid": "key-id", "alg": "HS256"}

    cache.set(client._jwk_set_cache_key, {"keys": [jwk]}, timeout=client.cache_timeout)
    cache.set(client._jwk_set_key_ids_cache_key, ["key-id"], timeout=client.cache_timeout)
    cache.set(client._signing_key_cache_key("key-id"), jwk, timeout=client.cache_timeout)

    AuthenticatorPlugin().authenticator_updated(authenticator_id=7, previous_modified=previous_modified)

    assert cache.get(client._jwk_set_cache_key) is None
    assert cache.get(client._jwk_set_key_ids_cache_key) is None
    assert cache.get(client._signing_key_cache_key("key-id")) is None


@pytest.mark.parametrize(
    ("user_field", "claim_key", "claims", "expected"),
    [
        ("email", "email", {"email": "Profile@Example.com"}, "profile@example.com"),
        ("email", "email", {"email": None}, None),
        ("first_name", "given_name", {"given_name": "Ada"}, "Ada"),
        ("first_name", "given_name", {"given_name": 42}, None),
        ("last_name", "", {"last_name": "Lovelace"}, None),
        ("last_name", "last_name", {}, None),
    ],
)
def test_oauth_bearer_plugin_profile_claim_value(user_field, claim_key, claims, expected):
    plugin = AuthenticatorPlugin(database_instance=SimpleNamespace(name="OAuth Bearer", configuration={}))

    assert plugin._profile_claim_value(user_field, claim_key, claims) == expected


def _authenticate_signed_token(plugin, token, public_key):
    with (
        patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client,
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.get_or_create_authenticator_user",
            return_value=(Mock(is_active=False), Mock(), False),
        ) as get_or_create,
    ):
        # A repeated key after a signature failure proves a refreshed JWKS did
        # not change. The plugin must decline the token without retrying it.
        signing_key = Mock(key=public_key, _jwk_data={"kid": "test-key"})
        jwk_client.return_value.get_signing_key_from_jwt.return_value = signing_key
        jwk_client.return_value.refresh_signing_key_from_jwt.return_value = signing_key
        try:
            result = plugin.authenticate(token=token)
        except BearerTokenValidationError:
            result = None
    return result, get_or_create


@pytest.mark.django_db
def test_oauth_bearer_plugin_validates_token_and_updates_claims(oauth_bearer_authenticator):
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    token = "signed-token"
    signing_key = Mock(key="public-key")
    user = Mock(is_active=True, username="external-user")
    claims = {
        **_routing_claims(oauth_bearer_authenticator.configuration),
        "email": "user@example.com",
        "sub": "subject",
        "groups": ["operators", 3],
        "scope": "read",
    }
    ssl_context = Mock()

    with (
        patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client,
        patch(
            "ansible_base.authentication.authenticator_plugins.jwks.build_jwks_ssl_context",
            return_value=ssl_context,
        ),
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.decode",
            return_value=claims,
        ) as decode_token,
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.get_or_create_authenticator_user",
            return_value=(user, Mock(), True),
        ) as get_or_create,
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.is_system_user",
            return_value=False,
        ),
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.update_user_claims",
            return_value=user,
        ) as update_claims,
    ):
        jwk_client.return_value.get_signing_key_from_jwt.return_value = signing_key
        result = plugin.authenticate(token=token)

    assert result.user == user
    assert result.auth.scopes == frozenset({"read"})

    jwk_client.assert_called_once_with(
        oauth_bearer_authenticator.configuration["JWKS_URI"],
        cache_namespace=(
            f"authenticator:{oauth_bearer_authenticator.pk}:{oauth_bearer_authenticator.modified.isoformat()}:"
            f"{oauth_bearer_authenticator.configuration['JWKS_URI']}"
        ),
        cache_family=f"authenticator:{oauth_bearer_authenticator.pk}:{oauth_bearer_authenticator.modified.isoformat()}",
        lifespan=oauth_bearer_authenticator.configuration["JWKS_CACHE_TIMEOUT"],
        timeout=oauth_bearer_authenticator.configuration["JWKS_URL_TIMEOUT"],
        ssl_context=ssl_context,
    )
    assert decode_token.call_count == 2
    assert decode_token.call_args_list[1].kwargs == {
        "key": signing_key.key,
        "algorithms": oauth_bearer_authenticator.configuration["ALLOWED_ALGORITHMS"],
        "audience": oauth_bearer_authenticator.configuration["AUDIENCE"],
        "issuer": oauth_bearer_authenticator.configuration["ISSUER_URL"],
        "options": {"require": ["exp"]},
        "leeway": 0,
    }
    get_or_create.assert_called_once_with(
        uid="user@example.com",
        email="user@example.com",
        authenticator=oauth_bearer_authenticator,
        user_details={},
        extra_data=claims,
    )
    update_claims.assert_called_once_with(user, oauth_bearer_authenticator, ["operators"], attrs=claims)


@pytest.mark.django_db
def test_oauth_bearer_plugin_defaults_missing_clock_skew_for_existing_configurations(oauth_bearer_authenticator):
    """Authenticators saved before this setting existed retain zero expiry grace."""
    configuration = dict(oauth_bearer_authenticator.configuration)
    configuration.pop("JWT_CLOCK_SKEW_TOLERANCE_SECONDS")
    signing_key = Mock(key="public-key")

    with patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.decode", return_value={}) as decode_token:
        AuthenticatorPlugin._decode_validated_token("token", signing_key, configuration)

    assert decode_token.call_args.kwargs["leeway"] == 0


@pytest.mark.parametrize(
    "configuration,claims,expected_scopes",
    [
        ({}, {}, set()),
        ({}, {"scope": "profile email"}, set()),
        ({}, {"scope": "read"}, {"read"}),
        ({}, {"scope": "write"}, {"read", "write"}),
        ({}, {"scope": ["profile", "write"]}, {"read", "write"}),
        (
            {"SCOPE_KEY": "scp", "READ_SCOPE_NAME": "gateway.read", "WRITE_SCOPE_NAME": "gateway.write"},
            {"scp": "openid gateway.read"},
            {"read"},
        ),
        (
            {"SCOPE_KEY": "scp", "READ_SCOPE_NAME": "gateway.read", "WRITE_SCOPE_NAME": "gateway.write"},
            {"scp": "openid gateway.write"},
            {"read", "write"},
        ),
        (
            {"SCOPE_KEY": "scp", "WRITE_SCOPE_NAME": "gateway.write"},
            {"scope": "write", "scp": "openid"},
            set(),
        ),
        ({}, {"scope": None}, set()),
        ({}, {"scope": 7}, set()),
        ({}, {"scope": {"read": True}}, set()),
        ({}, {"scope": ["read", 5, None]}, {"read"}),
        ({}, {"scope": "   "}, set()),
        ({}, {"scope": "READ"}, set()),
        ({}, {"scope": "read read"}, {"read"}),
    ],
)
@pytest.mark.django_db
def test_oauth_bearer_plugin_maps_configured_token_scopes_to_read_write(oauth_bearer_authenticator, configuration, claims, expected_scopes):
    """Only configured read/write token scopes grant authorization; write implies read."""
    oauth_bearer_authenticator.configuration.update(configuration)
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)

    with patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.logger") as logger:
        assert plugin._read_write_scopes(claims) == frozenset(expected_scopes)

    logger.debug.assert_called_once_with(
        f"OAuth Bearer authenticator {oauth_bearer_authenticator.name} mapped scope claim "
        f"{configuration.get('SCOPE_KEY', 'scope')} to API scopes {sorted(expected_scopes)}"
    )


@pytest.mark.django_db
def test_oauth_bearer_plugin_defaults_missing_optional_configuration_for_existing_configurations(oauth_bearer_authenticator):
    """Legacy authenticator records use schema defaults for settings added after creation."""
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    configuration = dict(oauth_bearer_authenticator.configuration)
    for setting in ("ALLOWED_ALGORITHMS", "VERIFY_SSL", "JWKS_CACHE_TIMEOUT", "JWKS_URL_TIMEOUT", "GROUPS_CLAIM"):
        configuration.pop(setting)

    signing_key = Mock(key="public-key")
    user = Mock(is_active=True, username="external-user")
    claims = {"email": "user@example.com", "sub": "subject", "groups": ["operators"]}
    ssl_context = Mock()
    with (
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.decode", return_value={}) as decode_token,
        patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client,
        patch(
            "ansible_base.authentication.authenticator_plugins.jwks.build_jwks_ssl_context",
            return_value=ssl_context,
        ),
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.get_or_create_authenticator_user",
            return_value=(user, Mock(), True),
        ),
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.is_system_user", return_value=False),
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.update_user_claims", return_value=user) as update_claims,
    ):
        AuthenticatorPlugin._decode_validated_token("token", signing_key, configuration)
        plugin._build_jwk_client(configuration["JWKS_URI"], configuration)
        assert plugin._user_from_claims(claims, claims, configuration) == user

    assert decode_token.call_args.kwargs["algorithms"] == ["RS256"]
    assert decode_token.call_args.kwargs["audience"] == configuration["AUDIENCE"]
    assert decode_token.call_args.kwargs["issuer"] == configuration["ISSUER_URL"]
    jwk_client.assert_called_once_with(
        configuration["JWKS_URI"],
        cache_namespace=(f"authenticator:{oauth_bearer_authenticator.pk}:{oauth_bearer_authenticator.modified.isoformat()}:{configuration['JWKS_URI']}"),
        cache_family=f"authenticator:{oauth_bearer_authenticator.pk}:{oauth_bearer_authenticator.modified.isoformat()}",
        lifespan=3600,
        timeout=5,
        ssl_context=ssl_context,
    )
    update_claims.assert_called_once_with(user, oauth_bearer_authenticator, ["operators"], attrs=claims)


@pytest.mark.django_db
def test_oauth_bearer_plugin_fetches_userinfo_with_original_bearer_token(oauth_bearer_authenticator):
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    configuration = plugin.database_instance.configuration
    configuration.update({"USERINFO_URL": "https://login.example.com/userinfo", "USERINFO_URL_TIMEOUT": 12, "VERIFY_SSL": False})
    response = Mock(status_code=200, headers={"Content-Type": "application/json"})
    response.json.return_value = {"sub": "subject", "email": "profile@example.com", "groups": ["operators"]}

    with patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.requests.get", return_value=response) as get:
        claims = plugin._fetch_userinfo_claims("original-access-token", {"sub": "subject"}, Mock(), configuration)

    assert claims == response.json.return_value
    get.assert_called_once_with(
        "https://login.example.com/userinfo",
        headers={"Accept": "application/json, application/jwt", "Authorization": "Bearer original-access-token"},
        timeout=12,
        verify=False,
    )


@pytest.mark.django_db
def test_oauth_bearer_plugin_silences_expected_insecure_userinfo_warning(oauth_bearer_authenticator):
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    configuration = plugin.database_instance.configuration
    configuration.update({"USERINFO_URL": "https://login.example.com/userinfo", "VERIFY_SSL": False})
    response = Mock(status_code=200, headers={"Content-Type": "application/json"})
    response.json.return_value = {"sub": "subject"}

    def response_with_tls_warning(*args, **kwargs):
        warnings.warn("certificate verification disabled", InsecureRequestWarning)
        return response

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.requests.get",
            side_effect=response_with_tls_warning,
        ):
            assert plugin._fetch_userinfo_claims("token", {"sub": "subject"}, Mock(), configuration) == {"sub": "subject"}

    assert not [warning for warning in caught if issubclass(warning.category, InsecureRequestWarning)]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("side_effect", "return_value"),
    [
        (requests.exceptions.Timeout("timed out"), None),
        (None, Mock(status_code=503, headers={"Content-Type": "application/json"})),
    ],
)
def test_oauth_bearer_plugin_treats_userinfo_failures_as_optional(oauth_bearer_authenticator, side_effect, return_value):
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    configuration = plugin.database_instance.configuration
    configuration["USERINFO_URL"] = "https://login.example.com/userinfo"

    with (
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.requests.get", side_effect=side_effect, return_value=return_value),
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.logger") as logger,
    ):
        assert plugin._fetch_userinfo_claims("token", {"sub": "subject"}, Mock(), configuration) is None

    logger.warning.assert_called_once()
    assert plugin.database_instance.name in logger.warning.call_args.args
    assert configuration["USERINFO_URL"] in logger.warning.call_args.args


@pytest.mark.django_db
def test_oauth_bearer_plugin_rejects_userinfo_for_another_subject(oauth_bearer_authenticator):
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    configuration = plugin.database_instance.configuration
    configuration["USERINFO_URL"] = "https://login.example.com/userinfo"
    response = Mock(status_code=200, headers={"Content-Type": "application/json"})
    response.json.return_value = {"sub": "another-subject", "email": "profile@example.com"}

    with patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.requests.get", return_value=response):
        assert plugin._fetch_userinfo_claims("token", {"sub": "subject"}, Mock(), configuration) is None


def test_oauth_bearer_plugin_rejects_userinfo_without_subject_binding():
    plugin = AuthenticatorPlugin(database_instance=SimpleNamespace(name="OAuth Bearer", configuration={}))
    configuration = {"USERINFO_URL": "https://login.example.com/userinfo"}
    response = Mock(status_code=200, headers={"Content-Type": "application/json"})
    response.json.return_value = {"email": "profile@example.com"}

    with patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.requests.get", return_value=response):
        assert plugin._fetch_userinfo_claims("token", {"sub": "subject"}, Mock(), configuration) is None


@pytest.mark.django_db
def test_oauth_bearer_plugin_preserves_validated_jwt_authority(oauth_bearer_authenticator):
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    jwt_claims = {"sub": "subject", "scope": "read", "email": "token@example.com"}
    userinfo_claims = {"sub": "subject", "scope": "write", "email": "profile@example.com", "groups": ["operators"]}

    assert plugin._merge_claims(jwt_claims, userinfo_claims) == {
        "sub": "subject",
        "scope": "read",
        "email": "profile@example.com",
        "groups": ["operators"],
    }


def test_oauth_bearer_plugin_uses_shared_group_union():
    """Bearer authentication uses the same UserInfo-plus-token group union as browser OIDC."""
    plugin = AuthenticatorPlugin(database_instance=SimpleNamespace(name="OAuth Bearer", configuration={}))
    configuration = {"ID_KEY": "sub", "GROUPS_CLAIM": "groups"}
    jwt_claims = {"sub": "stable-subject", "groups": ["token", "shared"]}
    userinfo_claims = {"sub": "stable-subject", "groups": ["profile", "shared"]}
    claims = plugin._merge_claims(jwt_claims, userinfo_claims)
    user = Mock(is_active=True, username="gateway_admin")

    with (
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.get_or_create_authenticator_user",
            return_value=(user, Mock(), False),
        ),
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.is_system_user", return_value=False),
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.update_user_claims", return_value=user) as update_claims,
    ):
        assert plugin._user_from_claims(claims, jwt_claims, configuration, userinfo_claims) is user

    assert update_claims.call_args.args[2] == ["profile", "shared", "token"]


def test_oauth_bearer_plugin_defaults_email_key_to_email_claim():
    plugin = AuthenticatorPlugin(database_instance=SimpleNamespace(name="OAuth Bearer", configuration={}))
    configuration = {"ID_KEY": "sub", "GROUPS_CLAIM": "groups"}
    claims = {"sub": "stable-subject", "email": "user@example.com", "groups": []}
    user = Mock(is_active=True, username="gateway_admin", email="user@example.com")
    authenticator_user = Mock(email="user@example.com")

    with (
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.get_or_create_authenticator_user",
            return_value=(user, authenticator_user, False),
        ) as get_or_create,
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.is_system_user", return_value=False),
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.update_user_claims", return_value=user),
    ):
        assert plugin._user_from_claims(claims, claims, configuration) is user

    assert get_or_create.call_args.kwargs["email"] == "user@example.com"


def test_oauth_bearer_plugin_derives_userinfo_audiences_from_validated_bearer_token():
    plugin = AuthenticatorPlugin(database_instance=SimpleNamespace(name="OAuth Bearer", configuration={}))
    jwt_claims = {"aud": ["aap-api", "secondary-resource"], "azp": "oauth-client", "client_id": "provider-client"}
    signing_key = Mock(key="public-key")

    configuration = {"ISSUER_URL": "https://issuer.example.com", "ALLOWED_ALGORITHMS": ["RS256"]}
    with patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.decode", return_value={}) as decode_token:
        assert plugin._decode_userinfo_jwt("userinfo-jwt", jwt_claims, Mock(get_signing_key_from_jwt=Mock(return_value=signing_key)), configuration) == {}

    assert decode_token.call_args.kwargs["audience"] == ("aap-api", "secondary-resource", "oauth-client", "provider-client")


@pytest.mark.django_db
def test_oauth_bearer_plugin_updates_configured_profile_fields(oauth_bearer_authenticator):
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    user = Mock(email="old@example.com", first_name="Old", last_name="Name")
    authenticator_user = Mock(email="old@example.com")
    configuration = {
        "EMAIL_KEY": "mail",
        "FIRST_NAME_KEY": "given_name",
        "LAST_NAME_KEY": "family_name",
    }

    plugin._update_profile_fields(
        user,
        authenticator_user,
        {"mail": "Profile@Example.com", "given_name": "Profile", "family_name": "User"},
        configuration,
    )

    assert (user.email, user.first_name, user.last_name) == ("profile@example.com", "Profile", "User")
    user.save.assert_called_once_with(update_fields=["email", "first_name", "last_name"])
    assert authenticator_user.email == "profile@example.com"
    authenticator_user.save.assert_called_once_with(update_fields=["email"])


@pytest.mark.django_db
def test_oauth_bearer_plugin_updates_profile_fields_from_jwt(oauth_bearer_authenticator):
    """Configured profile fields are populated when the validated JWT is the only claim source."""
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    user = Mock(email="old@example.com", first_name="Old", last_name="Name")
    authenticator_user = Mock(email="old@example.com")
    configuration = {
        "EMAIL_KEY": "email",
        "FIRST_NAME_KEY": "given_name",
        "LAST_NAME_KEY": "family_name",
    }

    plugin._update_profile_fields(
        user,
        authenticator_user,
        {"email": "Jwt@Example.com", "given_name": "JWT", "family_name": "User"},
        configuration,
    )

    assert (user.email, user.first_name, user.last_name) == ("jwt@example.com", "JWT", "User")
    user.save.assert_called_once_with(update_fields=["email", "first_name", "last_name"])
    assert authenticator_user.email == "jwt@example.com"
    authenticator_user.save.assert_called_once_with(update_fields=["email"])


@pytest.mark.django_db
def test_oauth_bearer_plugin_enriches_jwt_profile_fields_from_userinfo(oauth_bearer_authenticator):
    """Accepted UserInfo profile claims override JWT profile claims during provisioning."""
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    configuration = {
        "ID_KEY": "sub",
        "EMAIL_KEY": "email",
        "FIRST_NAME_KEY": "given_name",
        "LAST_NAME_KEY": "family_name",
        "GROUPS_CLAIM": "groups",
    }
    jwt_claims = {
        "sub": "stable-subject",
        "email": "token@example.com",
        "given_name": "Token",
        "family_name": "User",
        "groups": [],
    }
    userinfo_claims = {
        "sub": "stable-subject",
        "email": "Profile@Example.com",
        "given_name": "Profile",
        "family_name": "Person",
    }
    claims = plugin._merge_claims(jwt_claims, userinfo_claims)
    user = Mock(is_active=True, username="gateway_admin", email="old@example.com", first_name="Old", last_name="Name")
    authenticator_user = Mock(email="old@example.com")

    with (
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.get_or_create_authenticator_user",
            return_value=(user, authenticator_user, False),
        ) as get_or_create,
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.is_system_user", return_value=False),
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.update_user_claims", return_value=user),
    ):
        assert plugin._user_from_claims(claims, jwt_claims, configuration, userinfo_claims) is user

    assert get_or_create.call_args.kwargs["email"] == "profile@example.com"
    assert (user.email, user.first_name, user.last_name) == ("profile@example.com", "Profile", "Person")
    user.save.assert_called_once_with(update_fields=["email", "first_name", "last_name"])
    assert authenticator_user.email == "profile@example.com"
    authenticator_user.save.assert_called_once_with(update_fields=["email"])


@pytest.mark.django_db
def test_oauth_bearer_plugin_uses_configured_profile_email_for_merge(oauth_bearer_authenticator):
    """A configured validated JWT/UserInfo profile email participates in Email fallback."""
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    configuration = {"ID_KEY": "sub", "EMAIL_KEY": "mail"}
    user = Mock(is_active=True, username="gateway_admin")

    with (
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.get_or_create_authenticator_user",
            return_value=(user, Mock(), False),
        ) as get_or_create,
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.is_system_user", return_value=False),
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.update_user_claims", return_value=user),
    ):
        assert (
            plugin._user_from_claims(
                {"sub": "stable-subject", "groups": [], "mail": "No.One@Nowhere.com"},
                {"sub": "stable-subject"},
                configuration,
                {"sub": "stable-subject", "mail": "No.One@Nowhere.com"},
            )
            is user
        )

    assert get_or_create.call_args.kwargs["email"] == "no.one@nowhere.com"


@pytest.mark.django_db
@pytest.mark.parametrize("setting", ("ISSUER_URL", "AUDIENCE"))
def test_oauth_bearer_plugin_does_not_route_tokens_when_required_configuration_is_missing(oauth_bearer_authenticator, setting):
    """Missing required legacy configuration cannot select this JWT validator."""
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    configuration = dict(oauth_bearer_authenticator.configuration)
    configuration.pop(setting)

    with patch(
        "ansible_base.authentication.authenticator_plugins.oauth_bearer.decode",
        return_value=_routing_claims(oauth_bearer_authenticator.configuration),
    ):
        assert plugin._matches_token_routing_claims("token", configuration) is False


@pytest.mark.django_db
@pytest.mark.parametrize("setting", ("JWKS_URI", "ID_KEY"))
def test_oauth_bearer_plugin_rejects_missing_required_runtime_configuration(oauth_bearer_authenticator, setting):
    """Missing required legacy configuration is rejected without a KeyError."""
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    configuration = dict(oauth_bearer_authenticator.configuration)
    configuration.pop(setting)

    if setting == "JWKS_URI":
        plugin.database_instance.configuration = configuration
        with patch.object(plugin, "_matches_token_routing_claims", return_value=True), pytest.raises(BearerTokenValidationError):
            plugin.authenticate(token="token")
    else:
        with pytest.raises(BearerTokenValidationError):
            plugin._user_from_claims({"email": "user@example.com"}, {"email": "user@example.com"}, configuration)


@pytest.mark.django_db
def test_oauth_bearer_plugin_uses_id_key_for_uid(oauth_bearer_authenticator):
    """ID_KEY selects the uid passed to authenticator-user provisioning."""
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    plugin.database_instance.configuration["ID_KEY"] = "preferred_username"
    user = Mock(is_active=True, username="external-user")
    claims = {
        **_routing_claims(plugin.database_instance.configuration),
        "preferred_username": "first-claim-wins",
        "email": "user@example.com",
        "groups": [],
    }

    with (
        patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client,
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.decode",
            side_effect=[_routing_claims(plugin.database_instance.configuration), claims],
        ),
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.get_or_create_authenticator_user",
            return_value=(user, Mock(), True),
        ) as get_or_create,
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.is_system_user", return_value=False),
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.update_user_claims", return_value=user),
    ):
        jwk_client.return_value.get_signing_key_from_jwt.return_value = Mock(key="public-key")
        result = plugin.authenticate(token="token")

    assert result.user == user
    assert get_or_create.call_args.kwargs["uid"] == "first-claim-wins"


@pytest.mark.django_db
def test_oauth_bearer_plugin_uses_username_key(oauth_bearer_authenticator):
    """USERNAME_KEY selects the local username independently of ID_KEY."""
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    plugin.database_instance.configuration.update(
        {
            "ID_KEY": "sub",
            "USERNAME_KEY": "preferred_username",
        }
    )
    user = Mock(is_active=True, username="alice")
    claims = {
        **_routing_claims(plugin.database_instance.configuration),
        "sub": "stable-subject",
        "preferred_username": "alice",
        "groups": [],
    }

    with (
        patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client,
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.decode",
            side_effect=[_routing_claims(plugin.database_instance.configuration), claims],
        ),
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.get_or_create_authenticator_user",
            return_value=(user, Mock(), True),
        ) as get_or_create,
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.is_system_user", return_value=False),
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.update_user_claims", return_value=user),
    ):
        jwk_client.return_value.get_signing_key_from_jwt.return_value = Mock(key="public-key")
        result = plugin.authenticate(token="token")

    assert result.user == user
    assert get_or_create.call_args.kwargs["uid"] == "stable-subject"
    assert get_or_create.call_args.kwargs["username"] == "alice"


@override_settings(
    SOCIAL_AUTH_USERNAME_IS_FULL_EMAIL=True,
    ANSIBLE_BASE_SOCIAL_AUTH_STRATEGY_SETTINGS_FUNCTION="test_app.tests.authentication.authenticator_plugins.test_oauth_bearer_runtime._social_auth_settings",
)
def test_oauth_bearer_plugin_uses_email_as_username_when_globally_configured():
    """The global social-auth policy overrides this authenticator's USERNAME_KEY."""
    plugin = AuthenticatorPlugin(database_instance=SimpleNamespace(name="OAuth Bearer", configuration={}))
    configuration = {"ID_KEY": "sub", "USERNAME_KEY": "preferred_username", "EMAIL_KEY": "email", "GROUPS_CLAIM": "groups"}
    claims = {"sub": "stable-subject", "preferred_username": "alice", "email": "alice@example.com", "groups": []}
    user = Mock(is_active=True, username="alice@example.com")

    with (
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.get_or_create_authenticator_user",
            return_value=(user, Mock(), True),
        ) as get_or_create,
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.is_system_user", return_value=False),
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.update_user_claims", return_value=user),
    ):
        assert plugin._user_from_claims(claims, claims, configuration) is user

    assert get_or_create.call_args.kwargs["username"] == "alice@example.com"


@pytest.mark.django_db
def test_oauth_bearer_plugin_maps_azp_service_principal_through_user_claims(oauth_bearer_authenticator):
    """An azp-first service principal provisions an identity and applies normal authenticator maps."""
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    plugin.database_instance.configuration["ID_KEY"] = "azp"
    user = Mock(is_active=True, username="gateway-service")
    claims = {
        **_routing_claims(plugin.database_instance.configuration),
        "azp": "gateway-service",
        "email": "service@example.com",
        "groups": ["service-accounts"],
    }

    with (
        patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client,
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.decode",
            side_effect=[_routing_claims(plugin.database_instance.configuration), claims],
        ),
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.get_or_create_authenticator_user",
            return_value=(user, Mock(), True),
        ) as get_or_create,
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.is_system_user", return_value=False),
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.update_user_claims",
            return_value=user,
        ) as update_claims,
    ):
        jwk_client.return_value.get_signing_key_from_jwt.return_value = Mock(key="public-key")
        result = plugin.authenticate(token="token")

    assert result.user == user
    assert get_or_create.call_args.kwargs["uid"] == "gateway-service"
    update_claims.assert_called_once_with(user, oauth_bearer_authenticator, ["service-accounts"], attrs=claims)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "token,database_instance",
    [(None, True), ("token", False)],
)
def test_oauth_bearer_plugin_requires_token_and_database_instance(oauth_bearer_authenticator, token, database_instance):
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator if database_instance else None)
    assert plugin.authenticate(token=token) is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "claims",
    [
        {"iss": "https://another.example.com/issuer", "aud": "api://aap-example"},
        {"iss": "https://login.example.com/tenant/v2.0", "aud": "another-client"},
        {"iss": "https://login.example.com/tenant/v2.0", "aud": ["another-client", 42]},
    ],
)
def test_oauth_bearer_plugin_skips_jwks_for_tokens_owned_by_another_provider(oauth_bearer_authenticator, claims):
    """Routing claims reject foreign tokens before any JWKS lookup."""
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    token = jwt.encode(claims, "not-used-secret-key-for-jwt-sha256-tests", algorithm="HS256")

    with patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client:
        assert plugin.authenticate(token=token) is None

    jwk_client.assert_not_called()


@pytest.mark.django_db
def test_oauth_bearer_plugin_skips_jwks_for_opaque_tokens(oauth_bearer_authenticator):
    """A non-JWT Bearer credential is left for an API plugin that supports it."""
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)

    with patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client:
        assert plugin.authenticate(token="opaque-token") is None

    jwk_client.assert_not_called()


@pytest.mark.django_db
def test_oauth_bearer_plugin_propagates_unexpected_signing_key_lookup_failure(oauth_bearer_authenticator):
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    with (
        patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client,
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.decode",
            return_value=_routing_claims(oauth_bearer_authenticator.configuration),
        ),
    ):
        jwk_client.return_value.get_signing_key_from_jwt.side_effect = RuntimeError("unreachable")
        with pytest.raises(RuntimeError, match="unreachable"):
            plugin.authenticate(token="token")


@pytest.mark.django_db
def test_oauth_bearer_plugin_rejects_invalid_jwt_claims(oauth_bearer_authenticator):
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    with (
        patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client,
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.decode",
            side_effect=[_routing_claims(oauth_bearer_authenticator.configuration), jwt.InvalidIssuerError("invalid issuer")],
        ),
    ):
        jwk_client.return_value.get_signing_key_from_jwt.return_value = Mock(key="public-key")
        with pytest.raises(BearerTokenValidationError, match="Invalid Bearer token"):
            plugin.authenticate(token="token")


@pytest.mark.django_db
def test_oauth_bearer_plugin_classifies_expired_tokens(oauth_bearer_authenticator):
    """Expired JWTs communicate a safe failure category to the Bearer dispatcher."""
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    with (
        patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client,
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.decode",
            side_effect=[_routing_claims(oauth_bearer_authenticator.configuration), jwt.ExpiredSignatureError("expired")],
        ),
    ):
        jwk_client.return_value.get_signing_key_from_jwt.return_value = Mock(key="public-key")
        with pytest.raises(BearerTokenValidationError) as exc_info:
            plugin.authenticate(token="token")

    assert exc_info.value.reason == "expired"


@pytest.mark.django_db
def test_oauth_bearer_plugin_classifies_coordinated_jwks_fetch_timeout_as_provider_unavailable(oauth_bearer_authenticator):
    """A peer JWKS fetch timeout is not evidence that the bearer token is invalid."""
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    with (
        patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client,
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.decode",
            return_value=_routing_claims(oauth_bearer_authenticator.configuration),
        ),
    ):
        jwk_client.return_value.get_signing_key_from_jwt.side_effect = JWKSFetchTimeoutError("timed out")
        with pytest.raises(BearerTokenValidationError) as exc_info:
            plugin.authenticate(token="token")

    assert exc_info.value.reason == "provider_unavailable"


@pytest.mark.django_db
def test_oauth_bearer_plugin_classifies_unusable_jwks_provider_response(oauth_bearer_authenticator):
    """An unusable JWKS document is translated into a safe invalid-token failure."""
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    with (
        patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client,
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.decode",
            return_value=_routing_claims(oauth_bearer_authenticator.configuration),
        ),
    ):
        jwk_client.return_value.get_signing_key_from_jwt.side_effect = jwt.PyJWKClientError("unusable key set")
        with pytest.raises(BearerTokenValidationError) as exc_info:
            plugin.authenticate(token="token")

    assert exc_info.value.reason == "invalid"


@pytest.mark.django_db
def test_oauth_bearer_plugin_propagates_unexpected_identity_provisioning_errors(oauth_bearer_authenticator):
    """Provisioning defects bubble to the dispatcher, which records unexpected plugin exceptions."""
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    claims = {**_routing_claims(oauth_bearer_authenticator.configuration), "email": "user@example.com"}
    with (
        patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client,
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.decode",
            side_effect=[_routing_claims(oauth_bearer_authenticator.configuration), claims],
        ),
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.get_or_create_authenticator_user",
            side_effect=RuntimeError("provisioning failure"),
        ),
    ):
        jwk_client.return_value.get_signing_key_from_jwt.return_value = Mock(key="public-key")
        with pytest.raises(RuntimeError, match="provisioning failure"):
            plugin.authenticate(token="token")


@pytest.mark.django_db
def test_oauth_bearer_plugin_retries_once_after_invalid_signature(oauth_bearer_authenticator):
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    initial_key = Mock(key="old-key")
    refreshed_key = Mock(key="new-key")
    claims = {"sub": "subject", "groups": []}
    with (
        patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client,
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.decode",
            side_effect=[_routing_claims(oauth_bearer_authenticator.configuration), jwt.InvalidSignatureError("old key"), claims],
        ) as decode_token,
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.get_or_create_authenticator_user",
            return_value=(Mock(is_active=False), Mock(), False),
        ),
    ):
        jwk_client.return_value.get_signing_key_from_jwt.return_value = initial_key
        jwk_client.return_value.refresh_signing_key_from_jwt.return_value = refreshed_key
        with pytest.raises(BearerTokenValidationError, match="Invalid Bearer token"):
            plugin.authenticate(token="token")

    jwk_client.return_value.refresh_signing_key_from_jwt.assert_called_once_with("token")
    assert decode_token.call_args_list[2].kwargs["key"] == refreshed_key.key


@pytest.mark.django_db
def test_oauth_bearer_plugin_skips_retry_when_refreshed_key_is_unchanged(oauth_bearer_authenticator):
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    key_data = {"kid": "unchanged"}
    signing_key = Mock(key="old-key", _jwk_data=key_data)
    refreshed_key = Mock(key="same-key", _jwk_data=key_data)
    with (
        patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client,
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.decode",
            side_effect=[_routing_claims(oauth_bearer_authenticator.configuration), jwt.InvalidSignatureError("bad signature")],
        ) as decode_token,
    ):
        jwk_client.return_value.get_signing_key_from_jwt.return_value = signing_key
        jwk_client.return_value.refresh_signing_key_from_jwt.return_value = refreshed_key
        with pytest.raises(BearerTokenValidationError, match="Invalid Bearer token"):
            plugin.authenticate(token="token")

    assert decode_token.call_count == 2


@pytest.mark.django_db
def test_oauth_bearer_plugin_rejects_a_matching_token_without_a_jwks_uri(oauth_bearer_authenticator):
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    plugin.database_instance.configuration["JWKS_URI"] = ""

    with patch(
        "ansible_base.authentication.authenticator_plugins.oauth_bearer.decode",
        return_value=_routing_claims(plugin.database_instance.configuration),
    ):
        with pytest.raises(BearerTokenValidationError):
            plugin.authenticate(token="token")


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("exception", "reason"),
    [
        (jwt.ExpiredSignatureError(), "expired"),
        (jwt.PyJWKClientConnectionError(), "provider_unavailable"),
        (jwt.PyJWKClientError(), "invalid"),
    ],
)
def test_oauth_bearer_plugin_translates_key_refresh_failures(oauth_bearer_authenticator, exception, reason):
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    signing_key = Mock(_jwk_data={"kid": "old"})
    jwk_client = Mock()
    jwk_client.refresh_signing_key_from_jwt.side_effect = exception

    with pytest.raises(BearerTokenValidationError) as exc_info:
        plugin._validated_claims_after_key_refresh("token", signing_key, jwk_client, plugin.database_instance.configuration)

    assert exc_info.value.reason == reason


@pytest.mark.django_db
def test_oauth_bearer_plugin_treats_non_list_groups_as_empty(oauth_bearer_authenticator):
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    user = Mock(is_active=True)
    claims = {"email": "user@example.com", "sub": "subject", "groups": "operators"}

    with (
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.get_or_create_authenticator_user",
            return_value=(user, Mock(), False),
        ),
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.is_system_user", return_value=False),
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.update_user_claims", return_value=user) as update_claims,
    ):
        assert plugin._user_from_claims(claims, claims, plugin.database_instance.configuration) is user

    assert update_claims.call_args.args[2] == []


@pytest.mark.django_db
def test_oauth_bearer_plugin_rejects_wrong_signing_key(oauth_bearer_authenticator):
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    wrong_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = jwt.encode(_claims(oauth_bearer_authenticator.configuration), signing_key, algorithm="RS256")

    result, get_or_create = _authenticate_signed_token(plugin, token, wrong_key.public_key())

    assert result is None
    get_or_create.assert_not_called()


@pytest.mark.django_db
def test_oauth_bearer_plugin_rejects_unsupported_algorithm(oauth_bearer_authenticator):
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    token = jwt.encode(_claims(oauth_bearer_authenticator.configuration), "shared-secret-key-for-jwt-sha256-tests", algorithm="HS256")

    result, get_or_create = _authenticate_signed_token(plugin, token, "shared-secret-key-for-jwt-sha256-tests")

    assert result is None
    get_or_create.assert_not_called()


@pytest.mark.django_db
def test_oauth_bearer_plugin_accepts_es256_when_configured(oauth_bearer_authenticator):
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    plugin.database_instance.configuration["ALLOWED_ALGORITHMS"] = ["ES256"]
    signing_key = ec.generate_private_key(ec.SECP256R1())
    token = jwt.encode(_claims(plugin.database_instance.configuration), signing_key, algorithm="ES256")

    result, get_or_create = _authenticate_signed_token(plugin, token, signing_key.public_key())

    assert result is None
    get_or_create.assert_called_once()


@pytest.mark.django_db
def test_oauth_bearer_plugin_accepts_audience_list_containing_configured_audience(oauth_bearer_authenticator):
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = jwt.encode(
        _claims(plugin.database_instance.configuration, aud=["other-client", plugin.database_instance.configuration["AUDIENCE"]]),
        signing_key,
        algorithm="RS256",
    )

    result, get_or_create = _authenticate_signed_token(plugin, token, signing_key.public_key())

    assert result is None
    get_or_create.assert_called_once()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "tolerance_seconds,expired_seconds,expected_provisioning",
    [(30, 15, True), (30, 31, False), (0, 1, False)],
)
def test_oauth_bearer_plugin_uses_configured_clock_skew_tolerance(oauth_bearer_authenticator, tolerance_seconds, expired_seconds, expected_provisioning):
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    plugin.database_instance.configuration["JWT_CLOCK_SKEW_TOLERANCE_SECONDS"] = tolerance_seconds
    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = jwt.encode(
        _claims(plugin.database_instance.configuration, exp=datetime.now(timezone.utc) - timedelta(seconds=expired_seconds)),
        signing_key,
        algorithm="RS256",
    )

    _result, get_or_create = _authenticate_signed_token(plugin, token, signing_key.public_key())

    assert get_or_create.called is expected_provisioning


@pytest.mark.django_db
def test_oauth_bearer_plugin_requires_expiration_claim(oauth_bearer_authenticator):
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = jwt.encode(
        {
            "iss": oauth_bearer_authenticator.configuration["ISSUER_URL"],
            "aud": oauth_bearer_authenticator.configuration["AUDIENCE"],
            "sub": "subject",
        },
        private_key,
        algorithm="RS256",
    )
    with patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client:
        jwk_client.return_value.get_signing_key_from_jwt.return_value = Mock(key=private_key.public_key())
        with pytest.raises(BearerTokenValidationError, match="Invalid Bearer token"):
            plugin.authenticate(token=token)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "claims,user",
    [
        ({"groups": []}, None),
        ({"sub": "subject", "groups": []}, Mock(is_active=False)),
        ({"sub": "subject", "groups": []}, Mock(is_active=True)),
    ],
)
def test_oauth_bearer_plugin_rejects_unusable_identity(oauth_bearer_authenticator, claims, user):
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    with (
        patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client,
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.decode",
            side_effect=[_routing_claims(oauth_bearer_authenticator.configuration), claims],
        ),
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.get_or_create_authenticator_user",
            return_value=(user, Mock(), False),
        ),
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.is_system_user",
            return_value=True,
        ),
    ):
        jwk_client.return_value.get_signing_key_from_jwt.return_value = Mock(key="public-key")
        with pytest.raises(BearerTokenValidationError, match="Invalid Bearer token"):
            plugin.authenticate(token="token")


@pytest.mark.django_db
@pytest.mark.parametrize(
    "token",
    [
        pytest.param("", id="empty"),
        pytest.param("eyJhbGciOiJSUzI1NiJ9.only-two-segments", id="truncated"),
        pytest.param("eyJ!!!.payload.signature", id="invalid-base64"),
        pytest.param("not-a-jwt", id="no-segments"),
        pytest.param("a" * 65536, id="extremely-long"),
    ],
)
def test_oauth_bearer_plugin_declines_malformed_tokens_without_logging_them(oauth_bearer_authenticator, caplog, token):
    """Malformed credentials never route to a provider, never fetch JWKS, and never reach a log record."""
    caplog.set_level(logging.DEBUG, logger="ansible_base.authentication.authenticator_plugins.oauth_bearer")
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)

    with patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client:
        assert plugin.authenticate(token=token) is None

    jwk_client.assert_not_called()
    # An empty token occurs in any text, so it cannot demonstrate a leak either way.
    assert not token or token not in caplog.text


@pytest.mark.django_db
@pytest.mark.parametrize(
    "claims",
    [
        pytest.param({"iss": "https://login.example.com/tenant/v2.0", "sub": "subject"}, id="missing-audience"),
        pytest.param({"aud": "api://aap-example", "sub": "subject"}, id="missing-issuer"),
        pytest.param({"iss": "https://login.example.com/tenant/v2.0", "aud": "api://other", "sub": "subject"}, id="wrong-audience"),
        pytest.param({"iss": "https://other.example.com/tenant/v2.0", "aud": "api://aap-example", "sub": "subject"}, id="wrong-issuer"),
        pytest.param({"iss": "https://login.example.com/tenant/v2.0", "aud": [], "sub": "subject"}, id="empty-audience-list"),
    ],
)
def test_oauth_bearer_plugin_declines_tokens_that_do_not_match_routing_claims(oauth_bearer_authenticator, claims):
    """Routing requires both a matching issuer and a matching audience before any key lookup."""
    token = jwt.encode(claims, "routing-only-secret-key-for-jwt-sha256", algorithm="HS256")
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)

    with patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client:
        assert plugin.authenticate(token=token) is None

    jwk_client.assert_not_called()


@pytest.mark.django_db
def test_oauth_bearer_plugin_rejects_a_token_that_is_not_yet_valid(oauth_bearer_authenticator):
    """A future nbf claim is a validation failure, not a dispatcher error."""
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    with (
        patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client,
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.decode",
            side_effect=[
                _routing_claims(oauth_bearer_authenticator.configuration),
                jwt.ImmatureSignatureError("not yet valid"),
            ],
        ),
    ):
        jwk_client.return_value.get_signing_key_from_jwt.return_value = Mock(key="public-key")
        with pytest.raises(BearerTokenValidationError) as exc_info:
            plugin.authenticate(token="token")

    assert exc_info.value.reason == "invalid"


@pytest.mark.django_db
def test_oauth_bearer_plugin_grants_no_authorization_without_a_scope_claim(oauth_bearer_authenticator):
    """A valid token with no scope claim maps to no API scopes.

    ANSTRAT-1611 plan item TC-1 N12 expects read-only access for a missing scope
    claim; the implementation deliberately grants nothing. This test pins the
    implemented behaviour so the plan/item divergence stays visible.
    """
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    claims = {**_routing_claims(oauth_bearer_authenticator.configuration), "sub": "subject", "email": "user@example.com"}

    with (
        patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client,
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.decode",
            side_effect=[_routing_claims(oauth_bearer_authenticator.configuration), claims],
        ),
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.get_or_create_authenticator_user",
            return_value=(Mock(is_active=True), Mock(), False),
        ),
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.is_system_user", return_value=False),
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.update_user_claims"),
    ):
        jwk_client.return_value.get_signing_key_from_jwt.return_value = Mock(key="public-key")
        result = plugin.authenticate(token="token")

    assert result.auth.scopes == frozenset()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "identity",
    [
        pytest.param("o'brien+aliases@example.com", id="quotes-and-plus"),
        pytest.param("user\ntwo@example.com", id="embedded-newline"),
        pytest.param("ünïcode@example.com", id="non-ascii"),
        pytest.param("'; DROP TABLE authenticator_user; --", id="sql-injection-shaped"),
    ],
)
def test_oauth_bearer_plugin_passes_identity_claim_values_through_unchanged(oauth_bearer_authenticator, identity):
    """Identity claims reach provisioning verbatim; the ORM parameterizes them."""
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    claims = {**_routing_claims(oauth_bearer_authenticator.configuration), "sub": "subject", "email": identity}

    with (
        patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client,
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.decode",
            side_effect=[_routing_claims(oauth_bearer_authenticator.configuration), claims],
        ),
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.get_or_create_authenticator_user",
            return_value=(Mock(is_active=True), Mock(), False),
        ) as get_or_create,
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.is_system_user", return_value=False),
        patch("ansible_base.authentication.authenticator_plugins.oauth_bearer.update_user_claims"),
    ):
        jwk_client.return_value.get_signing_key_from_jwt.return_value = Mock(key="public-key")
        plugin.authenticate(token="token")

    assert get_or_create.call_args.kwargs["uid"] == identity


@pytest.mark.django_db
def test_oauth_bearer_plugin_provisions_a_non_elevated_user(oauth_bearer_authenticator):
    """A JIT-provisioned external identity holds no privileges until maps grant them."""
    plugin = AuthenticatorPlugin(database_instance=oauth_bearer_authenticator)
    claims = {**_routing_claims(oauth_bearer_authenticator.configuration), "sub": "subject", "email": "new-external@example.com"}

    with (
        patch("ansible_base.authentication.authenticator_plugins.jwks.CachedJWKClient") as jwk_client,
        patch(
            "ansible_base.authentication.authenticator_plugins.oauth_bearer.decode",
            side_effect=[_routing_claims(oauth_bearer_authenticator.configuration), claims],
        ),
    ):
        jwk_client.return_value.get_signing_key_from_jwt.return_value = Mock(key="public-key")
        result = plugin.authenticate(token="token")

    assert result.user.is_superuser is False
    assert result.user.is_staff is False
    assert result.user.groups.count() == 0
    assert result.auth.scopes == frozenset()
