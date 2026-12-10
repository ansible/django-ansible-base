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

`identity_fields` must unambiguously identify each row and keep their values
through the insert (include every component, e.g. partition keys). If they don't —
so an inserted row can't be matched back to an input object — the call raises and
rolls back instead of returning a wrong result.

All batches run in one transaction with a savepoint, so a failed batch rolls back
earlier ones. Writes go through the router unless `using` is given; `batch_size` is
optional. As with Django's `bulk_create`, `save()` and signals do not fire, and
preassigned primary keys and multi-table inheritance are unsupported.

Only uniqueness conflicts are skipped; NOT NULL, CHECK, and other integrity errors
raise. PostgreSQL and SQLite use `InsertQuery` with RETURNING; SQL Server routes
through DAB's safe bulk adapter
([Transparent bulk writes](../mssql-compatibility-guide.md#transparent-bulk-writes));
other backends raise `NotSupportedError`. On SQLite, use the
`ansible_base.backends.sqlite3` engine — the stock engine's `INSERT OR IGNORE` also
swallows NOT NULL/CHECK (the utility warns once per connection); the DAB engine
uses `INSERT ... ON CONFLICT DO NOTHING`, matching PostgreSQL.
