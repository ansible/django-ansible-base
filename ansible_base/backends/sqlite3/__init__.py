"""
Custom Django database backend for SQLite, built on Django's sqlite3 backend.

Set ``DATABASES[...]['ENGINE']`` to ``ansible_base.backends.sqlite3`` to use it.

The backend aligns SQLite's conflict handling with PostgreSQL, the reference backend:

* Inserts that ignore conflicts use ``INSERT ... ON CONFLICT DO NOTHING`` instead of
  ``INSERT OR IGNORE``, so only uniqueness conflicts are skipped and NOT NULL, CHECK,
  and other integrity errors raise.
"""
