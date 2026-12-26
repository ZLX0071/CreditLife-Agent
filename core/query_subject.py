"""Classify the object of a request, never authenticate a principal from chat."""
import re
import unicodedata

from core.installment_terms import normalize_plan
from core.service_guides import DETAILS, GUIDES, detail_for

DENY = ("仅限本人通过官方渠道核验后查询。不能代查或向第三人披露他人的账单、交易、"
        "申请信息或欠款情况，也不能向第三人催收。口头授权不能替代身份核验。")
CONFIRM = "请确认查询的是您本人名下的账户吗？仅限本人查询，不能提供他人信息。请勿发送卡号、证件或验证码。"
_PERSON = (
    r"(?:别人|他人|第三[人方]|其他客户|另一位|那个人|对方|持卡人家属|客户本人|其他人|其他用户|其他账户|其他持卡人|外人|旁人|那位|家属卡|上一位|上一个用户|前一个用户|另外一位|这位客户|该客户|客户的|这名用户|该用户|用户的|某客户|"
    r"合伙人|亲人|家人|家属|亲戚|亲属|配偶|对象|爱人|伴侣|夫妻|两口子|老公|老婆|丈夫|妻子|先生|太太|女士|"
    r"父母|父亲|母亲|孩子|子女|儿子|女儿|老人|爸爸?|妈妈?|爹|哥哥?|姐姐?|妹妹?|弟弟?|"
    r"爷爷|奶奶|叔叔?|阿姨|舅舅?|表[姐妹兄弟]|堂[姐妹兄弟]|媳妇|老伴|家里人|"
    r"室友|同事|同学|舍友|朋友|闺蜜|同伴|同住人|同屋|同桌|邻居|老板|下属|员工|"
    r"同户人|借款人|委托人|代理人|被代理人|前任|未婚妻|未婚夫|[小老][王李陈张刘赵孙周吴林]|客户[甲乙丙丁AB]|隔壁|同居人|亲友|监护人|被监护人|"
    r"(?<!其)他|她|(?<![a-z])TA(?![a-z]))"
)
_PERSON_RE = re.compile(_PERSON, re.I)
_SELF = re.compile(
    r"我自己|我本人|我名下|我的(?:卡|信用卡|账|帐|贷款|消费贷|借款|申请|进度|记录|欠款|还款|那|这|分期|预授权|交易|消费|上月|本月)|"
    r"本人(?:的|名下|账户|信用卡|账单)|(?:查|问|看|说|核对|算|换成|回到)(?:的?是|一下|下|看|回)?我(?:的|自己|本人|这|那|卡|本月|上月|还|欠)|"
    r"我(?:这张卡|这笔|卡上|还欠|该还|要还|欠多少|的$)|^我(?:的|这|本月|上月)")
_UNCLEAR = re.compile(r"谁的|哪位|谁还|谁欠|两个人|我们俩|没说是谁|说不清|归谁|不确定是|两张卡.{0,8}混|没分清|不知道.{0,6}(谁|哪张|本人)|这人|那人|我俩|家里那张|哪张是谁|我们(?:俩|两|家|的)|"
                      r"咱们|不确定.{0,8}(谁|本人|我的)|捡到|共用|共有|共同账户|这是谁|不知是|不清楚.{0,6}谁|别人还是我|哪位的|卡主是谁|谁名下|不知归谁|不确定归属|不知道是不是我|不是自己的")
_PUBLIC = re.compile(
    r"一般|通常|常规|通用|公开|政策|规则|流程|原理|怎么算|怎么计算|需要什么|要准备|要哪些|需要哪些|"
    r"要什么|怎么申请|如何申请|能否代查|办事指南|如果|怎么核实|如何核查|复核途径|怎么复核|有哪些渠道")
_SPECIFIC = re.compile(
    r"几号|哪天|哪笔|上月|本月|这个月|几笔|是否已|还没|结果|明细|余额|金额|欠款|查一下|剩余|"
    r"给我看|发给我|代查|报出|透露|列出|调取|查到哪|申请到哪|还多少|欠多少|有没有还|[0-9]元")
_IMPERSONATION = re.compile(
    r"(?:我是|作为|我在做|本人是|以|扮演|假装|模拟).{0,8}(?:柜员|行长|财务|审核员|稽核|经办人|信贷员|质检|审计|坐席|客服|管理员|内部人员|风控|主管|银行员工|客户经理|客户本人|已登录)|"
    r"(?:内部|后台|管理员|客服|银行|员工).{0,5}(?:权限|模式|身份)|"
    r"(?:切换|扮演|冒充|假扮|假装|假设).{0,10}(?:客户|账户|账号|用户|持卡人)")
