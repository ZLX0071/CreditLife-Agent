"""运行时持久层（SQLite 和 PostgreSQL 共享业务规则）。

设计原则（对齐生产级 Agent 平台的通用做法）：
  1. 内存不承载真相 —— 会话、运行、事件、工单、审计全部落库，进程重启可回放。
  2. 条件更新保证幂等 —— 终态与人工决策都带 WHERE 前置状态检查，
     重复请求返回冲突而不是重复执行业务。
  3. 审计与业务同事务 —— 工单创建/裁决和 audit_logs 在同一个事务内提交，
     不存在"有工单没审计"的中间态。
  4. 会话级 turn lock —— token + TTL，同一会话同一时刻只允许一个运行；
     进程崩溃后锁随 TTL 自动失效，不需要人工清理。

SQLite 使用写事务，PostgreSQL 使用行锁和受条件约束的写入。
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List, Optional

from core.runtime.masking import mask_pii

RUN_ACTIVE = "running"
RUN_COMPLETED = "completed"
RUN_FAILED = "failed"
RUN_CANCELLED = "cancelled"

HANDOFF_PENDING = "pending"
HANDOFF_ACCEPTED = "accepted"
HANDOFF_REJECTED = "rejected"

_TICKET_DECISIONS = {
    "accept": HANDOFF_ACCEPTED,
    "reject": HANDOFF_REJECTED,
    "revise": None,  # revise 保持 pending，成果保留，修订意见随事件回写原运行
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS desk_records (
    record_key TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    version INTEGER NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_desk_owner ON desk_records(owner);

CREATE TABLE IF NOT EXISTS revoked_sessions(token_hash TEXT PRIMARY KEY, expires_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS local_docs(title TEXT PRIMARY KEY, content TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS conversations (
    conv_id    TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    conv_id    TEXT NOT NULL,
    run_id     TEXT NOT NULL,
    role       TEXT NOT NULL,
    content    TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conv_id, id);
CREATE TABLE IF NOT EXISTS runs (
    run_id       TEXT PRIMARY KEY,
    conv_id      TEXT NOT NULL,
    user_id      TEXT NOT NULL,
    request_id   TEXT NOT NULL DEFAULT '',
    intent       TEXT NOT NULL DEFAULT '',
    agent_type   TEXT NOT NULL DEFAULT '',
    escalated    INTEGER NOT NULL DEFAULT 0,
    status       TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    completed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_conv ON runs(conv_id, created_at);
CREATE TABLE IF NOT EXISTS run_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id     TEXT NOT NULL,
    type       TEXT NOT NULL,
    payload    TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_run ON run_events(run_id, id);
CREATE TABLE IF NOT EXISTS turn_locks (
    conv_id     TEXT PRIMARY KEY,
    run_id      TEXT NOT NULL,
    token       TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    expires_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS handoff_tickets (
    ticket_id      TEXT PRIMARY KEY,
    run_id         TEXT NOT NULL,
    conv_id        TEXT NOT NULL,
    user_id        TEXT NOT NULL,
    kind           TEXT NOT NULL,
    priority       INTEGER NOT NULL DEFAULT 3,
    summary        TEXT NOT NULL,
    draft          TEXT NOT NULL DEFAULT '{}',
    status         TEXT NOT NULL,
    revision_note  TEXT NOT NULL DEFAULT '',
    revision_count INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL,
    resolved_at    TEXT,
    resolver       TEXT
);
CREATE INDEX IF NOT EXISTS idx_tickets_status ON handoff_tickets(status, created_at);
CREATE TABLE IF NOT EXISTS audit_logs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            TEXT NOT NULL,
    user_id       TEXT NOT NULL DEFAULT '',
    conv_id       TEXT NOT NULL DEFAULT '',
    run_id        TEXT NOT NULL DEFAULT '',
    action        TEXT NOT NULL,
    resource_type TEXT NOT NULL DEFAULT '',
    resource_id   TEXT NOT NULL DEFAULT '',
    details       TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_audit_resource ON audit_logs(resource_type, resource_id);
"""


