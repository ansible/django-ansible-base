"""Regression tests for global permissions granted via team membership.

Originally raised in PR ansible/django-ansible-base#873 and re-expressed onto the
post-#1092 access-list structure.

The access-list querysets collect actors who hold a global role *directly*, but an
actor (user or team) can also hold a global permission by being a member of a team
that holds a global role. These tests cover:

a. user access list -- users who are members of a team with a global role
b. team access list -- teams who are members of a team with a global role
c. drill-down -- the assignment endpoints agree with the list views

RoleDefinition.user_global_permissions already encodes the team->global traversal;
the access-list/drill-down querysets are expected to agree with it.
"""

import pytest

from ansible_base.lib.utils.response import get_relative_url
from ansible_base.rbac.models import RoleDefinition
from test_app.models import Team, User


@pytest.fixture
def global_view_inv_rd():
    """A global (content_type=None) role granting view_inventory everywhere."""
    return RoleDefinition.objects.create_from_permissions(
        permissions=['view_inventory'],
        name='global-view-inv',
        content_type=None,
    )


@pytest.mark.django_db
def test_user_via_global_team_in_user_access_list(inventory, member_rd, global_view_inv_rd, admin_api_client):
    """(a) A user who is a member of a team holding a global role appears in the user access list."""
    team = Team.objects.create(name='global-access-team', organization=inventory.organization)
    global_view_inv_rd.give_global_permission(team)

    user = User.objects.create(username='team-member-with-global-access')
    member_rd.give_permission(user, team)

    url = get_relative_url('role-user-access', kwargs={'pk': inventory.pk, 'model_name': 'aap.inventory'})
    response = admin_api_client.get(url)
    assert response.status_code == 200, response.data

    usernames = [u['username'] for u in response.data['results']]
    assert user.username in usernames, (
        f"User '{user.username}' should appear in the access list because they are a member of team "
        f"'{team.name}' which holds the global view_inventory permission. Found: {usernames}"
    )


@pytest.mark.django_db
def test_user_via_global_team_permission_filtered(inventory, member_rd, global_view_inv_rd, admin_api_client):
    """(a) Same, but the URL is scoped by a specific permission slug rather than a content type."""
    team = Team.objects.create(name='global-perm-team', organization=inventory.organization)
    global_view_inv_rd.give_global_permission(team)

    user = User.objects.create(username='team-member-perm-filtered')
    member_rd.give_permission(user, team)

    url = get_relative_url('role-user-access', kwargs={'pk': inventory.pk, 'model_name': 'aap.view_inventory'})
    response = admin_api_client.get(url)
    assert response.status_code == 200, response.data

    usernames = [u['username'] for u in response.data['results']]
    assert user.username in usernames, f"Found: {usernames}"


@pytest.mark.django_db
def test_team_via_global_team_in_team_access_list(inventory, member_rd, global_view_inv_rd, admin_api_client):
    """(b) A team which is a member of another team holding a global role appears in the team access list."""
    global_team = Team.objects.create(name='global-holding-team', organization=inventory.organization)
    global_view_inv_rd.give_global_permission(global_team)

    member_team = Team.objects.create(name='member-of-global-team', organization=inventory.organization)
    # A team can be a member of another team; this makes member_team inherit global_team's roles
    member_rd.give_permission(member_team, global_team)

    url = get_relative_url('role-team-access', kwargs={'pk': inventory.pk, 'model_name': 'aap.inventory'})
    response = admin_api_client.get(url)
    assert response.status_code == 200, response.data

    team_names = [t['name'] for t in response.data['results']]
    assert member_team.name in team_names, (
        f"Team '{member_team.name}' should appear because it is a member of team '{global_team.name}' "
        f"which holds the global view_inventory permission. Found: {team_names}"
    )


@pytest.mark.django_db
def test_drilldown_user_via_global_team(inventory, member_rd, global_view_inv_rd, admin_api_client):
    """(c) The user drill-down (assignments) endpoint shows the inheriting assignment, agreeing with the list."""
    team = Team.objects.create(name='global-access-team-detail', organization=inventory.organization)
    global_view_inv_rd.give_global_permission(team)

    user = User.objects.create(username='team-member-detail')
    member_rd.give_permission(user, team)

    # The user must be in the list view
    list_url = get_relative_url('role-user-access', kwargs={'pk': inventory.pk, 'model_name': 'aap.inventory'})
    list_response = admin_api_client.get(list_url)
    assert list_response.status_code == 200
    assert user.username in [u['username'] for u in list_response.data['results']]

    # The drill-down must agree: it should show the membership assignment that conveys the global perm
    detail_url = get_relative_url('role-user-access-assignments', kwargs={'pk': inventory.pk, 'model_name': 'aap.inventory', 'actor_pk': user.pk})
    detail_response = admin_api_client.get(detail_url)
    assert detail_response.status_code == 200, detail_response.data
    assert detail_response.data['count'] >= 1, (
        f"Drill-down should surface at least the team-membership assignment that grants the user " f"global access, found: {detail_response.data['results']}"
    )


