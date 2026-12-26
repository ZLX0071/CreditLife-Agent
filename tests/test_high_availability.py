"""Disposable loopback PostgreSQL streaming pair and Redis Sentinel quorum."""
import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import psycopg
import pytest
from redis import Redis, RedisError

from core.runtime import PostgresStore, RuntimeStore, migrate_sqlite
from memory.conversation_memory import MemoryManager, MsgRole
from test_distributed import ROOT, SERVER, port, registry, stop

BIN = os.getenv("TEST_PG_BIN") or os.path.dirname(shutil.which("initdb") or "")
pytestmark = pytest.mark.skipif(not BIN, reason="Set TEST_PG_BIN for PostgreSQL integration")


def eventually(check):
    for _ in range(300):
        try:
            if check():
                return
        except (psycopg.OperationalError, RedisError, httpx.TransportError):
            pass
        time.sleep(.1)
    pytest.fail(f"timeout waiting for {check}")


@pytest.fixture
def cluster(tmp_path):
    with ExitStack() as stack:
        env = dict(PATH=os.environ["PATH"], HOME=str(tmp_path), CREDITLIFE_OFFLINE="1")

        def launch(*args):
            process = subprocess.Popen(args, cwd=ROOT, env=env, stdout=subprocess.DEVNULL)
            stack.callback(stop, process)
            return process

        primary, replica = tmp_path / "primary", tmp_path / "replica"
        first, second = port(), port()
        dsn = f"postgresql://qa@127.0.0.1:{first},127.0.0.1:{second}/postgres"

        def run(tool, *args):
            subprocess.run([Path(BIN) / tool, *args], env=env, check=True, timeout=30,
                           stdout=subprocess.DEVNULL)

        def query(number, statement, params=()):
            with psycopg.connect(f"postgresql://qa@127.0.0.1:{number}/postgres") as conn:
                return conn.execute(statement, params).fetchone()[0]

        def start(folder, number):
            proc = launch(Path(BIN) / "postgres", "-D", folder, "-k", "", "-h", "127.0.0.1",
                          "-p", str(number), "-c", "log_min_messages=warning")
            eventually(lambda: query(number, "SELECT 1"))
            return proc

        run("initdb", "-D", primary, "-U", "qa", "--no-locale", "--encoding=UTF8", "--auth=trust")
        leader = start(primary, first)

        def promote():
            run("pg_basebackup", "-D", replica, "-h", "127.0.0.1", "-p", str(first), "-U", "qa",
                "-X", "stream", "-R", "-c", "fast")
            start(replica, second)
            assert query(second, "SELECT pg_is_in_recovery()")
            return switch

        def switch():
            lsn = query(first, "SELECT pg_current_wal_flush_lsn()::text")
            eventually(lambda: query(second, "SELECT pg_last_wal_replay_lsn() >= %s::pg_lsn", (lsn,)))
            leader.send_signal(signal.SIGINT)
            leader.wait(timeout=10)
            run("pg_ctl", "-D", replica, "-w", "promote")
            assert not query(second, "SELECT pg_is_in_recovery()")

        yield dsn, promote, launch, env, stack


def test_snapshot(cluster, tmp_path):
    dsn = cluster[0]
    source = tmp_path / "history.db"
    with closing(RuntimeStore(str(source))) as old:
        old.claim_conversation("legacy", "alex")
        old.append_message("legacy", "r", "user", "旧版记录")
        old.create_run("r", "legacy", "alex")
        old.append_event("r", "test", {})
        with pytest.raises(ValueError, match="活动"):
            migrate_sqlite(source, dsn, "default")
        old.finish_run("r", "completed")
        old.create_handoff(run_id="r", conv_id="legacy", user_id="alex", kind="test", summary="旧版")
        old.claim_conversation("forged", "principal:customer:alex")
    with closing(sqlite3.connect(source)) as db, db:
        for name in ("version", "assignee", "lease_until", "revised_by"):
            db.execute("ALTER TABLE handoff_tickets DROP COLUMN " + name)
        db.execute("DROP INDEX idx_audit_actor")
        db.execute("ALTER TABLE audit_logs DROP COLUMN actor")
        db.execute("DROP TABLE local_docs")
        db.execute("DROP TABLE revoked_sessions")
    before = source.read_bytes()
    with closing(PostgresStore(dsn, "default")) as target:
        db = target._conn
        db.execute("ALTER TABLE run_events ADD CONSTRAINT forced_failure CHECK(false)")
        with pytest.raises(psycopg.errors.CheckViolation):
            migrate_sqlite(source, dsn, "default")
        assert not target.list_messages("legacy")
        db.execute("ALTER TABLE run_events DROP CONSTRAINT forced_failure")
        result = migrate_sqlite(source, dsn, "default")
        assert result["counts"]["handoff_tickets"] == 1
        assert migrate_sqlite(source, dsn, "default")["already_imported"]
        assert source.read_bytes() == before
        assert not target.claim_conversation("legacy", "principal:customer:alex")
        assert not target.can_read_chat("forged", "principal:customer:alex", "customer")
        assert not target.claim_conversation("forged", "principal:customer:alex")
        assert target.list_messages("legacy")[0]["content"] == "旧版记录"
        target.append_message("legacy", "r", "assistant", "新记录")
        assert target.list_messages("legacy")[-1]["id"] == 2
    source = tmp_path / "modern.db"
    with closing(RuntimeStore(str(source))) as old:
        old.claim_conversation("other", "north:principal:customer:alex")
    with pytest.raises(ValueError, match="租户"):
        migrate_sqlite(source, dsn, "south")
    with closing(PostgresStore(dsn, "north")) as target:
        target.claim_conversation("current", "north:principal:customer:alex")
        with pytest.raises(ValueError, match="目标已有"):
            migrate_sqlite(source, dsn, "north")


