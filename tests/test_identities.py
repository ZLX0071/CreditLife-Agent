import hashlib
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from api.main import app
from core.runtime import RuntimeStore


@pytest.fixture
def users(monkeypatch, tmp_path):
    monkeypatch.setenv("CREDITLIFE_OFFLINE", "1")
    monkeypatch.delenv("CREDITLIFE_API_KEY", raising=False)
    path = tmp_path / "test.json"
    monkeypatch.setenv("CREDITLIFE_IDENTITIES_FILE", str(path))
    roles = dict(alice="customer", bob="customer", sam="agent", kim="agent", root="admin")
    path.write_text(json.dumps({name: {
        "role": role, "digest": hashlib.sha256(("test-"+name).encode()).hexdigest()
    } for name, role in roles.items()}))
    with TestClient(app) as client:
        tokens = {}
        for name in roles:
            session = client.post("/auth/login", headers={"X-API-Key": "test-"+name}).json()
            assert session["name"] == name and session["role"] == roles[name]
            tokens[name] = {"Authorization": "Bearer " + session["token"]}
        yield client, tokens


def test_expiry_logout_and_denial(users):
    client, auth = users
    assert client.post("/auth/login", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.get("/handoffs").status_code == 401
    assert client.post("/auth/logout", headers=auth["sam"]).is_success
    assert client.get("/handoffs", headers=auth["sam"]).status_code == 401
    assert client.get("/handoffs", headers=auth["kim"]).is_success
    token = auth["kim"]["Authorization"].split()[1]
    from core.runtime.sessions import digest
    sessions = app.state.sessions
    k = sessions.prefix + digest(token)
    sessions._local[k] = (sessions._local[k][0], 0)
    assert client.get("/handoffs", headers=auth["kim"]).status_code == 401


def test_server_ownership_and_staff_scope(users):
    c, h = users
    start = c.post("/chat", headers=h["alice"], json={"message": "你好"}).json()
    conv = start["conv_id"]
    history = f"/conversations/{conv}/messages"
    assert c.get(history, headers=h["alice"]).is_success
    for name in ("sam", "bob"):
        assert c.get(history, headers=h[name]).status_code == 403
    for body in ({"conv_id": conv}, {"user_id": "alice", "conv_id": conv}):
        assert c.post("/chat", headers=h["bob"], json={"message": "你好", **body}).status_code == 403
    for url in ("/handoffs", "/audit", "/monitor", "/trace/tools", f"/runs/{start['run_id']}/events"):
        assert c.get(url, headers=h["alice"]).status_code == 403
    assert c.post("/eval/run", headers=h["sam"]).status_code == 403
    t = c.post("/chat", headers=h["alice"], json={"message": "转人工", "conv_id": conv}).json()
    assert c.get(history, headers=h["sam"]).is_success
    assert c.get(history, headers=h["bob"]).status_code == 403
    url = f"/handoffs/{t['ticket_id']}/resolve"
    assert c.post(url, headers=h["alice"], json={"decision": "accept", "version": 0}).status_code == 403
    assert c.post(url, headers=h["sam"], json={"decision": "revise", "version": 0, "note": "内部意见"}).is_success
    reply = c.post("/chat", headers=h["alice"], json={"message": "你好", "conv_id": conv})
    assert reply.is_success and "内部意见" not in reply.text


def test_ticket_ownership_conflicts_and_audit(users):
    c, h = users
    tid = c.post("/chat", headers=h["alice"], json={"message": "转人工"}).json()["ticket_id"]

    def act(name, decision, **kw):
        return c.post(f"/handoffs/{tid}/resolve", headers=h[name],
                      json={"decision": decision, "resolver": "spoofed", **kw})

    assert act("sam", "accept").status_code == 428
    assert act("sam", "claim", version=0).json()["assignee"] == "sam"
    for decision in ("claim", "release", "revise", "accept", "reject"):
        assert act("kim", decision, version=1, note="test").status_code == 409
    assert act("sam", "release", version=1).is_success
    assert act("kim", "revise", version=2, note="test").is_success
    stale = act("sam", "revise", version=2, note="stale")
    assert stale.status_code == 409 and stale.json()["detail"]["current"]["revision_note"] == "test"
    assert stale.json()["detail"]["current"]["revised_by"] == "kim"
    assert act("sam", "accept", version=3).json()["resolver"] == "sam"
    assert act("kim", "reject", version=4).status_code == 409
    audit = c.get("/audit", headers=h["root"], params={"resource_id": tid})
    assert "spoofed" not in audit.text and "sam" in audit.text and "kim" in audit.text


@pytest.mark.parametrize("action", ["claim", "revise", "accept"])
def test_simultaneous_writers(tmp_path, action):
    path = str(tmp_path / "race.db")
    stores = [RuntimeStore(path), RuntimeStore(path)]
    try:
        tid = stores[0].create_handoff(run_id="r", conv_id="c", user_id="a", kind="handoff", summary="test")
        barrier = threading.Barrier(2)

        def attempt(i):
            barrier.wait(timeout=5)
            return stores[i].resolve_handoff(tid, action, "test", str(i), expected_version=0)

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(attempt, [0, 1]))
        assert sum(bool(r) for r in results) == 1
        assert stores[0].get_handoff(tid)["version"] == 1
        if action == "claim":
            stores[0]._conn.execute("UPDATE handoff_tickets SET lease_until='2000-01-01'")
            assert stores[1].resolve_handoff(tid, "claim", resolver="new", expected_version=1)["assignee"] == "new"
    finally:
        for store in stores:
            store.close()


