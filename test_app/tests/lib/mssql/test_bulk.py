"""Tests for ansible_base.lib.mssql.bulk — transparent MS SQL Server bulk writes."""

import contextlib
import re
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import Mock, call

import pytest
from django.db import DataError, IntegrityError, connection
from django.db.models import QuerySet
from django.db.models.signals import post_save, pre_save

from ansible_base.lib.mssql import bulk as bulk_module
from ansible_base.lib.mssql.bulk import MSSQLSafeQuerySet
from ansible_base.lib.mssql.bulk import bulk_create as bulk_create_function
from test_app.models import ExampleEvent


def make_connection(*, vendor="microsoft", can_return_rows=True, supports_ignore_conflicts=False):
    return SimpleNamespace(
        vendor=vendor,
        features=SimpleNamespace(
            can_return_rows_from_bulk_insert=can_return_rows,
            supports_ignore_conflicts=supports_ignore_conflicts,
        ),
        needs_rollback=False,
    )


def make_queryset(monkeypatch, *, using="default", **connection_kwargs):
    fake = make_connection(**connection_kwargs)
    monkeypatch.setattr(bulk_module, "connections", {"default": fake, "replica": fake})
    queryset = MSSQLSafeQuerySet(model=ExampleEvent, using=using)
    queryset._prepare_for_bulk_create = Mock()
    return queryset, fake


def patch_savepoints(monkeypatch, savepoint_ids):
    savepoint = Mock(side_effect=savepoint_ids)
    commit = Mock()
    rollback = Mock()
    monkeypatch.setattr(bulk_module.transaction, "savepoint", savepoint)
    monkeypatch.setattr(bulk_module.transaction, "savepoint_commit", commit)
    monkeypatch.setattr(bulk_module.transaction, "savepoint_rollback", rollback)
    return savepoint, commit, rollback


def patch_atomic(monkeypatch):
    """Replace transaction.atomic with a no-op context manager.

    The ignore-conflicts retry path runs each attempt inside transaction.atomic;
    these tests are not marked django_db, so the real atomic block must not
    touch a database connection. The savepoint/rollback bookkeeping inside
    atomic is Django's own and is covered by the live tests.
    """
    atomic = Mock(side_effect=lambda *args, **kwargs: contextlib.nullcontext())
    monkeypatch.setattr(bulk_module.transaction, "atomic", atomic)
    return atomic


def patch_super_bulk_create(monkeypatch, **kwargs):
    """Patch QuerySet.bulk_create (what MSSQLSafeQuerySet.bulk_create delegates to)."""
    spy = Mock(**kwargs)
    monkeypatch.setattr(QuerySet, "bulk_create", spy)
    return spy


def make_event(name="evt", pk=None):
    return ExampleEvent(id=pk, name=name)


def test_bulk_create_delegates_to_super_on_postgres(monkeypatch):
    queryset, _ = make_queryset(monkeypatch, vendor="postgresql", supports_ignore_conflicts=True)
    spy = patch_super_bulk_create(monkeypatch, return_value=[])
    objs = [make_event("a")]

    queryset.bulk_create(objs, batch_size=7, ignore_conflicts=True)

    spy.assert_called_once_with(objs, batch_size=7, ignore_conflicts=True)


def test_bulk_create_delegates_to_super_when_ignore_conflicts_supported(monkeypatch):
    "mssql-django turns ignore_conflicts support on in a future version: no interception."
    queryset, _ = make_queryset(monkeypatch, supports_ignore_conflicts=True)
    spy = patch_super_bulk_create(monkeypatch, return_value=[])
    objs = [make_event("a")]

    queryset.bulk_create(objs, ignore_conflicts=True)

    spy.assert_called_once_with(objs, batch_size=None, ignore_conflicts=True)


def test_bulk_create_microsoft_without_ignore_conflicts_uses_super(monkeypatch):
    "With return_rows_bulk_insert on (PR 2 default) the plain path needs no help."
    queryset, _ = make_queryset(monkeypatch, can_return_rows=True)
    spy = patch_super_bulk_create(monkeypatch, return_value=[])
    objs = [make_event("a")]

    queryset.bulk_create(objs, ignore_conflicts=False)

    spy.assert_called_once_with(objs, batch_size=None, ignore_conflicts=False)


def test_bulk_create_update_conflicts_not_special_cased(monkeypatch):
    "update_conflicts is unsupported on mssql-django; Django's own NotSupportedError must surface."
    queryset, _ = make_queryset(monkeypatch, supports_ignore_conflicts=False)
    spy = patch_super_bulk_create(monkeypatch, side_effect=NotImplementedError("django decides"))
    objs = [make_event("a")]

    with pytest.raises(NotImplementedError):
        queryset.bulk_create(objs, update_conflicts=True, unique_fields=["name"], update_fields=["name"])

    spy.assert_called_once()


def test_bulk_create_ignoring_conflicts_recovers_insertable_rows_after_batch_failure(monkeypatch):
    queryset, fake = make_queryset(monkeypatch, can_return_rows=True, supports_ignore_conflicts=False)
    atomic = patch_atomic(monkeypatch)
    spy = patch_super_bulk_create(monkeypatch, side_effect=IntegrityError("(2627) batch conflicted"))
    duplicate = make_event("dup")
    fresh = make_event("fresh")
    queryset._insert = Mock(side_effect=[IntegrityError("(2601) duplicate"), [(88,)]])

    result = queryset.bulk_create([duplicate, fresh], ignore_conflicts=True)

    spy.assert_called_once_with([duplicate, fresh], batch_size=None, ignore_conflicts=False)
    assert result == [fresh]
    assert fresh.id == 88
    # one outer all-or-nothing atomic, one for the batch attempt, one per row
    assert atomic.call_count == 4
    assert all(c == call(using="default") for c in atomic.call_args_list)


