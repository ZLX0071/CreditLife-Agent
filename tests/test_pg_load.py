"""Repeatable loopback workload with isolated accounts and a temporary database."""
import asyncio
import os
import sys
import time
from collections import Counter
from contextlib import AsyncExitStack, closing

import httpx
import psycopg
import pytest

from core.runtime import PostgresStore
from test_distributed import port, registry, stop
from test_high_availability import BIN, cluster, eventually

pytestmark = pytest.mark.skipif(not BIN, reason="Set TEST_PG_BIN to run the PostgreSQL workload")


def test_workbench_load(cluster, tmp_path):
    dsn, _, launch, env, _ = cluster
    accounts = tmp_path / "accounts.json"
    codes = registry(accounts)
    env.update(CREDITLIFE_POSTGRES_DSN=dsn, CREDITLIFE_IDENTITIES_FILE=str(accounts))
    count = int(os.getenv("TEST_PG_REQUESTS", "512"))
    concurrency = int(os.getenv("TEST_PG_CLIENTS", "32"))
    assert count >= concurrency >= 2
    for size in (1, 6):
        env["CREDITLIFE_PG_POOL_SIZE"] = str(size)
        number = port()
        url = f"http://127.0.0.1:{number}"
        with closing(PostgresStore(dsn, "north")) as store:
            with store.atomic():
                ids = [store.create_handoff(run_id=str(n), conv_id=str(n), user_id="test",
                                            kind="test", summary="并发演练") for n in range(count + 1)]
        proc = launch(sys.executable, "-m", "uvicorn", "api.main:app", "--host", "127.0.0.1",
                      "--port", str(number), "--no-access-log", "--log-level", "error")
        with httpx.Client(base_url=url, trust_env=False) as client:
            eventually(lambda: client.get("/health").is_success)
            headers = {"X-API-Key": codes["north-agent1"]}
            token = client.post("/auth/login", headers=headers).json()["token"]
        asyncio.run(workload(url, token, ids, concurrency, size, dsn))
        stop(proc)
        with psycopg.connect(dsn) as conn:
            versions, audits, distinct_audits = conn.execute("""
                SELECT (SELECT count(*) FROM creditlife_north.handoff_tickets
                        WHERE ticket_id=ANY(%s) AND version=1),
                       (SELECT count(*) FROM creditlife_north.audit_logs
                        WHERE resource_id=ANY(%s) AND action='handoff.claimed'),
                       (SELECT count(DISTINCT resource_id) FROM creditlife_north.audit_logs
                        WHERE resource_id=ANY(%s) AND action='handoff.claimed')
            """, (ids, ids, ids)).fetchone()
            assert versions == audits == distinct_audits == count + 1


async def workload(url, token, ids, concurrency, size, dsn):
    # One persistent HTTP connection per simulated seat. Avoid a shared client-side queue.
    async with AsyncExitStack() as stack:
        clients = [await stack.enter_async_context(httpx.AsyncClient(
            base_url=url, trust_env=False, timeout=12, headers={"Authorization": "Bearer " + token}
        )) for _ in range(concurrency)]

        async def claim(client, ticket):
            start = time.perf_counter()
            r = await client.post(f"/handoffs/{ticket}/resolve", json={"decision": "claim", "version": 0})
            return r.status_code, (time.perf_counter() - start) * 1000

        hot = await asyncio.gather(*(claim(client, ids[-1]) for client in clients))
        assert Counter(code for code, _ in hot) == {200: 1, 409: concurrency - 1}
        # Simulate a slow unrelated transaction. Only one ticket is blocked.
        with psycopg.connect(dsn) as blocker:
            blocker.execute("SELECT * FROM creditlife_north.handoff_tickets WHERE ticket_id=%s FOR UPDATE",
                            (ids[0],))
            stalled = asyncio.create_task(claim(clients[0], ids[0]))
            for _ in range(200):
                if blocker.execute("SELECT 1 FROM pg_stat_activity WHERE wait_event_type='Lock' "
                                   "AND query LIKE 'SELECT * FROM handoff_tickets%'").fetchone():
                    break
                blocker.execute("SELECT pg_stat_clear_snapshot()")
                await asyncio.sleep(.01)
            else:
                pytest.fail("no waiter observed")
            probes = [asyncio.create_task(clients[i].get("/handoffs/" + ids[i])) for i in range(1, concurrency)]
            await asyncio.sleep(.5)
            completed = sum(t.done() for t in probes)
        assert (await stalled)[0] == 200
        assert all(r.status_code == 200 for r in await asyncio.gather(*probes))
        if size > 1:
            assert completed > 0
        queue = iter(ids[1:-1])

        async def worker(client):
            return [await claim(client, i) for i in queue]

        start = time.perf_counter()
        results = await asyncio.gather(*(worker(client) for client in clients))
        elapsed = time.perf_counter() - start
        rows = [row for group in results for row in group]
        statuses = Counter(code for code, _ in rows)
        assert statuses == {200: len(ids) - 2}
        ms = sorted(t for _, t in rows)
        print(f"pool={size} clients={concurrency} independent={len(rows)} rps={len(rows)/elapsed:.1f} "
              f"p50={ms[len(ms)//2]:.1f}ms p95={ms[int(len(ms)*.95)]:.1f}ms "
              f"p99={ms[int(len(ms)*.99)]:.1f}ms during_lock={completed}/{len(probes)}")


