"""Bulk grants batch audit lookups and child evaluation reads."""

from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from ansible_base.rbac import caching
from ansible_base.rbac.models import DABContentType, ObjectRole, RoleDefinition, RoleEvaluation, RoleEvaluationUUID
from ansible_base.rbac.pipeline import bulk_give_permissions
from ansible_base.rbac.remote import RemoteObject
from test_app.models import ManualExtraUUIDModel, Organization, Team, UUIDModel


@pytest.mark.django_db
@pytest.mark.parametrize('remote', [False, True])
@pytest.mark.parametrize('team_actor', [False, True])
def test_bulk_grant_queries_do_not_scale_per_assignment(rando, team, org_member_rd, foo_rd, foo_type, settings, remote, team_actor):
    settings.ANSIBLE_BASE_ALLOW_TEAM_ORG_PERMS = True
    settings.ANSIBLE_BASE_ALLOW_TEAM_ORG_MEMBER = True
    actor = team if team_actor else rando
    role = foo_rd if remote else org_member_rd
    counts = []
    for size, offset in [(1, 0), (20, 1)]:
        if remote:
            objects = [RemoteObject(foo_type, offset + i + 1, ansible_id=str(uuid4())) for i in range(size)]
        else:
            objects = [Organization.objects.create(name=f'bulk-parent-{offset + i}') for i in range(size)]
            children = [Team.objects.create(name=f'child-{org.pk}', organization=org) for org in objects]
        kwargs = {'team_permissions' if team_actor else 'user_permissions': [(role, actor, obj) for obj in objects]}
        with CaptureQueriesContext(connection) as queries:
            assignments = bulk_give_permissions(**kwargs)
        counts.append(len(queries))
        assert len(assignments) == size
        if not remote:
            child_ids = set(
                RoleEvaluation.objects.filter(
                    role_id__in=[a.object_role_id for a in assignments],
                    content_type_id=DABContentType.objects.get_for_model(Team).pk,
                    codename='view_team',
                ).values_list('object_id', flat=True)
            )
            assert child_ids == {child.pk for child in children}
    assert counts[1] <= counts[0] + 2, counts


@pytest.mark.django_db
def test_child_prefetch_is_chunked_and_matches_uncached_evaluations(rando, org_member_rd, monkeypatch):
    monkeypatch.setattr(caching, 'RECOMPUTE_CHUNK_SIZE', 2)
    orgs = [Organization.objects.create(name=f'chunk-parent-{i}') for i in range(5)]
    for org in orgs:
        Team.objects.create(name=f'child-{org.pk}', organization=org)
    with patch.object(caching, '_build_child_ids_cache', wraps=caching._build_child_ids_cache) as build_cache:
        assignments = bulk_give_permissions(user_permissions=[(org_member_rd, rando, org) for org in orgs])
    assert [len(call.args[0]) for call in build_cache.call_args_list] == [2, 2, 1]
    roles = ObjectRole.objects.filter(pk__in=[a.object_role_id for a in assignments])
    evaluations = RoleEvaluation.objects.filter(role__in=roles)
    expected = set(evaluations.values_list('role_id', 'codename', 'content_type_id', 'object_id'))
    evaluations.delete()
    caching.recompute_role_evaluations(roles, prefetch_evaluations=False)
    assert set(evaluations.values_list('role_id', 'codename', 'content_type_id', 'object_id')) == expected


@pytest.mark.django_db
@pytest.mark.parametrize('team_actor', [False, True])
def test_uuid_parent_child_cache_uses_native_ids(organization, rando, team, team_actor):
    parent = UUIDModel.objects.create(organization=organization)
    child = ManualExtraUUIDModel.objects.create(uuidmodel_ptr=parent)
    role = RoleDefinition.objects.create_from_permissions(
        name='UUID parent child viewer',
        permissions=['view_manualextrauuidmodel'],
        content_type=DABContentType.objects.get_for_model(UUIDModel),
    )
    actor = team if team_actor else rando
    kwargs = {'team_permissions' if team_actor else 'user_permissions': [(role, actor, parent)]}
    [assignment] = bulk_give_permissions(**kwargs)
    assert RoleEvaluationUUID.objects.filter(
        role_id=assignment.object_role_id,
        content_type_id=DABContentType.objects.get_for_model(ManualExtraUUIDModel).pk,
        codename='view_manualextrauuidmodel',
        object_id=child.pk,
    ).exists()
