import pytest
from django.core import checks
from django.db import models
from django.test.utils import isolate_apps, override_settings
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from ansible_base.rest_filters.rest_framework.field_lookup_backend import FieldLookupBackend


@pytest.fixture
def filter_models():
    with isolate_apps('ansible_base.rest_filters') as registry:

        class Widget(models.Model):
            type = models.IntegerField()
            name = models.CharField(max_length=64)
            owners = models.ManyToManyField('self')

            class Meta:
                app_label = 'dab_rest_filters'

        class WidgetProxy(Widget):
            class Meta:
                app_label = 'dab_rest_filters'
                proxy = True

        yield registry.get_app_config('dab_rest_filters'), Widget


def run_filter_checks(configs):
    return checks.run_checks(app_configs=configs, tags=['rest_filters'], include_deployment_checks=True)


def test_reserved_field_warning(filter_models):
    config, widget = filter_models
    with override_settings(ANSIBLE_BASE_REST_FILTERS_RESERVED_NAMES=('type', 'page')):
        (warning,) = run_filter_checks([config])
        assert checks.run_checks(app_configs=[config], tags=['rest_filters']) == []
    assert warning.id == 'ansible_base.rest_filters.W001'
    assert warning.obj is widget._meta.get_field('type')
    assert warning.level == checks.WARNING
    assert 'type__exact' in warning.hint


def test_custom_reserved_names(filter_models):
    config, widget = filter_models
    with override_settings(ANSIBLE_BASE_REST_FILTERS_RESERVED_NAMES=('name', 'owners', 'name')):
        warnings = run_filter_checks([config])
        assert [w.obj for w in warnings] == [widget._meta.get_field('name'), widget._meta.get_field('owners')]
        assert run_filter_checks([]) == []
    with override_settings(ANSIBLE_BASE_REST_FILTERS_RESERVED_NAMES=()):
        assert run_filter_checks([config]) == []


def test_also_reserved_lookup(filter_models):
    config, _ = filter_models
    with override_settings(ANSIBLE_BASE_REST_FILTERS_RESERVED_NAMES=('type', 'type__exact')):
        (warning,) = run_filter_checks([config])
    assert 'type__exact' not in warning.hint


def test_check_all_apps(filter_models, monkeypatch):
    config, widget = filter_models
    monkeypatch.setattr('ansible_base.rest_filters.checks.apps', config.apps)
    with override_settings(ANSIBLE_BASE_REST_FILTERS_RESERVED_NAMES=('name',)):
        (warning,) = run_filter_checks(None)
    assert warning.obj is widget._meta.get_field('name')


def test_field_lookup_workaround(filter_models):
    _, widget = filter_models
    backend = FieldLookupBackend()
    factory = APIRequestFactory()
    queryset = widget.objects.all()
    with override_settings(ANSIBLE_BASE_REST_FILTERS_RESERVED_NAMES=('type',)):
        bare = Request(factory.get('/', {'type': '7'}))
        explicit = Request(factory.get('/', {'type__exact': '7'}))
        assert backend.filter_queryset(bare, queryset, None) is queryset
        filtered = backend.filter_queryset(explicit, queryset, None)
        assert filtered.query.sql_with_params() == queryset.filter(type=7).query.sql_with_params()
