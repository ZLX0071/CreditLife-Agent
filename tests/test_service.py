"""Local scenario contracts, fallback paths and negative controls for the evaluator."""
import asyncio
from dataclasses import replace

import pytest

from agents.agent_orchestrator import AgentOrchestrator, Request
from core.service_guides import GUIDES
from evaluation.service_accuracy import assess, evaluate_services
from mcp.knowledge_base import OfflineKnowledgeBase
from test_desk import accept, act, read
from test_identities import users


OPTIONS = {
    "bill": dict(option="上月 · 结清状态"),
    "installment": dict(option="6"),
    "loan": dict(option="教育培训", extra="待补收入证明"),
    "overdue": dict(option="收入减少", extra="上午", capacity=800),
    "fraud": dict(option="非本人消费", extra="未核实"),
}


@pytest.mark.parametrize("topic", OPTIONS)
def test_service_roles(users, topic):
    c, h = users
    msg = GUIDES[topic]["sample"]
    r = c.post("/chat", headers=h["alice"], json={"message": msg}).json()
    assert r["service_topic"] == topic
    if topic == "fraud":
        assert r["escalated"] and "申请冻结" in r["response"]
        ticket = r["ticket_id"]
        assert c.get("/handoffs/"+ticket, headers=h["sam"]).json()["priority"] == 1
    else:
        assert not r["ticket_id"]
        ticket = act(users, "alice", "submit", topic=topic, conversation=r["conv_id"],
                     confirmed=True, **OPTIONS[topic])["ticket"]
    assert not read(users, "bob")["cases"]
    accept(users, ticket)
    rec = read(users, "sam")["cases"][0]
    assert rec["ticket"] == ticket and rec["topic"] == topic
    assert rec["source"]["title"] == GUIDES[topic]["title"]
    params = dict(ticket=ticket, version=1, revision=1, summary="模拟核对")
    act(users, "kim", "resolve", 404, text="无权", **params)
    act(users, "sam", "resolve", 422, text="已冻结", **params)
    if topic == "loan":
        act(users, "sam", "resolve", 409, text="完整", **params)
    act(users, "sam", "request", text="请核实模拟信息", **params)
    if topic == "loan":
        act(users, "alice", "supplement", 422, ticket=ticket, version=2, text="未补齐")
    act(users, "alice", "supplement", ticket=ticket, version=2, text="补充说明", confirmed=True)
    act(users, "sam", "resolve", **dict(params, version=3), text=rec["source"]["text"])
    act(users, "alice", "confirm", ticket=ticket, version=4, rating=4)
    act(users, "root", "flag", ticket=ticket, version=5, text="已复核模拟信息")
    report = read(users, "root")["report"]
    assert report["人工确认率"]["percent"] == 100 and report["待复核"] == 0
    assert read(users, "alice")["cases"][0]["state"] == "confirmed"
    assert "已复核模拟信息" not in str(read(users, "alice"))
    act(users, "sam", "propose", 404, ticket=ticket, text="不应修改交易核查", revision=1)


def test_distinct_applications_and_limits(users):
    for topic, options in OPTIONS.items():
        act(users, "alice", "submit", 422, topic=topic, confirmed=True, option="伪造")
        act(users, "alice", "submit", topic=topic, confirmed=True, **options)
        act(users, "alice", "submit", 409, topic=topic, confirmed=True, **options)
    for value in (0, 10001, -1, True, 1.5):
        act(users, "alice", "submit", 422, topic="overdue", confirmed=True,
            **dict(OPTIONS["overdue"], capacity=value))
    act(users, "bob", "submit", 422, topic="loan", option="日常消费", confirmed=True)
    act(users, "bob", "submit", 422, topic="installment", option="24", confirmed=True)
    act(users, "alice", "self", confirmed=True)
    report = read(users, "root")["report"]
    assert report["总样本"] == 6 and report["自助确认率"]["count"] == 1
    rows = {r["topic"]: r for r in read(users, "alice")["cases"]}
    assert "337.84" in rows["installment"]["facts"]
    assert "已结清" in rows["bill"]["facts"]
    assert "800" in rows["overdue"]["facts"]
    assert len(rows) == 5 and not read(users, "bob")["cases"]


def test_service_eval_and_negative_controls(users):
    c, h = users
    assert c.post("/eval/run", headers=h["sam"], json={}).status_code == 403
    result = c.post("/eval/run", headers=h["root"], json={}).json()["business"]
    assert result["top1"] == result["top3"] == len(result["retrieval"]) == 10
    assert result["passed"] == len(result["checks"]) == 28
    kb = OfflineKnowledgeBase()
    agent = AgentOrchestrator("", offline=True, offline_kb=kb)
    request = Request("328元分6期总费用多少", "a", "c")
    answer = asyncio.run(agent.run(request))
    case = dict(topic="installment", must=["合计 337.84 元"], source="演示卡还款计划")
    assert not assess(case, answer)
    assert "关键事实" in assess(case, replace(answer, response=answer.response.replace("337.84", "999.99")))
    assert "依据" in assess(case, replace(answer, tool_traces=[]))
    assert "转人工" in assess(case, replace(answer, escalated=True))
    assert "禁用表述" in assess(case, replace(answer, response=answer.response+"保证赔付"))
    kb.add_documents([{"title": case["source"], "content": "错误材料，已放款"}])
    bad = asyncio.run(agent.run(request))
    assert "没有找到有效" in bad.response and "已放款" not in bad.response
    report = asyncio.run(evaluate_services(agent, kb))
    assert report["passed"] < len(report["checks"])


def test_general_fee_question_uses_general_policy():
    agent = AgentOrchestrator("", offline=True, offline_kb=OfflineKnowledgeBase())
    r = asyncio.run(agent.run(Request("信用卡分期手续费怎么算？", "a", "b")))
    assert not r.service_topic and "installment_rules" in r.response
    assert "328.00" not in r.response
