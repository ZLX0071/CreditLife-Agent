"""Three-node synchronous PostgreSQL with a real etcd quorum, loopback only."""
import json
import os
import secrets
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path
from types import SimpleNamespace

import httpx
import psycopg
import pytest

from core.runtime import PostgresStore, StorageUnavailable
from test_distributed import ROOT, port
from test_high_availability import BIN

ETCD = os.getenv("TEST_ETCD")
PATRONI = os.getenv("TEST_PATRONI")
pytestmark = pytest.mark.skipif(not (BIN and ETCD and PATRONI), reason="requires Patroni, etcd and PG")


def addr(number):
    return f"127.0.0.1:{number}"


def wait(check, timeout=65):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            result = check()
            if result:
                return result
        except (httpx.TransportError, psycopg.OperationalError, StorageUnavailable):
            pass
        time.sleep(.25)
    raise AssertionError(f"Timeout: {check}")


def stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(12)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


@pytest.fixture
def group(tmp_path, request):
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "LC_ALL": "C"}
    with ExitStack() as stack:
        def launch(*cmd, cleanup_stack=stack):
            proc = subprocess.Popen(cmd, env=env, cwd=tmp_path, stdout=subprocess.DEVNULL)
            cleanup_stack.callback(stop, proc)
            return proc

        numbers = set()
        while len(numbers) < 21:
            numbers.add(port())
        clients, peers, db, api, links, replication = [[numbers.pop() for _ in range(3)] for _ in range(6)]
        network = stack.enter_context(ExitStack())

        def relay(listen, target, *options):
            return launch(sys.executable, Path(__file__).with_name("tcp_link.py"),
                          str(listen), str(target), *options, cleanup_stack=network)

        # Peer URLs are separate from the client endpoints used by Patroni.
        split = getattr(request, "param", None) == "peer_partition"
        advertised = [numbers.pop() for _ in peers] if split else peers

        def peer_links():
            return [relay(public, local) for public, local in zip(advertised, peers)]

        bridges = peer_links() if split else []
        names = ["pg0", "pg1", "pg2"]
        members = ",".join(f"{name}=http://{addr(p)}" for name, p in zip(names, advertised))

        for i, name in enumerate(names):
            peer, client = "http://" + addr(peers[i]), "http://" + addr(clients[i])
            launch(
                ETCD, "--name", name, "--data-dir", tmp_path / ("etcd" + name),
                "--initial-cluster", members, "--listen-peer-urls", peer,
                "--initial-advertise-peer-urls", "http://" + addr(advertised[i]), "--listen-client-urls", client,
                "--advertise-client-urls", client, "--log-level", "error")
        http = stack.enter_context(httpx.Client(timeout=1, trust_env=False))
        wait(lambda: all(http.get(f"http://{addr(p)}/health").is_success for p in clients))

        def link(i):
            return relay(links[i], clients[i])

        streams = [relay(replication[i], db[i]) for i in range(3)]

        def pause_replication(i):
            stop(streams[i])

        def resume_replication(i):
            streams[i] = relay(replication[i], db[i])

        relays = [link(i) for i in range(3)]
        passwords = {role: {"username": role, "password": secrets.token_hex(16)}
                     for role in ("replicator", "postgres")}
        auth = {"superuser": passwords["postgres"], "replication": passwords["replicator"]}

        def cleanup(data):
            if (data / "postmaster.pid").exists():
                subprocess.run([Path(BIN) / "pg_ctl", "-D", data, "-m", "immediate", "-w", "stop"],
                               env=env, timeout=15, stdout=subprocess.DEVNULL)

        processes = []

        def patroni(i):
            return launch(PATRONI, tmp_path / (names[i] + ".yaml"))

        def crash(i):
            processes[i].kill()
            processes[i].wait(timeout=5)
            cleanup(tmp_path / names[i])

        for i, name in enumerate(names):
            data = tmp_path / name
            config = {
                "scope": "creditlife", "name": name, "log": {"level": "WARNING"},
                "restapi": {"listen": addr(api[i]), "connect_address": addr(api[i])},
                "etcd3": {"proxy": "http://" + addr(links[i])},
                "bootstrap": {
                    "dcs": json.loads((ROOT / "config/patroni-dcs.json").read_text()),
                    "initdb": ["data-checksums", {"encoding": "UTF8"}, {"locale": "C"}],
                    "pg_hba": ["host replication replicator 127.0.0.1/32 scram-sha-256",
                               "host all all 127.0.0.1/32 scram-sha-256"]},
                "postgresql": {"listen": addr(db[i]), "connect_address": addr(replication[i]),
                               "bin_dir": BIN, "data_dir": str(data), "authentication": auth,
                               "pgpass": str(tmp_path / (name + ".pgpass")),
                               "parameters": {"unix_socket_directories": ""}},
            }
            path = tmp_path / (name + ".yaml")
            path.write_text(json.dumps(config))
            stack.callback(cleanup, data)
            processes.append(patroni(i))

        def dsn(indices, ports=db):
            hosts = ",".join(addr(ports[i]) for i in indices)
            return f"postgresql://postgres:{auth['superuser']['password']}@{hosts}/postgres"

        def ready(i, role="primary"):
            try:
                return http.get(f"http://{addr(api[i])}/{role}").is_success
            except httpx.TransportError:
                return False

        def leader():
            candidates = [i for i in range(3) if ready(i)]
            return candidates if len(candidates) == 1 else None

        def synced(i):
            with psycopg.connect(dsn([i]), connect_timeout=2) as conn:
                return any(ready(j, "sync") for j in range(3) if j != i) and conn.execute(
                    "SELECT count(*) FROM pg_stat_replication WHERE sync_state='sync' AND state='streaming'"
                ).fetchone()[0]

        old = wait(leader)[0]
        wait(lambda: synced(old) and all(ready(i, "replica") for i in range(3) if i != old))
        yield SimpleNamespace(old=old, dsn=dsn, relays=relays, link=link, leader=leader,
                              synced=synced, ready=ready, crash=crash, patroni=patroni,
                              pause_replication=pause_replication, resume_replication=resume_replication,
                              relay=relay, db=db, bridges=bridges, peer_links=peer_links,
                              clients=clients, http=http)


