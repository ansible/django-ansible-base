# Bulk create ignoring conflicts

`ansible_base.lib.utils.bulk.bulk_create_ignoring_conflicts` is a `bulk_create`
that ignores unique conflicts and returns **only the rows it actually inserted**,
each with its generated primary key — so callers can tell new rows from duplicates
without a second query. For the transparent manager path (plain
`model.objects.bulk_create(objs, ignore_conflicts=True)` made uniform across
vendors, which returns the *input* objects), see
[Transparent bulk writes](../mssql-compatibility-guide.md#transparent-bulk-writes).

```python
from ansible_base.lib.utils.bulk import bulk_create_ignoring_conflicts

created = bulk_create_ignoring_conflicts(
    Event, events, identity_fields=['job_id', 'counter', 'job_created'],
)
```

`created` holds the inserted input instances, in input order, with primary keys
and Django state set. Conflicting objects are omitted from the returned list;
compare by Python object identity to find which inputs were skipped. An object is
a conflict when it violates **any** unique constraint, not only `identity_fields`,
so pick `identity_fields` that match the constraint you expect to collide on.
Because the backend — not this utility — decides what conflicts, a call skips
duplicates only for the unique constraints the database actually enforces; a
constraint that is absent on a given backend lets those rows insert instead of skip.

`identity_fields` is a list of field names that together uniquely identify a row.
List all of them — every column of the unique constraint, including any partition
key — and don't change their values before the insert. If they don't uniquely
identify each row, an inserted row can't be matched back to its input object, and
the call raises and rolls back rather than returning a wrong result.

Like Django's own `bulk_create`, the batches run inside a single
`transaction.atomic()`, so a multi-batch insert can't half-apply. It keeps the
savepoint (Django's `bulk_create` passes `savepoint=False`), so when called inside
a caller's own transaction a failed insert rolls back just itself and the caller
can continue. It writes through the router unless `using` is given, and takes an
optional `batch_size`. Also as with `bulk_create`, `save()` and signals do not
fire, and preassigned primary keys and multi-table inheritance are unsupported.

Only uniqueness conflicts are skipped; NOT NULL, CHECK, and other integrity errors
raise. PostgreSQL and SQLite use `InsertQuery` with RETURNING; SQL Server routes
through DAB's safe bulk adapter
([Transparent bulk writes](../mssql-compatibility-guide.md#transparent-bulk-writes));
other backends raise `NotSupportedError`. On SQLite, use the
`ansible_base.backends.sqlite3` engine — the stock engine's `INSERT OR IGNORE` also
swallows NOT NULL/CHECK, so it cannot honor the "only uniqueness conflicts are skipped"
contract and the utility rejects it with `NotSupportedError`; the DAB engine
uses `INSERT ... ON CONFLICT DO NOTHING`, matching PostgreSQL. (SQLite is a test/dev-only
backend here, so this surfaces a misconfigured test immediately rather than diverging
silently from production.)

## Three entry points for conflict-tolerant bulk insert

All three route SQL Server through the same `MSSQLSafeQuerySet` (see
[Transparent bulk writes](../mssql-compatibility-guide.md#transparent-bulk-writes));
they differ in return value and what the model must provide:

| Entry point | Returns | Requires |
| --- | --- | --- |
| `Model.objects.bulk_create(ignore_conflicts=True)` | input objects | `MSSQLSafeManager` on the model |
| `ansible_base.lib.mssql.bulk.bulk_create(model, objs, ignore_conflicts=True)` | input objects | nothing (migrations, historical models) |
| `bulk_create_ignoring_conflicts(...)` (this utility) | inserted rows only, with PKs | nothing; cross-vendor (RBAC, callback) |
