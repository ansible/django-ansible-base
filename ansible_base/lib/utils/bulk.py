"""Bulk insertion that reports only rows created by this call."""

from __future__ import annotations

import logging
from collections import defaultdict, deque
from collections.abc import Iterable, Iterator, Sequence
from typing import Any, TypeVar

from django.db import NotSupportedError, connections, router, transaction
from django.db.models import Field, Model
from django.db.models.constants import OnConflict
from django.db.models.expressions import DatabaseDefault
from django.db.models.sql import InsertQuery

from ansible_base.lib.mssql.bulk import MSSQLSafeQuerySet

ModelT = TypeVar('ModelT', bound=Model)

logger = logging.getLogger(__name__)

_warned_insert_or_ignore_aliases: set[str] = set()


def _warn_if_insert_or_ignore(connection: Any) -> None:
    """Warn once per alias when the backend ignores conflicts with INSERT OR IGNORE.

    INSERT OR IGNORE, used by Django's own sqlite3 engine, also skips NOT NULL and CHECK
    violations, so rows rejected as invalid are reported as conflicts. The
    ansible_base.backends.sqlite3 engine skips only uniqueness conflicts, as PostgreSQL does.
    """
    if connection.alias in _warned_insert_or_ignore_aliases:
        return
    if 'OR IGNORE' in connection.ops.insert_statement(on_conflict=OnConflict.IGNORE):
        _warned_insert_or_ignore_aliases.add(connection.alias)
        logger.warning(
            'Database %r ignores conflicts with INSERT OR IGNORE, which also skips NOT NULL and CHECK violations; '
            'bulk_create_ignoring_conflicts will report those rows as conflicts. On SQLite, use the ansible_base.backends.sqlite3 engine.',
            connection.alias,
        )


def _validate_insert(model: type[ModelT], objs: list[ModelT], identity_fields: Sequence[str]) -> list[Field]:
    """Validate supported objects and resolve identity names to model fields."""
    opts = model._meta
    for parent in opts.get_parent_list():
        if parent._meta.concrete_model is not opts.concrete_model:
            raise ValueError("Can't bulk create a multi-table inherited model")
    if any(obj.pk is not None for obj in objs):
        raise ValueError('Preassigned primary keys are not supported.')
    identity: list[Field] = []
    for name in identity_fields:
        field = opts.get_field(name)
        if not isinstance(field, Field) or not field.concrete or field.many_to_many or field.generated or field.primary_key:
            raise ValueError('Identity fields must be non-generated concrete fields other than the primary key.')
        identity.append(field)
    if not identity:
        raise ValueError('Identity fields must be non-generated concrete fields other than the primary key.')
    for field in identity:
        if any(isinstance(getattr(obj, field.attname), DatabaseDefault) for obj in objs):
            raise ValueError(f'Identity field {field.name!r} must be set on every object; its database default cannot be matched to returned rows.')
    return identity


def _match_returned_rows(objs: list[ModelT], rows: Iterable[Sequence[Any]], identity: Sequence[Field]) -> Iterator[tuple[ModelT, Any, Sequence[Any]]]:
    """Match returned rows to input objects, consuming each row once.

    Rows are (pk, *identity values, *database-computed values); yields (obj, pk, computed values).
    """
    returned = defaultdict(deque)
    n_identity = len(identity)
    for row in rows:
        key = tuple(field.get_prep_value(value) for field, value in zip(identity, row[1 : 1 + n_identity]))
        returned[key].append((row[0], row[1 + n_identity :]))
    for obj in objs:
        # Django accepts serialized field values without changing the instance.
        # Compare prepared values so, e.g., an ISO timestamp matches RETURNING's datetime.
        key = tuple(field.get_prep_value(getattr(obj, field.attname)) for field in identity)
        if matches := returned.get(key):
            pk, computed = matches.popleft()
            yield obj, pk, computed
    if any(returned.values()):
        # Still inside the insert savepoint: roll back rather than report inserted rows as conflicts.
        raise ValueError('Returned rows could not be matched to input identities.')


def _insert_mssql(model: type[ModelT], objs: list[ModelT], *, using: str, batch_size: int | None) -> list[ModelT]:
    """Use the SQL Server adapter, restoring object state if any batch fails."""
    # The adapter mutates instances before all rows have succeeded.
    states = [(obj, obj.pk, obj._state.adding, obj._state.db) for obj in objs]
    try:
        with transaction.atomic(using=using):
            return MSSQLSafeQuerySet(model=model, using=using).bulk_create(objs, batch_size=batch_size, ignore_conflicts=True)
    except Exception:
        for obj, pk, adding, alias in states:
            obj.pk, obj._state.adding, obj._state.db = pk, adding, alias
        raise


