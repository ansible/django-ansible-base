import logging

from django.conf import settings

logger = logging.getLogger(__name__)


def setup_prometheus() -> None:
    """Warn if the app is installed without HTTP instrumentation."""
    middleware = getattr(settings, 'MIDDLEWARE', [])
    if 'ansible_base.prometheus.middleware.PrometheusMiddleware' not in middleware:
        logger.warning(
            "ansible_base.prometheus is installed but PrometheusMiddleware is not in MIDDLEWARE. "
            "HTTP request metrics will not be collected. Add "
            "'ansible_base.prometheus.middleware.PrometheusMiddleware' to MIDDLEWARE."
        )
