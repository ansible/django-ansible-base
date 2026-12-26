from django.apps import AppConfig
from django.core.checks import register

import ansible_base.lib.checks  # noqa: F401 - register checks


class RestFiltersConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'ansible_base.rest_filters'
    label = 'dab_rest_filters'

    def ready(self):
        from ansible_base.rest_filters.checks import check_reserved_field_names

        register(check_reserved_field_names, 'rest_filters', deploy=True)