def test_partition(group):
    old, dsn, relays, link = group.old, group.dsn, group.relays, group.link
    leader, synced, ready = group.leader, group.synced, group.ready
    crash, patroni = group.crash, group.patroni
    pause_replication, resume_replication = group.pause_replication, group.resume_replication
    with closing(PostgresStore(dsn(range(3)), "north")) as store:
        store.claim_conversation("history", "alice")
        # Partition WAL transport only. Clients and the DCS can still reach the primary.
        with ThreadPoolExecutor(1) as pool, psycopg.connect(dsn([old]), autocommit=True) as observer:
            pause_replication(old)
            try:
                pending = pool.submit(store.append_message, "history", "r", "user", "before")
                wait(lambda: observer.execute(
                    "SELECT 1 FROM pg_stat_activity WHERE wait_event='SyncRep'"
                ).fetchone(), timeout=8)
                time.sleep(1)
                assert not pending.done()
            finally:
                resume_replication(old)
            pending.result(timeout=20)
        wait(lambda: synced(old))
        print("Replication partition blocked commit until reconnect", flush=True)
        start = time.monotonic()
        stop(relays[old])
        new = wait(lambda: [i for i in leader() or [] if i != old])[0]
        wait(lambda: synced(new))
        print("Election with sync standby (s)", round(time.monotonic() - start, 2), flush=True)
        with pytest.raises(psycopg.OperationalError):
            psycopg.connect(dsn([old]), target_session_attrs="read-write", connect_timeout=2)
        wait(lambda: store.list_messages("history")[0]["content"] == "before")
        store.append_message("history", "r", "assistant", "after")
        relays[old] = link(old)
        wait(lambda: ready(old, "replica"))
        with psycopg.connect(dsn([old])) as conn:
            wait(lambda: conn.execute("SELECT count(*) FROM creditlife_north.messages").fetchone()[0] == 2)
        print("Rejoined former leader", old)

        # Remove access to the DCS for all members, with PostgreSQL TCP still reachable.
        for relay in relays:
            stop(relay)

        def fenced():
            try:
                with psycopg.connect(dsn(range(3)), target_session_attrs="read-write", connect_timeout=2):
                    return False
            except psycopg.OperationalError:
                return True

        wait(fenced)
        # Stay disconnected past the leader lease. No node may authorize a write.
        time.sleep(21)
        assert fenced()
        with pytest.raises(StorageUnavailable):
            store.append_message("history", "r", "assistant", "not acknowledged")
        for i in range(3):
            link(i)
        recovered = wait(leader)[0]
        wait(lambda: synced(recovered))
        wait(lambda: len(store.list_messages("history")) == 2)
        store.append_message("history", "r", "assistant", "recovered")
        assert [m["content"] for m in store.list_messages("history")] == ["before", "after", "recovered"]
        print("DCS connectivity restored", recovered)

        # Both the controller and its database vanish without releasing the lease.
        wait(lambda: all(ready(i, "replica") for i in range(3) if i != recovered))
        start = time.monotonic()
        crash(recovered)
        successor = wait(leader)[0]
        assert successor != recovered
        wait(lambda: synced(successor))
        print("Crash to next synchronous leader (s)", round(time.monotonic() - start, 2), flush=True)
        wait(lambda: len(store.list_messages("history")) == 3)
        store.append_message("history", "r", "assistant", "post-crash")
        patroni(recovered)
        wait(lambda: ready(recovered, "replica"))
        with psycopg.connect(dsn([recovered])) as conn:
            wait(lambda: conn.execute("SELECT count(*) FROM creditlife_north.messages").fetchone()[0] == 4)


def test_sync_load(group, tmp_path):
    import asyncio
    from sync_workload import exercise
    asyncio.run(exercise(group, tmp_path, stop, wait))

@pytest.mark.parametrize("group", ["peer_partition"], indirect=True)
def test_quorum_loss(group):
    """Sever etcd peer links without cutting Patroni's client connections."""
    with closing(PostgresStore(group.dsn(range(3)), "north")) as store:
        store.claim_conversation("q", "qa")
        store.append_message("q", "run", "user", "before")
        for bridge in group.bridges:
            stop(bridge)

        def fenced():
            try:
                with psycopg.connect(group.dsn(range(3)), target_session_attrs="read-write", connect_timeout=2):
                    return False
            except psycopg.OperationalError:
                return True

        try:
            wait(fenced, timeout=35)
            assert all(group.http.get(f"http://{addr(p)}/version").is_success for p in group.clients)
            with pytest.raises(StorageUnavailable):
                store.append_message("q", "run", "user", "blocked")
            assert fenced()
        finally:
            group.peer_links()
        restored = wait(group.leader)[0]
        wait(lambda: group.synced(restored))
        wait(lambda: len(store.list_messages("q")) == 1)
        store.append_message("q", "run", "assistant", "after")
        assert [m["content"] for m in store.list_messages("q")] == ["before", "after"]
        print("PEERS quorum restored, acknowledged writes reconciled", flush=True)
