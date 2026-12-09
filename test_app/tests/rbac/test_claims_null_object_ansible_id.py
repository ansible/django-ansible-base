"""Reproducer for AAP-105402: JWT claims drop org/team roles whose assignment has NULL ``object_ansible_id``.

``get_user_object_roles`` annotates ``aid=F('object_ansible_id')`` and
``_build_objects_and_roles`` skips rows where it is None.  On the gateway, assignments
imported by ``migrate_service_data`` after a 2.4 -> 2.6 upgrade have NULL
``object_ansible_id`` even though the target organization/team has a Resource, so the
user's JWT silently loses those roles and downstream services revoke them.
"""

import pytest

from ansible_base.rbac.claims import get_user_claims
from ansible_base.rbac.models import RoleUserAssignment
from test_app.models import Organization, Team, User


@pytest.mark.xfail(
    strict=True,
    reason="AAP-105402: claims use the cached object_ansible_id column with no Resource fallback, so NULL rows are dropped from the JWT",
)
@pytest.mark.django_db
@pytest.mark.parametrize(
    'rd_fixture,target_model',
    [
        pytest.param('org_admin_rd', Organization, id='organization_admin'),
        pytest.param('org_member_rd', Organization, id='organization_member'),
        pytest.param('member_rd', Team, id='team_member'),
    ],
)
def test_claims_include_role_when_object_ansible_id_is_null(request, rd_fixture, target_model):
    """Claims must be the same whether or not the assignment's object_ansible_id cache is populated.

    The target object has a Resource, so its ansible_id is resolvable; only the cached
    column on the assignment row is NULL, which is the state rows imported by the
    gateway's ``migrate_service_data`` are left in.
    """
    role_definition = request.getfixturevalue(rd_fixture)
    user = User.objects.create(username='aap-105402-claims-user')
    organization = Organization.objects.create(name='claims org')
    target = organization if target_model is Organization else Team.objects.create(name='claims team', organization=organization)
    role_definition.give_permission(user, target)

    claims_with_cache = get_user_claims(user)
    assert role_definition.name in claims_with_cache['object_roles']

    RoleUserAssignment.objects.filter(user=user).update(object_ansible_id=None)

    assert get_user_claims(user) == claims_with_cache
