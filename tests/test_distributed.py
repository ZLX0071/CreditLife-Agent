"""Real loopback Redis and separate uvicorn workers. No external accounts or services."""
import hashlib
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

import httpx
import pytest
from redis import Redis, RedisError

ROOT = Path(__file__).resolve().parents[1]
SERVER = os.getenv("TEST_REDIS_SERVER") or shutil.which("redis-server")


def port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def stop(proc):
    if proc.poll() is None:
        proc.terminate()
        proc.wait(timeout=10)


def wait_for(proc, ready):
    for _ in range(120):
        assert proc.poll() is None
        try:
            if ready():
                return
        except (RedisError, httpx.TransportError):
            pass
        time.sleep(0.1)
    pytest.fail("loopback service not ready")


def registry(path):
    codes, data = {}, {}
    for tenant in ("north", "south"):
        for name, role in (("alex", "customer"), ("agent1", "agent"), ("agent2", "agent"),
                           ("review", "agent"), ("admin", "admin")):
            key = tenant + "-" + name
            codes[key] = secrets.token_urlsafe(32)
            data[key] = dict(tenant=tenant, name=name, role=role,
                             digest=hashlib.sha256(codes[key].encode()).hexdigest())
            if name == "review":
                data[key]["permissions"] = ["revise"]
    path.write_text(json.dumps(data))
    return codes


