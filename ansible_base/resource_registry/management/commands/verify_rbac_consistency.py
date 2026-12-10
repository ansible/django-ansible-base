"""
Verify RBAC / resource-registry consistency against a catalog of invariants.

This is the detection-side counterpart to ``fix_stale_ansible_ids``: it makes
"silent" RBAC corruption - the class of corruption behind AAP-105402 -
observable. It never repairs anything, and it is read-only.

Phase 1 checks are local-only and run offline (no cross-service calls):

  N1  organization/team-scoped object assignments with a NULL
      ``object_ansible_id`` - the artifact created by the gateway import
      after a 2.4->2.6 upgrade, and the root of the AAP-105402 incident
  N7  assignments whose target does not resolve cleanly in the local
      resource registry:

        N7a  ``object_ansible_id`` points at no Resource row (phantom target)
        N7b  the Resource row exists but its content type disagrees with the
             assignment's role content type (the AAP-87798 signature)
        N7c  ``object_id`` holds a UUID for a model whose primary key is not
             a UUID - the raw AAP-87798 corruption shape

Note: duplicate ``ansible_id`` values within one database are prevented by
the UNIQUE constraint on ``Resource.ansible_id`` (schema-enforced); the
surviving identity-drift corruption - the same natural object resolving to
different ansible_ids across services - is covered by the Phase 2 manifest
checks.

Planned later phases add cross-service checks (registry drift against the
gateway manifest, sync convergence, flap detection) behind the same entry
point.

Usage::

    awx-manage verify_rbac_consistency          # human-readable report
    awx-manage verify_rbac_consistency --json   # machine-readable, for CI

Exits non-zero if any invariant is violated.
"""

import json
import logging
import uuid
from dataclasses import dataclass, field

from django.apps import apps
from django.core.management.base import BaseCommand, CommandError
from django.db import models as db_models

from ansible_base.rbac.models import RoleTeamAssignment, RoleUserAssignment
from ansible_base.resource_registry.models import Resource

logger = logging.getLogger("ansible_base.resource_registry.verify_rbac_consistency")

# Models whose integer primary keys are meaningless across services - the
# same predicate role_sync_utils.get_content_object uses to prefer registry
# (UUID) resolution for these types.
SHARED_CONTENT_MODELS = ("organization", "team")

SAMPLE_LIMIT = 10

# (app_label, model) -> pk field is a UUIDField?
_uuid_pk_cache: dict[tuple[str, str], bool] = {}


def _has_uuid_pk(app_label: str, model_name: str) -> bool:
    key = (app_label, model_name)
    if key not in _uuid_pk_cache:
        try:
            model = apps.get_model(app_label, model_name)
            _uuid_pk_cache[key] = isinstance(model._meta.pk, db_models.UUIDField)
        except LookupError:
            # Unknown model - a wrong-type target will be caught by N7b/N7c
            _uuid_pk_cache[key] = True
    return _uuid_pk_cache[key]


@dataclass
class InvariantResult:
    invariant_id: str
    summary: str
    violation_details: list[str] = field(default_factory=list)
    total_violations: int = 0

    @property
    def passed(self) -> bool:
        return self.total_violations == 0

    def to_json(self) -> dict:
        return {
            "invariant": self.invariant_id,
            "summary": self.summary,
            "passed": self.passed,
            "violations": self.violation_details[:SAMPLE_LIMIT],
            "total_violations": self.total_violations,
        }


