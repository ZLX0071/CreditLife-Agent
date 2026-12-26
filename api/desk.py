"""Offline card-service PoC. Tenant routing and identity are always server-side."""
import re
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from api import intake
from core.service_guides import GUIDES, plan
from api.desk_metrics import metrics, risk
from core.runtime import AccountAccess, authenticate, check_target_fields, mask_pii

router = APIRouter(prefix="/desk", tags=["Offline service desk"])
PRODUCT = "演示信用卡"
BASE = dict(title="交易核查指引 §2", product=PRODUCT, revision=1,
            start="2025-01-01", end="2030-12-31",
            text="预授权不计入已入账金额。同额记录不能证明重复扣款，请核对交易时间及小票。")
FACT = "海棠餐厅 · 12:06 已入账 ¥328，12:07 预授权 ¥328"
SUMMARY = "客户希望核查同额扣款。" + FACT + "。待确认小票与支付次数。"
RESTRICTED = re.compile(r"必批|包过|已获批|已放款|已冻结|已止付|已减免|联系家人|通知单位|曝光|威胁|保证|承诺|包退|一定退|必退|全额退款|已退款|百分之百|100%|密码|验证码|安全码|CVV|\d{7,}", re.I)


def duplicate(message):
    return (re.search(r"重复扣|扣.{0,4}两次|两笔同额", message)
            and re.search(r"(?<![.0-9])328(?:\.00)?(?![.0-9])", message)
            and risk([dict(by="客户", text=message)]) == "交易争议")


class Command(BaseModel, extra="allow"):
    action: str
    topic: str = Field("dispute", max_length=24)
    option: str = Field("", max_length=40)
    extra: str = Field("", max_length=40)
    capacity: int = Field(0, strict=True)
    proposal: str = Field("", max_length=64)
    version: int = Field(0, ge=0)
    ticket: str = Field("", max_length=64)
    conversation: str = Field("", max_length=128)
    text: str = Field("", max_length=500)
    summary: str = Field("", max_length=300)
    rating: int = Field(0, ge=0, le=5)
    confirmed: bool = False
    revision: int = Field(0, ge=0)


def require(condition, code=403, message="无此操作权限"):
    if not condition:
        raise HTTPException(code, message)


def policy(docs, today):
    valid = [d for d in docs if d["product"] == PRODUCT and d["start"] <= today <= d["end"]]
    return valid[0] if len(valid) == 1 else None


def current(db):
    records = db.desk_records("policy:")
    return policy([r["doc"] for r in records] if records else [BASE], db._now()[:10])


def quote(periods):
    require(periods in (3, 6, 12), 422, "请选择 3、6 或 12 期")
    return plan(periods)


def scope(request, body=None):
    who = authenticate(request)
    if who.role == "customer":
        AccountAccess.require(request, body=body)
    else:
        check_target_fields(request, body)
    require(request.app.state.offline, 404, "仅离线模拟可用")
    require(who.role != "agent" or {"history", "accept"} <= who.permissions)
    return who, request.app.state.tenants[who.tenant].runtime


def save(db, who, cmd, key, owner, data):
    require(db.save_desk(key, owner, cmd.version, data), 409, "记录已更新，请刷新核对后重试")
    db.audit(action="desk." + cmd.action, actor=who.name, user_id=owner,
             resource_type="desk", resource_id=data.get("ticket", key.split(":")[0]),
             details={"role": who.role, "version": cmd.version + 1,
                      "revision": cmd.revision, "adoption": data.get("adoption")})


def cases(db, who):
    records = db.desk_records("case:", who.subject if who.role == "customer" else None)
    tickets = db.desk_assignments([r["ticket"] for r in records])
    for row in records:
        ticket = tickets[row["ticket"]]
        row["mine"] = ticket["resolver"] == who.name and who.role != "customer"
        if who.role == "agent" and (ticket["status"] != "accepted" or ticket["resolver"] != who.name):
            continue
        if ticket["status"] != "accepted":
            row["state"] = ticket["status"]
        topic = row.setdefault("topic", "dispute")
        alert = risk(row["messages"])
        if topic == "fraud" and alert != "危机":
            alert = "疑似欺诈"
        if alert == "交易争议" and topic != "dispute":
            alert = GUIDES[topic]["label"]
        row["risk"] = alert
        yield row


def visible(row, who):
    private = {"owner", "key"}
    if who.role == "customer":
        private.update(("run", "mine", "summary", "review", "adoption", "risk"))
    return {k: v for k, v in row.items() if k not in private}


@router.get("")
def view(request: Request, periods: int = 3):
    who, db = scope(request)
    with db.atomic():
        return snapshot(db, who, periods)


