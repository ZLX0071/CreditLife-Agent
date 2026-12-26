"""Closed-loop HTTP load against three real PostgreSQL nodes. Never replay a write."""
import asyncio
import math
import os
import statistics
import subprocess
import sys
import time
from collections import Counter
from contextlib import AsyncExitStack, closing
from itertools import count

import httpx
import psycopg

from core.runtime import PostgresStore
from test_distributed import ROOT, port, registry, wait_for


def report(records, phase, start, end):
    rows = [row for row in records if row[0] == phase and row[3] < end]
    assert rows, f"no responses completed during {phase}"
    codes = Counter(r[2] for r in rows)
    elapsed = end - start
    windows = [0] * math.floor(elapsed)
    for _, _, code, done, _ in rows:
        second = int(done - start)
        if code == 200 and 0 <= second < len(windows):
            windows[second] += 1
    latency = sorted(r[4] for r in rows)
    p95, p99 = (latency[math.ceil(len(rows) * p) - 1] for p in (.95, .99))
    print(f"SYNC {phase} duration={elapsed:.1f} counts={dict(codes)} "
          f"rps={sum(windows)/len(windows):.1f} std={statistics.pstdev(windows):.1f} "
          f"p95={p95:.1f}ms p99={p99:.1f}ms max={latency[-1]:.1f}ms", flush=True)
    return codes


