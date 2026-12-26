"""A tenant-specific PostgreSQL backend for the runtime repository."""
import os
import re
import threading
import time
from contextlib import contextmanager

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .store import RuntimeStore, _SCHEMA, _masked_json


class StorageUnavailable(RuntimeError):
    """The caller must check the outcome before repeating a write."""


class DeadlineConnection(psycopg.Connection):
    """Bound a libpq exchange even when the server's reply never reaches us."""

    io_timeout = 20

    def wait(self, gen, interval=0.1):
        # psycopg 3.2 calls send(READY_NONE) on polling timeouts. Discard the
        # physical connection on expiry. A lost COMMIT reply is indeterminate.
        def bounded():
            deadline = time.monotonic() + self.io_timeout
            try:
                state = next(gen)
                while True:
                    ready = yield state
                    if time.monotonic() >= deadline:
                        self.close()
                        raise psycopg.OperationalError("database I/O deadline exceeded")
                    state = gen.send(ready)
            except StopIteration as result:
                return result.value

        return super().wait(bounded(), interval=0.1)


class Database:
    """Pin a connection to the calling thread for each synchronous transaction."""

    def __init__(self, dsn, schema):
        self.schema = schema
        self.local = threading.local()
        size = int(os.getenv("CREDITLIFE_PG_POOL_SIZE", "6"))
        if not 1 <= size <= 64:
            raise ValueError("CREDITLIFE_PG_POOL_SIZE must be 1..64")
        self.io_timeout = float(os.getenv("CREDITLIFE_PG_IO_TIMEOUT", "20"))
        if not 0.5 <= self.io_timeout <= 300:
            raise ValueError("CREDITLIFE_PG_IO_TIMEOUT must be 0.5..300")
        self.checkout_timeout = 10  # bootstrap may need to try several hosts
        self.pool = ConnectionPool(
            dsn, min_size=0, max_size=size, timeout=1, max_waiting=64,
            connection_class=DeadlineConnection, reconnect_timeout=4,
            reconnect_failed=self._restart_empty_pool,
            kwargs=dict(autocommit=True, row_factory=dict_row, connect_timeout=3,
                        target_session_attrs="read-write"),
            configure=self._configure, open=True,
        )

    @staticmethod
    def _restart_empty_pool(pool):
        # Timed-out waiters occupy queue slots until the next connection arrives.
        # Once all reconnect attempts expire a full queue can't start a new one.
        if not pool.closed and pool.get_stats()["pool_size"] == 0:
            pool.check()

    def _configure(self, conn):
        conn.io_timeout = self.io_timeout
        conn.execute(sql.SQL("""
            SET search_path TO {};
            SET TIME ZONE 'UTC';
            SET lock_timeout = '5s';
            SET statement_timeout = '15s';
            SET synchronous_commit = on
        """).format(sql.Identifier(self.schema)))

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
            with self.pool.connection(timeout=self.checkout_timeout) as conn:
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
            self._conn.checkout_timeout = 1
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

    def resolve_handoff(self, ticket_id, decision, note="", resolver="agent-console",
                        expected_version=None, actor_role="agent"):
        if decision != "claim" or expected_version is None:
            return super().resolve_handoff(ticket_id, decision, note, resolver,
                                           expected_version, actor_role)
        # One server-side statement instead of BEGIN / lock / clock / update /
        # audit / COMMIT. The time is sampled after acquiring the row lock.
        details = _masked_json({"note": note, "resolver": resolver, "version": expected_version + 1,
                                "role": actor_role, "status": 200})
        result = self._conn.execute("""
            WITH locked AS MATERIALIZED (
                SELECT ticket_id, assignee, lease_until
                FROM handoff_tickets
                WHERE ticket_id=? AND status='pending' AND version=?
                FOR UPDATE
            ), timed AS MATERIALIZED (
                SELECT *, clock_timestamp() AT TIME ZONE 'UTC' AS instant FROM locked
            ), eligible AS (
                SELECT *, to_char(instant, 'YYYY-MM-DD"T"HH24:MI:SS.MS"+00:00"') AS stamp
                FROM timed
            ), claimed AS (
                UPDATE handoff_tickets t
                SET version=t.version+1, assignee=?,
                    lease_until=to_char(e.instant + interval '5 minutes',
                                        'YYYY-MM-DD"T"HH24:MI:SS.MS"+00:00"')
                FROM eligible e
                WHERE t.ticket_id=e.ticket_id
                  AND (e.assignee IS NULL OR e.assignee=? OR e.lease_until <= e.stamp)
                RETURNING t.*, e.stamp
            ), logged AS (
                INSERT INTO audit_logs(ts,user_id,conv_id,run_id,action,resource_type,resource_id,details,actor)
                SELECT stamp,user_id,conv_id,run_id,'handoff.claimed','handoff_ticket',ticket_id,?,?
                FROM claimed
            )
            SELECT * FROM claimed
        """, (ticket_id, expected_version, resolver, resolver, details, resolver)).fetchone()
        if result is None:
            return None
        stamp = result.pop("stamp")
        return self._ticket(result, stamp)