def test_bulk_create_ignoring_conflicts_bisects_instead_of_degrading_to_per_row(monkeypatch):
    """AAP-102750: one conflict must not demote the whole batch to single-row
    inserts. A failed batch splits in half and each half retries as a multi-row
    statement; only rows that conflict at singleton size are skipped."""
    queryset, _ = make_queryset(monkeypatch, can_return_rows=True, supports_ignore_conflicts=False)
    patch_atomic(monkeypatch)
    objs = [make_event(f"evt-{i}") for i in range(8)]
    first_half, second_half = objs[:4], objs[4:]
    spy = patch_super_bulk_create(
        monkeypatch,
        side_effect=[
            IntegrityError("(2627) batch conflicted"),
            first_half,
            IntegrityError("(2601) second half conflicted"),
            second_half[:2],
            second_half[2:],
        ],
    )
    queryset._insert = Mock()

    result = queryset.bulk_create(objs, ignore_conflicts=True)

    assert result == objs
    # whole batch, then the successful half, then the failed half's two quarters
    assert spy.call_count == 5
    # the defining assertion: no per-row inserts at all
    queryset._insert.assert_not_called()


def test_bulk_create_ignoring_conflicts_skips_conflicting_singletons_during_bisection(monkeypatch):
    """Bisection bottoms out at singletons: a row that still conflicts on its
    own is the conflicting row and is skipped; its batch-mates insert."""
    queryset, _ = make_queryset(monkeypatch, can_return_rows=True, supports_ignore_conflicts=False)
    patch_atomic(monkeypatch)
    a, b, c, d = (make_event(name) for name in "abcd")
    spy = patch_super_bulk_create(
        monkeypatch,
        side_effect=[
            IntegrityError("(2627) batch conflicted"),
            IntegrityError("(2601) first half conflicted"),
            [c, d],
        ],
    )
    queryset._insert = Mock(side_effect=[[(1,)], IntegrityError("(2601) duplicate")])

    result = queryset.bulk_create([a, b, c, d], ignore_conflicts=True)

    assert result == [a, c, d]
    assert a.id == 1
    assert b.id is None
    # whole batch, failed first half, successful second half; singletons go through _insert
    assert spy.call_count == 3
    assert queryset._insert.call_count == 2


def test_bulk_create_ignoring_conflicts_recovers_insertable_rows_after_numberless_batch_failure(monkeypatch):
    """The mssql_python driver reports a multi-row INSERT's duplicate key with
    no native error number (AAP-103941); the batch must still be retried by
    bisection, skipping only the rows that conflict at singleton size."""
    queryset, fake = make_queryset(monkeypatch, can_return_rows=True, supports_ignore_conflicts=False)
    patch_atomic(monkeypatch)
    message = (
        "Driver Error: Integrity constraint violation; DDBC Error: [Microsoft][SQL Server]Violation of UNIQUE KEY constraint '{}'. "
        "Cannot insert duplicate key in object 'dbo.test_app_exampleevent'. The duplicate key value is (taken)."
    )
    spy = patch_super_bulk_create(monkeypatch, side_effect=IntegrityError(message.format("batch")))
    objs = [make_event("a"), make_event("taken"), make_event("b"), make_event("taken")]
    queryset._insert = Mock(side_effect=[[(1,)], IntegrityError(message.format("row")), [(2,)], IntegrityError(message.format("row"))])

    result = queryset.bulk_create(objs, ignore_conflicts=True)

    # the whole batch, then each 2-row half retried before splitting to singletons
    assert spy.call_count == 3
    assert spy.call_args_list[0] == call(objs, batch_size=None, ignore_conflicts=False)
    assert result == [objs[0], objs[2]]
    assert [obj.id for obj in objs] == [1, None, 2, None]


def test_bulk_create_ignoring_conflicts_reraises_non_unique_integrity_errors(monkeypatch):
    "A foreign-key or check-constraint violation (547) is not a duplicate key; it must raise."
    queryset, _ = make_queryset(monkeypatch, can_return_rows=True, supports_ignore_conflicts=False)
    patch_atomic(monkeypatch)
    patch_super_bulk_create(monkeypatch, side_effect=IntegrityError("(547) INSERT conflicted with the FOREIGN KEY constraint"))

    obj = make_event("a")

    with pytest.raises(IntegrityError, match="547"):
        queryset.bulk_create([obj], ignore_conflicts=True)


def test_bulk_create_ignoring_conflicts_reraises_non_unique_errors_during_bisection(monkeypatch):
    "A non-duplicate IntegrityError surfacing inside a bisection fragment propagates."
    queryset, _ = make_queryset(monkeypatch, can_return_rows=True, supports_ignore_conflicts=False)
    patch_atomic(monkeypatch)
    objs = [make_event(name) for name in "abcd"]
    spy = patch_super_bulk_create(
        monkeypatch,
        side_effect=[
            IntegrityError("(2627) batch conflicted"),
            IntegrityError("(547) first half conflicted with the FOREIGN KEY constraint"),
        ],
    )
    queryset._insert = Mock()

    with pytest.raises(IntegrityError, match="547"):
        queryset.bulk_create(objs, ignore_conflicts=True)

    # whole batch, then the failing first half
    assert spy.call_count == 2
    queryset._insert.assert_not_called()


def test_bulk_create_attempt_ignoring_conflicts_empty_fragment_returns_no_rows(monkeypatch):
    "The empty-fragment guard returns no rows without touching the database."
    queryset, _ = make_queryset(monkeypatch, can_return_rows=True, supports_ignore_conflicts=False)
    patch_atomic(monkeypatch)
    spy = patch_super_bulk_create(monkeypatch)

    assert queryset._bulk_create_attempt_ignoring_conflicts([], batch_size=None) == []

    spy.assert_not_called()