def test_recover_saturated_pool(cluster, monkeypatch):
    """An exhausted pool must reject excess work without borrowing another transaction."""
    from concurrent.futures import ThreadPoolExecutor
    from core.runtime import StorageUnavailable

    monkeypatch.setenv("CREDITLIFE_PG_POOL_SIZE", "1")
    with closing(PostgresStore(cluster[0], "north")) as store, ThreadPoolExecutor(1) as pool:
        with store.atomic():
            ticket = store.create_handoff(run_id="r", conv_id="c", user_id="test",
                                          kind="test", summary="initial")
            reader = pool.submit(store.get_handoff, ticket)
            with pytest.raises(StorageUnavailable):
                reader.result(timeout=6)
        assert store.get_handoff(ticket)["version"] == 0
        for n, decision in enumerate(("claim", "revise", "release", "accept")):
            changed = store.resolve_handoff(ticket, decision, note="test", expected_version=n)
            assert changed["version"] == n + 1
            assert changed == store.get_handoff(ticket)
        assert changed["revision_count"] == 1
        assert len(store.list_events("r")) == 1


def test_parallel_chat_transactions(cluster, tmp_path):
    """Independent offline chats must never share a transaction or transcript."""
    dsn, _, launch, env, _ = cluster
    accounts = tmp_path / "accounts.json"
    codes = registry(accounts)
    env.update(CREDITLIFE_POSTGRES_DSN=dsn, CREDITLIFE_IDENTITIES_FILE=str(accounts))
    number = port()
    url = f"http://127.0.0.1:{number}"
    launch(sys.executable, "-m", "uvicorn", "api.main:app", "--host", "127.0.0.1",
           "--port", str(number), "--no-access-log", "--log-level", "error")
    with httpx.Client(base_url=url, trust_env=False) as client:
        eventually(lambda: client.get("/health").is_success)
        token = client.post("/auth/login", headers={"X-API-Key": codes["north-alex"]}).json()["token"]

    async def chats():
        async with httpx.AsyncClient(base_url=url, trust_env=False, timeout=15,
                                     headers={"Authorization": "Bearer " + token}) as client:
            results = await asyncio.gather(*(client.post(
                "/chat", json={"conv_id": f"case-{i}", "message": f"测试工单{i} 转人工"}
            ) for i in range(32)))
            assert all(r.is_success for r in results)
            assert len({r.json()["ticket_id"] for r in results}) == 32

    asyncio.run(chats())
    with psycopg.connect(dsn) as conn:
        conn.execute("SET search_path TO creditlife_north")
        assert conn.execute("SELECT count(*) FROM turn_locks").fetchone()[0] == 0
        rows = conn.execute("""
            SELECT r.conv_id, m.content
            FROM runs r JOIN messages m USING (conv_id,run_id)
            JOIN handoff_tickets t USING (conv_id,run_id)
            JOIN audit_logs a ON a.run_id=r.run_id AND a.conv_id=r.conv_id
            WHERE r.status='completed' AND m.role='user' AND a.action='chat.turn'
        """).fetchall()
        assert sorted(rows) == sorted((f"case-{i}", f"测试工单{i} 转人工") for i in range(32))
