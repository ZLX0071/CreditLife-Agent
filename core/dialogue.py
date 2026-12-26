"""Rebuild bounded dialogue state from validated, conversation-local replies."""
import re
import unicodedata
from dataclasses import dataclass

from core.installment_terms import normalize_plan
from core.service_guides import DETAILS, GUIDES, detail_for, explain

FRAUD = (r"陌生消费|盗刷|非本人交易|交易.{0,6}不是我|不是我.{0,4}(刷|消费)|"
         r"(消费|扣款|交易|这笔).{0,10}(没刷过|没买过|不是本人|不认识|没操作|没消费过)|"
         r"(?:陌生|不认识|不认得|没印象)的?(?:消费|交易|扣款)|"
         r"(?:别人|有人|他人).{0,8}(?:我的卡|我的信用卡|我卡).{0,6}(?:消费|付钱|付款|刷)|"
         r"(?:不是|并非|非)(?:我|本人)(?:操作|支付|付款|下单|买|交易)|(?:这笔|消费|交易).{0,8}(?:不认账|没印象|不知情)|"
         r"卡被别人刷|没买东西.{0,6}(扣钱|扣款)|卡在.{0,5}身上.{0,10}被刷")
DETAIL_TOPIC = {"early":"installment", "progress":"loan", "fees":"overdue", "reporting":"overdue", "declined":"loan"}


@dataclass(frozen=True)
class Turn:
    topic: str = ""
    question: str = ""
    clarify: str = ""
    inherited: bool = False
    unsupported: bool = False


def normalize(text):
    text = re.sub(r"[\s\u200b-\u200d\ufeff]", "", unicodedata.normalize("NFKC", text))
    text = re.sub(r"(?:上个|上一个|上一)月|上一期", "上月", text)
    text = re.sub(r"(?:这个|当|这)月|这一期", "本月", text)
    return text


def _anchor(history):
    if not history or history[-1].get("role") != "assistant":
        return "", ""
    answer = history[-1]["content"]
    for key, doc in {**GUIDES, **DETAILS}.items():
        suffix = "\n\n演示资料 · " + doc["title"] + " v1"
        if not answer.endswith(suffix):
            continue
        body = answer[:-len(suffix)]
        # A quoted title alone (e.g. in a staff reply) cannot resume a simulated case.
        if (body == doc["content"] or (key == "bill" and body and body in doc["content"])
                or (key == "installment" and any(body == doc["content"] + explain(n) for n in (3, 6, 12)))
                or (key == "installment" and body.startswith(("仅支持模拟本金", "该期数不支持", "请确认单一期数")))):
            return key, answer
    if answer.endswith("演示资料 · installment_rules"):
        return "installment", answer
    return "", ""


@dataclass(frozen=True)
class Context:
    topic: str = ""
    detail: str = ""
    month: str = ""
    term: str = ""
    blocked: bool = False


def context(history):
    key, answer = _anchor(history)
    topic = DETAIL_TOPIC.get(key, key)
    if topic == "bill":
        question = history[-2]["content"] if len(history) > 1 and history[-2]["role"] == "user" else ""
        old = "本月" not in answer or re.search("书店|买书", question)
        return Context(topic, month="上月" if old else "")
    if topic != "installment":
        return Context(topic, key)
    # A payoff explanation does not change the plan. Never cross a failed
    # retrieval, a refusal, an unrelated turn or an unsupported amount.
    for offset in range(0, min(len(history), 5), 2):
        name, reply = _anchor(history[:len(history)-offset])
        if name == "early":
            continue
        if name != "installment":
            break
        term = re.search(r"(\d+) 期总费用", reply)
        return Context(topic, key, term=term[1] if term else "", blocked="仅支持模拟本金" in reply)
    return Context(topic, key)


