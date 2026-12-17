import pytest

from ansible_base.resource_registry.registry import ResourceConfig, ResourceRegistry
from test_app.models import Organization, Team


def test_registry_instances_have_independent_model_sets():
    organizations = ResourceRegistry([ResourceConfig(Organization)])
    teams = ResourceRegistry([ResourceConfig(Team)])
    empty = ResourceRegistry([])

    assert set(organizations.get_resources()) == {Organization._meta.label}
    assert set(teams.get_resources()) == {Team._meta.label}
    assert empty.get_resources() == {}
    with pytest.raises(KeyError):
        teams.get_config_for_model(model=Organization)
    with pytest.raises(KeyError):
        empty.get_config_for_model(model=Organization)


def test_registry_instances_do_not_replace_each_others_configuration():
    first_config = ResourceConfig(Organization, name_field='name')
    second_config = ResourceConfig(Organization, name_field='description')
    first = ResourceRegistry([first_config])
    second = ResourceRegistry([second_config])

    assert first.get_config_for_model(model=Organization) is first_config
    assert second.get_config_for_model(model_label=Organization._meta.label) is second_config
    second.get_resources().clear()
    assert first.get_config_for_model(model=Organization) is first_config
