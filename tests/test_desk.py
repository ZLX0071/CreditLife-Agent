from concurrent.futures import ThreadPoolExecutor


from api.desk import BASE, policy, quote
from test_identities import users


def act(users, who, action, expected=200, **kw):
    c, h = users
    r = c.post("/desk", headers=h[who], json=dict(action=action, **kw))
    assert r.status_code == expected, r.text
    return r.json()


def read(users, who):
    c, h = users
    r = c.get("/desk", headers=h[who])
    assert r.is_success, r.text
    return r.json()


def accept(users, ticket):
    c, h = users
    r = c.post(f"/handoffs/{ticket}/resolve", headers=h["sam"],
               json=dict(decision="accept", version=0, note="核对交易"))
    assert r.is_success, r.text


def test_policy_and_plan():
    for n in (3, 6, 12):
        plan = quote(n)
        assert len(plan["payments"]) == n
        assert sum(plan["payments"]) == 32800 + plan["fee"] == plan["total"]
    for docs in ([], [BASE, BASE], [dict(BASE, product="其他")], [dict(BASE, end="2020")]):
        assert policy(docs, "2026-01-01") is None


def test_lifecycle(users):
    c, h = users
    conv = c.post("/chat", headers=h["alice"], json={"message": "你好"}).json()["conv_id"]
    act(users, "bob", "submit", 403, confirmed=True, conversation=conv)
    act(users, "alice", "submit", 422)
    act(users, "alice", "remind", confirmed=True)
    assert read(users, "alice")["reminder"] and not read(users, "bob")["reminder"]
    ticket = act(users, "alice", "submit", confirmed=True, conversation=conv)["ticket"]
    act(users, "alice", "submit", 409, confirmed=True)
    assert not read(users, "bob")["cases"]
    assert len(c.get("/handoffs", headers=h["sam"]).json()["items"]) == 1
    assert read(users, "alice")["cases"][0]["state"] == "pending"
    accept(users, ticket)
    args = dict(ticket=ticket, version=1, revision=1, summary="内部备注", text=BASE["text"])
    act(users, "kim", "resolve", 404, **args)
    act(users, "sam", "resolve", 422, **dict(args, text="保证退款"))
    act(users, "sam", "request", **args)
    act(users, "sam", "resolve", 409, **args)
    assert "内部备注" not in str(read(users, "alice"))
    act(users, "bob", "supplement", 404, ticket=ticket, version=2, text="非法")
    act(users, "alice", "supplement", ticket=ticket, version=2, text="仅一张小票")
    act(users, "sam", "resolve", **dict(args, version=3))
    act(users, "alice", "confirm", ticket=ticket, version=4, rating=5)
    assert read(users, "alice")["cases"][0]["state"] == "confirmed"
    assert "仅一张小票" in c.get(f"/conversations/{conv}/messages", headers=h["alice"]).text


def test_race(users):
    ticket = act(users, "alice", "submit", confirmed=True)["ticket"]
    accept(users, ticket)
    c, h = users
    def send(_):
        return c.post("/desk", headers=h["sam"], json=dict(action="resolve", ticket=ticket,
            version=1, revision=1, summary="核对", text="已核对")).status_code
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(send, range(2))) == [200, 409]
    assert len(read(users, "alice")["cases"][0]["messages"]) == 2


def test_quality(users):
    from api.desk_metrics import risk
    assert risk([dict(by="客户", text="盗刷")]) == "疑似欺诈"
    assert risk([dict(by="客户", text="想死")]) == "危机"
    assert read(users, "root")["report"]["人工确认率"]["percent"] is None
    act(users, "alice", "self", confirmed=True)
    act(users, "bob", "self", confirmed=True)
    ticket = act(users, "alice", "submit", confirmed=True, text="投诉 13800000000")["ticket"]
    accept(users, ticket)
    result = read(users, "root")
    assert "13800000000" not in str(result)
    assert result["cases"][0]["risk"] == "投诉"
    report = result["report"]
    assert report["自助确认率"]["percent"] == 50
    assert report["人工确认率"]["percent"] == 0
    assert report["估算净节约元"] == 4
    act(users, "sam", "flag", 403, ticket=ticket, version=1, text="风险")
    act(users, "root", "dismiss", ticket=ticket, version=1, text="质检记录")
    assert read(users, "root")["report"]["待复核"] == 0
    assert "质检记录" not in str(read(users, "alice"))


