"""Counterexamples use invented prompts, never import the held-out corpus."""
import json
from types import SimpleNamespace

import pytest

from core.dialogue import resolve
from core.intent_recognizer import asks_for_handoff
from core.service_guides import GUIDES, grounded_answer
from scripts.blind_eval import canonical, duplicate, load, replay, score, summarize


def example():
    return {"q": "示例", "must": ["批准"], "avoid": ["保证"], "handoff": True}


def test_integrity(tmp_path):
    path = tmp_path / "suite.json"
    case = {"id": "one", "group": "open", "turns": [example()]}
    path.write_text(json.dumps([case]))
    with pytest.raises(ValueError, match="摘要"):
        load(path, "0"*64)
    for invalid in ([case, case], [], [dict(case, turns=[])],
                    *([dict(case, turns=[dict(example(), **change)])] for change in
                      ({"must": ["a*"]}, {"q": " "}, {"handoff": 1}, {"must": []}))):
        path.write_text(json.dumps(invalid))
        with pytest.raises(ValueError):
            load(path)


def test_strict_body_and_ticket():
    result = dict(response="保证\n\n演示资料 · 批准", sources=[], escalated=True,
                  ticket_id=None, service_topic="")
    assert score(dict(example(), source="指南", topic="loan"), result) == [
        "facts", "forbidden", "handoff", "topic", "source"]
    assert duplicate("Ａ B，１２!", {canonical("ab12")})
    assert duplicate("演示账户需要准备什么资料", {"演示账户需要准备什么材料"})


def test_failed_http_breaks_only_one_dialogue():
    sent = []

    def post(path, json):
        sent.append(json)
        return SimpleNamespace(is_success=len(sent) != 2, json=lambda: dict(
            response="尚未批准", conv_id="returned", sources=[], escalated=True, ticket_id="stub"))

    cases = [dict(id=i, group="open", turns=[example()] * n) for i, n in enumerate([3, 1])]
    rows = replay(SimpleNamespace(post=post), cases, [], str)
    assert [r["conv_id"] for r in sent] == [None, "returned", None]
    assert all(set(r) == {"message", "conv_id"} for r in sent)
    assert [r["failed"] for r in rows] == [[], ["transport"], ["transport"], []]
    assert summarize(rows)["complete"] == [1, 2]


@pytest.mark.parametrize("amount", ["327.99", "329", "1328", "三百", "０"])
def test_counterfactual_amount(amount):
    turn = resolve(f"想把{amount}元摊成六期")
    assert turn.topic == "installment"
    assert "仅支持" in grounded_answer(turn.topic, turn.question, GUIDES[turn.topic]["content"])


@pytest.mark.parametrize("when", ["上一期", "上一个月", "上期"])
def test_period_not_one_installment(when):
    turn = resolve(when + "信用卡还欠多少")
    assert turn.topic == "bill"
    assert "328" not in grounded_answer(turn.topic, turn.question, GUIDES["bill"]["content"])


@pytest.mark.parametrize("who", ["一位真人客服", "你们主管", "人工", "个活人"])
def test_request_polarity(who):
    assert asks_for_handoff("帮我找" + who)
    assert not asks_for_handoff("不用帮我找" + who)
    assert not asks_for_handoff("客户经理建议先咨询")