def test_concurrent_owners_and_leases(cluster):
    with ExitStack() as stack, ThreadPoolExecutor(2) as pool:
        stores = [stack.enter_context(closing(PostgresStore(cluster[0], "north"))) for _ in range(2)]
        barrier = threading.Barrier(2)

        def race(i):
            barrier.wait(timeout=5)
            claimed = stores[i].claim_conversation("shared", f"north:principal:customer:u{i}")
            barrier.wait(timeout=5)
            token = stores[i].acquire_turn_lock("shared", f"r{i}")
            return claimed, token

        results = list(pool.map(race, range(2)))
        assert sum(claimed for claimed, _ in results) == 1
        assert sum(bool(token) for _, token in results) == 1
        winner = next(i for i, (_, token) in enumerate(results) if token)
        token = results[winner][1]
        assert not stores[1-winner].release_turn_lock("shared", "stale")
        assert stores[winner].heartbeat_turn_lock("shared", token)
        assert stores[winner].release_turn_lock("shared", token)


def redis_group(tmp_path, launch, stack):
    ports = [port() for _ in range(6)]

    def client(number):
        node = Redis(host="127.0.0.1", port=number, decode_responses=True, socket_timeout=1)
        stack.callback(node.close)
        eventually(node.ping)
        return node

    for number in ports[:3]:
        directory = tmp_path / str(number)
        directory.mkdir()
        extra = [] if number == ports[0] else ["--replicaof", "127.0.0.1", str(ports[0])]
        proc = launch(SERVER, "--bind", "127.0.0.1", "--port", str(number), "--save", "",
                      "--dir", directory, "--repl-diskless-sync-delay", "0", *extra)
        if not extra:
            primary = proc
    nodes = [client(n) for n in ports[:3]]
    eventually(lambda: all(c.info("replication")["master_link_status"] == "up" for c in nodes[1:]))
    for number in ports[3:]:
        config = tmp_path / f"{number}.conf"
        config.write_text(f"""port {number}
bind 127.0.0.1
dir "{tmp_path}"
sentinel announce-ip 127.0.0.1
sentinel announce-port {number}
sentinel monitor creditlife 127.0.0.1 {ports[0]} 2
sentinel down-after-milliseconds creditlife 1200
sentinel failover-timeout creditlife 8000
sentinel parallel-syncs creditlife 1
""")
        launch(SERVER, config, "--sentinel")
    sentinels = [client(n) for n in ports[3:]]
    eventually(lambda: all(s.sentinel_master("creditlife")["num-other-sentinels"] == 2
                           for s in sentinels))

    def switch():
        primary.kill()
        primary.wait(timeout=5)

        def elected():
            votes = {int(s.execute_command("SENTINEL", "get-master-addr-by-name", "creditlife")[1])
                     for s in sentinels}
            return len(votes) == 1 and votes.pop() in ports[1:3]
        eventually(elected)
        return next(c for c in nodes[1:] if c.info("replication")["role"] == "master")

    return ",".join(f"127.0.0.1:{n}" for n in ports[3:]), nodes, switch


