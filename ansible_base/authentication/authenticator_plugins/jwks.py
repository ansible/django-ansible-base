from typing import Any

from django.core.validators import MaxValueValidator, MinValueValidator
from django.utils.translation import gettext_lazy as _
from rest_framework.serializers import SerializerMetaclass

from ansible_base.authentication.jwk_client import (
    DEFAULT_JWKS_CACHE_TIMEOUT,
    DEFAULT_JWKS_URL_TIMEOUT,
    MAX_JWKS_URL_TIMEOUT,
    MIN_JWKS_URL_TIMEOUT,
    CachedJWKClient,
    build_jwks_ssl_context,
)
from ansible_base.lib.serializers.fields import IntegerField


class JWKSConfigurationMixin(metaclass=SerializerMetaclass):
    """Configuration fields shared by authenticators that verify JWTs with JWKS."""

    JWKS_URL_TIMEOUT = IntegerField(
        help_text=_("Timeout for JWKS URL requests in seconds."),
        default=DEFAULT_JWKS_URL_TIMEOUT,
        allow_null=False,
        validators=[MinValueValidator(MIN_JWKS_URL_TIMEOUT), MaxValueValidator(MAX_JWKS_URL_TIMEOUT)],
        ui_field_label=_("JWKS URL Timeout"),
    )

    JWKS_CACHE_TIMEOUT = IntegerField(
        help_text=_(
            "How long to cache JWKS keys, in seconds. Minimum 0 (cache disabled); this makes a JWKS call for every request. "
            "No maximum — longer TTLs are fine for stable IdPs; token validation refreshes keys on signature failure so rotation still works."
        ),
        default=DEFAULT_JWKS_CACHE_TIMEOUT,
        allow_null=False,
        validators=[MinValueValidator(0)],
        ui_field_label=_("JWKS Cache Timeout (seconds)"),
    )


class JWKSAuthenticatorMixin:
    """Shared runtime behavior for authenticators that verify JWTs with JWKS."""

    def _jwks_cache_namespace(self) -> str | None:
        """Return a cache namespace tied to this authenticator's persisted version."""
        instance = getattr(self, "database_instance", None)
        if instance is None or getattr(instance, "pk", None) is None:
            return None
        modified = getattr(instance, "modified", None)
        if modified is None:
            return None
        return f"authenticator:{instance.pk}:{modified.isoformat()}"

    def _jwks_key_cache_namespace(self, jwks_uri: str) -> str | None:
        """Return a cache namespace tied to an authenticator version and JWKS URI."""
        cache_namespace = self._jwks_cache_namespace()
        if cache_namespace is None:
            return None
        return f"{cache_namespace}:{jwks_uri}"

    def _jwks_setting(self, name: str, default: Any, configuration: dict[str, Any] | None = None) -> Any:
        """Read a JWKS setting from a supplied configuration or the plugin settings."""
        if configuration is None:
            return self.setting(name, default)
        return configuration.get(name, default)

    def _build_jwk_client(self, jwks_uri: str, configuration: dict[str, Any] | None = None) -> CachedJWKClient:
        """Create a JWKS client with shared namespace, TLS, and timeout handling."""
        return CachedJWKClient(
            jwks_uri,
            cache_namespace=self._jwks_key_cache_namespace(jwks_uri),
            cache_family=self._jwks_cache_namespace(),
            lifespan=self._jwks_setting("JWKS_CACHE_TIMEOUT", DEFAULT_JWKS_CACHE_TIMEOUT, configuration),
            timeout=self._jwks_setting("JWKS_URL_TIMEOUT", DEFAULT_JWKS_URL_TIMEOUT, configuration),
            ssl_context=build_jwks_ssl_context(self._jwks_setting("VERIFY_SSL", True, configuration)),
        )

    def authenticator_updated(self, *, authenticator_id: int, previous_modified: object) -> None:
        """Delete JWKS entries from the namespace superseded by this committed save."""
        CachedJWKClient.invalidate_cache_namespace(f"authenticator:{authenticator_id}:{previous_modified.isoformat()}")