def test_bulk_create_ignoring_conflicts_propagates_other_errors(monkeypatch):
    "A non-IntegrityError (deadlock, truncation) reaches the caller unchanged."
    queryset, _ = make_queryset(monkeypatch, can_return_rows=True, supports_ignore_conflicts=False)
    patch_atomic(monkeypatch)
    patch_super_bulk_create(monkeypatch, side_effect=DataError("(22001) string or binary data would be truncated"))
    obj = make_event("a")

    with pytest.raises(DataError, match="truncated"):
        queryset.bulk_create([obj], ignore_conflicts=True)


def test_bulk_create_ignoring_conflicts_sets_state_and_pk(monkeypatch):
    "Per-row retry results carry a populated PK and a settled _state, like plain bulk_create."
    queryset, _ = make_queryset(monkeypatch, can_return_rows=True, supports_ignore_conflicts=False)
    patch_atomic(monkeypatch)
    patch_super_bulk_create(monkeypatch, side_effect=IntegrityError("(2627) batch conflicted"))
    obj = make_event("fresh")
    queryset._insert = Mock(return_value=[(88,)])

    result = queryset.bulk_create([obj], ignore_conflicts=True)

    assert result == [obj]
    assert obj.id == 88
    assert obj._state.db == "default"
    assert obj._state.adding is False


def test_bulk_create_per_row_skips_unset_autofield(monkeypatch):
    "Unset AutoField PKs are left to the database, exactly like Django's own bulk paths."
    queryset, _ = make_queryset(monkeypatch, can_return_rows=True, supports_ignore_conflicts=False)
    patch_atomic(monkeypatch)
    patch_super_bulk_create(monkeypatch, side_effect=IntegrityError("(2627) batch conflicted"))
    obj = make_event("fresh")
    queryset._insert = Mock(return_value=[(88,)])

    queryset.bulk_create([obj], ignore_conflicts=True)

    inserted_fields = queryset._insert.call_args.args[1]
    assert inserted_fields == [ExampleEvent._meta.get_field("name")]

    # with the PK set it is included
    obj_with_pk = make_event("named", pk=42)
    queryset._insert.reset_mock()
    queryset.bulk_create([obj_with_pk], ignore_conflicts=True)
    inserted_fields = queryset._insert.call_args.args[1]
    assert ExampleEvent._meta.get_field("id") in inserted_fields


def test_ignore_conflicts_without_row_return_skips_batch_attempt(monkeypatch):
    "When the backend cannot return rows from a batch, go straight to per-row inserts (old return_ids=True path)."
    queryset, _ = make_queryset(monkeypatch, can_return_rows=False, supports_ignore_conflicts=False)
    atomic = patch_atomic(monkeypatch)
    spy = patch_super_bulk_create(monkeypatch)
    obj = make_event("fresh")
    queryset._insert = Mock(return_value=[(88,)])

    result = queryset.bulk_create([obj], ignore_conflicts=True)

    spy.assert_not_called()
    assert result == [obj]
    assert obj.id == 88
    # one outer all-or-nothing atomic plus one for the per-row insert
    assert atomic.call_count == 2
    assert all(c == call(using="default") for c in atomic.call_args_list)


@pytest.mark.parametrize(
    "message,expected",
    [
        ("(2627) Violation of PRIMARY KEY constraint", True),
        ("(2601) Cannot insert duplicate key row", True),
        ("(547) The INSERT statement conflicted with the FOREIGN KEY constraint", False),
        ("(23000) some other integrity failure", False),
        # mssql_python pip-driver messages carry no native error number
        # (AAP-103941): the driver's ddbc_error/driver_error attributes are
        # plain strings, so the SQL Server message text is the only signal.
        (
            "Driver Error: Integrity constraint violation; DDBC Error: [Microsoft][SQL Server]Violation of UNIQUE KEY constraint '_dup_probe_uc'. "
            "Cannot insert duplicate key in object 'dbo._dup_probe'. The duplicate key value is (a).",
            True,
        ),
        (
            "Driver Error: Integrity constraint violation; DDBC Error: [Microsoft][SQL Server]Cannot insert duplicate key row in object "
            "'dbo._dup_probe' with unique index '_dup_probe_ix'. The duplicate key value is (a).",
            True,
        ),
        (
            "Driver Error: Integrity constraint violation; DDBC Error: [Microsoft][SQL Server]Violation of PRIMARY KEY constraint "
            "'PK__dup_prob_3213E83F1A14E395'. Cannot insert duplicate key in object 'dbo._dup_probe'. The duplicate key value is (1).",
            True,
        ),
        (
            "Driver Error: Integrity constraint violation; DDBC Error: [Microsoft][SQL Server]The INSERT statement conflicted with the CHECK constraint "
            '"_dup_probe_cc". The conflict occurred in database "master", table "dbo._dup_probe", column \'id\'.',
            False,
        ),
        (
            "Driver Error: Integrity constraint violation; DDBC Error: [Microsoft][SQL Server]The INSERT statement conflicted with the FOREIGN KEY constraint "
            '"_dup_probe_fk". The conflict occurred in database "master", table "dbo._dup_probe".',
            False,
        ),
        # A number inside a quoted identifier is part of a constraint name,
        # not the native error number: a check constraint named [C(2627)] in
        # a 547 message must not read as a duplicate-key failure.
        (
            "(23000) [23000] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]The INSERT statement conflicted with the CHECK constraint "
            "'C(2627)'. The conflict occurred in database \"master\", table 'dbo._dup_probe', column 'id'. (547)",
            False,
        ),
        (
            "(23000) [23000] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]The INSERT statement conflicted with the CHECK constraint "
            '"C(2601)". The conflict occurred in database "master", column \'id\'. (547)',
            False,
        ),
    ],
)
def test_is_unique_key_violation(message, expected):
    assert bulk_module.is_unique_key_violation(IntegrityError(message)) is expected