@pytest.mark.skipif(not SERVER, reason="Set TEST_REDIS_SERVER for Sentinel integration")
def test_failover(cluster, tmp_path, monkeypatch):
    dsn, standby, launch, env, stack = cluster
    endpoints, nodes, elect = redis_group(tmp_path, launch, stack)
    accounts = tmp_path / "accounts.json"
    codes = registry(accounts)
    env.update(CREDITLIFE_POSTGRES_DSN=dsn, CREDITLIFE_SENTINELS=endpoints,
               CREDITLIFE_IDENTITIES_FILE=str(accounts))

    def worker():
        number = port()
        env["CREDITLIFE_STATE_DIR"] = str(tmp_path / str(number))
        proc = launch(sys.executable, "-m", "uvicorn", "api.main:app", "--host", "127.0.0.1",
                      "--port", str(number), "--no-access-log", "--log-level", "error")
        client = stack.enter_context(httpx.Client(base_url=f"http://127.0.0.1:{number}",
                                                   trust_env=False, timeout=6))
        eventually(lambda: client.get("/health").is_success)
        return proc, client

    def login(client, name):
        response = client.post("/auth/login", headers={"X-API-Key": codes[name]})
        assert response.is_success
        return {"Authorization": "Bearer " + response.json()["token"]}

    source = tmp_path / "north.db"
    with closing(RuntimeStore(str(source))) as old:
        owner = "north:principal:customer:alex"
        old.claim_conversation("shared", owner)
        old.create_run("history", "shared", owner)
        old.append_message("shared", "history", "user", "北区历史")
        old.append_event("history", "message.user", {"content": "北区历史"})
        old.finish_run("history", "completed")
        old.save_docs({"青鹤旧规": "青鹤旧规详情"})
    cli = [sys.executable, "-m", "scripts.migrate_postgres", "--source", source, "--tenant", "north"]
    result = json.loads(subprocess.check_output(cli, env=env, cwd=ROOT, timeout=20))
    assert result["counts"]["messages"] == result["counts"]["local_docs"] == 1
    assert not result["already_imported"]
    pa, a = worker()
    pb, b = worker()
    switch = standby()
    alice = login(a, "north-alex")
    admin = login(b, "north-admin")
    other = login(b, "south-admin")
    transcript = "/conversations/shared/messages"
    assert "北区历史" in b.get(transcript, headers=alice).text
    another_login = login(b, "north-alex")
    assert b.get(transcript, headers=another_login).status_code == 403
    assert b.get(transcript, headers=login(b, "south-alex")).status_code == 403
    assert a.post("/search?query=青鹤旧规", headers=admin).json()["results"]
    agents = [login(a, f"north-agent{i}") for i in (1, 2)]
    response = a.post("/chat", headers=alice, json={"message": "测试转人工", "conv_id": "shared"})
    assert response.is_success, response.text
    ticket = "/handoffs/" + response.json()["ticket_id"]
    assert b.get(ticket, headers=other).status_code == 404
    barrier = threading.Barrier(2)

    def claim(pair):
        client, headers = pair
        barrier.wait(timeout=5)
        return client.post(ticket + "/resolve", headers=headers,
                           json={"version": 0, "decision": "claim"}).status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(claim, zip([a, b], agents))) == [200, 409]
    visibility = [b.get(transcript, headers=agent, params={"ticket_id": response.json()["ticket_id"]})
                  for agent in agents]
    assert sorted(r.status_code for r in visibility) == [200, 403]
    assert "测试转人工" in next(r for r in visibility if r.is_success).text
    for question in ["查妹妹本月应还"] + ["分期一般怎么算"] * 4:
        assert a.post("/chat", headers=alice, json={"message": question, "conv_id": "challenge"}).is_success
    doc = {"documents": [{"title": "紫鹭专属", "content": "紫鹭专属规则"}]}
    assert a.post("/knowledge/add", headers=admin, json=doc).is_success
    query = "/search?query=紫鹭专属"
    assert b.post(query, headers=admin).json()["results"]
    assert not b.post(query, headers=other).json()["results"]
    stale = login(a, "north-admin")
    key = "creditlife:session:v1:local:" + hashlib.sha256(
        stale["Authorization"].split()[1].encode()).hexdigest()
    binding = nodes[0].get(key)
    assert binding and b.post("/auth/logout", headers=stale).is_success
    monkeypatch.setenv("CREDITLIFE_SENTINELS", endpoints)
    monkeypatch.setattr("chromadb.HttpClient", MagicMock(), raising=False)
    monkeypatch.setattr("chromadb.Settings", MagicMock(), raising=False)

    async def check_memory():
        memory = MemoryManager(api_key="offline-test")
        try:
            await memory.add_message("north", "shared", MsgRole.USER, "before")
            assert await memory._redis.wait(2, 5000) == 2
            elected = elect()
            elected.set(key, binding, ex=60)  # simulate stale replica retaining a logged-out token
            for _ in range(30):
                try:
                    history = await memory._get_working_memory("north", "shared")
                    break
                except RedisError:
                    await asyncio.sleep(.1)
            else:
                pytest.fail("working memory did not reconnect")
            assert [m.content for m in history] == ["before"]
            await memory.add_message("north", "shared", MsgRole.ASSISTANT, "after")
            assert elected.llen(memory._wm_key("north", "shared")) == 2
        finally:
            await memory.close()

    asyncio.run(check_memory())
    eventually(lambda: b.get(ticket, headers=admin).is_success)
    assert b.get(ticket, headers=stale).status_code == 401
    login(a, "north-alex")
    switch()
    for client in (a, b):
        assert client.get(ticket, headers=admin).status_code == 503
        eventually(lambda: client.get(ticket, headers=admin).is_success)
    stop(pa)
    stop(pb)
    _, c = worker()
    assert c.get(ticket, headers=admin).json()["version"] == 1
    audit = c.get("/audit", headers=admin, params={"resource_id": ticket.split("/")[-1]})
    actions = [row["action"] for row in audit.json()["items"]]
    assert actions.count("handoff.claimed") == actions.count("write.conflict") == 1
    assert c.get(ticket, headers=stale).status_code == 401
    assert c.post(query, headers=admin).json()["results"]
    assert "北区历史" in c.get(transcript, headers=alice).text
    assert c.get(transcript, headers=another_login).status_code == 403
    blocked = c.post("/chat", headers=alice, json={"conv_id": "challenge", "message": "上月交易呢"}).json()
    assert "本人" in blocked["response"] and not blocked["sources"]
    own = c.post("/chat", headers=alice, json={"conv_id": "challenge", "message": "我自己的上月交易呢"}).json()
    assert "书店" in own["response"]
    assert c.post("/chat", headers=alice, json={"conv_id": "shared", "message": "你好"}).is_success