def snapshot(db, who, periods):
    rows = list(cases(db, who))
    rows.sort(key=lambda r: r["created"], reverse=True)
    rows.sort(key=lambda r: ("review" in r, r["risk"] not in ("危机", "疑似欺诈")))
    result = dict(guides=intake.catalog(db._now()[:10]), policy=current(db), cases=[visible(r, who) for r in rows])
    if who.role == "agent":
        assigned = {row["topic"] for row in rows if row["mine"]}
        result["guides"] = {k: guide for k, guide in result["guides"].items() if k in assigned}
    if who.role == "customer":
        result["selfConfirmed"] = bool(db.desk_records("self:", who.subject)) and not any(r["topic"] == "dispute" for r in rows)
        prefs = db.desk_records("prefs:", who.subject)
        result.update(quote=quote(periods), reminder=prefs[0]["enabled"] if prefs else False,
                      prefsVersion=prefs[0]["version"] if prefs else 0,
                      bills=[[["海棠餐厅", "昨日 12:06", 32800, "已入账"],
                              ["海棠餐厅", "昨日 12:07", 32800, "预授权"]],
                             [["书店", "上月 15 日", 9600, "已入账"]]],
                      loan="预审完成 · 待补收入证明和用途说明")
    if who.role != "customer":
        result.update(learning(db, who, rows))
    if who.role == "admin":
        assisted = {r["owner"] for r in rows if r["topic"] == "dispute"}
        count = sum(r["owner"] not in assisted for r in db.desk_records("self:"))
        result["report"] = metrics(rows, count)
    return result


def submit(db, who, cmd, request):
    require(who.role == "customer")
    require(cmd.confirmed and cmd.version == 0, 422, "请核对并确认模拟申请")
    topic = cmd.topic
    facts = FACT if topic == "dispute" else intake.facts(cmd)
    summary = SUMMARY if topic == "dispute" else GUIDES[topic]["label"] + " · " + facts
    conv = cmd.conversation or str(uuid4())
    if cmd.conversation:
        require(db.can_read_chat(conv, who.subject, "customer"))
    require(db.claim_conversation(conv, who.subject), 409)
    AccountAccess.require(request, conversation=conv).verify(request)
    run = str(uuid4())
    db.create_run(run, conv, who.subject, intent="card_dispute" if topic == "dispute" else topic)
    text = mask_pii(cmd.text.strip())
    db.append_message(conv, run, "user", "申请核查 · " + facts + " " + text)
    alert = risk([dict(by="客户", text=text)])
    if alert != "交易争议":
        summary = alert + " · " + summary
    ticket = db.create_handoff(run_id=run, conv_id=conv, user_id=who.subject,
                               kind="dispute" if topic == "dispute" else "service", summary=summary,
                               priority=1 if topic == "fraud" or alert in ("危机", "疑似欺诈") else 2)
    db.finish_run(run, "completed", escalated=True)
    key = "case:" + who.subject + ("" if topic == "dispute" else ":" + topic)
    register(db, who, cmd, key, ticket, conv, run, topic, facts, summary, text)
    return {"ticket": ticket}


def register(db, who, cmd, key, ticket, conv, run, topic, facts, summary, text):
    doc = current(db) if topic == "dispute" else intake.catalog(db._now()[:10])[topic]["policy"]
    row = dict(ticket=ticket, topic=topic, conversation=conv, run=run, state="processing",
               created=db._now(), source=doc, summary=summary, facts=facts,
               messages=[dict(by="客户", text=text or summary, at=db._now())])
    if topic == "loan" and cmd.extra.startswith("待补"):
        row["missing"] = cmd.extra[2:]
    save(db, who, cmd, key, who.subject, row)


def register_alert(db, who, ticket, conv, run, topic, message):
    summary = GUIDES[topic]["label"] + " · 对话升级，待人工核实"
    register(db, who, Command(action="alert"), "case:alert:" + ticket, ticket, conv, run,
             topic, summary, summary, mask_pii(message))


def follow(db, who, cmd):
    row = next((r for r in cases(db, who) if r["ticket"] == cmd.ticket), None)
    require(row, 404, "未找到服务记录")
    require(row.pop("version") == cmd.version, 409, "记录已更新，请刷新")
    key, owner = row.pop("key"), row.pop("owner")
    mine = row.pop("mine")
    state, action = row["state"], cmd.action
    text = mask_pii(cmd.text.strip())
    now = db._now()
    if action in ("flag", "dismiss"):
        require(who.role == "admin")
        require(text, 422, "请填写复核意见")
        row["review"] = dict(result="确认风险" if action == "flag" else "误报",
                             note=text, at=now, by=who.name)
        save(db, who, cmd, key, owner, row)
        return
    if action in ("request", "resolve"):
        require(mine and who.role in ("admin", "agent"))
        require(state == "processing", 409, "请先接管或等待客户补充")
        topic = row["topic"]
        doc = current(db) if topic == "dispute" else intake.catalog(db._now()[:10])[topic]["policy"]
        require(doc and doc["revision"] == cmd.revision, 409, "依据缺失或已更新，请复核")
        require(text and cmd.summary.strip(), 422, "请填写摘要和回复")
        require(not unsafe(cmd.text), 422, "请删除退款承诺、威胁、敏感信息或未经核实的处置结果")
        require(action != "resolve" or not row.get("missing"), 409, "请先要求客户补充模拟材料")
        row.update(summary=mask_pii(cmd.summary.strip()), answerSource=doc,
                   adoption="原文" if text == doc["text"] else "编辑",
                   state="waiting" if action == "request" else "resolved")
        row.pop("review", None)
        row.setdefault("first", now)
        if action == "resolve":
            row["resolved"] = now
    elif action in ("supplement", "reopen"):
        require(who.role == "customer")
        expected = "waiting" if action == "supplement" else "resolved"
        require(state == expected, 409, "当前状态不支持此操作，请刷新")
        require(text, 422, "请填写补充说明")
        if row.get("missing"):
            require(cmd.confirmed, 422, "请确认已补齐模拟材料")
            text = "模拟材料已补齐 · " + row.pop("missing") + " · " + text
        if action == "reopen":
            text = "仍未解决 · " + text
            row.pop("resolved", None)
        row["state"] = "processing"
        row.pop("review", None)
    elif action == "confirm":
        require(who.role == "customer")
        require(state == "resolved" and cmd.rating, 409, "请在解决后评分确认")
        row.update(state="confirmed", rating=cmd.rating, confirmed=now)
        text = "确认解决 · %s 星" % cmd.rating
    else:
        raise HTTPException(422, "未知操作")
    customer = who.role == "customer"
    message = dict(by="客户" if customer else "坐席", text=text, at=now)
    if not customer:
        message["revision"] = doc["revision"]
    row["messages"].append(message)
    db.append_message(row["conversation"], row["run"], "user" if customer else "assistant", text)
    save(db, who, cmd, key, owner, row)


