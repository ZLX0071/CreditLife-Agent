import socket

import pytest
from fastapi.testclient import TestClient

from api.main import app


@pytest.fixture
def demo(monkeypatch, tmp_path):
    monkeypatch.setenv("CREDITLIFE_OFFLINE", "1")
    monkeypatch.setenv("CREDITLIFE_API_KEY", "mock-service")
    monkeypatch.setenv("CREDITLIFE_IDENTITIES_FILE", str(tmp_path / "accounts.json"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    attempts = []

    def block(*args):
        attempts.append(True)
        raise AssertionError("unexpected network connection")

    monkeypatch.setattr(socket.socket, "connect", block)
    with TestClient(app) as client:
        client.headers["X-API-Key"] = "mock-service"
        yield client
    assert not attempts


def test_offline_console(demo, monkeypatch):
    assert demo.get("/health").json()["offline"]
    for url in ("/", "/console/app.js", "/console/style.css", "/legacy"):
        assert demo.get(url).is_success
    assert demo.post("/chat", json={"message": "  "}).status_code == 422
    report = demo.post("/eval/run", json={}).json()
    assert report["results"][0]["metadata"]["total"] == 54
    assert len(report["results"]) == 59
    assert demo.post("/eval/run", json={"save_baseline": True}).status_code == 400
    monkeypatch.setenv("CREDITLIFE_API_KEY", "test")
    for url in ("/trace/tools", "/trace/tool/example", "/handoffs"):
        assert demo.get(url).status_code == 401
        assert demo.get(url, headers={"X-API-Key": "test"}).status_code != 401


def test_ticket_and_history(demo):
    response = demo.post("/chat", json={"message": "有人在骚扰我的联系人"}).json()
    assert response["intent"] == "complaint"
    ticket = "/handoffs/" + response["ticket_id"]
    assert demo.post(ticket+"/resolve", json={"decision": "typo"}).status_code == 422
    assert demo.post(ticket+"/resolve", json={"version": 0, "decision": "revise", "note": "核实"}).is_success
    follow = demo.post("/chat", json={"conv_id": response["conv_id"], "message": "贷款为什么还没有到账"}).json()
    assert follow["intent"] == "order_status"
    assert follow["revision_applied"]["revision_note"] == "核实"
    history = demo.get("/conversations/"+response["conv_id"]+"/messages").json()
    assert len(history["messages"]) == 4
    crisis = demo.post("/chat", json={"message": "我不 想 活了"}).json()
    t = demo.get("/handoffs/"+crisis["ticket_id"]).json()
    assert t["kind"] == "crisis" and t["priority"] == 1


def test_knowledge_validation_and_cache(demo):
    for name, data in [("bad.exe", b"a"), ("bad.md", b"\xff"), ("bad.json", b"[{}]"), ("empty.txt", b" ")]:
        assert demo.post("/knowledge/upload", files={"file": (name, data)}).status_code == 400
    assert demo.post("/search?query=x&top_k=-1").status_code == 422
    url = "/search?query=蓝鲸演示"
    assert not demo.post(url).json()["results"]
    assert demo.post("/knowledge/upload", files={"file": ("demo.md", "蓝鲸演示说明")}).is_success
    assert demo.post(url).json()["results"][0]["title"] == "demo"


def test_local_gateway_is_authenticated_and_ephemeral(monkeypatch):
    monkeypatch.setenv("CREDITLIFE_OFFLINE", "0")
    monkeypatch.setenv("CREDITLIFE_LOCAL", "1")
    monkeypatch.setenv("ANTHROPIC_MODEL", "deepseek-v4.1-flash")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://example.invalid/gateway")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-upstream")
    monkeypatch.delenv("CREDITLIFE_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="CREDITLIFE_API_KEY"):
        with TestClient(app):
            pass
    monkeypatch.setenv("CREDITLIFE_API_KEY", "fake-local")
    with TestClient(app) as client:
        health = client.get("/health").json()
        assert health["local"] and not health["offline"]
        assert "fake-upstream" not in str(health)
        assert client.post("/chat", json={"message": "你好"}).status_code == 401
        headers = {"X-API-Key": "fake-local"}
        assert client.post("/search?query=还款", headers=headers).is_success
        assert client.post("/eval/run", json={"save_baseline": True}, headers=headers).status_code == 400


def test_bearer_gateway(monkeypatch):
    from api.main import _anthropic_cfg
    from anthropic import AsyncAnthropic
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "test-token")
    client = AsyncAnthropic(api_key=_anthropic_cfg()["api_key"])
    assert client.auth_headers.get("Authorization") == "Bearer test-token"
    assert "X-Api-Key" not in client.auth_headers


def test_browser_writes_are_same_origin_by_default(demo):
    bad = {"Origin": "https://unrelated.example"}
    assert demo.post("/chat", headers=bad, data={"message": "你好"}).status_code == 403
    assert "access-control-allow-origin" not in demo.get("/", headers=bad).headers
    assert demo.post("/chat", headers={"Origin": "http://testserver"},
                     json={"message": "你好"}).status_code == 200


def test_local_host_boundary(demo):
    assert demo.get("/health", headers={"Host": "unrelated.example"}).status_code == 403
    assert demo.get("/health", headers={"Host": "127.0.0.1:8000"}).status_code == 200
    assert demo.post("/chat", headers={"Origin": "null"}, json={"message":"你好"}).status_code == 403


def test_conversation_owner_and_revision_isolation(demo):
    a = demo.post("/chat", json={"user_id": "service", "message": "转人工"}).json()
    path = "/handoffs/" + a["ticket_id"] + "/resolve"
    assert demo.post(path, json={"version": 0, "decision": "revise", "note": "仅供甲核实"}).is_success
    turn = {"conv_id": a["conv_id"], "message": "你好"}
    blocked = demo.post("/chat", json={**turn, "user_id": "bob"})
    assert blocked.status_code == 403 and "仅供甲" not in blocked.text
    history = demo.get(f"/conversations/{a['conv_id']}/messages").json()
    assert len(history["messages"]) == 2
    fresh = demo.post("/chat", json={"user_id": "service", "message": "你好"}).json()
    assert not fresh["revision_applied"]
    resumed = demo.post("/chat", json={**turn, "user_id": "service"}).json()
    assert resumed["revision_applied"]["revision_note"] == "仅供甲核实"


def test_ticket_search_before_limit_and_history_cursor(demo):
    first = demo.post("/chat", json={"message": "转人工"}).json()
    second = demo.post("/chat", json={"message": "转人工"}).json()
    tid = second["ticket_id"]
    path = f"/handoffs/{tid}/resolve"
    assert demo.post(path, json={"version": 0, "decision": "revise", "note": "  "}).status_code == 422
    demo.post(path, json={"version": 0, "decision": "revise", "note": "蓝鲸 13800000000"})
    hits = demo.get("/handoffs", params={"q": "蓝鲸", "limit": 1}).json()["items"]
    assert [i["ticket_id"] for i in hits] == [tid]
    assert "13800000000" not in str(hits)
    assert demo.get("/handoffs", params={"q": "%"}).json()["items"] == []
    assert demo.get("/handoffs?limit=1&offset=1").json()["items"][0]["ticket_id"] == tid
    assert demo.post(path, json={"version": 1, "decision": "accept"}).is_success
    assert demo.get("/handoffs?status=accepted&q=" + tid).json()["items"][0]["ticket_id"] == tid
    url = f"/conversations/{first['conv_id']}/messages"
    assert demo.get(url, params={"before_id": 2**64}).status_code == 422
    assert demo.get("/handoffs?offset=-1").status_code == 422
    last = demo.get(url + "?limit=1").json()["messages"][0]
    earlier = demo.get(url, params={"before_id": last["id"]}).json()["messages"]
    assert [m["role"] for m in earlier] == ["user"]


def test_handoff_topics_are_scoped_to_current_chat(demo):
    first = demo.post("/chat", json={"message": "信用卡分期手续费怎么算？"}).json()
    follow = demo.post("/chat", json={"message": "我要转人工", "conv_id": first["conv_id"]}).json()
    assert "human_handoff" not in follow["response"]
    demo.post("/chat", json={"message": "我要转人工"})
    matches = demo.get("/handoffs", params={"q": "账单与还款"}).json()["items"]
    assert [m["ticket_id"] for m in matches] == [follow["ticket_id"]]
