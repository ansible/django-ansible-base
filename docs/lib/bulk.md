# Insert rows and identify what was created

Use `ansible_base.lib.utils.bulk.bulk_create_ignoring_conflicts` when callers
need generated primary keys and must distinguish newly inserted rows from
duplicates, without a pre-insert or post-insert lookup.

```python
from ansible_base.lib.utils.bulk import bulk_create_ignoring_conflicts

created = bulk_create_ignoring_conflicts(
    Event,
    events,
    identity_fields=['job_id', 'counter', 'job_created'],
)
```

The result contains the original input instances that were inserted, in input
order, with their primary keys and Django database state populated. Conflicting
objects are omitted and remain unsaved. An object is treated as a conflict, and
omitted, when it violates any unique constraint on the model, not only the identity
fields; use `identity_fields` that match the constraint you expect to collide on. Repeated identities within a batch consume
one returned row per object. Use Python object identity, rather than model equality,
to identify which input instances were skipped.

Identity fields must unambiguously identify the inserted row and retain their
values during insertion. Include every component of the identity, including
partition keys. Matching uses Django field preparation, so serialized timestamps,
integer strings, and UUID strings match their returned Python values without
rewriting the input instances. Unmatched returned identities raise an error and
roll back the insertion instead of being silently classified as conflicts. Field names and foreign-key attnames are accepted. This utility
does not support preassigned primary keys or multi-table inheritance.

The utility selects the write database using Django's router unless `using` is
provided, respects backend batch limits, and accepts an optional `batch_size`.
All batches run in one transaction with a savepoint, so an insertion failure
rolls back earlier batches and callers can recover inside an outer transaction.
Primary keys and Django state are populated only on success; ordinary field
pre-save processing can still modify fields. A later rollback of a caller's
outer transaction does not restore Python objects.

As with Django's `bulk_create`, model `save()` methods and save signals are not
called. Callers own audit, notification, retry, and duplicate handling.

PostgreSQL and SQLite with RETURNING use Django's private `InsertQuery` compiler.
The utility fetches zero or more rows before applying Django's converters, avoiding
the singleton-conflict `[None]` conversion failure in `QuerySet._insert`. SQL Server
uses DAB's existing safe bulk adapter. Other backends must support both conflict
ignoring and bulk RETURNING or the call raises `NotSupportedError`.

Only uniqueness conflicts are skipped. NOT NULL, CHECK, and other integrity
errors raise on every supported backend.

On SQLite, set `DATABASES[...]['ENGINE']` to `ansible_base.backends.sqlite3`.
Django's own `django.db.backends.sqlite3` engine ignores conflicts with
`INSERT OR IGNORE`, which also skips NOT NULL and CHECK violations, so invalid
rows are reported as conflicts; the utility still works there but logs a warning
once per database alias. The DAB engine compiles ignored conflicts to `INSERT ... ON CONFLICT DO NOTHING`
instead, which matches PostgreSQL. This also applies to Django's
`bulk_create(ignore_conflicts=True)` on that engine.