def test_upgrade_previous_ticket_schema_without_data_loss(tmp_path):
    db = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE handoff_tickets (
            ticket_id TEXT PRIMARY KEY, run_id TEXT, conv_id TEXT, user_id TEXT, kind TEXT,
            priority INTEGER, summary TEXT, draft TEXT, status TEXT, revision_note TEXT,
            revision_count INTEGER, created_at TEXT, resolved_at TEXT, resolver TEXT
        );
        INSERT INTO handoff_tickets VALUES
            ('old','run','chat','a','handoff',2,'摘要','{}','pending','既有修订',2,'2026',NULL,NULL);
    """)
    conn.close()
    store = RuntimeStore(db)
    try:
        assert store.get_handoff("old")["version"] == 0
        store.resolve_handoff("old", "claim", resolver="sam", expected_version=0)
    finally:
        store.close()
    reopened = RuntimeStore(db)
    try:
        current = reopened.get_handoff("old")
        assert current["version"] == 1 and current["assignee"] == "sam"
        assert current["revision_note"] == "既有修订" and current["revision_count"] == 2
    finally:
        reopened.close()


def test_registry_rejects_ambiguous_or_unsafe_tenants(monkeypatch, tmp_path):
    from core.runtime import load_accounts
    path = tmp_path / "registry.json"
    monkeypatch.setenv("CREDITLIFE_IDENTITIES_FILE", str(path))
    base = dict(role="agent", name="demo", digest="a"*64)
    for record in (dict(tenant="../north"), dict(tenant="A"), dict(permissions=["admin"])):
        path.write_text(json.dumps({"a": {**base, **record}}))
        with pytest.raises(ValueError):
            load_accounts()
    path.write_text(json.dumps({"a": base, "b": {**base, "digest": "b"*64}}))
    with pytest.raises(ValueError):
        load_accounts()


def test_limited_agent_permissions_and_audit_filter(users, monkeypatch):
    from core.runtime import identity_file
    client, auth = users
    accounts = json.loads(identity_file().read_text())
    accounts["sam"]["permissions"] = []
    identity_file().write_text(json.dumps(accounts))
    assert client.get("/handoffs", headers=auth["sam"]).status_code == 401
    token = client.post("/auth/login", headers={"X-API-Key": "test-sam"}).json()["token"]
    agent = {"Authorization": "Bearer " + token}
    assert client.post("/chat", headers=agent, json={"message": "转人工"}).status_code == 403
    t = client.post("/chat", headers=auth["alice"], json={"message": "转人工"}).json()
    assert client.get(f"/conversations/{t['conv_id']}/messages", headers=agent).status_code == 403
    url = f"/handoffs/{t['ticket_id']}/resolve"
    for decision in ("claim", "release", "accept", "reject", "revise"):
        assert client.post(url, headers=agent, json={
            "decision": decision, "version": 0, "note": "拒绝时不能写入此内容"
        }).status_code == 403
    rows = client.get("/audit?actor=sam&action=access.denied", headers=auth["root"]).json()["items"]
    assert len(rows) == 7 and all(row["actor"] == "sam" for row in rows)
    assert "拒绝时不能写入此内容" not in str(rows) and token not in str(rows)
    assert client.get("/handoffs", headers=agent).json()["items"][0]["version"] == 0


def test_registry_cache_observes_corruption_and_same_size_edits(users, tmp_path):
    import os

    client, headers = users
    path = tmp_path / "test.json"
    original = path.read_text()
    stamp = path.stat()
    assert client.get("/handoffs", headers=headers["sam"]).is_success
    path.write_text("[]")
    assert client.get("/handoffs", headers=headers["sam"]).status_code == 503
    path.write_text(original.replace('"sam"', '"tom"'))
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert path.stat().st_size == stamp.st_size
    assert client.get("/handoffs", headers=headers["sam"]).status_code == 401
    assert client.get("/handoffs", headers=headers["kim"]).is_success


def test_full_claim_queue_refuses_before_mutation(users):
    from api.main import ClaimPacer

    client, headers = users
    ticket = client.post("/chat", headers=headers["alice"], json={"message": "转人工"}).json()["ticket_id"]
    path = f"/handoffs/{ticket}"
    scope = app.state.tenants["default"]
    scope.claim_pacer = ClaimPacer(1)
    scope.claim_pacer.next_slot = float("inf")
    response = client.post(path + "/resolve", headers=headers["sam"],
                           json={"decision": "claim", "version": 0})
    assert response.status_code == 503 and response.headers["Retry-After"] == "1"
    assert client.get(path, headers=headers["sam"]).json()["version"] == 0
    assert not scope.runtime.list_audit(action="handoff.claimed")
    assert client.post(path + "/resolve", headers=headers["sam"],
                       json={"decision": "revise", "note": "核对", "version": 0}).is_success
