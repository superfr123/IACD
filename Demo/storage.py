"""Small PostgreSQL adapter for the operational services (T05).

SQLite remains the explicit offline/snapshot backend. Existing internal SQL uses
qmark parameters; only those static query templates are translated to psycopg's
format parameters. SQL dialect differences are handled at their call sites.
"""
from __future__ import annotations

import os
import sqlite3


def postgres_enabled() -> bool:
    return os.getenv("IACD_DB_BACKEND", "sqlite") == "postgres"


def is_postgres(conn) -> bool:
    return getattr(conn, "_iacd_postgres", False) is True


def db_errors() -> tuple:
    """The offline tools can run without installing psycopg."""
    try:
        import psycopg
    except ImportError:
        return (sqlite3.Error,)
    return (sqlite3.Error, psycopg.Error)


class Row:
    """The row operations used by existing SQLite consumers: names and positions."""

    def __init__(self, names, values):
        self._names = names
        self._values = tuple(values)

    def keys(self):
        return list(self._names)

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                key = self._names.index(key)
            except ValueError:
                raise KeyError(key) from None
        return self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)


def row_factory(cursor):
    names = tuple(c.name for c in (cursor.description or ()))
    return lambda values: Row(names, values)


def pg_sql(sql: str) -> str:
    # Only for the existing internal query templates, never user-supplied SQL.
    # All question marks in those templates are bind placeholders.
    return sql.replace("?", "%s")


class PostgresConnection:
    """Expose the small connection interface used by collector/matcher/API."""

    _iacd_postgres = True

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, params=()):
        return self._conn.execute(pg_sql(sql), tuple(params) or None)

    def executemany(self, sql, params):
        cur = self._conn.cursor()
        cur.executemany(pg_sql(sql), params)
        return cur

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()


def connect_postgres(readonly: bool = False) -> PostgresConnection:
    import psycopg

    password = os.environ.get("POSTGRES_PASSWORD", "")
    if not password:
        raise ValueError("POSTGRES_PASSWORD must be set for PostgreSQL runtime")
    # Pass parameters individually: passwords can contain URI-special characters.
    conn = psycopg.connect(
        host=os.environ.get("POSTGRES_HOST", "postgres"),
        port=int(os.environ.get("POSTGRES_PORT", "5432")),
        dbname=os.environ.get("POSTGRES_DB", "iacd"),
        user=os.environ.get("POSTGRES_USER", "iacd"),
        password=password,
        connect_timeout=5,
        options="-c lock_timeout=5000",
        row_factory=row_factory,
    )
    conn.read_only = readonly
    return PostgresConnection(conn)


def insert_id(conn, sql: str, params) -> int:
    if is_postgres(conn):
        return conn.execute(sql + " RETURNING id", params).fetchone()[0]
    return conn.execute(sql, params).lastrowid


def recover_connection(conn):
    """Discard failed PG transactions/connections; reconnect next normal cycle.

    Do not blindly replay a write whose commit outcome could be ambiguous.
    SQLite can normally recover by rolling back its failed transaction.
    """
    if conn is None:
        return None
    if is_postgres(conn):
        conn.close()
        return None
    try:
        conn.rollback()
    except sqlite3.Error:
        conn.close()
        return None
    return conn