def test_is_unique_key_violation_walks_cause_chain():
    "mssql-django may wrap the driver error; the native number can live on the cause."
    cause = IntegrityError("(2601) duplicate key")
    exc = IntegrityError("(23000) wrapper")
    exc.__cause__ = cause

    assert bulk_module.is_unique_key_violation(exc) is True


def test_bulk_create_falls_back_to_savepoints_when_rows_not_returnable(monkeypatch):
    "User opted out of return_rows_bulk_insert: batches of 50, one row per _insert."
    queryset, _ = make_queryset(monkeypatch, can_return_rows=False)
    patch_atomic(monkeypatch)
    savepoint, commit, rollback = patch_savepoints(monkeypatch, ("batch-1", "batch-2"))
    spy = patch_super_bulk_create(monkeypatch)
    # spies on send() — the receiver registry staying unchanged would not
    # prove the signals were not fired
    pre_save_send = Mock()
    post_save_send = Mock()
    monkeypatch.setattr(pre_save, "send", pre_save_send)
    monkeypatch.setattr(post_save, "send", post_save_send)
    objs = [make_event(f"evt-{i}") for i in range(51)]
    next_id = iter(range(1, 52))
    queryset._insert = Mock(side_effect=lambda *args, **kwargs: [(next(next_id),)])

    result = queryset.bulk_create(objs, ignore_conflicts=False)

    spy.assert_not_called()
    assert result == objs
    assert queryset._insert.call_count == 51
    assert savepoint.call_count == 2
    assert commit.call_count == 2
    rollback.assert_not_called()
    assert [obj.id for obj in objs] == list(range(1, 52))
    assert all(obj._state.db == "default" and obj._state.adding is False for obj in objs)
    # per-row _insert fires no signals
    pre_save_send.assert_not_called()
    post_save_send.assert_not_called()


def test_bulk_create_savepoint_fallback_rolls_back_failed_batch(monkeypatch):
    queryset, _ = make_queryset(monkeypatch, can_return_rows=False)
    patch_atomic(monkeypatch)
    _, commit, rollback = patch_savepoints(monkeypatch, ("batch-1",))
    obj = make_event("fresh")
    obj.save = Mock(side_effect=RuntimeError("save must not be called"))
    queryset._insert = Mock(side_effect=RuntimeError("insert failed"))

    with pytest.raises(RuntimeError, match="insert failed"):
        queryset.bulk_create([obj], ignore_conflicts=False)

    obj.save.assert_not_called()
    commit.assert_not_called()
    rollback.assert_called_once_with("batch-1", using="default")


def test_bulk_update_delegates_to_super_on_postgres(monkeypatch):
    queryset, _ = make_queryset(monkeypatch, vendor="postgresql")
    spy = Mock(return_value=2)
    monkeypatch.setattr(QuerySet, "bulk_update", spy)
    objs = [make_event("a", pk=1)]

    queryset.bulk_update(objs, ["name"], batch_size=10)

    spy.assert_called_once_with(objs, ["name"], batch_size=10)


def test_bulk_update_clamps_explicit_batch_size_on_microsoft(monkeypatch):
    "A CASE...WHEN update binds two parameters per field per row plus one pk in the WHERE clause."
    queryset, _ = make_queryset(monkeypatch)
    spy = Mock(return_value=0)
    monkeypatch.setattr(QuerySet, "bulk_update", spy)
    objs = [make_event("a", pk=1)]

    # Django combines all fields into one UPDATE per batch: N rows bind
    # 2 parameters per field (WHEN key + value) plus N pk values in the
    # pk__in filter — 3 fields: (2100 - 100) // (2*3 + 1) = 285
    queryset.bulk_update(objs, ["f1", "f2", "f3"], batch_size=800)
    spy.assert_called_with(objs, ["f1", "f2", "f3"], batch_size=285)

    # a smaller explicit batch is never grown
    queryset.bulk_update(objs, ["f1", "f2", "f3"], batch_size=10)
    spy.assert_called_with(objs, ["f1", "f2", "f3"], batch_size=10)

    # batch_size=None is clamped too: mssql-django's bulk_batch_size halves its
    # row count for same-model fields but NOT for fields inherited from a
    # parent table, so the default batch can exceed the parameter ceiling
    queryset.bulk_update(objs, ["f1", "f2", "f3"], batch_size=None)
    spy.assert_called_with(objs, ["f1", "f2", "f3"], batch_size=285)


def test_function_form_delegates_through_queryset(monkeypatch):
    fake = make_connection(vendor="postgresql", supports_ignore_conflicts=True)
    monkeypatch.setattr(bulk_module, "connections", {"default": fake, "replica": fake})
    spy = patch_super_bulk_create(monkeypatch, return_value=[])
    objs = [make_event("a")]

    bulk_create_function(ExampleEvent, objs, ignore_conflicts=True, using="replica")

    spy.assert_called_once_with(objs, batch_size=None, ignore_conflicts=True)


def test_function_form_resolves_write_router_alias(monkeypatch):
    fake = make_connection(vendor="postgresql", supports_ignore_conflicts=True)
    monkeypatch.setattr(bulk_module, "connections", {"default": fake, "replica": fake})
    seen = {}

    def fake_super_bulk_create(self, objs, **kwargs):
        seen["db"] = self.db
        return []

    monkeypatch.setattr(QuerySet, "bulk_create", fake_super_bulk_create)
    monkeypatch.setattr(bulk_module, "router", SimpleNamespace(db_for_write=Mock(return_value="replica")))

    bulk_create_function(ExampleEvent, [make_event("a")], ignore_conflicts=True)

    assert seen["db"] == "replica"


