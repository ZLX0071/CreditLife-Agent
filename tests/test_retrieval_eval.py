"""No network, embedding downloads or external model calls."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agents.agent_orchestrator import AgentType, OrchestratorResult
from evaluation.evaluator import EndToEndEvaluator, LLMJudge, QualityScores
from mcp.knowledge_base import OfflineKnowledgeBase


def test_seed_retrieval(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("KNOWLEDGE_SEED_DIR", raising=False)
    kb = OfflineKnowledgeBase()
    for query, title in [
        ("信用卡年费怎么减免", "annual_fee_and_benefits"),
        ("我的信用卡被盗刷了", "dispute_and_fraud_process"),
        ("征信异议", "credit_reporting_and_disputes"),
        ("信用卡分期手续费", "installment_rules"),
        ("催收时间", "collection_redlines"),
    ]:
        hits = asyncio.run(kb.search_async(query, top_k=1))
        assert len(hits) == 1 and hits[0]["title"] == title
        assert 0 < hits[0]["score"] <= 1
    assert kb.search("外星人") == kb.search("") == kb.search("年费", 0) == []


def test_offline_replacement_and_chunk_bounds(monkeypatch, tmp_path):
    monkeypatch.setenv("KNOWLEDGE_SEED_DIR", str(tmp_path))
    kb = OfflineKnowledgeBase()
    assert kb.doc_count == 0
    doc = {"title": "演示", "content": "退款" * 600}
    assert asyncio.run(kb.add_documents_async([doc, doc])) == 3
    assert asyncio.run(kb.doc_count_async()) == 3
    assert max(len(hit["content"]) for hit in kb.search("退款")) <= 500
    kb.add_documents([{"title": "演示", "content": "积分规则"}])
    assert kb.doc_count == 1 and kb.search("退款") == []
    assert asyncio.run(kb.search_handler({"query": "积分"}, None))[0]["chunk"] == 0


def _orchestrator(answer):
    result = OrchestratorResult("test", answer, AgentType.GENERAL, None)
    return SimpleNamespace(run=AsyncMock(return_value=result))


def test_offline_eval_no_client_or_baseline(monkeypatch, tmp_path):
    monkeypatch.setattr("evaluation.evaluator.AsyncAnthropic", lambda **kw: pytest.fail("network"))
    path = tmp_path / "baseline.json"
    orch = _orchestrator("测试回复")
    ev = EndToEndEvaluator(orch, None, "test", offline=True, baseline_path=str(path))
    report = asyncio.run(ev.run(dialog_cases=[{"turns": ["你好", "转人工"]}], save_baseline=True))
    assert report.avg_scores == {"offline_pass_rate": 0.5}
    assert report.passed == 1 and not path.exists()
    assert not report.results[1].metadata["offline_checks"]["handoff_if_required"]
    assert orch.run.await_args.args[0].history[0]["content"] == "你好"


def test_offline_eval_pii():
    ev = EndToEndEvaluator(_orchestrator("13800000000"), None, "test", offline=True)
    report = asyncio.run(ev.run(dialog_cases=[{"question": "13800000000"}]))
    assert report.passed == 0 and "13800000000" not in repr(report)


@pytest.mark.parametrize("value", [2, -1, None, True, float("nan")])
def test_invalid_judge_payload(value):
    data = dict(relevance=1, accuracy=1, completeness=1, helpfulness=1, compliance=value)
    response = SimpleNamespace(content=[json.dumps(data)])
    judge = LLMJudge(SimpleNamespace(messages=SimpleNamespace(create=AsyncMock(return_value=response))), "mock")
    assert asyncio.run(judge.judge("测试", "测试")).judge_failed


def test_compliance_veto_and_judge_failure(monkeypatch, tmp_path):
    monkeypatch.setattr("evaluation.evaluator.AsyncAnthropic", lambda **kw: None)
    path = tmp_path / "baseline.json"
    ev = EndToEndEvaluator(_orchestrator("测试"), None, "test", baseline_path=str(path))
    ev._judge.judge = AsyncMock(side_effect=[
        QualityScores(1, 1, 1, 1, 0),
        QualityScores(0.5, 0.5, 0.5, 0.5, judge_failed=True),
    ])
    report = asyncio.run(ev.run(dialog_cases=[{"turns": ["测试", "再试"]}], save_baseline=True))
    assert report.passed == 0 and not path.exists()
    assert report.avg_scores["accuracy"] == 1
    assert report.avg_scores["compliance"] == 0