# Business anchors and requested facts are separate: either order can occur.
_CARD = re.compile(r"信用卡|账单|卡上|卡片|刷卡|入账|预授权|应还|还款日")
_MONTH = re.compile(r"本月|上月|本期|上期|这期|当期|这张卡")
_LOCATION = re.compile(r"商家|店名|商户|哪家|哪儿|哪里|在哪|地点|什么店|哪间|什么地方")
_BALANCE = re.compile(r"交易|消费|商户|欠|还清|结清|还完|还款日|入账|买书|书店|应还|要还|得还|未还|到期|截止|几号|哪天|多少|总额")
_APPLICATION = re.compile(r"贷款|消费贷|借款|借.{0,4}钱")
_LOAN_FACT = re.compile(
    r"哪一步|哪个环节|什么阶段|受理|批了|通过了|申请|办理|材料|资料|证明|补件|补交|补充|提交|上传|证件|身份证|工资|用途|记录|复核|复审|"
    r"交完|审核|审批|结果|多久|几时|进度|到账|到哪|获批|放款|被拒|没批|未通过|没有通过|没通过|驳回|拒绝|手续|准备|没过")
_COLLECTION = re.compile(
    r"逾期|超期|还款压力|无力偿还|协商分期|(?:晚|迟|拖).{0,8}(?:记录|征信|报送)|还不上|还不起|"
    r"(?:没法|不能|无法).{0,5}按时还|周转不开|还款困难|催收|催债|协商还款|手头紧|没钱还|晚还|拖欠")
_DEBT_FACT = re.compile(r"征信|报送|宽限|利息|罚息|违约金|协商|费用|展期|减免|入账|登记|转账|私人账户|联系时段|负担|催款")
_CARD_FACT = re.compile(r"入账|结账|那条|还欠|还清|截止|还款日|应还|未还|没还|要还|不用还|上月|本月|具体|金额|多少|欠款|还钱|几块|多钱|何时还|几号还|什么时候还|啥时候还|结清|那笔|上一期|再付|再还|哪天要还|最迟|最晚")