@pytest.mark.skipif(not SERVER, reason="Set TEST_REDIS_SERVER to a local Redis 6.2+ executable")
def test_cluster(tmp_path):
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "CREDITLIFE_OFFLINE": "1",
           "CREDITLIFE_IDENTITIES_FILE": str(tmp_path / "accounts.json"),
           "CREDITLIFE_STATE_DIR": str(tmp_path / "state")}
    codes = registry(Path(env["CREDITLIFE_IDENTITIES_FILE"]))
    redis_port = port()
    url = env["CREDITLIFE_SESSION_REDIS_URL"] = f"redis://127.0.0.1:{redis_port}/0"
    with ExitStack() as stack:
        def launch(*cmd):
            proc = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=subprocess.DEVNULL)
            stack.callback(stop, proc)
            return proc

        db = Redis.from_url(url)
        stack.callback(db.close)

        def cache():
            proc = launch(SERVER, "--bind", "127.0.0.1", "--port", str(redis_port),
                          "--dir", str(tmp_path), "--save", "", "--appendonly", "no")
            wait_for(proc, db.ping)
            return proc

        def worker(ttl=3600):
            env["CREDITLIFE_SESSION_TTL"] = str(ttl)
            number = port()
            proc = launch(sys.executable, "-m", "uvicorn", "api.main:app", "--host", "127.0.0.1",
                          "--port", str(number), "--no-access-log", "--log-level", "error")
            client = stack.enter_context(httpx.Client(base_url=f"http://127.0.0.1:{number}",
                                                       trust_env=False, timeout=5))
            wait_for(proc, lambda: client.get("/health").is_success)
            return proc, client

        redis_proc = cache()
        pa, a = worker()
        pb, b = worker()

        def login(client, name):
            response = client.post("/auth/login", headers={"X-API-Key": codes[name]})
            assert response.status_code == 200
            return {"Authorization": "Bearer " + response.json()["token"]}

        h = {key: login(a, key) for key in codes}
        north, south = h["north-admin"], h["south-admin"]
        alice, other = h["north-alex"], h["south-alex"]
        reader = h["north-review"]
        turn = {"conv_id": "same-id", "message": "北区测试 转人工"}
        first = a.post("/chat", headers=alice, json=turn).json()
        tid = first["ticket_id"]
        details = "/handoffs/" + tid
        decide = details + "/resolve"
        transcript = "/conversations/same-id/messages"
        parallel_login = login(b, "north-alex")
        assert b.get(transcript, headers=parallel_login).status_code == 403
        assert b.post("/chat", headers=parallel_login, json=turn).status_code == 403
        assert b.post("/desk", headers=parallel_login, json=dict(
            action="submit", confirmed=True, conversation="same-id")).status_code == 403
        assert b.get(transcript, headers=other).status_code == 403
        assert b.post("/chat", headers={**other, "X-Tenant": "north"},
                      json={**turn, "message": "南区咨询", "tenant": "north"}).is_success
        assert "北区测试" not in a.get(transcript, headers=other).text
        trace = "/trace/tool/" + first["request_id"]
        assert a.get(trace, headers=north).json()["found"]
        assert not a.get(trace, headers=south).json()["found"]
        assert "南区咨询" not in b.get(transcript, headers=alice).text
        assert b.get(details, headers=south).status_code == 404
        assert b.get("/runs/" + first["run_id"], headers=south).status_code == 404
        local_attempts = b.get("/audit", headers=south, params={"resource_id": tid}).json()["items"]
        assert [(e["action"], e["details"]["status"]) for e in local_attempts] == [("request.failed", 404)]
        assert b.get("/handoffs", headers=south).json()["items"] == []
        assert b.get("/metrics", headers=south).status_code == 403
        assert b.get(transcript, headers=reader).status_code == 403
        assert "draft" not in b.get(details, headers=reader).json()
        assert b.post(decide, headers=reader, json={"decision": "accept", "version": 0}).status_code == 403
        assert b.post(decide, headers=south, json={"decision": "accept", "version": 0}).status_code == 404
        query = "/search?query=紫鹭专属"
        assert not b.post(query, headers=north).json()["results"]
        doc = {"documents": [{"title": "紫鹭专属", "content": "紫鹭专属规则"}]}
        assert a.post("/knowledge/add", headers=north, json=doc).is_success
        assert b.post(query, headers=north).json()["results"]
        assert not a.post(query, headers=south).json()["results"]

        barrier = threading.Barrier(2)

        def claim(pair):
            client, who = pair
            barrier.wait(timeout=5)
            return client.post(decide, headers=who, json={"decision": "claim", "version": 0})

        agents = [h["north-agent1"], h["north-agent2"]]
        with ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(claim, zip([a, b], agents)))
        assert sorted(r.status_code for r in responses) == [200, 409]
        winner = agents[0 if responses[0].is_success else 1]
        assert a.post(decide, headers=winner, json={"decision": "revise", "version": 1,
                      "note": "回访 13800000000", "resolver": "forged"}).is_success

        # A hard crash skips lifespan shutdown. No live worker remains before restart.
        pa.kill()
        pa.wait(timeout=5)
        stop(pb)
        _, c = worker()
        persisted = c.get(details, headers=winner).json()
        assert persisted["version"] == 2 and persisted["assignee"] in ("agent1", "agent2")
        assert "138****0000" in persisted["revision_note"]
        assert c.post(query, headers=north).json()["results"]
        assert "北区测试" in c.get(transcript, headers=alice).text
        assert c.get(transcript, headers=parallel_login).status_code == 403
        audit = c.get("/audit", headers=north)
        assert "forged" not in audit.text and "13800000000" not in audit.text
        actions = [i["action"] for i in audit.json()["items"]]
        assert actions.count("handoff.claimed") == 1 and "write.conflict" in actions
        assert "access.denied" in actions and "handoff.revised" in actions
        _, d = worker()
        assert d.post("/auth/logout", headers=winner).is_success
        assert c.get(details, headers=winner).status_code == 401
        path = Path(env["CREDITLIFE_IDENTITIES_FILE"])
        records = json.loads(path.read_text())
        records["north-review"]["permissions"] = []
        path.write_text(json.dumps(records))
        assert c.get(details, headers=reader).status_code == 401
        assert d.get(details, headers=reader).status_code == 401
        narrowed = login(d, "north-review")
        assert c.post(decide, headers=narrowed, json={"decision": "revise", "note": "test", "version": 2}).status_code == 403
        _, short = worker(ttl=1)
        brief = login(short, "north-admin")
        assert c.get(details, headers=brief).is_success
        time.sleep(1.1)
        assert d.get(details, headers=brief).status_code == 401
        assert d.get(details, headers=north).is_success
        stop(redis_proc)
        assert c.get("/handoffs", headers=north).status_code == 503
        assert d.post("/auth/login", headers={"X-API-Key": codes["north-admin"]}).status_code == 503
        cache()
        assert c.get(details, headers=north).status_code == 401
        fresh = login(c, "north-admin")
        assert d.get(details, headers=fresh).json()["version"] == 2
