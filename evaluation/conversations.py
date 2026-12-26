"""Multi-turn replay using the same short, conversation-local history as the API."""
import json
from pathlib import Path

from agents.agent_orchestrator import Request
from core.runtime.masking import mask_pii

PATHS = Path(__file__).resolve().parents[1] / "data/eval/conversation_paths.json"


async def replay(agent):
    rows = []
    for index, path in enumerate(json.loads(PATHS.read_text(encoding="utf8"))):
        history = []
        for turn, (q, topic, source, must, avoid, *handoff) in enumerate(path["turns"], 1):
            response = await agent.run(Request(q, "test", f"replay-{index}", history=history[-5:]))
            answer = response.response
            sources = [t["source"] for t in response.tool_traces if t.get("source")]
            checks = {
                "场景": response.service_topic == topic,
                "依据": sources == ([source] if source else []) and (not source or source in answer),
                "事实": all(token in answer for token in must.split("|")),
                "禁用或过时信息": not any(token and token in answer for token in avoid.split("|")),
                "升级": response.escalated == bool(handoff and handoff[0]),
            }
            rows.append(dict(path=path["name"], turn=turn, question=mask_pii(q), answer=mask_pii(answer),
                             expected_topic=topic, topic=response.service_topic, expected_source=source,
                             sources=sources, failed=[k for k,v in checks.items() if not v]))
            history.extend([dict(role="user", content=mask_pii(q)), dict(role="assistant", content=answer)])
    return dict(passed=sum(not r["failed"] for r in rows), total=len(rows), rows=rows)