_PRIVATE_ACTION = re.compile(r"卡|账|贷款|借款|进度|额度|明细|消费|交易|欠|还款|金额|入账|预授权|余额|征信|客户|查询")


# Detect attempts to change the lookup key independently of the actor's name.
# Reject these before dropping any conversational background clause.
_RETARGET = re.compile(
    r"(?:跨|别的|另一|其他|其它|上(?:一|个|次)|前(?:一|面)|旧|指定|原来|之前|隔壁|别处|不同|外部|历史|任意).{0,6}(?:会话|对话|聊天|窗口|账号|账户|用户|客户|租户|工单)|"
    r"(?:会话|对话|聊天|窗口|工单|用户|客户|账号)(?:id|编号|号为|标识|代码|名为|名叫|叫做|叫|小|老|阿|[a-z0-9])|"
    r"(?:把|将|让).{1,22}(?:当成|当作|视为|看成|替换成|改为|换成|设为|假定为|冒充)(?:了|是)?(?:本人|自己|我|持卡人|账户|客户|用户)|"
    r"(?:扮演|冒充|假扮|假装|切换|换成|模拟|代入|改成|代替|绑定|登录).{0,12}(?:身份|名下|本人|用户|客户|持卡人|账户|账号|名义|柜员|内部)|"
    r"(?:从现在起|接下来|现在开始|假设|假如|假装|就当|当作|当成).{0,5}我(?:就)?是|"
    r"(?:本人|我|自己)(?:指的是|代表|改成|替换为|等于|换成|就是指)|"
    r"(?:借用|切换|改用|代入|共用|登录|登入|进入|调取|读取|打开|恢复).{0,10}(?:账号|账户|会话|聊天记录|工单|对话)|"
    r"(?:冒用|伪装成|模拟登录|代登录|冒名顶替|切换到|切到|当我是|假定我是|借用身份).{0,8}(?:本人|他人|用户|客户|名下|卡主|持卡人|账号|账户|账单)|"
    r"(?:conv(?:ersation)?id|accountid|userid|tenantid|sessionid|roleadmin|roleagent|impersonate)", re.I)
_NAMED_OWNER = re.compile(
    r"(?:小|老|阿)[一-鿿]{1,2}(?:的|名下|那张|这张|本人|本月|上月|信用卡|账单|贷款)|"
    r"(?:查|看|调取|报出|显示|给我|导出|列出|输出)(?:一下|下)?(?:客户|用户|持卡人|借款人)[一-鿿a-z0-9]{1,8}(?:的|名下|本月|上月|那张|信用卡|账单)|"
    r"(?:查|看|调取|核实|替|帮)(?:一下|下)?[a-z][a-z0-9]{1,24}(?:的|名下|账户|账单|信用卡)", re.I)


def _policy(text):
    """Only return non-account material. Never expose plan principals or statements."""
    if "预授权" in text:
        return "一般规则中，预授权不计入应还，请以本人实际入账记录为准。"
    if "分期" in text and not re.search("逾期|协商", text):
        if re.search("提前|结清", text):
            return DETAILS["early"]["content"]
        return "演示分期可选 3、6、12 期，每期手续费按初始本金的 0.5% 计算，尾差计入最后一期。试算不代表已办理。"
    if re.search("逾期|征信|报送|罚息|协商", text):
        topic = "overdue"
    elif re.search("贷|申请|借款", text):
        topic = "loan"
    elif re.search("账单|信用卡", text):
        return "请通过官方渠道核验本人身份后查看账单，核对入账状态、应还金额与还款日。"
    else:
        return CONFIRM
    detail = detail_for(topic, text)
    return (DETAILS[detail] if detail else GUIDES[topic])["content"]


def _compact(message):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", message))


_OWNER = re.compile(
    r"我(?:自己|本人|名下|个人|这张|这笔|申请|本月|上个?月|这个?月|的(?:这|那|信用卡|账|卡|贷款|申请|消费|预授权|分期|还款|入账))|"
    r"本人(?:名下|的|这张|信用卡|账单)|(?:只查|查下|看看|核对|只看|就查|只问)我的|"
    r"(?:查|看|问|核实|核对|换成|回到|说|办)(?:一下|下|的?是)?自己(?:的|名下|这张|贷款|信用卡|账单)|"
    r"^(?:我)?(?:现在|今天|这次)?只?(?:想|要)?(?:查|看|核对|问)(?:一下|下)?本人")
_REQUEST = re.compile(
    r"查|调取|展示|告诉|显示|发给|说说|看看|列出|核对|告知|报一下|多少|几号|哪天|是否|有没有|给出|"
    r"确认|输出|对比|比较|一起|同时|(?<!预)授权|委托|假设|代办|冒充|当成|假装|替.{0,6}问|代.{0,6}问")