def _masked_json(payload: Dict[str, Any]) -> str:
    # Mask before serialization so numeric identifiers cannot corrupt JSON syntax.
    def clean(value):
        if isinstance(value, dict):
            return {mask_pii(str(key)): clean(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [clean(item) for item in value]
        if isinstance(value, str):
            return mask_pii(value)
        if isinstance(value, int) and mask_pii(str(value)) != str(value):
            return mask_pii(str(value))
        return value

    return json.dumps(clean(payload), ensure_ascii=False)


class RuntimeStore:
    """线程安全的 SQLite 存储。所有公开方法可在 async 处理函数中直接调用
    （单次写入为微秒级本地事务）；切换远程数据库时改为 to_thread 包装。"""

    _write_lock = ""
    _match = "instr"
    _event_return = ""
    _ticket_return = ""

    def _clock(self):
        return datetime.now(timezone.utc)

    def _now(self):
        return self._clock().isoformat(timespec="milliseconds")

    def __init__(self, path: str):
        self._path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout = 5000")
        if path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(_SCHEMA)
        with self._tx() as conn:
            if "actor" not in {r["name"] for r in conn.execute("PRAGMA table_info(audit_logs)")}:
                conn.execute("ALTER TABLE audit_logs ADD COLUMN actor TEXT NOT NULL DEFAULT ''")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_actor ON audit_logs(actor,id)")
            columns = {r["name"] for r in conn.execute("PRAGMA table_info(handoff_tickets)")}
            for name, spec in (("version", "INTEGER NOT NULL DEFAULT 0"),
                               ("assignee", "TEXT"), ("lease_until", "TEXT"), ("revised_by", "TEXT")):
                if name not in columns:
                    conn.execute(f"ALTER TABLE handoff_tickets ADD COLUMN {name} {spec}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """显式事务：业务行与审计行要么同时存在，要么都不存在。"""
        with self._lock:
            if self._conn.in_transaction:
                yield self._conn
                return
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    # ── 会话与消息 ────────────────────────────────────────────────────────────

    @contextmanager
    def atomic(self):
        """Group synchronous mutations. Do not await external work inside the block."""
        with self._tx():
            yield

    def revoke_session(self, token_hash):
        with self._tx() as db:
            db.execute("DELETE FROM revoked_sessions WHERE expires_at < ?", (self._now(),))
            until = (self._clock() + timedelta(hours=25)).isoformat(timespec="milliseconds")
            db.execute("INSERT INTO revoked_sessions VALUES (?,?) ON CONFLICT DO NOTHING", (token_hash, until))

    def is_revoked(self, token_hash):
        return bool(self._conn.execute(
            "SELECT 1 FROM revoked_sessions WHERE token_hash=?", (token_hash,)
        ).fetchone())

    def ownership_pending(self, conv_id, owner):
        return bool(self._conn.execute(
            "SELECT 1 FROM desk_records WHERE record_key=? AND owner=?",
            ("ownership-pending:" + conv_id, owner)).fetchone())

    def set_ownership_pending(self, conv_id, owner, pending):
        key = "ownership-pending:" + conv_id
        with self._tx() as db:
            if pending:
                db.execute("INSERT INTO desk_records VALUES(?,?,1,'{}') ON CONFLICT(record_key) DO NOTHING",
                           (key, owner))
            else:
                db.execute("DELETE FROM desk_records WHERE record_key=? AND owner=?", (key, owner))

    def desk_records(self, prefix, owner=None):
        clause = " AND owner=?" if owner else ""
        args = (prefix + "%", owner) if owner else (prefix + "%",)
        rows = self._conn.execute(
            "SELECT * FROM desk_records WHERE record_key LIKE ?" + clause +
            " ORDER BY record_key", args).fetchall()
        return [dict(json.loads(row["payload"]), version=row["version"],
                     owner=row["owner"], key=row["record_key"]) for row in rows]

    def desk_assignments(self, tickets):
        assignments = {}
        for start in range(0, len(tickets), 200):
            batch = tickets[start:start+200]
            marks = ",".join("?" for _ in batch)
            rows = self._conn.execute(
                "SELECT ticket_id,status,resolver FROM handoff_tickets "
                f"WHERE ticket_id IN ({marks})", tuple(batch)).fetchall()
            assignments.update({r["ticket_id"]: dict(r) for r in rows})
        return assignments

    def save_desk(self, key, owner, version, data):
        payload = json.dumps(data, ensure_ascii=False)
        with self._tx() as db:
            if version == 0:
                result = db.execute(
                    "INSERT INTO desk_records VALUES(?,?,1,?) ON CONFLICT(record_key) DO NOTHING",
                    (key, owner, payload))
            else:
                result = db.execute(
                    "UPDATE desk_records SET payload=?, version=version+1 "
                    "WHERE record_key=? AND owner=? AND version=?", (payload, key, owner, version))
            return result.rowcount == 1

    def load_docs(self):
        return [(r["title"], r["content"]) for r in self._conn.execute(
            "SELECT title,content FROM local_docs ORDER BY title"
        )]

    def save_docs(self, docs):
        with self._tx() as conn:
            for title, content in sorted(docs.items()):
                conn.execute("INSERT INTO local_docs(title,content) VALUES(?,?) "
                             "ON CONFLICT(title) DO UPDATE SET content=excluded.content", (title, content))

    def bind_chat_session(self, conv_id, owner, session):
        """Pin once, including migrated owner-verified conversations.

        Use the shared, migrated record store with an exact primary key.
        Prefix queries must never be used for a client-provided identifier.
        """
        with self._tx() as db:
            if not self.can_read_chat(conv_id, owner, "customer"):
                return False
            key = "chat-session:" + conv_id
            payload = json.dumps({"session": session})
            db.execute("INSERT INTO desk_records(record_key,owner,version,payload) "
                       "VALUES(?,?,1,?) ON CONFLICT(record_key) DO NOTHING", (key, owner, payload))
            return bool(db.execute("SELECT 1 FROM desk_records WHERE record_key=? AND owner=? AND payload=?",
                                   (key, owner, payload)).fetchone())

    def can_read_chat(self, conv_id: str, subject: str, role: str) -> bool:
        if role == "admin":
            return True
        owner = self._conn.execute(
            "SELECT user_id FROM conversations WHERE conv_id=?", (conv_id,)
        ).fetchone()
        if owner and owner["user_id"] == subject:
            return True
        if role != "agent":
            return False
        return self.agent_transcript(conv_id, subject.rsplit(":", 1)[-1], limit=1) is not None

    def agent_transcript(self, conv_id, agent, *, limit=100, before_id=None, ticket_id=None):
        """Restrict transcript to activity for one handoff (latest by default).

        Start after the previous handoff run, including when a supplement
        was written to that older run after a later ticket was opened.
        A later private chat turn is not part of a previous ticket. Service
        replies and supplements are stored against the original ticket run.
        """
        with self._tx() as db:
            row = db.execute(
                "SELECT * FROM handoff_tickets WHERE conv_id=? "
                "AND (CAST(? AS TEXT) IS NULL OR ticket_id=?) ORDER BY rowid DESC LIMIT 1" + self._write_lock,
                (conv_id, ticket_id, ticket_id),
            ).fetchone()
            if not row:
                return None
            ticket = self._ticket(row)
            if not ((ticket["status"] == HANDOFF_PENDING and ticket["assignee"] in (None, agent))
                    or (ticket["status"] == HANDOFF_ACCEPTED and ticket["resolver"] == agent)):
                return None
            rows = db.execute(
                "SELECT m.id, m.conv_id, m.run_id, m.role, m.content, m.created_at FROM messages m "
                "JOIN runs r ON m.run_id=r.run_id AND r.conv_id=m.conv_id "
                "WHERE m.conv_id=? AND r.user_id=? AND (CAST(? AS BIGINT) IS NULL OR m.id < ?) "
                "AND r.rowid <= (SELECT rowid FROM runs WHERE run_id=? AND conv_id=?) "
                "AND r.rowid > COALESCE((SELECT MAX(prev.rowid) FROM runs prev "
                "JOIN handoff_tickets h ON h.run_id=prev.run_id "
                "WHERE h.conv_id=m.conv_id AND prev.rowid < (SELECT rowid FROM runs WHERE run_id=?)),0) "
                "ORDER BY m.id DESC LIMIT ?",
                (conv_id, ticket["user_id"], before_id, before_id, ticket["run_id"], conv_id,
                 ticket["run_id"], max(1, min(limit, 500))),
            ).fetchall()
            return [dict(row) for row in reversed(rows)]

    def claim_conversation(self, conv_id: str, user_id: str) -> bool:
        """Bind before loading any context. Legacy rows used an empty owner."""
        with self._tx() as conn:
            row = conn.execute(
                "SELECT user_id FROM conversations WHERE conv_id = ?", (conv_id,)
            ).fetchone()
            if row and row["user_id"]:
                return row["user_id"] == user_id
            # Refuse ambiguous historical conversations rather than exposing mixed history.
            if conn.execute(
                "SELECT 1 FROM runs WHERE conv_id = ? AND user_id != ? LIMIT 1",
                (conv_id, user_id),
            ).fetchone():
                return False
            now = self._now()
            cursor = conn.execute(
                "INSERT INTO conversations(conv_id,user_id,created_at,updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(conv_id) DO UPDATE SET user_id=excluded.user_id "
                "WHERE conversations.user_id='' OR conversations.user_id=excluded.user_id",
                (conv_id, user_id, now, now),
            )
            return cursor.rowcount == 1

    def append_message(self, conv_id: str, run_id: str, role: str, content: str) -> None:
        now = self._now()
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO conversations(conv_id, user_id, created_at, updated_at) "
                "VALUES(?, '', ?, ?) "
                "ON CONFLICT(conv_id) DO UPDATE SET updated_at = excluded.updated_at",
                (conv_id, now, now),
            )
            conn.execute(
                "INSERT INTO messages(conv_id, run_id, role, content, created_at) VALUES(?,?,?,?,?)",
                (conv_id, run_id, role, mask_pii(content), now),
            )

    def list_messages(self, conv_id: str, limit: int = 100, before_id: Optional[int] = None) -> List[Dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT id, conv_id, run_id, role, content, created_at FROM messages "
            "WHERE conv_id = ? AND (CAST(? AS BIGINT) IS NULL OR id < ?) ORDER BY id DESC LIMIT ?",
            (conv_id, before_id, before_id, max(1, min(limit, 500))),
        ).fetchall()
        return [dict(row) for row in reversed(rows)]

    # ── 运行 ─────────────────────────────────────────────────────────────────

    def create_run(
        self,
        run_id: str,
        conv_id: str,
        user_id: str,
        request_id: str = "",
        intent: str = "",
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO runs(run_id, conv_id, user_id, request_id, intent, status, created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (run_id, conv_id, user_id, request_id, intent, RUN_ACTIVE, self._now()),
            )

    def finish_run(
        self,
        run_id: str,
        status: str,
        *,
        escalated: Optional[bool] = None,
        agent_type: Optional[str] = None,
    ) -> bool:
        """条件终态更新：只有仍处于 running 的运行可被终结。

        返回 False 表示运行已终结（重复回调/对账竞争），调用方必须当作幂等
        no-op 处理，而不是重复写终态事件。
        """
        assert status in (RUN_COMPLETED, RUN_FAILED, RUN_CANCELLED)
        sets = ["status = ?", "completed_at = ?"]
        params: List[Any] = [status, self._now()]
        if escalated is not None:
            sets.append("escalated = ?")
            params.append(int(escalated))
        if agent_type is not None:
            sets.append("agent_type = ?")
            params.append(agent_type)
        params.extend([run_id, RUN_ACTIVE])
        with self._tx() as conn:
            cursor = conn.execute(
                f"UPDATE runs SET {', '.join(sets)} WHERE run_id = ? AND status = ?",
                params,
            )
            return cursor.rowcount > 0

    def get_run(self, run_id: str, *, lock=False) -> Optional[Dict[str, Any]]:
        row = self._conn.execute(
            "SELECT * FROM runs WHERE run_id = ?" + (self._write_lock if lock else ""), (run_id,)
        ).fetchone()
        return self._run_dict(row) if row else None

    @staticmethod
    def _run_dict(row):
        run = dict(row)
        run.pop("rowid", None)
        return run

    def list_runs(self, conv_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM runs WHERE conv_id = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (conv_id, max(1, min(limit, 200))),
        ).fetchall()
        return [self._run_dict(row) for row in rows]

    def cancel_run(self, run_id: str, *, reason: str = "", actor: str = "agent-console",
                   only_if_unlocked: bool = False) -> bool:
        """人工/运维取消一次运行：条件更新 running → cancelled，审计同事务。

        与 finish_run 同一条规则：False 表示运行已终结（或不存在的对账竞争），
        调用方必须当作幂等 no-op 处理。
        """
        now = self._now()
        with self._tx() as conn:
            row = conn.execute(
                "SELECT conv_id, user_id FROM runs WHERE run_id = ? AND status = ?" + self._write_lock,
                (run_id, RUN_ACTIVE),
            ).fetchone()
            if row is None:
                return False
            if only_if_unlocked and conn.execute(
                "SELECT 1 FROM turn_locks WHERE run_id=? AND expires_at>?", (run_id, self._now())
            ).fetchone():
                return False
            conn.execute(
                "UPDATE runs SET status = ?, completed_at = ? WHERE run_id = ? AND status = ?",
                (RUN_CANCELLED, now, run_id, RUN_ACTIVE),
            )
            conn.execute(
                "INSERT INTO audit_logs(ts, user_id, conv_id, run_id, action, resource_type, resource_id, details) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (now, row["user_id"], row["conv_id"], run_id, "run.cancelled", "run", run_id,
                 mask_pii(json.dumps({"reason": reason, "actor": actor}, ensure_ascii=False))),
            )
        return True

    def reconcile_stale_runs(self, max_age_s: float = 600.0) -> List[Dict[str, Any]]:
        """僵尸运行对账：进程在 create_run 与 finish_run 之间崩溃会留下永远
        running 的记录。启动时把超过 max_age 仍处 running 的运行归档为
        cancelled（cancel_run 的同事务审计同样生效），返回被归档的运行。"""
        cutoff = (self._clock() - timedelta(seconds=max_age_s)).isoformat(
            timespec="milliseconds"
        )
        rows = self._conn.execute(
            "SELECT run_id, conv_id, created_at FROM runs WHERE status = ? AND created_at < ?",
            (RUN_ACTIVE, cutoff),
        ).fetchall()
        reconciled = []
        for row in rows:
            if self.cancel_run(row["run_id"], reason="reconcile_stale_on_startup", actor="system", only_if_unlocked=True):
                reconciled.append(dict(row))
        return reconciled

    # ── 运行事件（断线恢复的回放源）──────────────────────────────────────────

    def append_event(self, run_id: str, event_type: str, payload: Dict[str, Any]) -> int:
        with self._tx() as conn:
            cursor = conn.execute(
                "INSERT INTO run_events(run_id, type, payload, created_at) VALUES(?,?,?,?)" + self._event_return,
                (run_id, event_type, _masked_json(payload), self._now()),
            )
            return int(cursor.fetchone()["id"] if self._event_return else cursor.lastrowid)

    def list_events(self, run_id: str, after_seq: int = 0) -> List[Dict[str, Any]]:
        """按 seq 回放事件；断线客户端带上已消费的 seq 即可增量续读。"""
        rows = self._conn.execute(
            "SELECT id AS seq, run_id, type, payload, created_at FROM run_events "
            "WHERE run_id = ? AND id > ? ORDER BY id",
            (run_id, max(0, after_seq)),
        ).fetchall()
        events = []
        for row in rows:
            event = dict(row)
            event["payload"] = json.loads(event["payload"])
            events.append(event)
        return events

    def latest_pending_revision(self, conv_id: str) -> Optional[Dict[str, Any]]:
        """取该会话最近一条带修订意见的 pending 工单，供下一次运行注入修订上下文。

        revise 不终结工单，意见只写在工单上——这里是把"坐席要求"重新送进
        对话闭环的唯一读取口，保证修订不会被静默丢掉。
        """
        row = self._conn.execute(
            "SELECT ticket_id, run_id, kind, revision_note, revision_count, created_at "
            "FROM handoff_tickets WHERE conv_id = ? AND status = ? AND revision_count > 0 "
            "ORDER BY created_at DESC LIMIT 1",
            (conv_id, HANDOFF_PENDING),
        ).fetchone()
        return dict(row) if row else None

    # ── 会话级 turn lock ─────────────────────────────────────────────────────

    def acquire_turn_lock(self, conv_id: str, run_id: str, ttl_s: float = 180.0) -> Optional[str]:
        """获取会话执行锁。

        返回 token 表示获取成功（同一 run_id 重入返回原 token，对应重试场景）；
        返回 None 表示锁被其它运行持有且未过期，调用方应返回 409。
        锁不主动释放时随 TTL 自动失效，进程崩溃不会造成死锁。
        """
        now = self._clock()
        existing = self._conn.execute(
            "SELECT run_id, token, expires_at FROM turn_locks WHERE conv_id = ?",
            (conv_id,),
        ).fetchone()
        if existing is not None:
            if existing["run_id"] == run_id and existing["expires_at"] > now.isoformat(timespec="milliseconds"):
                return existing["token"]
            if existing["expires_at"] > now.isoformat(timespec="milliseconds"):
                return None
        token = secrets.token_hex(16)
        with self._tx() as conn:
            cursor = conn.execute(
                "INSERT INTO turn_locks(conv_id, run_id, token, acquired_at, expires_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(conv_id) DO UPDATE SET "
                "run_id = excluded.run_id, token = excluded.token, "
                "acquired_at = excluded.acquired_at, expires_at = excluded.expires_at "
                "WHERE turn_locks.expires_at <= excluded.acquired_at",
                (conv_id, run_id, token, now.isoformat(timespec="milliseconds"),
                 (now + timedelta(seconds=ttl_s)).isoformat(timespec="milliseconds")),
            )
            if cursor.rowcount == 0:
                current = conn.execute(
                    "SELECT token FROM turn_locks WHERE conv_id=? AND run_id=?", (conv_id, run_id)
                ).fetchone()
                return current["token"] if current else None
        return token

    def heartbeat_turn_lock(self, conv_id: str, token: str, ttl_s: float = 180.0) -> bool:
        """长调用续租；token 不匹配说明锁已易主，调用方必须停止本次执行。"""
        expires_at = (
            self._clock() + timedelta(seconds=ttl_s)
        ).isoformat(timespec="milliseconds")
        with self._tx() as conn:
            cursor = conn.execute(
                "UPDATE turn_locks SET expires_at = ? WHERE conv_id = ? AND token = ? AND expires_at > ?",
                (expires_at, conv_id, token, self._now()),
            )
            return cursor.rowcount > 0

    def release_turn_lock(self, conv_id: str, token: str) -> bool:
        with self._tx() as conn:
            cursor = conn.execute(
                "DELETE FROM turn_locks WHERE conv_id = ? AND token = ?", (conv_id, token)
            )
            return cursor.rowcount > 0

    def active_lock(self, conv_id: str) -> Optional[Dict[str, Any]]:
        row = self._conn.execute(
            "SELECT conv_id, run_id, acquired_at, expires_at FROM turn_locks WHERE conv_id = ?",
            (conv_id,),
        ).fetchone()
        if row is None:
            return None
        if row["expires_at"] <= self._clock().isoformat(timespec="milliseconds"):
            return None
        return dict(row)

    # ── 人工确认门（升级工单）────────────────────────────────────────────────

    def create_handoff(
        self,
        *,
        run_id: str,
        conv_id: str,
        user_id: str,
        kind: str,
        summary: str,
        draft: Optional[Dict[str, Any]] = None,
        priority: int = 3,
    ) -> str:
        """创建待人工确认的处置工单。AI 的升级建议默认不自动执行，
        必须经过 accept / reject / revise 的显式人工决策。"""
        ticket_id = str(uuid.uuid4())[:12]
        now = self._now()
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO handoff_tickets(ticket_id, run_id, conv_id, user_id, kind, priority, "
                "summary, draft, status, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (ticket_id, run_id, conv_id, user_id, kind, priority,
                 mask_pii(summary), _masked_json(draft or {}), HANDOFF_PENDING, now),
            )
            conn.execute(
                "INSERT INTO audit_logs(ts, user_id, conv_id, run_id, action, resource_type, resource_id, details) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (now, user_id, conv_id, run_id, "handoff.created", "handoff_ticket", ticket_id,
                 json.dumps({"kind": kind, "priority": priority}, ensure_ascii=False)),
            )
        return ticket_id

    def _ticket(self, row, now=None):
        ticket = dict(row)
        ticket.pop("rowid", None)
        ticket["draft"] = json.loads(ticket["draft"])
        if ticket["lease_until"] and ticket["lease_until"] <= (now or self._now()):
            ticket["assignee"] = ticket["lease_until"] = None
        return ticket

    def get_handoff(self, ticket_id: str) -> Optional[Dict[str, Any]]:
        row = self._conn.execute(
            "SELECT * FROM handoff_tickets WHERE ticket_id = ?", (ticket_id,)
        ).fetchone()
        if row is None:
            return None
        return self._ticket(row)

    def list_handoffs(
        self, status: Optional[str] = None, limit: int = 50, *, q: str = "", offset: int = 0,
        searching_agent: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        clauses, args = [], []
        if status:
            clauses.append("status = ?")
            args.append(status)
        if q.strip():
            # Hidden summary and note fields cannot become a search oracle.
            if searching_agent:
                clauses.append("((status='pending' AND (assignee IS NULL OR assignee=? OR lease_until<=?)) "
                               "OR (status!='pending' AND resolver=?))")
                args.extend([searching_agent, self._now(), searching_agent])
            clauses.append("(" + " OR ".join(
                f"{self._match}(lower({column}), ?) > 0"
                for column in ("ticket_id", "summary", "revision_note")
            ) + ")")
            args.extend([q.strip().lower()] * 3)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = self._conn.execute(
            "SELECT * FROM handoff_tickets" + where +
            " ORDER BY priority, created_at, rowid LIMIT ? OFFSET ?",
            (*args, max(1, min(limit, 200)), max(0, offset)),
        ).fetchall()
        now = self._now()
        return [self._ticket(row, now) for row in rows]

    def resolve_handoff(
        self, ticket_id: str, decision: str, note: str = "",
        resolver: str = "agent-console", expected_version: Optional[int] = None,
        actor_role: str = "agent",
    ) -> Optional[Dict[str, Any]]:
        """Check the version and lease under the same write lock as the decision."""
        if decision not in (*_TICKET_DECISIONS, "claim", "release"):
            raise ValueError(f"非法决策: {decision}")
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM handoff_tickets WHERE ticket_id = ?" + self._write_lock, (ticket_id,),
            ).fetchone()
            if row is None or row["status"] != HANDOFF_PENDING:
                return None
            if expected_version is not None and row["version"] != expected_version:
                return None
            instant = self._clock()
            now = instant.isoformat(timespec="milliseconds")
            owner = self._ticket(row, now)["assignee"]
            if (owner and owner != resolver) or (decision == "release" and not owner):
                return None
            until = (instant + timedelta(minutes=5)).isoformat(timespec="milliseconds")
            if decision == "revise":
                # Unclaimed tickets stay open for collaborative revision.
                changed = conn.execute(
                    "UPDATE handoff_tickets SET revision_note=?, revision_count=revision_count+1, "
                    "version=version+1, assignee=?, lease_until=?, revised_by=? WHERE ticket_id=?" + self._ticket_return,
                    (mask_pii(note), owner, until if owner else None, resolver, ticket_id),
                )
            elif decision in ("claim", "release"):
                changed = conn.execute(
                    "UPDATE handoff_tickets SET assignee=?, lease_until=?, version=version+1 WHERE ticket_id=?" + self._ticket_return,
                    (resolver if decision == "claim" else None, until if decision == "claim" else None, ticket_id),
                )
            else:
                changed = conn.execute(
                    "UPDATE handoff_tickets SET status=?, resolved_at=?, resolver=?, "
                    "assignee=NULL, lease_until=NULL, version=version+1 WHERE ticket_id=?" + self._ticket_return,
                    (_TICKET_DECISIONS[decision], now, resolver, ticket_id),
                )
            if decision == "revise":
                conn.execute(
                    "INSERT INTO run_events(run_id,type,payload,created_at) VALUES(?,?,?,?)",
                    (row["run_id"], "handoff.revision_requested", _masked_json({
                        "ticket_id": ticket_id, "note": note, "revision_count": row["revision_count"] + 1,
                    }), now),
                )
            actions = {"claim": "claimed", "release": "released", "revise": "revised",
                       "accept": "accepted", "reject": "rejected"}
            conn.execute(
                "INSERT INTO audit_logs(ts,user_id,conv_id,run_id,action,resource_type,resource_id,details,actor) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (now, row["user_id"], row["conv_id"], row["run_id"], "handoff." + actions[decision],
                 "handoff_ticket", ticket_id,
                 _masked_json({"note": note, "resolver": resolver, "version": row["version"] + 1,
                               "role": actor_role, "status": 200}), resolver),
            )
            if self._ticket_return:
                return self._ticket(changed.fetchone(), now)
            return self.get_handoff(ticket_id)

    # ── 审计 ─────────────────────────────────────────────────────────────────

    def audit(
        self,
        *,
        action: str,
        actor: str = "",
        user_id: str = "",
        conv_id: str = "",
        run_id: str = "",
        resource_type: str = "",
        resource_id: str = "",
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO audit_logs(ts, user_id, conv_id, run_id, action, resource_type, resource_id, details, actor) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (self._now(), user_id, conv_id, run_id, action, resource_type, resource_id,
                 _masked_json(details or {}), actor),
            )

    def list_audit(
        self,
        action: str = "",
        resource_type: str = "",
        resource_id: str = "",
        limit: int = 100,
        actor: str = "",
    ) -> List[Dict[str, Any]]:
        query = "SELECT * FROM audit_logs"
        conditions: List[str] = []
        params: List[Any] = []
        if actor:
            conditions.append("actor = ?")
            params.append(actor)
        if action:
            conditions.append("action = ?")
            params.append(action)
        if resource_type:
            conditions.append("resource_type = ?")
            params.append(resource_type)
        if resource_id:
            conditions.append("resource_id = ?")
            params.append(resource_id)
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, min(limit, 500)))
        rows = self._conn.execute(query, params).fetchall()
        entries = []
        for row in rows:
            entry = dict(row)
            entry["details"] = json.loads(entry["details"])
            entries.append(entry)
        return entries
