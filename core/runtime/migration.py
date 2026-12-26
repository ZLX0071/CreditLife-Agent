"""Quiescent per-tenant SQLite snapshot import. Never merges two populated stores."""
import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from psycopg import sql

from .postgres import PostgresStore

# Never copy temporary lock credentials. Preserve the SQLite tie-break order.
TABLES = {
    "conversations": "conv_id", "messages": "id", "runs": "rowid",
    "run_events": "id", "handoff_tickets": "rowid", "audit_logs": "id",
    "desk_records": "record_key", "local_docs": "title", "revoked_sessions": "token_hash",
}


def _fingerprint(cursor, destination=None, insert=None):
    checksum = hashlib.sha256()
    count = 0
    while rows := cursor.fetchmany(500):
        if destination is not None:
            destination.executemany(insert, rows)
        for row in rows:
            values = list(row.values()) if isinstance(row, dict) else list(row)
            checksum.update(json.dumps(values, ensure_ascii=False).encode() + b"\n")
        count += len(rows)
    return count, checksum.hexdigest()


def migrate_sqlite(path, dsn, tenant):
    source = Path(path).resolve(strict=True)
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
        src.execute("BEGIN")
        tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        required = (set(TABLES) - {"local_docs", "revoked_sessions", "desk_records"}) | {"turn_locks"}
        if required - tables:
            raise ValueError("源库缺少运行时表")
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        if (src.execute("SELECT 1 FROM runs WHERE status='running' LIMIT 1").fetchone()
                or src.execute("SELECT 1 FROM turn_locks WHERE expires_at>? LIMIT 1", (now,)).fetchone()):
            raise ValueError("存在活动运行或会话锁，请停止写入并完成对账")
        # Before authenticated principals, even a name resembling a principal was untrusted.
        legacy = "version" not in {r[1] for r in src.execute("PRAGMA table_info(handoff_tickets)")}
        if legacy and tenant != "default":
            raise ValueError("旧版身份仅允许迁入 default")
        if not legacy:
            for (subject,) in src.execute(
                "SELECT user_id FROM conversations UNION SELECT user_id FROM runs "
                "UNION SELECT user_id FROM handoff_tickets UNION SELECT user_id FROM audit_logs"
            ):
                if ":principal:" in subject and not subject.startswith(tenant + ":principal:"):
                    raise ValueError("源数据的租户身份与目标不匹配")
                if subject.startswith("principal:") and tenant != "default":
                    raise ValueError("旧版身份仅允许迁入 default")
        if "desk_records" in tables:
            prefix = "" if tenant == "default" else tenant + ":"
            for (owner,) in src.execute("SELECT DISTINCT owner FROM desk_records"):
                if not owner.startswith(prefix + "principal:"):
                    raise ValueError("业务记录与目标租户不匹配")
        with closing(PostgresStore(dsn, tenant)) as store, store._tx() as db:
            pg = db.connection
            pg.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (store.schema,))
            targets = [*TABLES, "turn_locks", "imports"]
            pg.execute(sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(
                sql.SQL(",").join(map(sql.Identifier, targets))))
            prior = pg.execute("SELECT digest FROM imports").fetchone()
            if not prior:
                for table in targets:
                    if pg.execute(sql.SQL("SELECT 1 FROM {} LIMIT 1").format(sql.Identifier(table))).fetchone():
                        raise ValueError("目标已有业务数据，拒绝覆盖")
            report = {}
            for table, key in TABLES.items():
                if table not in tables:
                    continue
                cols = [r[1] for r in src.execute(f'PRAGMA table_info("{table}")')]
                if key == "rowid":
                    cols.insert(0, "rowid")
                # Identifiers originate in the snapshot and must be quoted on both sides.
                sqlite_names = ",".join('"' + c.replace('"', '""') + '"' for c in cols)
                if legacy and table in ("conversations", "runs", "handoff_tickets"):
                    sqlite_names = sqlite_names.replace('"user_id"', """'legacy:' || "user_id" """)
                rows = src.execute(f'SELECT {sqlite_names} FROM "{table}" ORDER BY "{key}"')
                names = sql.SQL(",").join(map(sql.Identifier, cols))
                target = sql.Identifier(table)
                insert = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                    target, names, sql.SQL(",").join(sql.Placeholder() for _ in cols))
                with pg.cursor() as out:
                    fingerprint = _fingerprint(rows, None if prior else out, insert)
                report[table] = fingerprint
                if prior:
                    continue
                order = sql.Identifier(key)
                if key in ("title", "conv_id", "record_key"):
                    order = sql.SQL('{} COLLATE "C"').format(order)
                with pg.cursor(name="verify_" + table) as check:
                    check.execute(sql.SQL("SELECT {} FROM {} ORDER BY {}").format(names, target, order))
                    if _fingerprint(check) != fingerprint:
                        raise ValueError(f"{table} 逐行校验不一致")
                if key in ("id", "rowid"):
                    next_id = pg.execute(sql.SQL("SELECT COALESCE(max({}),0)+1 AS value FROM {}").format(
                        sql.Identifier(key), target)).fetchone()["value"]
                    pg.execute(sql.SQL("ALTER SEQUENCE {} RESTART WITH {}").format(
                        sql.Identifier(f"{table}_{key}_seq"), sql.Literal(next_id)))
            digest = hashlib.sha256(json.dumps(report, sort_keys=True).encode()).hexdigest()
            counts = {k: v[0] for k, v in report.items()}
            if prior and prior["digest"] != digest:
                raise ValueError("已导入另一份快照，拒绝合并")
            if not prior:
                pg.execute("INSERT INTO imports(digest,counts) VALUES(%s,%s)", (digest, json.dumps(counts)))
            return {"tenant": tenant, "already_imported": bool(prior), "counts": counts, "digest": digest}