@pytest.mark.django_db
class TestBulkCreateLive:
    @skipUnless(connection.vendor == "microsoft", "MS SQL Server only: postgres has native ignore_conflicts")
    def test_bulk_create_ignore_conflicts_live(self):
        from test_app.models import ExampleEvent as Event

        Event.objects.create(name="taken")
        fresh = Event(name="fresh-1")
        duplicate = Event(name="taken")

        result = MSSQLSafeQuerySet(model=Event).bulk_create([duplicate, fresh], ignore_conflicts=True)

        assert result == [fresh]
        assert fresh.pk is not None
        assert Event.objects.filter(name__in=["taken", "fresh-1"]).count() == 2

    def test_bulk_create_returns_pks_live(self):
        from test_app.models import ExampleEvent as Event

        objs = [Event(name=f"pk-probe-{i}") for i in range(3)]

        result = MSSQLSafeQuerySet(model=Event).bulk_create(objs)

        assert len(result) == 3
        assert all(obj.pk is not None and obj._state.adding is False for obj in result)

    @skipUnless(connection.vendor == "microsoft", "MS SQL Server only: PostgreSQL FKs are DEFERRABLE, checked at COMMIT")
    @pytest.mark.django_db
    def test_ignore_conflicts_still_raises_non_unique_violations(self, organization):
        """ignore_conflicts means "skip duplicate keys" only. A row that violates
        a foreign key must raise on SQL Server, not be silently dropped with
        bulk_create reporting success. (On PostgreSQL the same row surfaces as an
        IntegrityError at COMMIT — Django's postgres backend creates FKs
        DEFERRABLE INITIALLY DEFERRED — so the error is never lost there either.)"""
        from django.contrib.auth import get_user_model

        from ansible_base.rbac.models import RoleDefinition, RoleUserAssignment

        rd = RoleDefinition.objects.create(name='bulk-fk-rd')
        user = get_user_model().objects.create(username='bulk-fk-user')
        good = RoleUserAssignment(user=user, role_definition=rd, object_id='')
        dangling_fk = RoleUserAssignment(user_id=99999999, role_definition=rd, object_id='')

        with pytest.raises(IntegrityError):
            RoleUserAssignment.objects.bulk_create([good, dangling_fk], ignore_conflicts=True)

    @skipUnless(connection.vendor == "microsoft", "MS SQL Server inline truncation errors")
    @pytest.mark.django_db
    def test_ignore_conflicts_does_not_mask_other_errors(self, organization):
        """A non-IntegrityError inside the ignore-conflicts path (here: a value too
        long for its column) must reach the caller unchanged — the transaction
        bookkeeping must not replace it with a TransactionManagementError."""
        from django.db.transaction import TransactionManagementError

        from ansible_base.rbac.models import ObjectRole, RoleDefinition, RoleEvaluation
        from ansible_base.rbac.permission_registry import permission_registry
        from test_app.models import Inventory

        rd = RoleDefinition.objects.create(name='bulk-trunc-rd')
        inventory = Inventory.objects.create(name='bulk-trunc-inv', organization=organization)
        ct = permission_registry.content_type_model.objects.get_for_model(Inventory)
        object_role = ObjectRole.objects.create(role_definition=rd, content_type=ct, object_id=str(inventory.pk))
        evaluation = RoleEvaluation(role=object_role, codename='x' * 500, content_type_id=ct.id, object_id=inventory.pk)

        with pytest.raises(Exception) as excinfo:
            RoleEvaluation.objects.bulk_create([evaluation], ignore_conflicts=True)

        assert not isinstance(excinfo.value, TransactionManagementError)
        assert 'truncat' in str(excinfo.value).lower()

    @skipUnless(connection.vendor == "microsoft", "MS SQL Server only: postgres has native ignore_conflicts")
    @pytest.mark.django_db(transaction=True)
    def test_ignore_conflicts_fallback_is_all_or_nothing(self, monkeypatch):
        """Without an outer transaction the per-row fallback commits each row as
        it goes, so a later foreign-key error would leave earlier rows committed
        — a native ON CONFLICT DO NOTHING statement is all-or-nothing, so the
        fallback must be too. Uses the trigger-table opt-out (no bulk row
        returns) to reach the per-row path deterministically."""
        from django.contrib.auth import get_user_model

        from ansible_base.rbac.models import RoleDefinition, RoleUserAssignment

        monkeypatch.setattr(connection.features, "can_return_rows_from_bulk_insert", False)

        rd = RoleDefinition.objects.create(name='bulk-atomic-rd')
        user = get_user_model().objects.create(username='bulk-atomic-user')
        good = RoleUserAssignment(user=user, role_definition=rd, object_id='')
        dangling_fk = RoleUserAssignment(user_id=99999999, role_definition=rd, object_id='')

        with pytest.raises(IntegrityError):
            RoleUserAssignment.objects.bulk_create([good, dangling_fk], ignore_conflicts=True)

        assert not RoleUserAssignment.objects.filter(role_definition=rd).exists()

    @skipUnless(connection.vendor == "microsoft", "MS SQL Server only: savepoint fallback is mssql-specific")
    @pytest.mark.django_db(transaction=True)
    def test_savepoint_fallback_is_all_or_nothing(self, monkeypatch):
        """The savepoint-batched fallback releases each batch at its savepoint;
        a failure in a later batch must not leave earlier batches committed."""
        from ansible_base.rbac.models import ObjectRole, RoleDefinition
        from ansible_base.rbac.permission_registry import permission_registry
        from test_app.models import Inventory

        monkeypatch.setattr(connection.features, "can_return_rows_from_bulk_insert", False)

        rd = RoleDefinition.objects.create(name='bulk-sp-atomic-rd')
        ct = permission_registry.content_type_model.objects.get_for_model(Inventory)
        good = [ObjectRole(role_definition=rd, content_type=ct, object_id=str(i)) for i in range(bulk_module._SAVEPOINT_FALLBACK_BATCH)]
        # one row past the first batch, with a dangling role_definition FK
        dangling = ObjectRole(role_definition_id=99999999, content_type=ct, object_id='dangling')

        with pytest.raises(IntegrityError):
            ObjectRole.objects.bulk_create(good + [dangling])

        assert not ObjectRole.objects.filter(role_definition=rd).exists()


