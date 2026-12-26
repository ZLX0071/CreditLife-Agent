"""A tenant-specific PostgreSQL backend for the runtime repository."""
import os
import re
import threading
from contextlib import contextmanager

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .store import RuntimeStore, _SCHEMA


class StorageUnavailable(RuntimeError):
    """The caller must check the outcome before repeating a write."""


class Database:
    """Pin a connection to the calling thread for each synchronous transaction."""

    def __init__(self, dsn, schema):
        self.schema = schema
        self.local = threading.local()
        size = int(os.getenv("CREDITLIFE_PG_POOL_SIZE", "6"))
        if not 1 <= size <= 64:
            raise ValueError("CREDITLIFE_PG_POOL_SIZE must be 1..64")
        self.pool = ConnectionPool(
            dsn, min_size=0, max_size=size, timeout=3, max_waiting=64,
            kwargs=dict(autocommit=True, row_factory=dict_row, connect_timeout=3,
                        target_session_attrs="read-write"),
            configure=self._configure, open=True,
        )

    def _configure(self, conn):
        conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(self.schema)))
        conn.execute("SET TIME ZONE 'UTC'")
        conn.execute("SET lock_timeout = '5s'")
        conn.execute("SET statement_timeout = '15s'")
        conn.execute("SET synchronous_commit = on")

    @property
    def connection(self):
        return getattr(self.local, "conn", None)

    def close(self):
        self.pool.close()

    @contextmanager
    def access(self):
        if self.connection is not None:
            yield self.connection
            return
        try:
            with self.pool.connection() as conn:
                try:
                    yield conn
                except (psycopg.OperationalError, psycopg.InterfaceError,
                        psycopg.errors.ReadOnlySqlTransaction):
                    conn.close()
                    raise
        except (psycopg.OperationalError, psycopg.InterfaceError,
                psycopg.errors.ReadOnlySqlTransaction):
            raise StorageUnavailable("业务存储暂不可用，请先核对写入结果") from None

    def execute(self, statement, params=()):
        # Normal psycopg cursors buffer results before returning the connection.
        with self.access() as conn:
            return conn.execute(statement.replace("?", "%s"), params)

    @contextmanager
    def transaction(self):
        if self.connection is not None:
            yield self
            return
        with self.access() as conn:
            self.local.conn = conn
            try:
                with conn.transaction():
                    yield self
            finally:
                del self.local.conn


class PostgresStore(RuntimeStore):
    _write_lock = " FOR UPDATE"
    _match = "strpos"
    _event_return = " RETURNING id"
    _ticket_return = " RETURNING *"

    def __init__(self, dsn, tenant):
        if not re.fullmatch("[a-z][a-z0-9_-]{0,30}", tenant):
            raise ValueError("invalid tenant")
        self.schema = "creditlife_" + tenant
        self._conn = Database(dsn, self.schema)
        try:
            self._initialize()
        except Exception:
            self.close()
            raise

    def close(self):
        self._conn.close()

    def _initialize(self):
        with self._tx() as db:
            db.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (self.schema,))
            conn = db.connection
            conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(self.schema)))
            ddl = _SCHEMA.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")
            for table in ("runs", "handoff_tickets"):
                ddl = ddl.replace(f"EXISTS {table} (", f"EXISTS {table} (rowid BIGSERIAL UNIQUE,")
            conn.execute(ddl)
            conn.execute("""
                ALTER TABLE handoff_tickets
                    ADD COLUMN IF NOT EXISTS version INTEGER NOT NULL DEFAULT 0,
                    ADD COLUMN IF NOT EXISTS assignee TEXT,
                    ADD COLUMN IF NOT EXISTS lease_until TEXT,
                    ADD COLUMN IF NOT EXISTS revised_by TEXT;
                ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS actor TEXT NOT NULL DEFAULT '';
                CREATE INDEX IF NOT EXISTS idx_audit_actor ON audit_logs(actor,id);
                CREATE TABLE IF NOT EXISTS imports (
                    digest TEXT PRIMARY KEY, counts JSONB NOT NULL, imported_at TIMESTAMPTZ DEFAULT now()
                );
            """)

    def _tx(self):
        return self._conn.transaction()

    def _clock(self):
        return self._conn.execute("SELECT clock_timestamp() AS ts").fetchone()["ts"]
