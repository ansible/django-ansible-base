"""Bulk insertion that reports only rows created by this call."""

from collections import defaultdict, deque

from django.db import NotSupportedError, connections, router, transaction
from django.db.models.constants import OnConflict

from ansible_base.lib.mssql.bulk import MSSQLSafeQuerySet


def bulk_create_ignoring_conflicts(model, objs, *, identity_fields, using=None, batch_size=None):
    """Insert objects without signals, returning only newly inserted objects in input order.

    Unlike bulk_create(ignore_conflicts=True), populate generated primary keys and
    distinguish inserted objects from conflicts without a follow-up query. Identity
    fields must identify a row unambiguously and retain their values during insertion.
    Field names and foreign-key attnames are accepted. Repeated identities consume
    one returned row per object, including across backend-sized batches.

    Supports PostgreSQL, SQLite with RETURNING, and SQL Server. SQLite's INSERT OR
    IGNORE also skips NOT NULL and CHECK violations, as Django's bulk_create does.
    Callers requiring PostgreSQL's stricter semantics must validate on PostgreSQL.
    Multi-table inheritance and preassigned primary keys are not supported.
    All batches form one transaction; exceptions leave primary keys and Django state unchanged.
    An enclosing transaction's later rollback remains the caller's responsibility.
    """
    objs = list(objs)
    if batch_size is not None and batch_size <= 0:
        raise ValueError('Batch size must be a positive integer.')
    if not objs:
        return []
    opts = model._meta
    for parent in opts.all_parents:
        if parent._meta.concrete_model is not opts.concrete_model:
            raise ValueError("Can't bulk create a multi-table inherited model")
    if any(obj.pk is not None for obj in objs):
        raise ValueError('Preassigned primary keys are not supported.')
    identity = [opts.get_field(name) for name in identity_fields]
    if not identity or any(not f.concrete or f.many_to_many or f.generated or f.primary_key for f in identity):
        raise ValueError('Identity fields must be non-generated concrete fields other than the primary key.')
    using = using or router.db_for_write(model)
    connection = connections[using]
    if connection.vendor != 'microsoft' and (not connection.features.supports_ignore_conflicts or not connection.features.can_return_rows_from_bulk_insert):
        raise NotSupportedError('This backend cannot return rows from inserts ignoring conflicts.')
    fields = [f for f in opts.concrete_fields if not f.generated and f is not opts.pk]
    for obj in objs:
        obj._prepare_related_fields_for_save(operation_name='bulk_create')
    if connection.vendor == 'microsoft':
        # The adapter mutates instances before all rows have succeeded.
        states = [(obj, obj.pk, obj._state.adding, obj._state.db) for obj in objs]
        try:
            with transaction.atomic(using=using):
                return MSSQLSafeQuerySet(model=model, using=using).bulk_create(objs, batch_size=batch_size, ignore_conflicts=True)
        except Exception:
            for obj, pk, adding, alias in states:
                obj.pk, obj._state.adding, obj._state.db = pk, adding, alias
            raise
    queryset = model._default_manager.using(using)
    size = max(connection.ops.bulk_batch_size(fields, objs), 1)
    if batch_size is not None:
        size = min(size, batch_size)
    inserted = []
    # A savepoint lets callers recover from a failed batch inside their transaction.
    with transaction.atomic(using=using):
        for start in range(0, len(objs), size):
            batch = objs[start : start + size]
            rows = queryset._insert(batch, fields=fields, returning_fields=[opts.pk, *identity], on_conflict=OnConflict.IGNORE, using=using)
            returned = defaultdict(deque)
            for row in rows:
                # Django's single-row fetchone() path returns [None] on conflict.
                if row is not None:
                    returned[tuple(row[1:])].append(row[0])
            for obj in batch:
                key = tuple(getattr(obj, f.attname) for f in identity)
                if returned[key]:
                    inserted.append((obj, returned[key].popleft()))
    for obj, pk in inserted:
        obj.pk = pk
        obj._state.adding = False
        obj._state.db = using
    return [obj for obj, _ in inserted]
