"""Transparent MS SQL Server bulk-write compatibility for Django QuerySets.

SQL Server (via mssql-django) lacks native ``ignore_conflicts`` support for
``bulk_create``, and multi-row inserts cannot always return generated primary
keys. This module provides ``MSSQLSafeQuerySet``, a QuerySet whose
``bulk_create``/``bulk_update`` fall back to batch-then-bisection inserts (and
per-row inserts when generated primary keys must be returned without bulk row
returns) and batch clamping on SQL Server while delegating to stock Django
everywhere else.

Attach ``MSSQLSafeManager`` (built from this QuerySet) as ``objects`` on the
shared abstract model bases so application code keeps writing plain ORM calls;
``bulk_create()`` below is the same logic in function form, for migration
utilities only — Django swaps historical models' managers for a plain
``Manager``, so migrations cannot reach the queryset override.
"""

import logging
import re

from django.db import DEFAULT_DB_ALIAS, IntegrityError, connections, models, router, transaction

from ansible_base.lib.mssql.params import SQL_SERVER_MAX_QUERY_PARAMETERS, SQL_SERVER_QUERY_PARAMETER_HEADROOM

logger = logging.getLogger(__name__)

# Rows per savepoint-batched fallback when the backend cannot return rows from
# a multi-row insert (ported from the original SQL Server support work).
_SAVEPOINT_FALLBACK_BATCH = 50

# SQL Server native error numbers for duplicate-key failures:
# 2627 = unique constraint violation, 2601 = unique index violation.
# Other integrity errors (foreign key 547, check constraints) must not be
# swallowed by ignore_conflicts — PostgreSQL's ON CONFLICT DO NOTHING only
# skips unique conflicts, and the two vendors must agree.
_UNIQUE_KEY_ERROR_NUMBERS = frozenset((2627, 2601))
_NATIVE_ERROR_NUMBER_RE = re.compile(r"\((\d+)\)")
# SQL Server quotes identifiers in message text ('name' or "name"); a number
# inside those quotes is part of a constraint/table/column name — e.g. a check
# constraint named [C(2627)] in a 547 message — not the native error number,
# so the number scan skips quoted segments (the message-shape patterns below
# are unaffected: their skeletons live outside any quotes).
_QUOTED_SEGMENT_RE = re.compile(r"'[^']*'|\"[^\"]*\"")

# The mssql_python pip driver (the stack components install when the runtime
# image carries no system MS ODBC driver) exposes no structured error
# information — its ddbc_error/driver_error attributes are plain strings —
# so its messages carry no "(2627)"/"(2601)" numbers. The SQL Server message
# text is the only signal there. These patterns match the English message
# shapes for the two duplicate-key failures and nothing else: check- and
# foreign-key violations read "The INSERT statement conflicted with the
# CHECK/FOREIGN KEY constraint ...", which matches neither pattern. A server
# configured with a non-English message language defeats this match (and the
# numbers above keep working on pyodbc-based stacks).
_UNIQUE_KEY_MESSAGE_RES = (
    re.compile(r"Violation of UNIQUE KEY constraint"),
    re.compile(r"Violation of PRIMARY KEY constraint"),
    re.compile(r"Cannot insert duplicate key row in object .+ with unique index"),
)


def _text_has_unique_key_error_number(text: str) -> bool:
    """True when the native duplicate-key error number appears in unquoted text.

    _QUOTED_SEGMENT_RE.split drops the quoted spans, leaving the unquoted
    segments — the native number "(2627)"/"(2601)" and the unquoted
    duplicate-key value "(2627)" both live there; the latter only ever
    appears in actual duplicate-key messages.
    """
    for segment in _QUOTED_SEGMENT_RE.split(text):
        for match in _NATIVE_ERROR_NUMBER_RE.finditer(segment):
            if int(match.group(1)) in _UNIQUE_KEY_ERROR_NUMBERS:
                return True
    return False


def is_unique_key_violation(exc: BaseException) -> bool:
    """True when a SQL Server IntegrityError is a duplicate-key failure.

    Public name for components that need to classify IntegrityErrors raised
    outside this module's bulk paths — e.g. AWX's callback receiver treating
    a duplicate job event as already-stored. Two detection mechanisms, tried
    in order against the exception and its cause chain: the native error
    number inside message text ("(2627)" / "(2601)", the pyodbc path) and
    the English message shapes the mssql_python driver emits (AAP-103941).
    """
    error: BaseException | None = exc
    while error is not None:
        for arg in getattr(error, "args", ()) or ():
            if _text_has_unique_key_error_number(str(arg)):
                return True
            if any(pattern.search(str(arg)) for pattern in _UNIQUE_KEY_MESSAGE_RES):
                return True
        error = error.__cause__
    return False