# A multi-row VALUES list: "VALUES (...), (...)" — placeholders may render as
# %s or ? depending on the backend, so match only the row-group shape.
_MULTI_ROW_VALUES_RE = re.compile(r"\bVALUES\s*\([^()]*\)(\s*,\s*\([^()]*\))+", re.IGNORECASE)


@contextlib.contextmanager
def capture_inserts(table):
    """Record the row count of every INSERT sent for ``table``.

    Uses connection.execute_wrapper, which sees the SQL exactly as the backend
    sends it. A multi-row statement is a VALUES list on SQL Server and SQLite
    and an UNNEST of per-column arrays on PostgreSQL. Execute-time success
    says nothing about the outcome: with ``OUTPUT INSERTED`` the mssql_python
    driver raises a duplicate-key error only when the returned rows are
    fetched, after execute has returned.
    """
    row_counts = []

    def wrapper(execute, sql, params, many, context):
        if sql.lstrip().upper().startswith("INSERT") and table in sql:
            match = _MULTI_ROW_VALUES_RE.search(sql)
            if match:
                row_counts.append(match.group(0).count("("))
            elif "UNNEST(" in sql.upper():
                # PostgreSQL bulk inserts bind one array per column through
                # INSERT ... SELECT * FROM UNNEST(...) instead of a VALUES list.
                row_counts.append(len(params[0]))
            else:
                row_counts.append(1)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(wrapper):
        yield row_counts


def batch_conflict_warnings(caplog):
    "Warnings the ignore-conflicts fallback logs when it classifies a batch statement's error as a duplicate key."
    return [r for r in caplog.records if r.name == bulk_module.__name__ and r.getMessage().startswith("bulk_create batch conflicted")]


@pytest.mark.django_db
class TestMultiRowInsertIgnoringConflicts:
    """ignore_conflicts against a real multi-row ``INSERT ... VALUES (...), (...)``.

    The vendor-neutral assertions run everywhere, so PostgreSQL's native
    ON CONFLICT DO NOTHING is the reference behavior. On SQL Server the batch
    attempt is one multi-row INSERT (``return_rows_bulk_insert`` is on by
    default); a single conflicting row rejects the whole statement, and the
    duplicate-key detector must classify that statement-level error so the
    bisection fallback can retry in multi-row statements, skipping only the
    rows that conflict at singleton size.
    """

    table = ExampleEvent._meta.db_table

    def names(self, prefix):
        return sorted(ExampleEvent.objects.filter(name__startswith=prefix).values_list("name", flat=True))

    def test_conflict_in_the_middle_of_a_multi_row_insert(self, caplog):
        ExampleEvent.objects.create(name="mr-taken")
        objs = [ExampleEvent(name=name) for name in ("mr-a", "mr-b", "mr-taken", "mr-c", "mr-d")]

        with capture_inserts(self.table) as row_counts:
            MSSQLSafeQuerySet(model=ExampleEvent).bulk_create(objs, ignore_conflicts=True)

        # The first statement is a single multi-row INSERT carrying every row.
        assert row_counts[0] == len(objs)
        if connection.vendor == "microsoft":
            # SQL Server rejects the whole statement on one duplicate; the
            # detector recognizes it, and the fallback bisects (AAP-102750):
            # [a, b] succeeds as a 2-row statement, [taken, c, d] fails and
            # splits into the skipped singleton [taken] and [c, d].
            assert len(batch_conflict_warnings(caplog)) == 1
            assert row_counts[1:] == [2, 3, 1, 2]
            created = [obj for obj in objs if obj.name != "mr-taken"]
            assert all(obj.pk is not None and obj._state.adding is False for obj in created)
        assert self.names("mr-") == ["mr-a", "mr-b", "mr-c", "mr-d", "mr-taken"]

    def test_duplicates_within_one_multi_row_insert(self, caplog):
        "Rows of the same statement conflicting with each other: the first wins, as with ON CONFLICT DO NOTHING."
        objs = [ExampleEvent(name=name) for name in ("dup-x", "dup-y", "dup-x", "dup-z", "dup-y")]

        with capture_inserts(self.table) as row_counts:
            MSSQLSafeQuerySet(model=ExampleEvent).bulk_create(objs, ignore_conflicts=True)

        assert row_counts[0] == len(objs)
        if connection.vendor == "microsoft":
            # bisection: [x, y] succeeds; [x, z, y] fails and splits into the
            # skipped duplicate [x] and [z, y] — which fails again, because y
            # duplicates the first half's y — and splits into [z] and the
            # skipped [y]
            assert len(batch_conflict_warnings(caplog)) == 1
            assert row_counts[1:] == [2, 3, 1, 2, 1, 1]
            assert [obj.pk is not None for obj in objs] == [True, True, False, True, False]
        assert self.names("dup-") == ["dup-x", "dup-y", "dup-z"]

    def test_conflict_in_a_later_multi_row_statement(self, caplog):
        "With batch_size, a conflict in the second statement must neither drop nor duplicate rows of the first."
        ExampleEvent.objects.create(name="mb-taken")
        objs = [ExampleEvent(name=name) for name in ("mb-a", "mb-b", "mb-c", "mb-taken", "mb-d", "mb-e")]

        with capture_inserts(self.table) as row_counts:
            MSSQLSafeQuerySet(model=ExampleEvent).bulk_create(objs, batch_size=3, ignore_conflicts=True)

        assert row_counts[:2] == [3, 3]
        if connection.vendor == "microsoft":
            # The first statement succeeded, but the batch attempt is one
            # savepoint: the second statement's conflict rolls both back, and
            # bisection re-inserts all six rows — [a, b, c] as one statement,
            # then [taken, d, e] splitting into the skipped singleton and [d, e].
            assert len(batch_conflict_warnings(caplog)) == 1
            assert row_counts[2:] == [3, 3, 1, 2]
        assert self.names("mb-") == ["mb-a", "mb-b", "mb-c", "mb-d", "mb-e", "mb-taken"]

    @skipUnless(connection.vendor == "microsoft", "MS SQL Server only: PostgreSQL FKs are DEFERRABLE, checked at COMMIT")
    @pytest.mark.django_db(transaction=True)
    def test_multi_row_insert_with_duplicate_and_foreign_key_violation_raises(self):
        """A multi-row INSERT mixing a duplicate key (unique filtered index,
        error 2601) with a dangling foreign key must raise and leave nothing
        committed: whichever error SQL Server reports for the statement, the
        FK row is never skipped as a conflict."""
        from django.contrib.auth import get_user_model

        from ansible_base.rbac.models import RoleDefinition, RoleUserAssignment

        rd = RoleDefinition.objects.create(name='bulk-mr-fk-rd')
        user = get_user_model().objects.create(username='bulk-mr-fk-user')
        other = get_user_model().objects.create(username='bulk-mr-fk-other')
        RoleUserAssignment.objects.create(user=user, role_definition=rd, object_id='')
        objs = [
            RoleUserAssignment(user=other, role_definition=rd, object_id=''),
            RoleUserAssignment(user=user, role_definition=rd, object_id=''),  # duplicate global assignment
            RoleUserAssignment(user_id=99999999, role_definition=rd, object_id=''),  # dangling FK
        ]

        with capture_inserts(RoleUserAssignment._meta.db_table) as row_counts:
            with pytest.raises(IntegrityError):
                RoleUserAssignment.objects.bulk_create(objs, ignore_conflicts=True)

        assert row_counts[0] == len(objs)
        assert list(RoleUserAssignment.objects.filter(role_definition=rd).values_list("user_id", flat=True)) == [user.id]