async def exercise(group, tmp_path, stop, wait):
    seconds = int(os.getenv("TEST_SYNC_SECONDS", "12"))
    seats = int(os.getenv("TEST_SYNC_CLIENTS", "32"))
    assert 5 <= seconds <= 300 and 2 <= seats <= 128
    direct = group.dsn(range(3))
    capacity = 2000 * (seconds + 80)
    with closing(PostgresStore(direct, "north")):
        with psycopg.connect(direct, target_session_attrs="read-write") as conn:
            conn.execute("""
                INSERT INTO creditlife_north.handoff_tickets
                (ticket_id, run_id, conv_id, user_id, kind, summary, status, created_at)
                SELECT 'w'||n, n, n, 'test', 'handoff', '模拟', 'pending', now()::text
                FROM generate_series(1, %s) AS n
            """, (capacity,))
    available = set()
    while len(available) < len(group.db):
        available.add(port())
    ports = list(available)
    for p, target in zip(ports, group.db):
        group.relay(p, target, "1")
    accounts = tmp_path / "accounts.json"
    codes = registry(accounts)
    env = dict(PATH=os.environ["PATH"], HOME=str(tmp_path), CREDITLIFE_OFFLINE="1",
               CREDITLIFE_POSTGRES_DSN=group.dsn(range(3), ports),
               CREDITLIFE_IDENTITIES_FILE=str(accounts), CREDITLIFE_PG_POOL_SIZE="6",
               CREDITLIFE_CLAIM_RPS=os.getenv("TEST_SYNC_CLAIM_RPS", "0"),
               CREDITLIFE_PG_IO_TIMEOUT="4")
    print(f"SYNC clients={seats} claim_rps={env['CREDITLIFE_CLAIM_RPS']}", flush=True)
    number = port()
    url = f"http://127.0.0.1:{number}"
    async with AsyncExitStack() as stack:
        proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "api.main:app",
                                 "--host", "127.0.0.1", "--port", str(number),
                                 "--no-access-log", "--log-level", "error"],
                                env=env, cwd=ROOT, stdout=subprocess.DEVNULL)
        stack.callback(stop, proc)
        with httpx.Client(base_url=url, trust_env=False, timeout=8) as client:
            wait_for(proc, lambda: client.get("/health").is_success)
            token = client.post("/auth/login", headers={"X-API-Key": codes["north-agent1"]}).json()["token"]
        clients = [await stack.enter_async_context(httpx.AsyncClient(
            base_url=url, trust_env=False, timeout=20, headers={"Authorization": "Bearer " + token}
        )) for _ in range(seats)]
        sequence = count(1)
        records = []
        phase = "warmup"
        times = {phase: time.monotonic()}

        def enter(name):
            nonlocal phase
            phase = name
            times[name] = time.monotonic()
            print(f"SYNC enter {name}", flush=True)

        async def worker(client):
            while phase != "end":
                i = next(sequence)
                assert i <= capacity
                start = time.monotonic()
                response = await client.post(f"/handoffs/w{i}/resolve",
                                             json={"decision": "claim", "version": 0})
                done = time.monotonic()
                records.append((phase, i, response.status_code, done, 1000 * (done - start)))
                if response.status_code != 200:
                    await asyncio.sleep(.1)

        tasks = [asyncio.create_task(worker(c)) for c in clients]
        try:
            await asyncio.sleep(3)
            enter("steady")
            await asyncio.sleep(seconds)
            enter("partition")
            old = group.old
            # Simulate a site cut. Clients retain SQL reachability but the primary
            # loses both replication paths and the coordination lease.
            await asyncio.to_thread(group.pause_replication, old)
            await asyncio.to_thread(stop, group.relays[old])
            new = (await asyncio.to_thread(wait, lambda: [i for i in group.leader() or [] if i != old]))[0]
            await asyncio.to_thread(wait, lambda: group.synced(new))
            try:
                with psycopg.connect(group.dsn([old]), target_session_attrs="read-write", connect_timeout=2):
                    raise AssertionError("old primary still writable")
            except psycopg.OperationalError:
                pass
            group.resume_replication(old)
            group.link(old)
            # Patroni can return replica before pg_rewind detects a divergent
            # timeline. Verify WAL replay on the new timeline, not only its role.
            def caught_up():
                with psycopg.connect(group.dsn([new]), connect_timeout=2) as conn:
                    mark = conn.execute("SELECT pg_current_wal_flush_lsn()::text").fetchone()[0]

                def streaming():
                    with psycopg.connect(group.dsn([new]), connect_timeout=2) as conn:
                        return conn.execute("""
                            SELECT 1 FROM pg_stat_replication
                            WHERE application_name=%s AND state='streaming'
                            AND replay_lsn >= %s::pg_lsn
                        """, (f"pg{old}", mark)).fetchone()

                wait(streaming, timeout=35)

            await asyncio.to_thread(caught_up)
            after = time.monotonic()
            def healthy():
                recent = records[-seats:]
                return len(recent) == seats and all(r[2] == 200 and r[3] > after for r in recent)

            await asyncio.to_thread(wait, healthy)
            enter("restored")
            await asyncio.sleep(10)
        finally:
            enter("end")
            await asyncio.gather(*tasks)
        for name, following in zip(times, list(times)[1:]):
            codes = report(records, name, times[name], times[following])
            assert not codes.keys() - {200, 503}
            if name in ("steady", "restored"):
                assert codes[200] and not codes[503]
            if name == "partition":
                assert codes[503]

        assert all(row[2] == 200 for row in records if row[0] == "end")
        acknowledged = {i for _, i, status, _, _ in records if status == 200}
        attempted = {i for _, i, _, _, _ in records}
        with psycopg.connect(direct, target_session_attrs="read-write") as conn:
            tickets = conn.execute("SELECT run_id::int,version FROM creditlife_north.handoff_tickets "
                                   "WHERE version<>0").fetchall()
            audits = conn.execute("SELECT run_id::int FROM creditlife_north.audit_logs "
                                  "WHERE action='handoff.claimed'").fetchall()
            committed = {i for i, version in tickets if version == 1}
            assert acknowledged <= committed <= attempted
            assert len(tickets) == len(committed) == len(audits)
            assert committed == {i for i, in audits}
            print(f"SYNC ack={len(acknowledged)} unknown_committed={len(committed-acknowledged)} "
                  f"audits={len(audits)}", flush=True)