@pytest.mark.django_db
def test_drilldown_team_via_global_team(inventory, member_rd, global_view_inv_rd, admin_api_client):
    """(c) The team drill-down endpoint agrees with the team access list."""
    global_team = Team.objects.create(name='global-holding-team-detail', organization=inventory.organization)
    global_view_inv_rd.give_global_permission(global_team)

    member_team = Team.objects.create(name='member-of-global-team-detail', organization=inventory.organization)
    member_rd.give_permission(member_team, global_team)

    detail_url = get_relative_url('role-team-access-assignments', kwargs={'pk': inventory.pk, 'model_name': 'aap.inventory', 'actor_pk': str(member_team.pk)})
    detail_response = admin_api_client.get(detail_url)
    assert detail_response.status_code == 200, detail_response.data
    assert detail_response.data['count'] >= 1, detail_response.data['results']


@pytest.mark.django_db
def test_direct_global_team_role_still_listed(inventory, global_view_inv_rd, admin_api_client):
    """Sanity: a team holding a global role directly still appears in the team access list.

    Guards against the member-traversal branch regressing the pre-existing direct-global branch.
    """
    team = Team.objects.create(name='direct-global-team', organization=inventory.organization)
    global_view_inv_rd.give_global_permission(team)

    url = get_relative_url('role-team-access', kwargs={'pk': inventory.pk, 'model_name': 'aap.inventory'})
    response = admin_api_client.get(url)
    assert response.status_code == 200, response.data
    assert team.name in [t['name'] for t in response.data['results']]


@pytest.mark.django_db
def test_member_of_non_global_team_not_listed_via_branch(inventory, member_rd, inv_rd, admin_api_client):
    """Negative: membership in a team that holds only an *object-level* (non-global) role on a
    different object must NOT make the user appear in this inventory's access list.

    This confirms the new branch does not over-match -- it keys on global roles only.
    """
    other_inventory = type(inventory).objects.create(name='other-inv', organization=inventory.organization)

    team = Team.objects.create(name='object-only-team', organization=inventory.organization)
    # Object-level role on a *different* inventory, not a global role
    inv_rd.give_permission(team, other_inventory)

    user = User.objects.create(username='member-of-object-only-team')
    member_rd.give_permission(user, team)

    url = get_relative_url('role-user-access', kwargs={'pk': inventory.pk, 'model_name': 'aap.inventory'}) + '?is_superuser=false'
    response = admin_api_client.get(url)
    assert response.status_code == 200, response.data
    usernames = [u['username'] for u in response.data['results']]
    assert user.username not in usernames, f"User should not appear for this inventory; found: {usernames}"


@pytest.mark.django_db
def test_multiple_global_team_roles(inventory, member_rd, admin_api_client):
    """Several teams with different global roles -- all their members should be listed."""
    global_view_rd = RoleDefinition.objects.create_from_permissions(
        permissions=['view_inventory'],
        name='global-view-multi',
        content_type=None,
    )
    global_change_rd = RoleDefinition.objects.create_from_permissions(
        permissions=['view_inventory', 'change_inventory'],
        name='global-change-multi',
        content_type=None,
    )

    team1 = Team.objects.create(name='global-view-team', organization=inventory.organization)
    global_view_rd.give_global_permission(team1)
    team2 = Team.objects.create(name='global-change-team', organization=inventory.organization)
    global_change_rd.give_global_permission(team2)

    user1 = User.objects.create(username='user-in-view-team')
    member_rd.give_permission(user1, team1)
    user2 = User.objects.create(username='user-in-change-team')
    member_rd.give_permission(user2, team2)
    user3 = User.objects.create(username='user-in-both-teams')
    member_rd.give_permission(user3, team1)
    member_rd.give_permission(user3, team2)

    url = get_relative_url('role-user-access', kwargs={'pk': inventory.pk, 'model_name': 'aap.inventory'})
    response = admin_api_client.get(url)
    assert response.status_code == 200

    usernames = {u['username'] for u in response.data['results']}
    missing = [u.username for u in (user1, user2, user3) if u.username not in usernames]
    assert not missing, f"Users with global team access missing: {missing}. Found: {usernames}"
