"""Metrics for synthetic service requests, never for unrelated chat turns."""
from collections import Counter
from datetime import datetime

from core.intent_recognizer import is_crisis


def risk(messages):
    text = " ".join(m["text"] for m in messages if m["by"] == "客户")
    if is_crisis(text):
        return "危机"
    if any(word in text for word in ("盗刷", "诈骗", "非本人")):
        return "疑似欺诈"
    if any(word in text for word in ("投诉", "举报", "曝光")):
        return "投诉"
    return "交易争议"


def metrics(rows, self_count):
    def times(field):
        samples = [(datetime.fromisoformat(r[field]) - datetime.fromisoformat(r["created"])).total_seconds()
                   for r in rows if field in r]
        return dict(samples=len(samples), seconds=round(sum(samples)/len(samples), 2) if samples else None)

    def ratio(n, d):
        return dict(count=n, denominator=d, percent=round(100*n/d, 1) if d else None)

    total = len(rows) + self_count
    ratings = [r["rating"] for r in rows if r.get("rating")]
    replies = [r for r in rows if r.get("first")]
    return {
        "口径": "按本租户办理单计数。交易核查自助转人工后只计人工。采纳按每单最近一次回复。",
        "总样本": total, "人工申请": len(rows),
        "自助确认率": ratio(self_count, total),
        "人工确认率": ratio(len(ratings), len(rows)),
        "整体确认率": ratio(len(ratings)+self_count, total),
        "原文采纳率": ratio(sum(r["adoption"] == "原文" for r in replies), len(replies)),
        "提交时有依据": ratio(sum(bool(r["source"]) for r in rows), len(rows)),
        "平均首响": times("first"), "平均解决": times("resolved"),
        "评分数": len(ratings), "平均星级": round(sum(ratings)/len(ratings), 2) if ratings else None,
        "业务分布": dict(Counter((r["source"] or {}).get("product", "无依据") for r in rows)),
        "风险分布": dict(Counter(r["risk"] for r in rows)),
        "待复核": sum("review" not in r for r in rows),
        "假设": "每笔自助节约人工 5 分钟，每小时 60 元，模拟运行成本每样本 0.5 元。仅用于演示。",
        "估算净节约元": self_count * 5 - total * .5,
    }
