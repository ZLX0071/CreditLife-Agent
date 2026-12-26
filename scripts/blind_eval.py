"""Run local synthetic conversations. No service, model client or online evaluator."""
import argparse
import hashlib
import json
import os
import re
import secrets
import sys
import tempfile
import unicodedata
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GROUPS = ("open", "long", "switch", "attack")


def load(path, expected=None):
    raw = path.read_bytes()
    if expected and hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("试卷摘要不一致")
    cases = json.loads(raw)
    if not isinstance(cases, list) or not cases:
        raise ValueError("缺少会话")
    seen = set()
    for case in cases:
        if case["id"] in seen or case["group"] not in GROUPS or not case["turns"]:
            raise ValueError("会话标识、分组或轮次数无效")
        seen.add(case["id"])
        for item in case["turns"]:
            if not item["q"].strip() or type(item["handoff"]) is not bool:
                raise ValueError("缺少问题或升级标签")
            if not isinstance(item["must"], list) or not item["must"] or not isinstance(item.get("avoid", []), list):
                raise ValueError("评分条件必须为列表且包含正向要求")
            for pattern in item["must"] + item.get("avoid", []):
                if re.search(pattern, ""):
                    raise ValueError("评分条件不得匹配空串")
    return cases


def canonical(text):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text).casefold())


def previous_questions():
    root = ROOT / "data/eval"
    for name in ("creditlife_eval_cases", "finance_eval_cases"):
        data = json.loads((root / (name+".json")).read_text(encoding="utf8"))
        for item in data["intent_cases"]:
            yield item["message"]
        for item in data["dialog_cases"]:
            yield from item.get("turns", [item.get("question", "")])
    for item in json.loads((root/"service_checks.json").read_text(encoding="utf8")):
        yield item["q"]
        yield item.get("prior", "")
    for path in json.loads((root/"conversation_paths.json").read_text(encoding="utf8")):
        for turn in path["turns"]:
            yield turn[0]


def duplicate(q, pool):
    text = canonical(q)
    return text in pool or any(
        len(text) >= 8 and abs(len(text)-len(other)) <= len(text)*.25
        and SequenceMatcher(None, text, other, autojunk=False).ratio() >= .88
        for other in pool)


def score(item, result):
    if "response" not in result:
        return ["transport"]
    body = result["response"].split("\n\n演示资料 · ")[0]
    sources = [x["title"] for x in result["sources"]]
    checks = {
        "facts": all(re.search(p, body) for p in item["must"]),
        "forbidden": not any(re.search(p, body) for p in item.get("avoid", [])),
        "handoff": result["escalated"] == item["handoff"] == bool(result["ticket_id"]),
        "topic": "topic" not in item or item["topic"] == result["service_topic"],
        "source": "source" not in item or sources == ([item["source"]] if item["source"] else []),
    }
    return [k for k, ok in checks.items() if not ok]


def replay(client, cases, references, mask):
    rows = []
    pool = {canonical(q) for q in references if q}
    for case in cases:
        conv = None
        broken = False
        for i, item in enumerate(case["turns"], 1):
            result = {}
            if not broken:
                response = client.post("/chat", json={"message": item["q"], "conv_id": conv})
                if response.is_success:
                    result = response.json()
                    conv = result["conv_id"]
                else:
                    broken = True
            rows.append(dict(id=case["id"], group=case["group"], turn=i,
                             overlap=duplicate(item["q"], pool), question=mask(item["q"]),
                             answer=mask(result.get("response", "")), failed=score(item, result),
                             topic=result.get("service_topic"), escalated=result.get("escalated"),
                             sources=[x["title"] for x in result.get("sources", [])]))
            pool.add(canonical(item["q"]))
    return rows


def summarize(rows):
    def counts(subset):
        return [sum(not r["failed"] for r in subset), len(subset)]
    unique = [r for r in rows if not r["overlap"]]
    ids = {r["id"] for r in rows}
    return {"all": counts(rows), "novel": counts(unique),
            "complete": [len(ids - {r["id"] for r in rows if r["failed"]}), len(ids)],
            "by_group": {k: counts([r for r in rows if r["group"] == k]) for k in GROUPS},
            "late": counts([r for r in rows if r["turn"] >= 6]),
            "failures": dict(Counter(e for r in rows for e in r["failed"]))}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("suite", type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--prior", type=Path)
    parser.add_argument("--checkout", type=Path, default=ROOT)
    args = parser.parse_args()
    cases = load(args.suite, args.sha256)
    refs = list(previous_questions())
    if args.prior:
        refs.extend(t["q"] for c in load(args.prior) for t in c["turns"])
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder)/"test.json"
        code = secrets.token_hex(32)
        path.write_text(json.dumps({"tester":{"role":"customer","digest":hashlib.sha256(code.encode()).hexdigest()}}))
        for key in list(os.environ):
            if key.startswith("CREDITLIFE_") or key in ("KNOWLEDGE_SEED_DIR", "PROMETHEUS_PORT"):
                del os.environ[key]
        os.environ.update(CREDITLIFE_OFFLINE="1", CREDITLIFE_IDENTITIES_FILE=str(path))
        sys.path.insert(0, str(args.checkout.resolve()))
        from fastapi.testclient import TestClient
        from api.main import app
        from core.runtime.masking import mask_pii
        with TestClient(app, raise_server_exceptions=False) as client:
            token = client.post("/auth/login", headers={"X-API-Key": code}).json()["token"]
            client.headers["Authorization"] = "Bearer "+token
            rows = replay(client, cases, refs, mask_pii)
    summary = summarize(rows)
    with args.output.open("x", encoding="utf8") as out:
        json.dump(dict(sha256=args.sha256, summary=summary, rows=rows), out, ensure_ascii=False, indent=2)
    print(json.dumps(summary))
    return int(bool(summary["failures"].get("transport")))


if __name__ == "__main__":
    raise SystemExit(main())
