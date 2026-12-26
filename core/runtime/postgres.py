"""A tenant-specific PostgreSQL backend for the runtime repository."""
import re
import threading
from contextlib import contextmanager

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from .store import RuntimeStore, _SCHEMA


class StorageUnavailable(RuntimeError):
    """The caller must check the outcome before repeating a write."""


class Database:
    """One synchronous connection per worker and tenant. Never replay a transaction."""

    def __init__(self, dsn, schema):
        self.dsn = dsn
        self.schema = schema
        self.lock = threading.RLock()
        self.connection = None
        self.depth = 0

    def close(self):
        with self.lock:
            if self.connection is not None:
                self.connection.close()
                self.connection = None

    @contextmanager
    def access(self):
        with self.lock:
            try:
                if self.connection is None:
                    self.connection = psycopg.connect(
                        self.dsn, autocommit=True, row_factory=dict_row,
                        target_session_attrs="read-write", connect_timeout=3,
                    )
                    self.connection.execute(sql.SQL("SET search_path TO {}").format(
                        sql.Identifier(self.schema)))
                    self.connection.execute("SET TIME ZONE 'UTC'")
                    self.connection.execute("SET lock_timeout = '5s'")
                    self.connection.execute("SET statement_timeout = '15s'")
                yield self.connection
            except (psycopg.OperationalError, psycopg.InterfaceError,
                    psycopg.errors.ReadOnlySqlTransaction):
                if self.depth:
                    raise
                self.close()
                raise StorageUnavailable("业务存储暂不可用，请先核对写入结果") from None

    def execute(self, statement, params=()):
        # Only static repository SQL uses qmark parameters; never interpolate values.
        with self.access() as conn:
            return conn.execute(statement.replace("?", "%s"), params)

    @contextmanager
    def transaction(self):
        with self.access() as conn:
            if self.depth:
                yield self
                return
            self.depth += 1
            try:
                with conn.transaction():
                    yield self
            finally:
                self.depth -= 1


class PostgresStore(RuntimeStore):
    _write_lock = " FOR UPDATE"
    _match = "strpos"
    _event_return = " RETURNING id"

    def __init__(self, dsn, tenant):
        if not re.fullmatch("[a-z][a-z0-9_-]{0,30}", tenant):
            raise ValueError("invalid tenant")
        self.schema = "creditlife_" + tenant
        self._conn = Database(dsn, self.schema)
        self._lock = self._conn.lock
        try:
            self._initialize()
        except Exception:
            self.close()
            raise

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
