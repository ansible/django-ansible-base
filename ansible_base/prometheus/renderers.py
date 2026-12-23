"""
DRF renderers for the Prometheus metrics endpoint.

PrometheusTextRenderer  — passes raw prometheus_client text bytes through unchanged.
PrometheusJSONRenderer  — converts Prometheus text format to a structured JSON document,
                          matching the format exposed by AWX's PrometheusJSONRenderer.
"""

from prometheus_client import CONTENT_TYPE_LATEST
from prometheus_client.parser import text_string_to_metric_families
from rest_framework.renderers import BaseRenderer, JSONRenderer


class PrometheusTextRenderer(BaseRenderer):
    """Return Prometheus text exposition format (the default for scrapers)."""

    media_type = 'text/plain'
    format = 'txt'
    charset = 'utf-8'

    def render(self, data, accepted_media_type=None, renderer_context=None):
        if renderer_context:
            response = renderer_context.get('response')
            if response is not None:
                response['Content-Type'] = CONTENT_TYPE_LATEST
        if isinstance(data, bytes):
            return data
        return str(data).encode(self.charset)


class PrometheusJSONRenderer(JSONRenderer):
    """Render metric families in AWX's JSON format; preserve DRF error responses."""

    def render(self, data, accepted_media_type=None, renderer_context=None):
        if not isinstance(data, bytes):
            return super().render(data, accepted_media_type, renderer_context)
        output = {}
        for family in text_string_to_metric_families(data.decode()):
            # Without metadata the parser yields one family per sample.
            entry = output.setdefault(family.name, {'help_text': family.documentation, 'type': family.type, 'samples': []})
            for sample in family.samples:
                item = {'labels': sample.labels, 'value': sample.value}
                if family.type == 'histogram':
                    suffix = sample.name.rsplit('_', 1)[-1]
                    if suffix in ('bucket', 'sum', 'count'):
                        item['sample_type'] = suffix
                entry['samples'].append(item)
        return super().render(output, accepted_media_type, renderer_context)