def test_demo_chat(users):
    c, h = users
    r = c.post("/chat", headers=h["alice"], json={"message": "我昨天在一家餐厅消费了328元，为什么信用卡被扣了两次？"}).json()
    assert r["ticket_id"] is None and "预授权" in r["response"], (r["ticket_id"], r["response"])


def test_learning(users):
    ticket = act(users, "alice", "submit", confirmed=True)["ticket"]
    accept(users, ticket)
    assert read(users, "root")["gaps"] == {"交易争议": 1}
    def propose(text):
        act(users, "sam", "propose", ticket=ticket, revision=1, text=text)
        return next(r["id"] for r in read(users, "root")["drafts"] if r["text"] == text)
    bad = propose(BASE["text"]+"保证退款，申请人工核查")
    act(users, "root", "publish", 422, proposal=bad, version=1)
    act(users, "root", "decline", proposal=bad, version=1)
    good = propose(BASE["text"]+"可申请人工核查。")
    stale = propose(BASE["text"]+"有疑问可申请人工核查。")
    act(users, "sam", "publish", 403, proposal=good, version=1)
    act(users, "root", "publish", proposal=good, version=1)
    act(users, "root", "publish", 409, proposal=good, version=1)
    act(users, "root", "publish", 409, proposal=stale, version=1)
    assert "drafts" not in read(users, "alice")
    assert read(users, "alice")["policy"]["revision"] == 2
    assert read(users, "alice")["cases"][0]["source"]["revision"] == 1
    act(users, "sam", "resolve", 409, version=1, ticket=ticket, revision=1,
        summary="核查", text=BASE["text"])


def test_tenant_restart(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from api.main import app
    from test_distributed import registry
    path = tmp_path/"test.json"
    codes = registry(path)
    monkeypatch.setenv("CREDITLIFE_IDENTITIES_FILE", str(path))
    monkeypatch.setenv("CREDITLIFE_OFFLINE", "1")
    monkeypatch.setenv("CREDITLIFE_STATE_DIR", str(tmp_path))
    for n in range(2):
        with TestClient(app) as c:
            h = {}
            for k, code in codes.items():
                token = c.post("/auth/login", headers={"X-API-Key": code}).json()["token"]
                h[k] = {"Authorization": "Bearer " + token}
            if not n:
                act((c, h), "north-alex", "submit", confirmed=True)
            assert read((c, h), "north-admin")["report"]["总样本"] == 1
            assert not read((c, h), "south-admin")["cases"]
            assert not read((c, h), "south-alex")["cases"]
            assert c.get("/desk", headers=h["north-review"]).status_code == 403


def test_manager_assignment_and_risk(users):
    c, h = users
    ticket = act(users, "alice", "submit", confirmed=True, text="疑似盗刷")["ticket"]
    assert c.get("/handoffs/"+ticket, headers=h["root"]).json()["priority"] == 1
    accept(users, ticket)
    act(users, "root", "resolve", 403, ticket=ticket, version=1, revision=1,
        summary="越权", text="测试")
    own = act(users, "bob", "submit", confirmed=True)["ticket"]
    assert c.post(f"/handoffs/{own}/resolve", headers=h["root"],
                  json=dict(decision="accept", version=0)).is_success
    act(users, "root", "resolve", ticket=own, version=1, revision=1,
        summary="主管接管", text="已核对")
    assert read(users, "bob")["cases"][0]["state"] == "resolved"


def test_customer_declines_resolution(users):
    ticket = act(users, "alice", "submit", confirmed=True)["ticket"]
    accept(users, ticket)
    act(users, "sam", "resolve", ticket=ticket, version=1, summary="申请", text="已核对", revision=1)
    act(users, "alice", "reopen", 422, ticket=ticket, version=2)
    act(users, "alice", "reopen", ticket=ticket, version=2, text="请再次核对")
    act(users, "alice", "confirm", 409, ticket=ticket, version=3, rating=5)
    assert read(users, "sam")["cases"][0]["state"] == "processing"
    report = read(users, "root")["report"]
    assert report["平均解决"]["samples"] == 0
    assert report["人工确认率"]["percent"] == 0
