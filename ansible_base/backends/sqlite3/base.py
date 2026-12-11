"""
Custom SQLite database backend.

Extends Django's sqlite3 backend so that ignoring conflicts behaves as on PostgreSQL.
"""

from django.db.backends.sqlite3.base import DatabaseWrapper as SQLiteDatabaseWrapper
from django.db.backends.sqlite3.operations import DatabaseOperations as SQLiteDatabaseOperations
from django.db.models.constants import OnConflict


class DatabaseOperations(SQLiteDatabaseOperations):
    """Compile ignored conflicts to ON CONFLICT DO NOTHING.

    Django's sqlite3 backend uses INSERT OR IGNORE, which also skips NOT NULL and CHECK
    violations, so rows rejected as invalid are indistinguishable from duplicates.
    ON CONFLICT DO NOTHING (SQLite 3.35+ without a conflict target) skips only uniqueness
    conflicts, matching PostgreSQL. Django places the suffix before any RETURNING clause.

    Net effect on an ignoring insert (prefix + suffix composed by Django):
        Django sqlite3:  INSERT OR IGNORE INTO t (...) VALUES (...)                        RETURNING ...
        this backend:    INSERT INTO           t (...) VALUES (...) ON CONFLICT DO NOTHING RETURNING ...
    """

    def insert_statement(self, on_conflict=None):
        if on_conflict == OnConflict.IGNORE:
            # Django sqlite3 would return: "INSERT OR IGNORE INTO" (that OR IGNORE also eats NOT NULL/CHECK).
            return "INSERT INTO"  # drop the OR IGNORE; the ignoring is done by the suffix below instead.
        return super().insert_statement(on_conflict=on_conflict)

    def on_conflict_suffix_sql(self, fields, on_conflict, update_fields, unique_fields):
        if on_conflict == OnConflict.IGNORE:
            # Django sqlite3 would return: "" (empty — it relies on the OR IGNORE prefix instead).
            return "ON CONFLICT DO NOTHING"  # skip only uniqueness conflicts, like PostgreSQL.
        return super().on_conflict_suffix_sql(fields, on_conflict, update_fields, unique_fields)


class DatabaseWrapper(SQLiteDatabaseWrapper):
    """
    Custom SQLite database backend using our operations class.

    Usage in settings.py:
        DATABASES = {
            'default': {
                'ENGINE': 'ansible_base.backends.sqlite3',
                'NAME': 'db.sqlite3',
            }
        }
    """

    ops_class = DatabaseOperations