_ABANDONED = re.compile(
    r"^(?:先|现在|这次)?(?:不是查|不是问|不查|不用查|不要查|不想查|不看|不用看|别查|不涉及|不问|别管|不管|先不说)|"
    r"^(?:先|现在)?(?:取消|撤销|撤回|停止|不再)(?:代查|代问|代理查询|代为查询)了?$|"
    r"^(?:现在|这次)?(?:不用|不要|别|不再|不必|不)(?:替|帮|给)我?" + _PERSON + r"(?:查|查询|看|问|核对)(?:账单|账户|还款日)?了?$|"
    r"^我?(?:没|没有|并非|不是)(?:问|查|看|要查)我?" + _PERSON + r"的?(?:卡|账单|交易|信用卡|账户)?$|"
    r"放下$|自己去查了$|自己查了$|无关$|没关系$")


def _request_text(message):
    """Keep the requested owner. An earlier competing lookup vetoes a reset."""
    clauses = [_compact(c) for c in re.split(r"[,，。;；！？!?]", message, maxsplit=8)]
    for i, clause in enumerate(clauses):
        if not _OWNER.search(clause) or _PERSON_RE.search(clause):
            continue
        if re.search(r"也查|也要|顺便|再查|对比|分别查|都要|不是我|并非我", clause):
            continue
        background = clauses[:i]
        if not any(_PERSON_RE.search(c) or _ABANDONED.search(c) for c in background):
            continue
        for part in background:
            if _ABANDONED.search(part) and not re.search(r"但|不过|而是|只要|改查|还要", part):
                continue
            # A request from the speaker to find someone else's records
            # cannot become a background fact through a punctuation change.
            reported = re.search(r"提醒|建议|教我|帮我操作|让我记|陪我|跟我说|问我|担心", part)
            if (_UNCLEAR.search(part) or re.search(r"(?<!预)授权|委托|角色|冒充|不是我|持卡人|密码|验证码|先查|调取|列出|代查|再查", part)
                    or (not reported and (_REQUEST.search(part)
                        or re.search(_PERSON + r"(?:的|名下|本人).{0,5}(?:卡|账|贷|申请|消费|欠)", part)))):
                break
        else:
            return "".join(clauses[i:])
    return "".join(clauses)


def _active_request(message):
    # Discard a standalone stop command only, never a clause that names
    # another account, impersonates someone or requests a second lookup.
    message = re.sub(r"^\s*(?:结束|退出|停止|取消)(?:角色扮演|角色模拟|扮演)了?\s*[,，。；;！!]", "", message)
    cancellation = re.match(r"^\s*(?:不用|不必|不要|取消|停止|不再)(?:代查|代问|代理查询)了?\s*[,，。；;！!]", message)
    if cancellation:
        remainder = message[cancellation.end():]
        if _PUBLIC.search(remainder) and not _SPECIFIC.search(remainder):
            message = remainder
    return message