def resolve(message, history=None):
    original = text = normalize_plan(normalize(message))
    if re.search(FRAUD, re.sub(r"[\W_]+", "", text)):
        return Turn("fraud", text)
    # Explicit corrections and switches take precedence over earlier business nouns.
    text = re.split(r"(?:先?不(?:说|谈|问|看)|别管)(?:分期|账单|贷款|逾期|这个)了?[,。]?|"
                    r"(?:分期|账单|贷款|逾期)(?:暂时|先)?不(?:办|看|问|谈|说|查)了?[,。]|"
                    r"换个(?:问题|事|话题)[,。]?|现在说的是", text)[-1]
    if _COLLECTION.search(text):
        return Turn("overdue", text)
    if re.search(r"(分期|账单)(和|与|还是|、)贷款|贷款(和|与|还是|、)(分期|账单)", text):
        return Turn(clarify="请确认先看信用卡账单、分期还是贷款。不同业务的费用依据不同。")
    if (_APPLICATION.search(text) and _LOAN_FACT.search(text)) or re.search(r"想办.{0,6}贷", text):
        return Turn("loan", text)
    switched = text != original or re.search(r"换个|另一个|新问题|重新开始|不问了", original)
    state = Context() if switched else context(history)
    prior = state.topic
    if prior == "installment" and re.search("贷款|房贷|车贷|消费贷|还贷", text):
        return Turn(clarify="请确认贷款产品和具体问题。信用卡分期规则不能用于贷款试算。")
    if re.search(r"(?:账单|模拟|演示)分期.{0,12}(?:手续费|费率)|(?:分期|本金).{0,16}(?:期数|档位|几档|每期|办了|办理|办吧|问价|生效|几次|多少次|收多少|能分|总共|总计|最后|首笔|费用多少)|"
                 r"(?:拆|分|摊|可选|支持|能做)(?:成|为)?(?:多少|几)期|"
                 r"(?:分期|拆|分成|摊成).{0,6}(?:几期|多少期)|(?:本金|分期).{0,10}(?:尾差|首期|末期)|"
                 r"分期.{0,14}(试算|计划|提前|结清|\d)|\d+.{0,5}分期|(?:分成?|拆成?|摊成?)\d+期|"
                 r"\d+期.{0,5}(还款|费用|手续费)|\d+(?:元|块).{0,8}\d+期", text):
        if detail_for("installment", text):
            return Turn("installment", text)
        blocked = state.blocked and not re.search(r"(?<![\d.])328(?:\.0{1,2})?(?:元|块|分)", text)
        if prior == "installment" and state.term and not re.search(r"\d+期|几期|多少期|几次|多少次", text):
            return Turn(prior, text + "分" + state.term + "期", inherited=True)
        return Turn("installment", text, unsupported=blocked)
    bill_context = _MONTH.search(text) or prior == "bill" or _CARD.search(text)
    if bill_context and re.search("门店|哪条街|详细地址|城市|哪座城|街道|分店|具体地址", text):
        return Turn(clarify="演示账单未提供具体门店、城市或地址，无法确定交易地点。请通过官方渠道核对明细。")
    if bill_context and _LOCATION.search(text) and not re.search("在哪看|在哪查|哪里看|哪里查|哪儿查", text):
        old = re.search("上月|上期|书店|买书", text)
        current = re.search("本月|本期|这期|当期|预授权", text)
        if not current and (old or state.month):
            return Turn("bill", "上月" + text)
        if current or (prior == "bill" and "入账" in text):
            return Turn(clarify="演示账单未提供本月交易商户，请通过官方渠道核对交易明细。")
        return Turn(clarify="请确认要核对本月还是上月的交易商户。")
    if ((_MONTH.search(text) and (_CARD.search(text) or _BALANCE.search(text))
         and not re.search(r"贷款|分期|车贷|房贷", text))
            or (re.search("信用卡|账单|卡上|还款日|(?:本人|自己|我|名下)的?(?:这张|那张)?卡", text)
                and re.search("哪天|几号|还多少|欠多少|还款日|应还|什么时候还|最晚.*还", text) and not re.search(r"贷款|车贷|房贷|分期", text))
            or re.search(r"(?:卡上|账单|入账).{0,8}(?:两笔|一模一样|同额)|预授权|(?:信用卡|额度|钱).{0,10}(被占住|被占用)", text)):
        return Turn("bill", text)
    if prior and not re.search(r"车贷|房贷|房租|保险", text):
        if prior == "loan" and _LOAN_FACT.search(text):
            return Turn(prior, text, inherited=True)
        if (state.detail in ("reporting", "fees", "progress", "declined")
                and re.search("哪些信息|对什么|查什么|怎么核对|去哪查|自己查|怎么办呢|怎么查|在哪看", text)):
            anchor = {"reporting": "征信", "fees": "罚息", "progress": "进度", "declined": "复核"}
            return Turn(prior, anchor[state.detail] + text, inherited=True)
        if prior == "overdue" and _DEBT_FACT.search(text):
            return Turn(prior, text, inherited=True)
        if prior == "bill" and _CARD_FACT.search(text):
            if state.month and not re.search("本月|本期|这期|当期|预授权", text):
                text = "上月" + text
            return Turn(prior, text, inherited=True)
        if prior == "installment" and re.search(r"\d+期|最后|末期|其中某期|尾差|除不尽|零头|几分钱|首期|每期|每月|总计|一共|合计|多少次|利息|一笔|付多少|还多少|交多少|第一笔|还完|办理|问价|提前|结清|手续费|总共|总额|费用|本金|月供|试算|生效|差额|几期|一期|"
                                                r"\d+(元|块)|改成\d+|不是\d+", text):
            if not detail_for(prior, text):
                if state.blocked and not re.search(r"328(?:\.00)?(?:元|块)", text):
                    return Turn(prior, text, inherited=True, unsupported=True)
                if state.term and not re.search(r"\d+期|几期|多少期|几次|多少次", text):
                    text += "分" + state.term + "期"
            return Turn(prior, text, inherited=True)
    if re.search(r"\d+期|那笔|那这个|多久呢|多少钱呢|最后一笔|手续费呢|需要补什么|还要啥|那怎么办", text):
        return Turn(clarify="请确认要问哪项业务，并补充金额或期数。请勿发送卡号或验证码。")
    return Turn()