def test_desk_migration_and_race(cluster, tmp_path):
    source = tmp_path / "desk.db"
    owner = "north:principal:customer:alex"
    key = "prefs:" + owner
    with closing(RuntimeStore(str(source))) as old:
        assert old.save_desk(key, owner, 0, {"enabled": True})
    with pytest.raises(ValueError, match="租户"):
        migrate_sqlite(source, cluster[0], "south")
    assert migrate_sqlite(source, cluster[0], "north")["counts"]["desk_records"] == 1
    with ExitStack() as stack, ThreadPoolExecutor(2) as pool:
        stores = [stack.enter_context(closing(PostgresStore(cluster[0], "north"))) for _ in range(2)]
        assert stores[0].desk_records("prefs:", owner)[0]["enabled"]
        assert sorted(pool.map(lambda s: s.save_desk(key, owner, 1, {"enabled": False}),
                               stores)) == [False, True]


def test_desk_survives_promotion(cluster, tmp_path, monkeypatch):
    """A request for additional evidence must survive leader replacement and app restart."""
    from fastapi.testclient import TestClient
    from api.main import app
    path = tmp_path / "test-accounts.json"
    codes = registry(path)
    monkeypatch.setenv("CREDITLIFE_IDENTITIES_FILE", str(path))
    monkeypatch.setenv("CREDITLIFE_OFFLINE", "1")
    monkeypatch.setenv("CREDITLIFE_POSTGRES_DSN", cluster[0])

    def login(client, name):
        token = client.post("/auth/login", headers={"X-API-Key": codes[name]}).json()["token"]
        return {"Authorization": "Bearer " + token}

    with TestClient(app) as c:
        customer = login(c, "north-alex")
        agent = login(c, "north-agent1")
        ticket = c.post("/desk", headers=customer, json={"action": "submit", "confirmed": True}).json()["ticket"]
        assert c.post(f"/handoffs/{ticket}/resolve", headers=agent,
                      json=dict(decision="accept", version=0)).is_success
        switch = cluster[1]()
        assert c.post("/desk", headers=agent, json=dict(
            action="request", ticket=ticket, version=1, revision=1,
            summary="交易争议", text="请核对小票")).is_success
    switch()
    with TestClient(app) as c:
        customer = login(c, "north-alex")
        data = c.get("/desk", headers=customer).json()["cases"]
        assert len(data) == 1 and data[0]["state"] == "waiting"
        assert data[0]["messages"][-1]["text"] == "请核对小票"
        assert c.post("/desk", headers=customer, json=dict(
            action="supplement", ticket=ticket, version=2, text="只有一笔")).is_success
        agent = login(c, "north-agent1")
        case = c.get("/desk", headers=agent).json()["cases"][0]
        assert case["version"] == 3 and case["state"] == "processing"
        assert not c.get("/desk", headers=login(c, "south-admin")).json()["cases"]