def _insert_batch(model: type[ModelT], objs: list[ModelT], fields: list[Field], returning_fields: list[Field], using: str) -> list[Sequence[Any]]:
    """Use Django's insert compiler, fetching zero or more rows before conversion."""
    query = InsertQuery(model, on_conflict=OnConflict.IGNORE)
    query.insert_values(fields, objs, raw=False)
    compiler = query.get_compiler(using=using)
    compiler.returning_fields = returning_fields
    rows = []
    with connections[using].cursor() as cursor:
        for sql, params in compiler.as_sql():
            cursor.execute(sql, params)
            # Django's execute_sql() wraps fetchone() in [None] for a singleton
            # conflict, which crashes its converters for datetime/UUID identities.
            rows.extend(cursor.fetchall())
    cols = [field.get_col(model._meta.db_table) for field in returning_fields]
    return list(compiler.apply_converters(rows, compiler.get_converters(cols)))


def _insert_returning(model: type[ModelT], objs: list[ModelT], identity: Sequence[Field], *, using: str, batch_size: int | None) -> list[ModelT]:
    """Insert all batches atomically, then populate successful objects' state."""
    opts = model._meta
    fields = [f for f in opts.concrete_fields if not f.generated and f is not opts.pk]
    computed_fields = [f for f in opts.db_returning_fields if f is not opts.pk and f not in identity]
    returning_fields = [opts.pk, *identity, *computed_fields]
    size = max(connections[using].ops.bulk_batch_size(fields, objs), 1)
    if batch_size is not None:
        size = min(size, batch_size)

    inserted = []
    # A savepoint lets callers recover from a failed batch inside their transaction.
    with transaction.atomic(using=using):
        for start in range(0, len(objs), size):
            batch = objs[start : start + size]
            rows = _insert_batch(model, batch, fields, returning_fields, using)
            inserted.extend(_match_returned_rows(batch, rows, identity))

    # Defer these mutations until every batch has succeeded.
    for obj, pk, computed in inserted:
        obj.pk = pk
        for field, value in zip(computed_fields, computed):
            setattr(obj, field.attname, value)
        obj._state.adding = False
        obj._state.db = using
    return [obj for obj, _, _ in inserted]


def bulk_create_ignoring_conflicts(
    model: type[ModelT],
    objs: Iterable[ModelT],
    *,
    identity_fields: Sequence[str],
    using: str | None = None,
    batch_size: int | None = None,
) -> list[ModelT]:
    """Insert objects without signals, returning only newly inserted objects in input order.

    Unlike bulk_create(ignore_conflicts=True), populate generated primary keys and
    distinguish inserted objects from conflicts without a follow-up query. Identity
    fields must identify a row unambiguously and retain their values during insertion.
    Field names and foreign-key attnames are accepted. Repeated identities consume
    one returned row per object, including across backend-sized batches.

    Supports PostgreSQL, SQL Server, and SQLite with RETURNING. Only uniqueness
    conflicts are skipped; NOT NULL, CHECK, and other integrity errors raise. On SQLite
    this requires the ansible_base.backends.sqlite3 engine: Django's own sqlite3 engine
    uses INSERT OR IGNORE, which also skips those errors and reports the rows as
    conflicts, and a warning is logged once per database alias. Multi-table inheritance and preassigned primary keys are not supported.
    All batches form one transaction; exceptions leave primary keys and Django state unchanged.
    An enclosing transaction's later rollback remains the caller's responsibility.
    """
    objs = list(objs)
    if batch_size is not None and batch_size <= 0:
        raise ValueError('Batch size must be a positive integer.')
    if not objs:
        return []
    identity = _validate_insert(model, objs, identity_fields)
    using = using or router.db_for_write(model)
    connection = connections[using]
    if connection.vendor != 'microsoft' and (not connection.features.supports_ignore_conflicts or not connection.features.can_return_rows_from_bulk_insert):
        raise NotSupportedError('This backend cannot return rows from inserts ignoring conflicts.')
    _warn_if_insert_or_ignore(connection)
    for obj in objs:
        obj._prepare_related_fields_for_save(operation_name='bulk_create')

    if connection.vendor == 'microsoft':
        return _insert_mssql(model, objs, using=using, batch_size=batch_size)
    return _insert_returning(model, objs, identity, using=using, batch_size=batch_size)
