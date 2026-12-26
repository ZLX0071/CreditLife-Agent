"""Versioned fixtures shared by the offline agent and the simulated service desk."""
import json
import re
from pathlib import Path

GUIDES = {g["id"]: g for g in json.loads(
    (Path(__file__).resolve().parents[1] / "data/demo_docs/service_guides.json").read_text(encoding="utf8"))}


DETAILS = {g["id"]: g for g in json.loads(
    (Path(__file__).resolve().parents[1] / "data/demo_docs/service_details.json").read_text(encoding="utf8"))}


def detail_for(topic, message):
    if topic == "overdue":
        if re.search("征信|报送|宽限|留记录|入账", message):
            return "reporting"
        if re.search("减免|免掉|免除|免去|展期", message):
            return ""
        if re.search("罚息|利息|违约金|费用", message):
            return "fees"
    if topic == "installment" and re.search("提前|结清", message):
        return "early"
    if topic == "loan" and re.search("被拒|没批|未通过|没有通过|没通过|没过|驳回|拒绝|拒贷|复核|复审", message):
        return "declined"
    if topic == "loan" and re.search("证件|证明|身份证|材料|用途", message) and not re.search("进度|何时|多久|到账|结果|放款", message):
        return ""
    if topic == "loan" and re.search("进度|哪一步|哪个环节|什么阶段|到哪|多久|到账|结果|交完|几时|放款|补交|记录|查到|提交后", message):
        return "progress"
    return ""


def document(topic, detail=""):
    g = DETAILS[detail] if detail else GUIDES[topic]
    return dict(title=g["title"], product=GUIDES[topic]["label"], revision=1, start="2025-01-01",
                end="2030-12-31", text=g["content"])


def plan(periods):
    if periods not in (3, 6, 12):
        raise ValueError("请选择 3、6 或 12 期")
    principal, fee = 32800, 164
    payments = [principal // periods + fee] * periods
    payments[-1] += principal % periods
    return dict(periods=periods, fee=fee * periods, payments=payments, total=sum(payments))


def explain(periods):
    q = plan(periods)
    return (f'每期手续费 {q["fee"]/periods/100:.2f} 元。{periods} 期总费用 {q["fee"]/100:.2f} 元，合计 {q["total"]/100:.2f} 元，'
            f'前 {periods-1} 期每期 {q["payments"][0]/100:.2f} 元，末期 {q["payments"][-1]/100:.2f} 元。')


def grounded_answer(topic, message, content):
    if topic == "bill" and re.search(r"上个?月|上期|上一期|书店|买书", message) and not re.search(
            r"本月|这个?月|本期|预授权", message):
        return next(sentence + "。" for sentence in content.split("。") if "上月" in sentence)
    if topic == "installment" and not detail_for(topic, message):
        message = re.sub(r"\s+", "", message)
        terms = set(re.findall(r"(\d+)期", message))
        amounts = re.findall(r"[-+]?\d+(?:\.\d+)?", re.sub(r"\d+期", "", message))
        if (re.search(r"(?:元|块)[一二三四五六七八九0-9](?:毛|角|分(?!期))", message)
                or any(not re.fullmatch(r"328(?:\.0{1,2})?", a) for a in amounts)
                or re.search(r"[零一二三四五六七八九十百千万]+元|\d+万", message)):
            return "仅支持模拟本金 328.00 元，请选择单一期数后试算。"
        if len(terms) > 1:
            return "请确认单一期数后试算，可选择 3、6 或 12 期。"
        if terms:
            term = next(iter(terms))
            if term not in ("3", "6", "12"):
                return "该期数不支持。请选择 3、6 或 12 期。"
            content += explain(int(term))
    return content
