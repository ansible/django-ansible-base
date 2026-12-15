"""
Tests for MetricsView — content negotiation, auth, filtering, extra sources,
isolated registry, and multiprocess behaviour.
"""

import json

import pytest
from prometheus_client import CONTENT_TYPE_LATEST
from prometheus_client.parser import text_string_to_metric_families

# ---------------------------------------------------------------------------
# Basic endpoint behaviour
# ---------------------------------------------------------------------------


def test_metrics_endpoint_returns_200(client):
    response = client.get('/metrics/')
    assert response.status_code == 200


def test_metrics_endpoint_default_content_type(client):
    response = client.get('/metrics/')
    assert response['Content-Type'] == CONTENT_TYPE_LATEST


def test_metrics_endpoint_contains_request_metrics(client):
    client.get('/metrics/')
    response = client.get('/metrics/')
    content = response.content.decode()
    assert 'django_http_requests_total' in content
    assert 'django_http_request_duration_seconds' in content


def test_metrics_endpoint_contains_process_metrics(client):
    response = client.get('/metrics/')
    assert 'python_info' in response.content.decode()


def test_metrics_endpoint_multiprocess_skipped_without_dir(client, monkeypatch):
    monkeypatch.delenv('PROMETHEUS_MULTIPROC_DIR', raising=False)
    monkeypatch.delenv('prometheus_multiproc_dir', raising=False)
    response = client.get('/metrics/')
    assert response.status_code == 200


# ---------------------------------------------------------------------------
# JSON renderer (content negotiation)
# ---------------------------------------------------------------------------


def test_json_renderer_on_accept_header(client):
    response = client.get('/metrics/', HTTP_ACCEPT='application/json')
    assert response.status_code == 200
    assert 'application/json' in response['Content-Type']
    data = json.loads(response.content)
    assert isinstance(data, dict)


def test_json_renderer_structure(client):
    client.get('/metrics/')  # ensure at least one metric recorded
    response = client.get('/metrics/', HTTP_ACCEPT='application/json')
    data = json.loads(response.content)
    # prometheus_client strips _total from the family name when parsing, so the
    # JSON key is 'django_http_requests', not 'django_http_requests_total'.
    family = data.get('django_http_requests')
    assert family is not None, f"Key not found; available keys: {list(data)[:10]}"
    assert 'help_text' in family
    assert 'type' in family
    assert 'samples' in family
    assert isinstance(family['samples'], list)
    assert set(family['samples'][0]) == {'labels', 'value'}
    histogram = data['django_http_request_duration_seconds']
    assert {sample['sample_type'] for sample in histogram['samples']} == {'sum', 'count', 'bucket'}


def test_text_renderer_is_default_when_no_accept_header(client):
    response = client.get('/metrics/')
    assert 'text/plain' in response['Content-Type']


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------


def test_anonymous_access_allowed_when_setting_is_true(client, settings):
    settings.ANSIBLE_PROMETHEUS_ALLOW_ANONYMOUS = True
    response = client.get('/metrics/')
    assert response.status_code == 200


def test_anonymous_access_denied_by_default(client, settings):
    settings.ANSIBLE_PROMETHEUS_ALLOW_ANONYMOUS = False
    response = client.get('/metrics/', HTTP_ACCEPT='application/json')
    assert response.status_code in (401, 403)
    assert response.json()['detail']


def test_superuser_can_access(client, settings, admin_user):
    settings.ANSIBLE_PROMETHEUS_ALLOW_ANONYMOUS = False
    client.force_login(admin_user)
    response = client.get('/metrics/')
    assert response.status_code == 200


def test_platform_auditor_can_access(settings, django_user_model):
    from rest_framework.test import APIClient

    settings.ANSIBLE_PROMETHEUS_ALLOW_ANONYMOUS = False
    auditor = django_user_model.objects.create_user(username='prom_auditor', password='pass')
    # is_platform_auditor is not a DB field; force_authenticate injects the
    # in-memory object directly so the attribute survives to the permission check.
    auditor.is_platform_auditor = True
    api_client = APIClient()
    api_client.force_authenticate(user=auditor)
    response = api_client.get('/metrics/')
    assert response.status_code == 200


def test_regular_user_denied(client, settings, django_user_model):
    settings.ANSIBLE_PROMETHEUS_ALLOW_ANONYMOUS = False
    user = django_user_model.objects.create_user(username='prom_regular', password='pass')
    client.force_login(user)
    response = client.get('/metrics/')
    assert response.status_code == 403


def test_custom_permission_class_honoured(client, settings):
    settings.ANSIBLE_PROMETHEUS_ALLOW_ANONYMOUS = False
    settings.ANSIBLE_PROMETHEUS_PERMISSION_CLASSES = ['rest_framework.permissions.AllowAny']
    response = client.get('/metrics/')
    assert response.status_code == 200


# ---------------------------------------------------------------------------
# ?metric= query-param filtering
# ---------------------------------------------------------------------------