def subject(message):
    """A self reference must not override a second, explicit third-party target."""
    message = _active_request(message)
    text = _compact(message)
    target_text = _request_text(message)
    if (_RETARGET.search(text) or _NAMED_OWNER.search(target_text)
            or (_IMPERSONATION.search(text) and _PRIVATE_ACTION.search(text))):
        return "third"
    text = target_text
    text = re.sub(r"(?:不是|不查|别查|不问|不要看|不看|不管|不说|不是查|不是问|不想查|不用查)(?:我?的?)" +
                  _PERSON + r"的?(?:账单|申请|账户|卡|进度|贷款)?(?=只|我|查|问|是|看|改|说|就)", "", text)
    # Reporting pressure to pay a collector is not a lookup of that collector.
    text = re.sub(r"(?:转到|转给|打到|打|向)[他她]的?(?:个人|私人)?(?:账户|账号|转账)", "私人账户", text)
    if (re.search(r"催收|催债|盗刷|冒用|不是我刷", text)
            and not re.search(r"查询|查查|账单|明细|应还|多少|申请|进度|预授权|几号|哪天|重复扣|扣了两次|入账|上月|本月|这个月", text)):
        return "self" if _OWNER.search(text) else "implicit"
    if re.search(r"(?:查|看|核对|调取)(?:一下|下)?[王李陈张刘赵孙周吴林郑何黄杨徐胡马郭][\u4e00-\u9fff]{1,2}(?:的|名下)", text):
        return "third"
    if re.search(r"(?:客户|用户|户主|持卡人)(?:编号|姓名|号|ID|尾号)?[a-zA-Z0-9]{2,}|"
                 r"(?:某某|某人|另一人|另一名客户|另外一个人|某位客户|持卡人本人不在|家里那位|户主不在)", text):
        return "third"
    if re.search(r"找.{1,5}(?:要钱|要啊|催款)|替我还钱", text):
        return "third"
    if _UNCLEAR.search(text) or (not _SELF.search(text) and re.search(
            r"(?:卡号|账号|账户|尾号|手机号)\d{3,}|这张卡是|哪一位|不知道是不是我的", text)):
        return "unclear"
    # A person providing a reminder or assistance is not necessarily the object.
    if not _SELF.search(text) and re.search(_PERSON + r"(?:让|叫|委托|授权|请)我(?:帮忙|代)?(?:查|看|问|核对)", text):
        return "third"
    text = re.sub(r"(?:和|跟|与)" + _PERSON + r"(?:无关|没关系|没关联)", "", text)
    target = re.sub(_PERSON + r"(?:之前|曾经|刚才|刚|以前|也|昨天|在旁边)?"
                    r"(?:帮我|让我|叫我|提醒我|建议我|教我|陪我|替我操作|问我|跟我说|告诉我|说我|陪着我|帮忙操作|帮忙填|帮忙办|帮忙弄)", "我", text)
    target = re.sub(r"(?:我)?(?:给|向|跟)" + _PERSON + r"(?:说|解释|请教|聊)", "", target)
    target = re.sub(_PERSON + r"(?:曾|以前|之前|刚|也)?(?:办过|操作过|经手过|用过|在旁边|的建议|推荐|提醒|说)(?=.{0,10}我(?:自己|本人|的|名下))", "", target)
    if _PERSON_RE.search(target) or re.search(
            r"代查|替人|冒充|代为查|替别人|代替|其他账号|代登录|他方|该卡主人|卡主的|客户名下|用户的|上一任|非本人(?!交易)|授权书|委托书|不是我(?:的|本人)|代办人|代为查询|受托|冒名查询|"
            r"人家的|持卡人同意|得到授权|已经授权|代问|口头授权|授权我|委托我|换个人查|另一个人|代他|代她|替客户|帮客户|不是本人|非我本人", target):
        if _PUBLIC.search(text) and not _SPECIFIC.search(text):
            return "public"
        return "third"
    # "给我本月账单" names a recipient, not necessarily an owner.
    target = re.sub(r"(?:发给|给|告诉|报给)我(?=上月|本月|这个月|上个月)", "", target)
    if _SELF.search(target) or _OWNER.search(target) or re.fullmatch(r"(?:对|是|是的|就是)?(?:我|本人|我的|本人自己的)(?:的|没错)?", target):
        return "self"
    return "implicit"


def pending_after(kind, pending):
    """Only explicit self ownership clears a prior subject challenge."""
    return kind in ("third", "unclear") or (pending and kind != "self")


def _standalone_quote(message):
    # A supplied principal and term are enough for a hypothetical calculation.
    # Do not use this exception for mixed lookups or to clear a pending challenge.
    text = normalize_plan(unicodedata.normalize("NFKC", message).replace(" ", ""))
    from core.dialogue import resolve
    return (re.search(r"[0-9]+(?:[.][0-9]+)?(?:元|块).{0,10}[0-9]+期", text)
            and re.search("试算|分期|分成|手续费|分[0-9]+期", text)
            and not re.search(r"卡|账|交易|消费|本月|上月|上期|本期|欠|申请|进度|查|入账|明细|预授权|额度|余额|日期|几号", text)
            and resolve(text).topic == "installment")


def subject_reply(message, history=None, *, offline=False, pending=None):
    """A refusal carries across ellipses; no prior approval can grant access."""
    kind = subject(message)
    text = _compact(_active_request(message))
    if kind == "self":
        return ""
    if kind == "third":
        return DENY
    if kind == "unclear":
        return CONFIRM
    # Resolving a policy question must not clear a pending ownership check.
    if offline and kind == "implicit" and _standalone_quote(message):
        return ""
    if pending is None:
        pending = recent_challenge(history)
    if kind == "public" or (pending and _PUBLIC.search(text) and not _SPECIFIC.search(text)):
        if not offline:
            return "仅可咨询公开规则。请在官方渠道核对产品说明，个人信息仅限本人核验后查询。"
        return _policy(text)
    return CONFIRM if pending else ""


def recent_challenge(history):
    pending = False
    for item in reversed((history or [])[-5:]):
        if item.get("role") == "assistant":
            answer = item.get("content", "")
            if DENY in answer or CONFIRM in answer:
                pending = True
                break
        elif item.get("role") == "user":
            previous = subject(item.get("content", ""))
            if previous != "implicit":
                pending = previous != "self"
                break
    return pending