class MSSQLSafeQuerySet(models.QuerySet):
    """QuerySet with SQL Server-safe bulk_create/bulk_update; stock behavior on other vendors."""

    def bulk_create(
        self,
        objs,
        batch_size=None,
        ignore_conflicts=False,
        update_conflicts=None,
        update_fields=None,
        unique_fields=None,
    ):
        objs = list(objs)
        # Mirror stock bulk_create's up-front validations: the fallback paths
        # below never call it, so without these a bad batch_size or a
        # multi-table-inherited model would fail with a confusing database
        # error instead of Django's own ValueError.
        if batch_size is not None and batch_size <= 0:
            raise ValueError("Batch size must be a positive integer.")
        for parent in self.model._meta.all_parents:
            if parent._meta.concrete_model is not self.model._meta.concrete_model:
                raise ValueError("Can't bulk create a multi-table inherited model")
        # Route through the write alias, like Django's own QuerySet.bulk_create:
        # without _for_write, self.db resolves to the router's read database.
        self._for_write = True
        connection = connections[self.db]
        # update_conflicts is gated on truthiness, not ``is not None``: False is
        # stock Django's default, and a caller passing it explicitly (forwarded
        # kwargs) must get the same treatment as one omitting it.
        if connection.vendor != "microsoft" or update_conflicts:
            # Other vendors — and update_conflicts, which mssql-django does not
            # support — are Django's business: delegate and let Django's own
            # NotSupportedError surface unchanged.
            return self._delegate_bulk_create(
                objs,
                batch_size=batch_size,
                ignore_conflicts=ignore_conflicts,
                update_conflicts=update_conflicts,
                unique_fields=unique_fields,
                update_fields=update_fields,
            )
        if ignore_conflicts and not connection.features.supports_ignore_conflicts:
            # All-or-nothing, like a native ON CONFLICT DO NOTHING statement:
            # without the outer atomic, the per-row fallback below would commit
            # each row separately, leaving rows before a later error committed.
            with transaction.atomic(using=self.db):
                return self._bulk_create_ignoring_conflicts(objs, batch_size)
        if not ignore_conflicts and not connection.features.can_return_rows_from_bulk_insert:
            # Same guarantee for the savepoint fallback: each batch releases at
            # its savepoint, so a failure in a later batch must not leave
            # earlier batches committed.
            with transaction.atomic(using=self.db):
                return self._bulk_create_with_savepoints(objs)
        return self._delegate_bulk_create(
            objs,
            batch_size=batch_size,
            ignore_conflicts=ignore_conflicts,
            update_conflicts=update_conflicts,
            unique_fields=unique_fields,
            update_fields=update_fields,
        )

    def _delegate_bulk_create(self, objs, *, batch_size, ignore_conflicts, update_conflicts=None, unique_fields=None, update_fields=None):
        "Forward to stock QuerySet.bulk_create, passing conflict kwargs through only when set."
        kwargs = {"batch_size": batch_size, "ignore_conflicts": ignore_conflicts}
        if update_conflicts is not None:
            kwargs.update(update_conflicts=update_conflicts, unique_fields=unique_fields, update_fields=update_fields)
        return super().bulk_create(objs, **kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        # Mirror stock bulk_update's validation: the clamp below runs before
        # stock on SQL Server, and a batch_size of 0 is falsy — without this
        # check it would be silently replaced with the max batch.
        if batch_size is not None and batch_size <= 0:
            raise ValueError("Batch size must be a positive integer.")
        connection = connections[self.db]
        if connection.vendor != "microsoft":
            return super().bulk_update(objs, fields, batch_size=batch_size)
        # Django combines all fields into one UPDATE per batch: each row binds
        # two parameters per field (the CASE WHEN key comparison and the new
        # value) plus one pk value in the WHERE clause. mssql-django's
        # bulk_batch_size halves its row count for same-model fields but NOT
        # for fields inherited from a parent table, so clamp every batch —
        # explicit or default — with the safe formula.
        max_batch = (SQL_SERVER_MAX_QUERY_PARAMETERS - SQL_SERVER_QUERY_PARAMETER_HEADROOM) // max(1, 2 * len(fields) + 1)
        batch_size = min(batch_size, max_batch) if batch_size else max_batch
        return super().bulk_update(objs, fields, batch_size=batch_size)

    def _bulk_create_ignoring_conflicts(self, objs, batch_size):
        """Insert ignoring conflicts without native support: try the batch, then bisect it.

        Each attempt runs inside ``transaction.atomic`` so a failure rolls back
        to its savepoint with Django's own rollback bookkeeping — a caller's
        outer transaction is never left with ``needs_rollback`` set, and the
        original exception reaches the caller unchanged. Only duplicate-key
        IntegrityErrors (SQL Server 2627/2601) are ignored, matching what
        PostgreSQL's ``ON CONFLICT DO NOTHING`` skips.

        With bulk row returns (the backend default) a conflicted batch is
        retried by bisection — see ``_bulk_create_bisecting_conflicts``. The
        ``OPTIONS['return_rows_bulk_insert'] = False`` opt-out keeps the
        per-row path below, because a multi-row statement there cannot
        populate the primary keys the fallback promises to return.
        """
        connection = connections[self.db]
        created = []
        if connection.features.can_return_rows_from_bulk_insert:
            try:
                with transaction.atomic(using=self.db):
                    return super().bulk_create(objs, batch_size=batch_size, ignore_conflicts=False)
            except IntegrityError as exc:
                if not is_unique_key_violation(exc):
                    raise
                logger.warning("bulk_create batch conflicted for %s: %s", self.model.__name__, exc)
                return self._bulk_create_bisecting_conflicts(objs, batch_size)
        for obj in objs:
            try:
                with transaction.atomic(using=self.db):
                    created.append(self._bulk_insert_one(obj))
            except IntegrityError as exc:
                if not is_unique_key_violation(exc):
                    raise
                logger.warning("bulk_create row conflicted for %s: %s", self.model.__name__, exc)
        return created

    def _bulk_create_attempt_ignoring_conflicts(self, objs, batch_size):
        """Attempt one bisection fragment as a multi-row insert (a single row via ``_bulk_insert_one``).

        On a duplicate-key failure the fragment is bisected again; only a
        singleton that conflicts on its own is the conflicting row and is
        skipped.
        """
        if not objs:
            return []
        if len(objs) == 1:
            try:
                with transaction.atomic(using=self.db):
                    return [self._bulk_insert_one(objs[0])]
            except IntegrityError as exc:
                if not _is_unique_key_violation(exc):
                    raise
                logger.warning("bulk_create skipped conflicting row for %s: %s", self.model.__name__, exc)
                return []
        try:
            with transaction.atomic(using=self.db):
                return super().bulk_create(objs, batch_size=batch_size, ignore_conflicts=False)
        except IntegrityError as exc:
            if not _is_unique_key_violation(exc):
                raise
            logger.info("bulk_create bisecting conflicted batch of %d %s rows", len(objs), self.model.__name__)
            return self._bulk_create_bisecting_conflicts(objs, batch_size)

    def _bulk_create_bisecting_conflicts(self, objs, batch_size):
        """Split a batch that failed on a duplicate key and retry each half (AAP-102750).

        Each half is attempted as its own multi-row statement, recursively:
        a batch of N rows with K conflicting rows costs O(K log N) multi-row
        INSERT statements instead of degrading to N single-row inserts.
        Duplicate-key IntegrityErrors are the only ones ignored — anything
        else propagates, and the caller's outer atomic rolls the whole call
        back (all-or-nothing, like the native statement).
        """
        if len(objs) <= 1:
            return self._bulk_create_attempt_ignoring_conflicts(objs, batch_size)
        mid = len(objs) // 2
        return self._bulk_create_attempt_ignoring_conflicts(objs[:mid], batch_size) + self._bulk_create_attempt_ignoring_conflicts(objs[mid:], batch_size)

    def _bulk_create_with_savepoints(self, objs):
        """Insert one row at a time in batched savepoints when generated IDs are needed.

        Used when the backend cannot return rows from a multi-row insert (a
        user opting out of ``OPTIONS['return_rows_bulk_insert']``).
        """
        created = []
        for start in range(0, len(objs), _SAVEPOINT_FALLBACK_BATCH):
            batch = objs[start : start + _SAVEPOINT_FALLBACK_BATCH]
            savepoint_id = transaction.savepoint(using=self.db)
            try:
                for obj in batch:
                    created.append(self._bulk_insert_one(obj))
                transaction.savepoint_commit(savepoint_id, using=self.db)
            except BaseException:
                transaction.savepoint_rollback(savepoint_id, using=self.db)
                raise
        return created

    def _bulk_insert_one(self, obj):
        """Insert one object without calling its model save override or save signals."""
        self._prepare_for_bulk_create([obj])
        opts = self.model._meta
        fields = [field for field in opts.concrete_fields if not field.generated]
        if obj.pk is None:
            # Version-safe form of Model._is_pk_set (Django 5.2+): leave unset
            # AutoField PKs to the database, like Django's own bulk paths.
            fields = [field for field in fields if not isinstance(field, models.AutoField)]

        returning_fields = opts.db_returning_fields
        returned_rows = self._insert([obj], fields, using=self.db, returning_fields=returning_fields)
        for returned_row in returned_rows:
            for value, field in zip(returned_row, returning_fields):
                setattr(obj, field.attname, value)
        obj._state.db = self.db
        obj._state.adding = False
        return obj


MSSQLSafeManager = models.Manager.from_queryset(MSSQLSafeQuerySet)
# Never serialize this manager into migration files (historical models keep a
# plain Manager; migration code uses the bulk_create function form instead).
MSSQLSafeManager.use_in_migrations = False


def bulk_create(model, objs, *, ignore_conflicts=False, using=None):
    """Vendor-safe bulk_create for migration utilities.

    Migration historical models carry a plain Manager, so they cannot reach
    ``MSSQLSafeQuerySet`` through ``Model.objects``; this function applies the
    same dispatch by constructing the queryset directly. Application code
    should never call this — use ``Model.objects.bulk_create(...)``.
    """
    if using is None:
        using = router.db_for_write(model) or DEFAULT_DB_ALIAS
    return MSSQLSafeQuerySet(model=model, using=using).bulk_create(objs, ignore_conflicts=ignore_conflicts)
