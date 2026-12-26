"""Server-validated choices for synthetic requests. No account writes."""
from fastapi import HTTPException
from core.service_guides import GUIDES, document, explain

FIELDS = {
    "bill": ("账单月份与核查事项", ["本月 · 已入账金额", "本月 · 预授权", "上月 · 结清状态"]),
    "installment": ("还款期数", ["3", "6", "12"]),
    "loan": ("申请用途", ["教育培训", "家庭装修", "日常消费"]),
    "overdue": ("困难原因", ["收入减少", "临时支出", "还款渠道异常"]),
    "fraud": ("异常类型", ["非本人消费", "陌生交易提醒", "卡片遗失后出现扣款"]),
}
EXTRA = {
    "loan": ("模拟材料", ["已有收入证明及用途说明", "待补收入证明", "待补用途说明"]),
    "overdue": ("希望联系时段", ["上午", "下午"]),
    "fraud": ("核实状态", ["未核实", "已联系官方客服"]),
}
HINT = {
    "bill": "核对月份与入账状态，避免把预授权计入应还。",
    "installment": "核对期数、总费用和末期尾差。未执行分期。",
    "loan": "核对用途和材料，禁止预先确认审批结果。",
    "overdue": "核对负担能力和联系意愿。不得威胁或联系第三方催款。",
    "fraud": "优先核实并引导官方止付。不得索取验证信息或确认已冻结。",
}


def catalog(today):
    result = {}
    for key, guide in GUIDES.items():
        doc = document(key)
        result[key] = dict(label=guide["label"], sample=guide["sample"], field=FIELDS[key],
                           extra=EXTRA.get(key), hint=HINT[key],
                           policy=doc if doc["start"] <= today <= doc["end"] else None)
    return result


def facts(cmd):
    topic = cmd.topic
    if topic not in FIELDS or cmd.option not in FIELDS[topic][1]:
        raise HTTPException(422, "请选择有效的业务事项")
    if topic in EXTRA and cmd.extra not in EXTRA[topic][1]:
        raise HTTPException(422, "请补充办理信息")
    if topic == "installment":
        return "模拟本金 328.00 元 · " + explain(int(cmd.option))
    if topic == "bill":
        return cmd.option + (" · 96.00 元已结清" if cmd.option.startswith("上月") else
                             " · 已入账 328.00 元，预授权 328.00 元另列")
    if topic == "overdue":
        if not 1 <= cmd.capacity <= 10000:
            raise HTTPException(422, "请填写 1 至 10000 元之间的模拟月还款能力")
        return f"{cmd.option} · 每月可负担 {cmd.capacity} 元 · 希望{cmd.extra}联系"
    return cmd.option + " · " + cmd.extra