class TestManagerAttachment:
    "Task 2: the shared bases hand every model a bulk-safe default manager."

    SAFE_MANAGER_MODELS = [
        ("dab_activitystream", "Entry"),
        ("dab_authentication", "Authenticator"),
        ("dab_authentication", "AuthenticatorMap"),
        ("dab_feature_flags", "AAPFlag"),
        ("dab_oauth2_provider", "OAuth2AccessToken"),
        ("dab_oauth2_provider", "OAuth2Application"),
        ("dab_oauth2_provider", "OAuth2IDToken"),
        ("dab_oauth2_provider", "OAuth2RefreshToken"),
        ("dab_rbac", "ObjectRole"),
        ("dab_rbac", "RoleEvaluation"),
        ("dab_rbac", "RoleEvaluationUUID"),
        ("dab_rbac", "RoleUserAssignment"),
        ("dab_rbac", "RoleTeamAssignment"),
        ("dab_rbac", "DABPermission"),
        ("dab_rbac", "DABContentType"),
        ("dab_rbac", "RoleDefinition"),
        ("dab_resource_registry", "Resource"),
    ]

    @pytest.mark.parametrize("app_label,model_name", SAFE_MANAGER_MODELS)
    def test_models_dispatch_bulk_writes_through_mssql_safe_queryset(self, app_label, model_name):
        from django.apps import apps

        model = apps.get_model(app_label, model_name)
        # a subclass is fine (RoleDefinition adds a delete() override); what
        # matters is that bulk writes dispatch through the mssql-safe queryset
        assert issubclass(model.objects.get_queryset().__class__, MSSQLSafeQuerySet), f"{app_label}.{model_name}"

    def test_abstract_dab_user_manager_unchanged(self):
        "Users are never bulk-written with ignore_conflicts; UserManager stays."
        from django.contrib.auth import get_user_model

        assert get_user_model().objects.get_queryset().__class__ is not MSSQLSafeQuerySet

    def test_custom_manager_methods_survive(self):
        "Subclassing MSSQLSafeManager does not displace the rbac managers' own methods."
        from ansible_base.rbac.models import DABContentType, DABPermission, RoleDefinition

        assert hasattr(DABPermission.objects, "load_remote_objects")
        assert hasattr(DABContentType.objects, "clear_cache")
        assert hasattr(RoleDefinition.objects, "give_creator_permissions")

    def test_mssql_safe_manager_not_serialized_into_migrations(self):
        from ansible_base.lib.mssql.bulk import MSSQLSafeManager

        assert MSSQLSafeManager.use_in_migrations is False


class TestMigrationUtils:
    """give_permissions runs inside migrations, where apps.get_model returns
    historical models with plain managers — the attached MSSQLSafeManager is
    unreachable there, so the migration utils must use the function form."""

    @pytest.mark.django_db
    def test_give_permissions_ignores_conflicts_through_historical_models(self):
        from django.apps import apps as global_apps
        from django.contrib.auth import get_user_model
        from django.db.migrations.state import ProjectState

        from ansible_base.rbac import permission_registry
        from ansible_base.rbac.migrations import _utils
        from ansible_base.rbac.models import RoleDefinition, RoleUserAssignment
        from test_app.models import Inventory, Organization

        organization = Organization.objects.create(name='mig-utils-org')
        inventory = Inventory.objects.create(name='mig-utils-inv', organization=organization)
        rd = RoleDefinition.objects.create_from_permissions(
            permissions=['view_inventory'],
            name='mig-utils-view-inv',
            content_type=permission_registry.content_type_model.objects.get_for_model(Inventory),
        )
        user = get_user_model().objects.create(username='mig-utils-user')
        object_role = rd.give_permission(user, inventory).object_role
        assert RoleUserAssignment.objects.filter(user=user, object_role=object_role).count() == 1

        state_apps = ProjectState.from_apps(global_apps).apps
        historical_manager = state_apps.get_model('dab_rbac', 'RoleUserAssignment').objects
        assert historical_manager.get_queryset().__class__ is not MSSQLSafeQuerySet

        # migration context only ever sees historical instances, so fetch rd and user through it
        historical_rd = state_apps.get_model('dab_rbac', 'RoleDefinition').objects.get(pk=rd.pk)
        historical_user = state_apps.get_model('test_app', 'User').objects.get(pk=user.pk)

        # replaying the assignment through migration context must not raise
        _utils.give_permissions(
            state_apps, historical_rd, users=[historical_user], object_id=object_role.object_id, content_type_id=object_role.content_type_id
        )
        assert RoleUserAssignment.objects.filter(user=user, object_role=object_role).count() == 1


