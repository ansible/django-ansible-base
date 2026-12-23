"""
Prometheus metrics endpoint.

MetricsView is a DRF APIView that:
  - negotiates text/plain (for Prometheus scrapers) and application/json
  - enforces configurable permissions (default: superusers and platform auditors, bypass with
    ANSIBLE_PROMETHEUS_ALLOW_ANONYMOUS = True)
  - aggregates output from the local registry and any ANSIBLE_PROMETHEUS_EXTRA_SOURCES
  - supports ?metric=<name> query-param filtering on the final text output
"""

import logging
import os
import re
from io import StringIO

from django.conf import settings
from django.utils.module_loading import import_string
from prometheus_client import REGISTRY, generate_latest
from prometheus_client.parser import text_string_to_metric_families
from rest_framework.response import Response
from rest_framework.views import APIView

from .registry import isolated_registry
from .renderers import PrometheusJSONRenderer, PrometheusTextRenderer

logger = logging.getLogger(__name__)

# In the text format, a family declaration names the family; a sample line names
# the series before its labels/value. Preserve the original lines (including
# timestamps and integer values) rather than parsing and re-serializing values.
_METADATA = re.compile(r'^#\s+(HELP|TYPE)\s+("(?:\\.|[^"\\])*"|[^\s]+)(?:\s+(\S+))?')
_SAMPLE_NAME = re.compile(r'[^{\s]+')
_FAMILY_SUFFIXES = {'histogram': ('_bucket', '_count', '_sum'), 'summary': ('_count', '_sum')}


def _build_registry():
    """Return the CollectorRegistry that generate_latest() should use."""
    if os.environ.get('PROMETHEUS_MULTIPROC_DIR') or os.environ.get('prometheus_multiproc_dir'):
        from prometheus_client import CollectorRegistry
        from prometheus_client.multiprocess import MultiProcessCollector

        registry = CollectorRegistry()
        MultiProcessCollector(registry)
        return registry

    if getattr(settings, 'ANSIBLE_PROMETHEUS_USE_ISOLATED_REGISTRY', False):
        return isolated_registry

    return REGISTRY


def _parse_metadata(line: str) -> tuple[str, str, str | None] | None:
    """Return (directive, family name, metric type) for a HELP/TYPE line, or None."""
    metadata = _METADATA.match(line)
    if not metadata:
        return None
    directive, name, metric_type = metadata.groups()
    if name.startswith('"'):
        # Parse the name as HELP to avoid the parser's counter normalization.
        name = next(iter(text_string_to_metric_families(f'# HELP {name}'))).name
    return directive, name, metric_type


def _sample_family_name(line: str) -> str:
    """Return the metric name a sample line exposes."""
    match = _SAMPLE_NAME.match(line)
    if match:
        return match.group()
    # UTF-8 exposition can put a quoted metric name inside the braces.
    return next(iter(text_string_to_metric_families(line))).name


def _register_family_suffixes(sample_families: dict[str, str], name: str, metric_type: str | None) -> None:
    """Map histogram/summary sample names (e.g. ``_bucket``) back to their family."""
    for suffix in _FAMILY_SUFFIXES.get(metric_type, ()):
        sample_families[name + suffix] = name


def _line_family_name(line: str, sample_families: dict[str, str]) -> str | None:
    """Resolve the family name for a metadata or sample line, or None if unrecognized."""
    if not line.startswith('#'):
        name = _sample_family_name(line)
        return sample_families.get(name, name)

    metadata = _parse_metadata(line)
    if metadata is None:
        return None
    directive, name, metric_type = metadata
    if directive == 'TYPE':
        _register_family_suffixes(sample_families, name, metric_type)
    return name


def _filter_by_metric_name(text: bytes, name_filter: str) -> bytes:
    """Keep only metric families whose name contains name_filter."""
    result = []
    sample_families = {}
    for line in StringIO(text.decode()):
        stripped = line.strip()
        if not stripped:
            continue
        name = _line_family_name(stripped, sample_families)
        if name is None:
            continue
        if name_filter in name:
            result.append(line)
    return ''.join(result).encode()


class MetricsView(APIView):
    """Expose Prometheus metrics for scraping.

    Content negotiation:
      - ``Accept: text/plain`` (or no Accept header) → Prometheus text format
      - ``Accept: application/json``                  → structured JSON

    Settings:
      ANSIBLE_PROMETHEUS_ALLOW_ANONYMOUS (bool, default False)
          Allow unauthenticated access. Set True when Prometheus scrapes without
          credentials, or protect the endpoint at the network level instead.

      ANSIBLE_PROMETHEUS_PERMISSION_CLASSES (list[str])
          Dotted-path DRF permission classes used when anonymous access is
          disabled. Defaults to IsSuperuserOrAuditor, which grants access to
          superusers and platform auditors only. Override to relax or tighten.

      ANSIBLE_PROMETHEUS_EXTRA_SOURCES (list[str])
          Dotted-path callables invoked as ``fn(request) -> bytes``. Each must
          return valid Prometheus text-format bytes. Their output is appended to
          the local registry output before filtering. Use this to bridge
          subsystem metrics (Redis-backed, multi-node, external processes) into
          the endpoint without modifying DAB.

      ANSIBLE_PROMETHEUS_USE_ISOLATED_REGISTRY (bool, default False)
          When True, only metrics registered via DAB's helpers are exposed.
          The default process/platform collectors (python_info, process_*) are
          omitted. Matches AWX's isolated CollectorRegistry behaviour.

    Query parameters:
      metric=<name>
          Return only metric families whose name contains the given string.
          Applied after extra-source output is appended.
    """

    renderer_classes = [PrometheusTextRenderer, PrometheusJSONRenderer]

    def get_permissions(self):
        if getattr(settings, 'ANSIBLE_PROMETHEUS_ALLOW_ANONYMOUS', False):
            from rest_framework.permissions import AllowAny

            return [AllowAny()]
        classes = getattr(
            settings,
            'ANSIBLE_PROMETHEUS_PERMISSION_CLASSES',
            ['rest_framework.permissions.IsAuthenticated', 'ansible_base.lib.utils.views.permissions.IsSuperuserOrAuditor'],
        )
        return [import_string(cls)() for cls in classes]

    def get(self, request):
        output = generate_latest(_build_registry())

        for source_path in getattr(settings, 'ANSIBLE_PROMETHEUS_EXTRA_SOURCES', []):
            try:
                output += import_string(source_path)(request)
            except Exception:
                logger.exception("Failed to collect metrics from extra source %s", source_path)

        if name_filter := request.query_params.get('metric'):
            output = _filter_by_metric_name(output, name_filter)

        return Response(output)


# Backward-compatible function alias so existing url confs keep working.
metrics_view = MetricsView.as_view()
