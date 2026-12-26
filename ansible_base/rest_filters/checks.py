from itertools import chain

from django.apps import apps
from django.conf import settings
from django.core.checks import Warning


def check_reserved_field_names(app_configs, **kwargs):
    """Flag bare field lookups that FieldLookupBackend would ignore."""
    reserved = set(getattr(settings, 'ANSIBLE_BASE_REST_FILTERS_RESERVED_NAMES', ()) or ())
    if not reserved:
        return []

    if app_configs is None:
        app_configs = apps.get_app_configs()

    warnings = []
    for config in app_configs:
        for model in config.get_models():
            # Check inherited fields once, on the model that declares them.
            for field in chain(model._meta.local_fields, model._meta.local_many_to_many):
                if field.name not in reserved:
                    continue
                lookup = f'{field.name}__exact'
                hint = f"Use '{lookup}' for an exact match." if lookup not in reserved else "Review ANSIBLE_BASE_REST_FILTERS_RESERVED_NAMES."
                warnings.append(
                    Warning(
                        f"FieldLookupBackend ignores '{field.name}' as a field filter because the query parameter is reserved.",
                        hint=hint,
                        obj=field,
                        id='ansible_base.rest_filters.W001',
                    )
                )
    return warnings