def test_bulk_create_positional_arguments_follow_django_order(monkeypatch):
    """The override must keep Django's positional order (update_fields before
    unique_fields) so a positional call binds the conflict target and the
    updated fields the way callers of stock bulk_create expect."""
    queryset, _ = make_queryset(monkeypatch)
    spy = patch_super_bulk_create(monkeypatch, return_value=[])
    objs = [make_event("a")]

    # Django's signature order: (objs, batch_size, ignore_conflicts, update_conflicts, update_fields, unique_fields)
    queryset.bulk_create(objs, None, False, False, ["updated"], ["unique"])

    spy.assert_called_once_with(objs, batch_size=None, ignore_conflicts=False, update_conflicts=False, update_fields=["updated"], unique_fields=["unique"])


def test_bulk_create_resolves_the_write_database(monkeypatch):
    """QuerySet.db routes through db_for_read until _for_write is set, and
    stock bulk_create sets it before resolving its connection; the override
    must do the same so its fallback transactions and inserts run on the write
    database rather than a read replica."""
    from django.db import router

    class ReadReplicaRouter:
        def db_for_read(self, model, **hints):
            return "replica"

        def db_for_write(self, model, **hints):
            return "default"

    monkeypatch.setattr(bulk_module, "connections", {"default": make_connection(vendor="microsoft"), "replica": make_connection(vendor="postgresql")})
    monkeypatch.setattr(router, "routers", [ReadReplicaRouter()])
    atomic = patch_atomic(monkeypatch)
    spy = patch_super_bulk_create(monkeypatch, return_value=[])
    queryset = MSSQLSafeQuerySet(model=ExampleEvent)
    queryset._prepare_for_bulk_create = Mock()
    objs = [make_event("a")]

    assert queryset.bulk_create(objs, ignore_conflicts=True) == []

    # the mssql ignore-conflicts emulation ran (the stock call is made with
    # ignore_conflicts disabled), and its transaction opened on the write database
    spy.assert_called_once_with(objs, batch_size=None, ignore_conflicts=False)
    atomic.assert_called_with(using="default")


def test_bulk_create_explicit_false_update_conflicts_uses_safe_path(monkeypatch):
    """update_conflicts=False is stock Django's default value, so passing it
    explicitly (e.g. forwarded **kwargs) must behave like omitting it: the
    mssql ignore-conflicts emulation runs instead of delegating the
    ignore_conflicts request to a backend that does not support it."""
    queryset, _ = make_queryset(monkeypatch, supports_ignore_conflicts=False)
    patch_atomic(monkeypatch)
    spy = patch_super_bulk_create(monkeypatch, return_value=[])
    objs = [make_event("a")]

    assert queryset.bulk_create(objs, ignore_conflicts=True, update_conflicts=False) == []

    spy.assert_called_once_with(objs, batch_size=None, ignore_conflicts=False)


def test_bulk_create_rejects_nonpositive_batch_size(monkeypatch):
    """The fallback paths never call stock bulk_create, so its up-front
    batch_size validation must be mirrored here — the savepoint fallback
    otherwise silently ignores a bad batch_size in favor of fixed batches."""
    queryset, _ = make_queryset(monkeypatch, can_return_rows=False)
    patch_atomic(monkeypatch)
    patch_savepoints(monkeypatch, ())
    obj = make_event("a")

    with pytest.raises(ValueError, match="Batch size must be a positive integer."):
        queryset.bulk_create([obj], batch_size=0)


def test_bulk_create_rejects_multi_table_inheritance(monkeypatch):
    """The fallback paths never call stock bulk_create, so its up-front
    multi-table-inheritance validation must be mirrored here: an MTI model
    fails with Django's clear ValueError instead of a confusing FK/NOT NULL
    error from the per-row fallback."""
    from test_app.models import Inventory

    queryset, _ = make_queryset(monkeypatch, can_return_rows=False)
    patch_atomic(monkeypatch)
    patch_savepoints(monkeypatch, ())
    # stand in for a model with a concrete (non-proxy) parent
    monkeypatch.setattr(ExampleEvent._meta, "all_parents", (Inventory,), raising=False)
    obj = make_event("a")

    with pytest.raises(ValueError, match="Can't bulk create a multi-table inherited model"):
        queryset.bulk_create([obj])


def test_bulk_update_rejects_nonpositive_batch_size(monkeypatch):
    """The mssql clamp runs before stock bulk_update, so its batch_size
    validation must be mirrored here — a batch_size of 0 is falsy and would
    otherwise be silently replaced with the max batch."""
    queryset, _ = make_queryset(monkeypatch)
    spy = Mock(return_value=0)
    monkeypatch.setattr(QuerySet, "bulk_update", spy)
    obj = make_event("a", pk=1)

    with pytest.raises(ValueError, match="Batch size must be a positive integer."):
        queryset.bulk_update([obj], ["f1"], batch_size=0)

    with pytest.raises(ValueError, match="Batch size must be a positive integer."):
        queryset.bulk_update([obj], ["f1"], batch_size=-1)

    spy.assert_not_called()
