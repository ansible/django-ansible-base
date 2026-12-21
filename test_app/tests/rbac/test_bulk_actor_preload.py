"""The bulk permission pipeline must preload the actor on assignments it persists.

``_create_assignments`` preserves the caller-provided actor instances on the
newly-created rows. Post-save signal receivers, callers of
``bulk_give_permissions``, and the RBAC recomputation pass all consume that
loaded actor. Nothing fails functionally if the preload is removed -- the rows
are identical -- but every consumer goes back to one query per assignment.
These tests pin the preload so the regression fails loudly instead of only
slowing down.
"""

import re

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.db.models.signals import post_save
from django.test.utils import CaptureQueriesContext

from ansible_base.rbac.models import RoleTeamAssignment, RoleUserAssignment
from ansible_base.rbac.pipeline import bulk_give_permissions
from test_app.models import Team


def _actor_queries(captured, model):
    """Return captured queries that read the given model's table directly."""
    table = model._meta.db_table
    table_pattern = re.compile(rf'FROM\s+["`\[]?{re.escape(table)}["`\]]?', re.IGNORECASE)
    return [q['sql'] for q in captured if table_pattern.search(q['sql'])]


@pytest.mark.django_db
def test_post_save_signal_path_has_no_actor_queries(rando, organization, org_inv_rd):
    """Post-save receivers get instances with the actor loaded; a batch must not add per-row user queries."""
    users = [get_user_model().objects.create(username=f'signal-user-{i}') for i in range(10)]
    signal_actors = []
    signal_queries = []

    def probe(sender, instance, **kwargs):
        with CaptureQueriesContext(connection) as ctx:
            signal_actors.append(instance.user)
        signal_queries.extend(_actor_queries(ctx.captured_queries, get_user_model()))

    post_save.connect(probe, sender=RoleUserAssignment)
    try:
        bulk_give_permissions(user_permissions=[(org_inv_rd, user, organization) for user in users])
    finally:
        post_save.disconnect(probe, sender=RoleUserAssignment)

    # the probe ran once per newly-created assignment, so the test cannot pass vacuously
    assert len(signal_actors) == 10, signal_actors
    assert {u.pk for u in signal_actors} == {u.pk for u in users}
    assert signal_queries == [], f'post-save signal path issued per-row user queries: {signal_queries}'


@pytest.mark.django_db
def test_returned_user_assignments_have_preloaded_actor(rando, organization, org_inv_rd):
    """Callers reading .user on returned user assignments must not trigger a lookup per assignment."""
    users = [get_user_model().objects.create(username=f'returned-user-{i}') for i in range(5)]
    assignments = bulk_give_permissions(user_permissions=[(org_inv_rd, user, organization) for user in users])

    user_assignments = [a for a in assignments if isinstance(a, RoleUserAssignment)]
    assert len(user_assignments) == 5

    with CaptureQueriesContext(connection) as ctx:
        actors = [a.user for a in user_assignments]

    assert {u.pk for u in actors} == {u.pk for u in users}
    assert _actor_queries(ctx.captured_queries, get_user_model()) == []


@pytest.mark.django_db
def test_returned_team_assignments_have_preloaded_actor(organization, org_inv_rd):
    """Callers reading .team on returned team assignments must not trigger a lookup per assignment."""
    teams = [Team.objects.create(name=f'returned-team-{i}', organization=organization) for i in range(5)]
    assignments = bulk_give_permissions(team_permissions=[(org_inv_rd, team, organization) for team in teams])

    team_assignments = [a for a in assignments if isinstance(a, RoleTeamAssignment)]
    assert len(team_assignments) == 5

    with CaptureQueriesContext(connection) as ctx:
        actors = [a.team for a in team_assignments]

    assert {t.pk for t in actors} == {t.pk for t in teams}
    assert _actor_queries(ctx.captured_queries, Team) == []


@pytest.mark.django_db
def test_team_actor_queries_flat_across_batch_size(organization, org_inv_rd):
    """The recomputation pass after the bulk create reads .team per assignment; team reads must not scale with batch size."""
    counts = {}
    for batch_size in (1, 8):
        teams = [Team.objects.create(name=f'flat-team-{batch_size}-{i}', organization=organization) for i in range(batch_size)]
        with CaptureQueriesContext(connection) as ctx:
            bulk_give_permissions(team_permissions=[(org_inv_rd, team, organization) for team in teams])
        counts[batch_size] = len(_actor_queries(ctx.captured_queries, Team))

    delta = counts[8] - counts[1]
    assert delta <= 1, f'team table reads grew with batch size ({counts}), a per-assignment actor lookup is back in the bulk create or recompute path'