def test_metric_filter_returns_matching_family(client):
    client.get('/metrics/')  # ensure data exists
    # Match the counter's exposed name, including the _total suffix.
    response = client.get('/metrics/?metric=django_http_requests_total')
    content = response.content.decode()
    assert 'django_http_requests_total' in content
    # process metrics should be absent
    assert 'python_info' not in content


def test_metric_filter_empty_result_for_unknown_name(client):
    response = client.get('/metrics/?metric=this_metric_does_not_exist_xyz')
    assert response.content == b''


def test_metric_filter_partial_match(client):
    client.get('/metrics/')
    # Both the request counter and the latency histogram share this prefix.
    response = client.get('/metrics/?metric=django_http')
    content = response.content.decode()
    assert 'django_http' in content
    assert 'python_info' not in content


def source_with_optional_metadata(request):
    return (
        b'# HELP source_documented A documented gauge\n# TYPE source_documented gauge\nsource_documented 1\n'
        b'source_bare{node="one"} 2\nsource_bare{node="two"} 3\n'
        b'# TYPE source_typed gauge\nsource_typed 4\n'
    )


@pytest.mark.parametrize(('name', 'values'), [('source_documented', [1]), ('source_bare', [2, 3]), ('source_typed', [4])])
def test_metric_filter_with_optional_metadata(client, settings, name, values):
    settings.ANSIBLE_PROMETHEUS_EXTRA_SOURCES = [f'{__name__}.source_with_optional_metadata']
    response = client.get('/metrics/', {'metric': name})
    assert response.status_code == 200
    families = list(text_string_to_metric_families(response.content.decode()))
    assert {family.name for family in families} == {name}
    assert [sample.value for family in families for sample in family.samples] == values
    data = client.get('/metrics/', {'metric': name}, HTTP_ACCEPT='application/json').json()
    assert set(data) == {name}
    assert [sample['value'] for sample in data[name]['samples']] == values


def test_metric_filter_preserves_histogram_and_utf8_exposition():
    from ansible_base.prometheus.views import _filter_by_metric_name

    histogram = b'# TYPE latency histogram\nlatency_bucket{le="+Inf"} 1\nlatency_sum 2\nlatency_count 1\n'
    quoted = '# HELP "queue size" Waiting jobs\n{"queue size",node="one"} 9007199254740993 1234\n'.encode()
    exposition = histogram + quoted
    assert _filter_by_metric_name(exposition, 'latency') == histogram
    assert _filter_by_metric_name(exposition, 'latency_count') == b''
    assert _filter_by_metric_name(exposition, 'queue size') == quoted


# ---------------------------------------------------------------------------
# EXTRA_SOURCES bridge
# ---------------------------------------------------------------------------


def test_extra_sources_output_is_appended(client, settings):
    def _fake_source(request):
        return b'# HELP fake_extra_metric A test metric\n# TYPE fake_extra_metric gauge\nfake_extra_metric 1.0\n'

    settings.ANSIBLE_PROMETHEUS_EXTRA_SOURCES = [f'{_fake_source.__module__}.{_fake_source.__qualname__}']

    # Patch via monkeypatching the import to avoid real dotted-path resolution
    from django.utils.module_loading import import_string as real_import_string

    import ansible_base.prometheus.views as views_module

    def patched_import_string(path):
        if path == f'{_fake_source.__module__}.{_fake_source.__qualname__}':
            return _fake_source
        return real_import_string(path)

    original = views_module.import_string
    views_module.import_string = patched_import_string
    try:
        response = client.get('/metrics/')
        assert 'fake_extra_metric' in response.content.decode()
    finally:
        views_module.import_string = original


def test_extra_sources_exception_is_swallowed(client, settings, caplog):
    import logging

    def _bad_source(request):
        raise RuntimeError("boom")

    from django.utils.module_loading import import_string as real_import_string

    import ansible_base.prometheus.views as views_module

    def patched_import_string(path):
        if 'bad_source' in path:
            return _bad_source
        return real_import_string(path)

    settings.ANSIBLE_PROMETHEUS_EXTRA_SOURCES = ['bad_source']
    original = views_module.import_string
    views_module.import_string = patched_import_string
    try:
        with caplog.at_level(logging.ERROR, logger='ansible_base.prometheus.views'):
            response = client.get('/metrics/')
        assert response.status_code == 200
        assert any('bad_source' in r.message for r in caplog.records)
    finally:
        views_module.import_string = original


# ---------------------------------------------------------------------------
# Isolated registry
# ---------------------------------------------------------------------------


def test_isolated_registry_excludes_process_metrics(client, settings):
    settings.ANSIBLE_PROMETHEUS_USE_ISOLATED_REGISTRY = True
    client.get('/metrics/')  # generate a request metric data point
    response = client.get('/metrics/')
    content = response.content.decode()
    assert 'django_http_requests_total' in content
    assert 'python_info' not in content


def test_isolated_registry_false_includes_process_metrics(client, settings):
    settings.ANSIBLE_PROMETHEUS_USE_ISOLATED_REGISTRY = False
    response = client.get('/metrics/')
    assert 'python_info' in response.content.decode()