class Command(BaseCommand):
    help = "Verify RBAC and resource-registry consistency against a catalog of invariants. " "Read-only; exits non-zero if any invariant is violated."

    def add_arguments(self, parser):
        parser.add_argument(
            "--json",
            action="store_true",
            dest="as_json",
            help="Emit a machine-readable JSON report instead of human-readable output.",
        )

    # ------------------------------------------------------------------
    # invariant N1: org/team-scoped assignments with NULL object_ansible_id
    # ------------------------------------------------------------------

    def _n1_null_object_ansible_id(self) -> InvariantResult:
        result = InvariantResult(
            "N1",
            "organization/team-scoped object assignments with NULL object_ansible_id",
        )
        for assignment_model in (RoleUserAssignment, RoleTeamAssignment):
            rows = (
                assignment_model.objects.filter(
                    object_ansible_id__isnull=True,
                    object_id__isnull=False,
                    content_type__model__in=SHARED_CONTENT_MODELS,
                )
                .values("id", "content_type__app_label", "content_type__model", "object_id", "role_definition__name")
                .order_by("id")
            )
            for row in rows:
                if result.total_violations < SAMPLE_LIMIT:
                    result.violation_details.append(
                        f"{assignment_model.__name__} id={row['id']} role={row['role_definition__name']!r} "
                        f"target={row['content_type__app_label']}.{row['content_type__model']} pk={row['object_id']}"
                    )
                result.total_violations += 1
        return result

    # ------------------------------------------------------------------
    # invariant N7: assignment targets must resolve cleanly in the registry
    # ------------------------------------------------------------------

    def _n7_target_resolution(self) -> list[InvariantResult]:
        results = [
            InvariantResult("N7a", "assignment object_ansible_id points at no Resource row"),
            InvariantResult("N7b", "assignment target Resource has a wrong content type"),
            InvariantResult("N7c", "assignment object_id is a UUID on a non-UUID-pk model"),
        ]
        by_id = {r.invariant_id: r for r in results}

        for assignment_model in (RoleUserAssignment, RoleTeamAssignment):
            rows = list(
                assignment_model.objects.values("id", "object_ansible_id", "object_id", "content_type__app_label", "content_type__model").order_by("id")
            )
            ansible_ids = {row["object_ansible_id"] for row in rows if row["object_ansible_id"] is not None}
            resource_types: dict = {}
            if ansible_ids:
                for aid, app_label, model_name in Resource.objects.filter(ansible_id__in=ansible_ids).values_list(
                    "ansible_id", "content_type__app_label", "content_type__model"
                ):
                    # same ansible_id claimed by several Resource rows -> content type is
                    # ambiguous; N3 covers that shape separately
                    resource_types[aid] = (app_label, model_name)
            for row in rows:
                app_label, model_name = row["content_type__app_label"], row["content_type__model"]
                result = None
                if row["object_ansible_id"] is not None:
                    resource_ct = resource_types.get(row["object_ansible_id"])
                    if resource_ct is None:
                        result = by_id["N7a"]
                    elif (resource_ct[0], resource_ct[1]) != (app_label, model_name):
                        result = by_id["N7b"]
                if result is None and row["object_id"]:
                    if not _has_uuid_pk(app_label, model_name):
                        try:
                            uuid.UUID(str(row["object_id"]))
                        except (ValueError, TypeError, AttributeError):
                            pass
                        else:
                            result = by_id["N7c"]
                if result is not None:
                    if result.total_violations < SAMPLE_LIMIT:
                        detail = f"{assignment_model.__name__} id={row['id']} role target=" f"{app_label}.{model_name} object_id={row['object_id']}"
                        if row["object_ansible_id"] is not None:
                            detail += f" object_ansible_id={row['object_ansible_id']}"
                        if result.invariant_id == "N7b":
                            detail += (
                                f" but Resource content type is {resource_types[row['object_ansible_id']][0]}.{resource_types[row['object_ansible_id']][1]}"
                            )
                        result.violation_details.append(detail)
                    result.total_violations += 1
        return results

    # ------------------------------------------------------------------
    # reporting
    # ------------------------------------------------------------------

    def _print_result(self, result: InvariantResult) -> None:
        if result.passed:
            self.stdout.write(self.style.SUCCESS(f"  {result.invariant_id}: PASS"))
            return
        self.stdout.write(self.style.WARNING(f"  {result.invariant_id}: FAIL - {result.total_violations} violation(s)"))
        for detail in result.violation_details[:SAMPLE_LIMIT]:
            self.stdout.write(f"    - {detail}")
        hidden = result.total_violations - len(result.violation_details[:SAMPLE_LIMIT])
        if hidden > (SAMPLE_LIMIT - len(result.violation_details)):
            self.stdout.write(f"    - ... and {result.total_violations - SAMPLE_LIMIT} more")

    def handle(self, *args, **options):
        results: list[InvariantResult] = [
            self._n1_null_object_ansible_id(),
            *self._n7_target_resolution(),
        ]
        failed = [r for r in results if not r.passed]

        if options["as_json"]:
            report = {"passed": not failed, "results": [r.to_json() for r in results]}
            self.stdout.write(json.dumps(report, indent=2, default=str))

        self.stdout.write("Verifying RBAC / resource-registry consistency")
        for result in results:
            self.stdout.write(f"Checking {result.invariant_id} ({result.summary})")
            self._print_result(result)

        if failed:
            raise CommandError(
                f"Verification failed: {len(failed)} of {len(results)} invariant checks violated ({', '.join(r.invariant_id for r in failed)}). "
                "See details above; see fix_stale_ansible_ids for applicable repairs."
            )
        self.stdout.write(self.style.SUCCESS(f"All {len(results)} invariant checks passed"))
