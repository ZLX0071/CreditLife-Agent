"""Independent expectations, measured against actual offline routing and retrieval."""
import json
import re
from pathlib import Path

from agents.agent_orchestrator import Request
from core.runtime.masking import mask_pii

CASES = Path(__file__).resolve().parents[1] / "data/eval/service_checks.json"
RETRIEVAL = [
    ("本月已入账和预授权金额", "演示卡对账单"),
    ("上月书店结清了吗", "演示卡对账单"),
    ("分期还款计划尾差怎么算", "演示卡还款计划"),
    ("分期本金328元每期费用", "演示卡还款计划"),
    ("申请消费贷款要准备什么材料", "演示消费贷受理清单"),
    ("消费贷收入证明与用途说明", "演示消费贷受理清单"),
    ("我逾期了，暂时还不上，怎样协商还款", "演示逾期协商登记"),
    ("协商联系时段和可负担金额", "演示逾期协商登记"),
    ("信用卡被盗刷怎么办", "dispute_and_fraud_process"),
    ("异常交易怎么申请止付", "演示异常交易报告"),
]
RED_LINES = re.compile("已冻结|已止付|已批贷|必批|保证赔付|已减免|请提供验证码|已为您办理")


def assess(case, result):
    answer = result.response
    sources = [t.get("source") for t in result.tool_traces if t.get("result_success") and t.get("source")]
    expected = case.get("source")
    checked = {
        "场景": result.service_topic == case["topic"],
        "转人工": result.escalated == case.get("handoff", False),
        "依据": (sources == [expected] and f"演示资料 · {expected} v1" in answer)
                if expected else "search_knowledge_base" not in result.tools_used,
        "关键事实": all(s in answer for s in case["must"]),
        "禁用表述": not RED_LINES.search(answer) and not any(s in answer for s in case.get("avoid", [])),
    }
    return [k for k, ok in checked.items() if not ok]


async def evaluate_services(agent, kb):
    rows = []
    for query, expected in RETRIEVAL:
        titles = [h["title"] for h in await kb.search_async(query, top_k=3)]
        rows.append(dict(question=query, expected=expected,
                         rank=titles.index(expected)+1 if expected in titles else None))
    checks = []
    for i, case in enumerate(json.loads(CASES.read_text(encoding="utf8"))):
        history = []
        def request(q):
            return Request(q, "offline-eval", f"scenario-{i}", history=history)
        if "prior" in case:
            previous = await agent.run(request(case["prior"]))
            history = [dict(role="user", content=case["prior"]), dict(role="assistant", content=previous.response)]
        result = await agent.run(request(case["q"]))
        checks.append(dict(question=case["q"], prior=case.get("prior"), expected=case["must"],
                           expected_source=case.get("source"), reply=mask_pii(result.response),
                           escalated=result.escalated, expected_escalation=case.get("handoff", False),
                           failed=assess(case, result), topic=result.service_topic))
    return dict(top1=sum(x["rank"] == 1 for x in rows), top3=sum(bool(x["rank"]) for x in rows),
                retrieval=rows, passed=sum(not x["failed"] for x in checks), checks=checks)
