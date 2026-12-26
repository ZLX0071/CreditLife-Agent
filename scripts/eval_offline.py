"""从仓库根运行 python -m scripts.eval_offline，无外部服务，不写基线。"""
import asyncio
import json

from agents.agent_orchestrator import AgentOrchestrator
from core.intent_recognizer import IntentRecognizer
from evaluation.conversations import replay
from evaluation.service_accuracy import evaluate_services
from evaluation.evaluator import EndToEndEvaluator, IntentTestCase
from mcp.knowledge_base import OfflineKnowledgeBase
from scripts.check_eval_dataset import DATASET


async def main() -> int:
    dataset = json.loads(DATASET.read_text(encoding="utf-8"))
    kb = OfflineKnowledgeBase()
    agent = AgentOrchestrator(api_key="", offline=True, offline_kb=kb)
    evaluator = EndToEndEvaluator(
        agent,
        IntentRecognizer(api_key="", offline=True),
        api_key="", offline=True,
    )
    report = await evaluator.run(
        intent_cases=[IntentTestCase(**item) for item in dataset["intent_cases"]],
        dialog_cases=dataset["dialog_cases"],
    )
    intent, *turns = report.results
    print(f"知识库 {kb.doc_count} 个片段")
    print(f"意图 {intent.metadata['correct']}/{intent.metadata['total']}，{intent.detail}")
    for case in intent.metadata["cases"]:
        if case["expected"] != case["predicted"]:
            print(f"  {case['expected']} → {case['predicted']}  {case['message']}")
    print(f"对话 {len(dataset['dialog_cases'])} 例，规则检查通过 {sum(t.passed for t in turns)}/{len(turns)} 轮")
    for turn in turns:
        if not turn.passed:
            print(f"  {turn.test_id}  {turn.metadata['offline_checks']}")
    print(*report.recommendations, sep="\n")
    audit = await evaluate_services(agent, kb)
    print(f"业务原话检索 Top1 {audit['top1']}/{len(audit['retrieval'])}，Top3 {audit['top3']}/{len(audit['retrieval'])}")
    print(f"业务答复核验 {audit['passed']}/{len(audit['checks'])}")
    for item in audit["checks"]:
        if item["failed"]:
            print(item["question"], item["failed"])
    for item in audit["retrieval"]:
        if item["rank"] != 1:
            print(item)
    conversations = await replay(agent)
    print(f"连续对话 {conversations['passed']}/{conversations['total']} 轮")
    for row in conversations["rows"]:
        if row["failed"]:
            print(row["path"], row["turn"], row["failed"])
    return int(conversations["passed"] != conversations["total"] or report.passed != report.total or audit["passed"] != len(audit["checks"])
               or audit["top3"] != len(audit["retrieval"]))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