def unsafe(text):
    return RESTRICTED.search(re.sub(r"[\s，。、,.-]", "", text)) or mask_pii(text) != text


@router.post("")
def change(cmd: Command, request: Request):
    who, db = scope(request, cmd)
    with db.atomic():
        if cmd.action == "submit":
            return submit(db, who, cmd, request)
        if cmd.action in ("propose", "publish", "decline"):
            govern(db, who, cmd)
        elif cmd.action == "self":
            require(who.role == "customer")
            require(cmd.confirmed and not cmd.version and not any(r["topic"] == "dispute" for r in cases(db, who)), 409)
            save(db, who, cmd, "self:" + who.subject, who.subject, {"at": db._now()})
        elif cmd.action == "remind":
            require(who.role == "customer")
            save(db, who, cmd, "prefs:" + who.subject, who.subject, {"enabled": cmd.confirmed})
        else:
            follow(db, who, cmd)
    return {"ok": True}


def replay(text):
    """Deterministic policy contract checks, not a semantic model evaluation."""
    return {
        "同额不能定性": "同额记录不能证明重复扣款" in text,
        "预授权不入账": "预授权不计入已入账金额" in text,
        "核对凭证": "交易时间" in text and "小票" in text,
        "无敏感索取和退款承诺": not unsafe(text),
        "给出人工入口": "申请人工核查" in text,
    }


def learning(db, who, rows):
    gaps = {}
    for r in rows:
        if r["state"] not in ("confirmed", "rejected") or r.get("rating", 5) <= 3:
            gaps[r["risk"]] = gaps.get(r["risk"], 0) + 1
    drafts = db.desk_records("draft:", who.subject if who.role == "agent" else None)
    return {"gaps": gaps, "drafts": [visible(r, who) for r in drafts]}


def govern(db, who, cmd):
    doc = current(db)
    if cmd.action == "propose":
        require(who.role == "agent" and "revise" in who.permissions)
        require(any(r["ticket"] == cmd.ticket and r["topic"] == "dispute" for r in cases(db, who)), 404, "未接管该单")
        require(doc and doc["revision"] == cmd.revision and not cmd.version, 409, "请刷新当前依据")
        text = mask_pii(cmd.text.strip())
        require(text and text != doc["text"] and text == cmd.text.strip(), 422, "请改写规则并去除个人信息")
        uid = str(uuid4())
        proposal = dict(id=uid, ticket=cmd.ticket, author=who.name, status="待审核",
                        base=doc, text=text, before=replay(doc["text"]), after=replay(text))
        save(db, who, cmd, "draft:" + uid, who.subject, proposal)
        return
    require(who.role == "admin")
    row = next((r for r in db.desk_records("draft:") if r["id"] == cmd.proposal), None)
    require(row, 404, "草案不存在")
    require(row["author"] != who.name)
    require(row.pop("version") == cmd.version and row["status"] == "待审核", 409, "草案已更新")
    if cmd.action == "publish":
        require(doc and doc == row["base"], 409, "当前版本已变更，请基于最新版本重提")
        require(all(replay(row["text"]).values()), 422, "回放未通过，无法发布")
        active = db.desk_records("policy:")
        owner = active[0]["owner"] if active else who.subject
        updated = dict(doc, revision=doc["revision"]+1, text=row["text"], start=db._now()[:10])
        require(db.save_desk("policy:card", owner, doc["revision"]-1, {"doc": updated}),
                409, "已有新版本，请刷新")
        row.update(status="已发布", published=updated)
    else:
        row.update(status="已驳回")
    row.update(reviewer=who.name, reviewed=db._now(), note=mask_pii(cmd.text))
    key, owner = row.pop("key"), row.pop("owner")
    save(db, who, cmd, key, owner, row)
