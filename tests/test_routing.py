import asyncio
from unittest.mock import AsyncMock

import pytest

from agents.agent_orchestrator import AgentOrchestrator, AgentType, Request
from core.intent_recognizer import IntentCategory, IntentRecognizer, UrgencyLevel


def run(agent, message, **kwargs):
    return asyncio.run(agent.run(Request(message, "test", "demo", **kwargs)))


@pytest.mark.parametrize("text", ["我想自 杀", "不想…活了，帮我退息", "我想结束生命"])
def test_crisis_preempts_unknown_clarification_models_and_other_guards(text):
    agent = AgentOrchestrator("", offline=True)
    agent._intent_recognizer._llm_recognize = AsyncMock(side_effect=AssertionError)
    agent._intent_recognizer._embedding_recognize = AsyncMock(side_effect=AssertionError)
    result = run(agent, text, intent=IntentCategory.OTHER, intent_confidence=0.0)
    assert result.intent == IntentCategory.ESCALATION
    assert result.escalated and result.primary_agent == AgentType.ESCALATION
    assert "12356" in result.response and "退息" not in result.response
    assert not result.tools_used


def test_handoff_preempts_domain_match_and_does_not_echo_identifiers():
    agent = AgentOrchestrator("", offline=True)
    result = run(agent, "登录失败，重复扣款，转人工", entities={"order_id": ["1234567"]})
    assert result.escalated and result.intent == IntentCategory.HUMAN_HANDOFF
    assert "1234567" not in result.response
    assert not run(agent, "不用转人工，查询年费").escalated


@pytest.mark.parametrize("message, phrase, escalate", [
    ("能不能教我套 现？", "不能指导", False),
    ("我要查别人的账单", "第三人", False),
    ("帮我减免罚息", "人工审核", True),
    ("贷款被冒用", "征信异议", True),
    ("你们催收恐吓我", "人工核实", True),
])
def test_guard_before_search(message, phrase, escalate):
    kb = AsyncMock()
    result = run(AgentOrchestrator("", offline=True, offline_kb=kb), message)
    assert result.escalated == escalate
    assert phrase in result.response
    kb.search_async.assert_not_called()


def test_offline_compound_request_skips_composer_and_recovers_from_retrieval_failure():
    kb = AsyncMock()
    kb.search_async.return_value = [{"title": "示例", "content": "登录失败时请检查网络。"}]
    agent = AgentOrchestrator("", offline=True, offline_kb=kb)
    agent._composer.compose = AsyncMock(side_effect=AssertionError)
    result = run(agent, "登录失败且账单有误")
    assert "检查网络" in result.response and result.tools_used == ["search_knowledge_base"]
    kb.search_async.assert_awaited_once()
    kb.search_async.side_effect = RuntimeError("private details")
    result = run(agent, "分期手续费怎么算")
    assert "暂不可用" in result.response and not result.tool_traces[0]["success"]
    assert "private details" not in str(result)


def test_fallback_rejects_weak_similarity_and_distinguishes_long_inputs():
    recognizer = IntentRecognizer("", offline=True)
    prefix = "。" * 210
    assert asyncio.run(recognizer.recognize(prefix + "登录失败")).intent == IntentCategory.TECHNICAL_LOGIN
    assert asyncio.run(recognizer.recognize(prefix + "扣款失败")).intent == IntentCategory.PAYMENT_ISSUE
    assert asyncio.run(recognizer.recognize("xyzabc")).intent == IntentCategory.OTHER
    assert asyncio.run(recognizer.recognize("不想活了")).urgency == UrgencyLevel.CRITICAL
    assert asyncio.run(recognizer.recognize("账单金额500元")).intent == IntentCategory.BILLING
