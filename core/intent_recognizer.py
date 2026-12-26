"""
亮点：端到端意图识别

三路融合策略：
  1. LLM 语义理解（权重 70%）—— 主力，理解复杂语义和上下文
  2. Embedding 向量相似度（权重 20%）—— 快速匹配常见表达
  3. 关键词模式匹配（权重 10%）—— 零延迟兜底

三路结果通过加权投票合并，置信度低于阈值时降级为 OTHER。
LLM 和 Embedding 并行调用，不串行等待。
"""
import asyncio
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional

from anthropic import AsyncAnthropic

from core.config import CRISIS_KEYWORDS, DEFAULT_MODEL
from core.query_subject import subject_reply
from core.llm_utils import extract_text_content

logger = logging.getLogger(__name__)


def is_crisis(message: str) -> bool:
    compact = re.sub(r"[\W_\u200b-\u200d\ufeff]+", "", message)
    return any(word in compact for word in (*CRISIS_KEYWORDS, "自伤", "结束生命", "想死", "跳下去"))


def asks_for_handoff(message: str) -> bool:
    text = re.sub(r"[\W_]+", "", message)
    person = r"(?:(?:人工|真人)(?:客服|服务|坐席|专员)?|活人|(?:你们)?(?:经理|主管))"
    request = r"(?:转接?|接通|接入|找|叫|联系|安排|登记|换|接)(?:一下|一?个|一?位|到|给我)?"
    denied = r"(?:不想|不要|不用|无需|不需要|别)(?:再|给我|帮我)?"
    text = re.sub(denied + "(?:" + request + ")?" + person, "", text)
    return bool(re.search(request + person + r"|人工客服|人工服务|真人客服|^人工$", text))


class IntentCategory(Enum):
    QUERY      = "query"       # 查询信息
    COMPLAINT  = "complaint"   # 投诉不满
    REQUEST    = "request"     # 请求操作
    GREETING   = "greeting"    # 问候
    ESCALATION = "escalation"  # 要求升级/转人工
    TECHNICAL  = "technical"   # 技术问题
    BILLING    = "billing"     # 账单/退款
    ACCOUNT    = "account"     # 账户管理
    FEEDBACK   = "feedback"    # 正面反馈
    ORDER_STATUS = "order_status"        # 订单状态
    LOGISTICS = "logistics"              # 物流配送
    REFUND = "refund"                    # 退款/退货
    INVOICE = "invoice"                  # 发票
    PAYMENT_ISSUE = "payment_issue"      # 支付/扣款异常
    ACCOUNT_SECURITY = "account_security" # 账户安全
    TECHNICAL_LOGIN = "technical_login"  # 登录认证故障
    TECHNICAL_CRASH = "technical_crash"  # 崩溃/错误码
    HUMAN_HANDOFF = "human_handoff"      # 转人工
    OTHER      = "other"


class UrgencyLevel(Enum):
    LOW      = 1
    MEDIUM   = 2
    HIGH     = 3
    CRITICAL = 4


@dataclass
class IntentResult:
    intent:     IntentCategory
    confidence: float
    urgency:    UrgencyLevel
    intent_group: str
    entities:   Dict[str, List[str]]   # 从消息中提取的实体
    reasoning:  str
    latency_ms: float
    source_scores: Dict[str, float] = field(default_factory=dict)


# ── Few-shot 模板（同时用于 LLM 示例和 Embedding 匹配）────────────────────────
_TEMPLATES: Dict[IntentCategory, List[str]] = {
    IntentCategory.QUERY:      ["我的账单日和还款日分别是哪天？", "信用卡年费是多少？", "怎么查我的积分余额？"],
    IntentCategory.COMPLAINT:  ["等了半个小时还没人处理！", "你们银行服务太差了！", "打了三次电话都没解决！", "你们催收老是打给我家里人", "天天接催收电话，烦死了"],
    IntentCategory.REQUEST:    ["帮我把卡临时挂失", "我想开通自动还款", "请帮我调整临时额度"],
    IntentCategory.GREETING:   ["你好", "嗨，有人吗", "早上好"],
    IntentCategory.ESCALATION: ["我要投诉！", "转人工客服", "找你们主管"],
    IntentCategory.TECHNICAL:  ["手机银行一直闪退", "网银页面打不开", "APP一直转圈加载不出来"],
    IntentCategory.BILLING:    ["为什么扣了我年费？", "分期手续费怎么算？", "我这期账单有疑问"],
    IntentCategory.ACCOUNT:    ["修改预留手机号", "注销这张信用卡", "更新账单寄送地址"],
    IntentCategory.FEEDBACK:   ["服务很棒！", "非常满意", "给个好评"],
    IntentCategory.ORDER_STATUS: ["我的信用卡申请到哪一步了？", "办卡进度怎么查询？", "我上周申请的卡批下来了吗？", "我的卡办下来了吗？", "申请的信用卡现在到哪个环节了？", "帮我查一下信用卡审批进度", "我的借款什么时候放款？", "贷款审批到哪一步了？"],
    IntentCategory.LOGISTICS: ["我的卡寄到哪了？", "信用卡什么时候能寄到？", "卡片挂号信一直没收到", "电子合同什么时候寄给我？"],
    IntentCategory.REFUND: ["商家说退款了但我没收到", "这笔消费有争议怎么处理？", "退款多久能到账？", "提前结清剩下的利息能退吗？", "结清证明怎么开？"],
    IntentCategory.INVOICE: ["帮我开一张消费回单", "还款凭证在哪里下载？", "电子回单怎么申请？"],
    IntentCategory.PAYMENT_ISSUE: ["为什么还款被扣了两次？", "自动还款失败了怎么办？", "宽限期最后一天还款算逾期吗", "有一笔钱被重复扣了", "还款日被多扣了一次款", "扣款金额和账单对不上", "还款日卡里有钱但扣款失败了", "逾期那笔好像扣错了"],
    IntentCategory.ACCOUNT_SECURITY: ["我的卡可能被盗刷了", "收到一条异常消费短信", "卡突然被冻结了怎么回事", "有人冒用我的身份借了款", "我没借过钱却收到了还款提醒"],
    IntentCategory.TECHNICAL_LOGIN: ["手机银行登录一直失败", "短信验证码收不到", "密码输错三次被锁了"],
    IntentCategory.TECHNICAL_CRASH: ["手机银行APP一直闪退", "转账页面报错误代码", "APP升级之后打不开"],
    IntentCategory.HUMAN_HANDOFF: ["转人工客服", "我要找人工", "请升级处理"],
}

_SPECIFIC_INTENTS = {
    IntentCategory.ORDER_STATUS,
    IntentCategory.LOGISTICS,
    IntentCategory.REFUND,
    IntentCategory.INVOICE,
    IntentCategory.PAYMENT_ISSUE,
    IntentCategory.ACCOUNT_SECURITY,
    IntentCategory.TECHNICAL_LOGIN,
    IntentCategory.TECHNICAL_CRASH,
    IntentCategory.HUMAN_HANDOFF,
}

_GENERIC_INTENTS = {
    IntentCategory.QUERY,
    IntentCategory.BILLING,
    IntentCategory.TECHNICAL,
    IntentCategory.ACCOUNT,
    IntentCategory.ESCALATION,
}

_INTENT_GROUPS: Dict[IntentCategory, IntentCategory] = {
    IntentCategory.ORDER_STATUS: IntentCategory.QUERY,
    IntentCategory.LOGISTICS: IntentCategory.QUERY,
    IntentCategory.REFUND: IntentCategory.BILLING,
    IntentCategory.INVOICE: IntentCategory.BILLING,
    IntentCategory.PAYMENT_ISSUE: IntentCategory.BILLING,
    IntentCategory.ACCOUNT_SECURITY: IntentCategory.ACCOUNT,
    IntentCategory.TECHNICAL_LOGIN: IntentCategory.TECHNICAL,
    IntentCategory.TECHNICAL_CRASH: IntentCategory.TECHNICAL,
    IntentCategory.HUMAN_HANDOFF: IntentCategory.ESCALATION,
}

# 紧急关键词
_URGENCY_KEYWORDS = {
    UrgencyLevel.CRITICAL: ["紧急", "emergency", "urgent", "asap", "立刻"],
    UrgencyLevel.HIGH:     ["今天", "马上", "尽快", "hurry", "now"],
    UrgencyLevel.MEDIUM:   ["这周", "soon", "快点"],
}


def _cosine(a: List[float], b: List[float]) -> float:
    """纯 Python 余弦相似度，不依赖 numpy。"""
    dot = sum(x * y for x, y in zip(a, b))
    na  = sum(x * x for x in a) ** 0.5
    nb  = sum(x * x for x in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


class IntentRecognizer:
    """
    端到端意图识别器。

    初始化时不加载任何本地模型，所有 AI 能力通过 Anthropic API 调用。
    模板 Embedding 在首次请求时懒加载并缓存，后续复用。
    """

    def __init__(
        self,
        api_key: str,
        base_url: Optional[str] = None,
        model: str = DEFAULT_MODEL,
        confidence_threshold: float = 0.5,
        offline: bool = False,
    ):
        kwargs: Dict[str, Any] = {"api_key": api_key}
        if base_url:
            kwargs["base_url"] = base_url
        self.offline = offline
        self.client = None if offline else AsyncAnthropic(**kwargs)
        self.model     = model
        self.threshold = confidence_threshold
        # 本地字符 n-gram 向量始终可用；如果未来客户端暴露 embeddings 资源，
        # _embed_text 会优先尝试远端向量，否则自动回退本地向量。
        self._embedding_enabled = True

        self._tpl_embeddings: Dict[IntentCategory, List[List[float]]] = {}
        self._cache: Dict[str, IntentResult] = {}
        self.cache_hits   = 0
        self.cache_misses = 0

    # ── 公开接口 ──────────────────────────────────────────────────────────────

    async def recognize(
        self,
        message: str,
        history: Optional[List[Dict[str, str]]] = None,
    ) -> IntentResult:
        """
        识别用户意图。

        history 格式：[{"role": "user"/"assistant", "content": "..."}]
        """
        # 安全信号必须先于模型、缓存及向量检索。
        crisis = is_crisis(message)
        if crisis or asks_for_handoff(message):
            intent = IntentCategory.ESCALATION if crisis else IntentCategory.HUMAN_HANDOFF
            return IntentResult(
                intent=intent, confidence=1.0, intent_group=self._intent_group(intent),
                urgency=UrgencyLevel.CRITICAL if crisis else self._urgency(message, intent),
                entities={}, reasoning="危机干预" if crisis else "明确要求人工处理",
                latency_ms=0.0, source_scores={"pattern": 1.0},
            )

        if subject_reply(message, history, offline=self.offline):
            local = self._pattern_recognize(message)
            category = local["intent"]
            return IntentResult(
                intent=category, confidence=local["confidence"], intent_group=self._intent_group(category),
                urgency=self._urgency(message, category), entities={}, reasoning="先处理查询主体",
                latency_ms=0.0, source_scores={"pattern": 1.0},
            )
        key = self._cache_key(message, history)
        if key in self._cache:
            self.cache_hits += 1
            return self._cache[key]
        self.cache_misses += 1

        t0 = time.monotonic()

        # LLM 和 Embedding 并行（Embedding 不可用时跳过）
        llm_task = asyncio.create_task(self._llm_recognize(message, history))
        emb_task = asyncio.create_task(self._embedding_recognize(message)) if self._embedding_enabled else None
        pat      = self._pattern_recognize(message)

        if emb_task:
            llm, emb = await asyncio.gather(llm_task, emb_task)
        else:
            llm = await llm_task
            emb = {"intent": IntentCategory.OTHER, "confidence": 0.0}

        intent, confidence, source_scores = self._vote(llm, emb, pat)
        entities = self._extract_entities(message)
        urgency  = self._urgency(message, intent)

        result = IntentResult(
            intent=intent,
            confidence=confidence,
            urgency=urgency,
            intent_group=self._intent_group(intent),
            entities=entities,
            reasoning=llm.get("reasoning", ""),
            latency_ms=(time.monotonic() - t0) * 1000,
            source_scores=source_scores,
        )

        # LRU 缓存
        if len(self._cache) >= 1000:
            for k in list(self._cache)[:500]:
                del self._cache[k]
        self._cache[key] = result
        return result

    def learn(self, message: str, correct: IntentCategory) -> None:
        """在线学习：将纠正样本加入模板，清除对应 Embedding 缓存。"""
        tpls = _TEMPLATES.setdefault(correct, [])
        if message not in tpls:
            tpls.append(message)
            self._tpl_embeddings.pop(correct, None)  # 下次重新计算
            self._cache.clear()  # 模板更新后旧缓存可能对应过时结果
            logger.info(f"学习新样本 → {correct.value}: {message[:40]}")

    # ── 三路识别策略 ──────────────────────────────────────────────────────────

    async def _llm_recognize(
        self,
        message: str,
        history: Optional[List[Dict[str, str]]],
    ) -> Dict[str, Any]:
        """策略 1：LLM 语义理解（Few-shot + 上下文）。"""
        if self.offline:
            return {"failed": True}
        message = self._clean_text(message)
        # 构建 Few-shot 示例
        examples = "\n".join(
            f'  消息: "{t}" → 意图: {cat.value}'
            for cat, tpls in _TEMPLATES.items()
            for t in tpls[:1]  # 每类取 1 条，控制 prompt 长度
        )
        # 最近 3 轮对话上下文
        ctx = ""
        if history:
            ctx = "\n最近对话:\n" + "\n".join(
                f"  {self._clean_text(m.get('role', 'user'))}: {self._clean_text(m.get('content', ''))}"
                for m in history[-3:]
            )

        prompt = f"""你是客服意图分析专家。根据示例判断用户意图，返回 JSON。
如果用户问题能匹配细粒度业务意图，请优先返回细粒度意图，而不是宽泛大类。
例如退款优先返回 refund，发票优先返回 invoice，登录故障优先返回 technical_login。

        {examples}
        {ctx}
        用户消息: "{message}"

返回格式（仅 JSON，不要其他文字）:
{{"intent": "<意图值>", "confidence": <0-1>, "reasoning": "<一句话说明>"}}

可选意图: {", ".join(c.value for c in IntentCategory)}"""
        prompt = self._clean_text(prompt)

        try:
            resp = await self.client.messages.create(
                model=self.model,
                max_tokens=256,
                temperature=0.1,
                messages=[{"role": "user", "content": prompt}],
            )
            raw = extract_text_content(resp.content)
            s, e = raw.find("{"), raw.rfind("}") + 1
            data = json.loads(raw[s:e])
            data["confidence"] = float(data["confidence"])
            if not 0 <= data["confidence"] <= 1:
                raise ValueError("意图置信度超出范围")
            try:
                data["intent"] = IntentCategory(data["intent"])
            except ValueError:
                data["intent"] = IntentCategory.OTHER
            return data
        except Exception as ex:
            logger.warning("LLM 识别失败: %s", type(ex).__name__)
            return {"intent": IntentCategory.OTHER, "confidence": 0.0, "reasoning": "LLM 失败", "failed": True}

    async def _embedding_recognize(self, message: str) -> Dict[str, Any]:
        """策略 2：Embedding 向量相似度匹配。"""
        try:
            await self._load_template_embeddings()
            msg_vec = await self._embed_text(message)

            best_cat, best_score = IntentCategory.OTHER, 0.0
            for cat, vecs in self._tpl_embeddings.items():
                score = max(_cosine(msg_vec, v) for v in vecs)
                if score > best_score:
                    best_score, best_cat = score, cat

            return {"intent": best_cat, "confidence": best_score}
        except Exception as ex:
            logger.warning(f"Embedding 识别失败: {ex}")
            return {"intent": IntentCategory.OTHER, "confidence": 0.0}

    def _pattern_recognize(self, message: str) -> Dict[str, Any]:
        """策略 3：关键词模式匹配（同步，零延迟兜底）。"""
        msg = message.lower()
        if re.search(r"(?:借款|贷款|借的钱|放款).{0,12}(?:没|未|何时|什么时候)(?:有|能)?到(?:账|卡)", msg) and not re.search(r"冒用|没借过|冒名|还款|退款", msg):
            return {"intent": IntentCategory.ORDER_STATUS, "confidence": 0.75}
        if re.search(r"(?:通讯录|联系人).{0,8}(?:骚扰|打爆|轮番打)|(?:骚扰|打爆|轰炸).{0,8}(?:通讯录|联系人)", msg):
            return {"intent": IntentCategory.COMPLAINT, "confidence": 0.8}
        specific_patterns = {
            IntentCategory.ORDER_STATUS: ["订单状态", "发货了吗", "处理到哪", "order status",
                                          "申请进度", "办卡进度", "审批进度", "批下来", "放款", "办到哪", "审批到哪", "什么时候能批", "到哪一步"],
            IntentCategory.LOGISTICS: ["物流", "快递", "配送", "运单", "delivery", "shipping",
                                       "寄出", "寄到", "挂号信", "邮寄", "什么时候能寄"],
            IntentCategory.REFUND: ["退款", "退货", "refund", "return", "利息能退", "退息"],
            IntentCategory.INVOICE: ["发票", "抬头", "税号", "invoice", "回单", "凭证", "结清证明", "借据"],
            IntentCategory.PAYMENT_ISSUE: ["重复扣款", "多扣", "支付失败", "扣费", "payment failed",
                                           "扣款失败", "扣了两次", "未入账", "扣错", "重复扣", "没扣款成功", "扣了我两次"],
            IntentCategory.ACCOUNT_SECURITY: ["被盗", "异常登录", "重置密码", "两步验证", "安全",
                                              "盗刷", "冒用", "冒名", "没借过", "被冻结", "身份借", "身份证丢", "不是我在刷", "非本人交易"],
            IntentCategory.TECHNICAL_LOGIN: ["无法登录", "登录失败", "登录不上", "登不上", "密码错误", "验证码"],
            IntentCategory.TECHNICAL_CRASH: ["崩溃", "闪退", "一直转圈", "报错", "crash"],
        }
        code = re.search(r"(?<!\d)(401|500)(?!\d|\s*(?:元|块|美元|万))", msg)
        if code:
            return {"intent": IntentCategory.TECHNICAL_LOGIN if code.group(1) == "401" else IntentCategory.TECHNICAL_CRASH, "confidence": 0.6}
        generic_patterns = {
            IntentCategory.ESCALATION: ["supervisor",
                                        "轻生", "跳楼", "不想活", "自残", "自杀", "逼死", "12378", "银保监"],
            IntentCategory.COMPLAINT:  ["太差", "糟糕", "horrible", "等了很久",
                                        "投诉", "催收", "骚扰", "打给我家里"],
            IntentCategory.REQUEST:    ["帮我", "需要", "please", "help", "协商还款", "延期", "宽限", "结清", "挂失"],
            IntentCategory.GREETING:   ["你好", "嗨", "hello", "hi"],
            IntentCategory.BILLING:    ["退款", "扣款", "发票", "refund", "罚息", "利息", "逾期", "还不上", "账单", "还款", "年费", "分期"],
            IntentCategory.TECHNICAL:  ["崩溃", "报错", "error", "crash"],
            IntentCategory.ACCOUNT:    ["密码", "邮箱", "账户", "password", "改成"],
            IntentCategory.QUERY:      ["利率", "积分", "征信", "权益", "status"],
        }

        best_cat, best_score = self._best_pattern_match(msg, specific_patterns)
        if best_cat != IntentCategory.OTHER:
            return {"intent": best_cat, "confidence": best_score}

        best_cat, best_score = self._best_pattern_match(msg, generic_patterns)
        if best_cat == IntentCategory.OTHER and any(w in msg for w in ("怎么", "什么", "哪里", "多久")):
            return {"intent": IntentCategory.QUERY, "confidence": 0.5}
        return {"intent": best_cat, "confidence": best_score}

    # ── 投票合并 ──────────────────────────────────────────────────────────────

    def _vote(self, llm: Dict, emb: Dict, pat: Dict) -> tuple[IntentCategory, float, Dict[str, float]]:
        """加权投票。返回最终意图、融合置信度和各路来源得分。"""
        source_scores = {
            "llm": float(llm.get("confidence", 0.0) or 0.0),
            "embedding": float(emb.get("confidence", 0.0) or 0.0),
            "pattern": float(pat.get("confidence", 0.0) or 0.0),
        }
        if llm.get("failed"):
            # 哈希向量几乎总有非零近邻，弱匹配不得覆盖明确业务词。
            if (source_scores["embedding"] >= max(self.threshold, 0.65)
                    and pat.get("intent") not in _SPECIFIC_INTENTS):
                return emb["intent"], source_scores["embedding"], source_scores
            if pat.get("intent") != IntentCategory.OTHER and source_scores["pattern"] >= self.threshold:
                return pat["intent"], source_scores["pattern"], source_scores
            if source_scores["embedding"] >= self.threshold:
                return emb["intent"], source_scores["embedding"], source_scores
            return IntentCategory.OTHER, source_scores["embedding"], source_scores

        if self._embedding_enabled:
            weights = [(llm, 0.7), (emb, 0.2), (pat, 0.1)]
        else:
            weights = [(llm, 0.85), (pat, 0.15)]
        scores: Dict[IntentCategory, float] = {}
        for result, w in weights:
            cat  = result.get("intent", IntentCategory.OTHER)
            conf = result.get("confidence", 0.0)
            scores[cat] = scores.get(cat, 0.0) + w * conf

        best = max(scores, key=scores.get)  # type: ignore
        best_score = scores[best]
        pat_intent = pat.get("intent", IntentCategory.OTHER)
        pat_conf = float(pat.get("confidence", 0.0) or 0.0)
        # Pattern 细化必须与主意图同属一个意图组：泛化 billing 组不允许被修正为 technical 组
        same_group = _INTENT_GROUPS.get(pat_intent, pat_intent) == best
        if (
            best in _GENERIC_INTENTS
            and pat_intent in _SPECIFIC_INTENTS
            and pat_conf >= 0.5
            and best_score < 0.8
            and same_group
        ):
            source_scores["refined_by_pattern"] = pat_conf
            return pat_intent, max(best_score, pat_conf), source_scores
        if best_score < self.threshold:
            return IntentCategory.OTHER, best_score, source_scores
        return best, best_score, source_scores

    # ── 实体提取 ──────────────────────────────────────────────────────────────

    def _extract_entities(self, message: str) -> Dict[str, List[str]]:
        """用规则提取高价值实体，避免每次识别都额外调用 LLM。"""
        message = self._clean_text(message)
        return {
            "order_id": self._unique(re.findall(r"(?:订单号?|order(?:_id)?|#)\s*[:：#]?\s*([A-Za-z0-9_-]{4,32})", message, re.I)),
            "product": [],
            "date": self._unique(re.findall(r"(今天|明天|昨天|本周|这周|下周|\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?)", message)),
            "amount": self._unique(re.findall(r"((?:¥|￥)\s*\d+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?\s*(?:元|块|rmb|cny|usd|美元))", message, re.I)),
            "error_code": self._unique(
                re.findall(r"(?:error(?:_code)?|错误码|状态码|http)\s*[:：#]?\s*([45]\d{2})\b", message, re.I)
                + re.findall(r"\b([45]\d{2})\b", message)
            ),
        }

    # ── 辅助 ──────────────────────────────────────────────────────────────────

    async def _load_template_embeddings(self) -> None:
        """懒加载所有模板的 Embedding（只在首次调用时执行）。"""
        missing = [cat for cat in _TEMPLATES if cat not in self._tpl_embeddings]
        if not missing:
            return

        all_texts = [t for cat in missing for t in _TEMPLATES[cat]]
        vecs = [await self._embed_text(text) for text in all_texts]
        idx = 0
        for cat in missing:
            n = len(_TEMPLATES[cat])
            self._tpl_embeddings[cat] = vecs[idx: idx + n]
            idx += n

    async def _embed_text(self, text: str) -> List[float]:
        """
        生成文本向量。

        如果未来接入的官方/兼容客户端提供 embeddings.create，会优先使用远端向量；
        当前 Anthropic SDK 没有该资源时，退化为字符 n-gram 哈希向量。这样不会因为
        Embedding 服务缺失导致三路融合中断。
        """
        embeddings = getattr(self.client, "embeddings", None)
        if embeddings is not None:
            try:
                resp = await embeddings.create(model="voyage-3-lite", input=[text])
                return list(resp.data[0].embedding)
            except Exception as ex:
                logger.warning(f"远端 Embedding 失败，使用本地向量兜底: {ex}")

        return self._local_embedding(text)

    @staticmethod
    def _local_embedding(text: str, dims: int = 256) -> List[float]:
        """稳定的字符 n-gram 哈希向量，用于无远端 Embedding 时的语义近似匹配。"""
        normalized = text.lower().strip()
        vec = [0.0] * dims
        tokens = set()
        for n in (1, 2, 3):
            if len(normalized) >= n:
                tokens.update(normalized[i:i + n] for i in range(len(normalized) - n + 1))
        if not tokens:
            tokens.add(normalized)

        for token in tokens:
            digest = hashlib.md5(token.encode("utf-8")).digest()
            idx = int.from_bytes(digest[:4], "big") % dims
            sign = 1.0 if digest[4] % 2 == 0 else -1.0
            vec[idx] += sign
        return vec

    def _urgency(self, message: str, intent: IntentCategory) -> UrgencyLevel:
        msg = message.lower()
        for level, kws in _URGENCY_KEYWORDS.items():
            if any(kw in msg for kw in kws):
                return level
        if intent in (IntentCategory.ESCALATION, IntentCategory.HUMAN_HANDOFF):
            return UrgencyLevel.HIGH
        if intent == IntentCategory.COMPLAINT:
            return UrgencyLevel.MEDIUM
        return UrgencyLevel.LOW

    def _cache_key(self, message: str, history: Optional[List[Dict[str, str]]] = None) -> str:
        payload = {"message": self._clean_text(message)}
        if history:
            payload["history"] = [
                {
                    "role": self._clean_text(item.get("role", ""))[:20],
                    "content": self._clean_text(item.get("content", "")),
                }
                for item in history[-3:]
            ]
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        return hashlib.md5(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _unique(values: List[str]) -> List[str]:
        return list(dict.fromkeys(value.strip() for value in values if value and value.strip()))

    @staticmethod
    def _best_pattern_match(
        message: str,
        patterns: Dict[IntentCategory, List[str]],
    ) -> tuple[IntentCategory, float]:
        best_cat, best_score = IntentCategory.OTHER, 0.0
        for cat, kws in patterns.items():
            hits = sum(1 for kw in kws if kw in message)
            if not hits:
                continue
            # 单个明确业务关键词就给可用置信度；多个关键词命中时提高置信度。
            score = min(1.0, 0.5 + 0.25 * (hits - 1))
            if score > best_score:
                best_score, best_cat = score, cat
        return best_cat, best_score

    @staticmethod
    def _intent_group(intent: IntentCategory) -> str:
        return _INTENT_GROUPS.get(intent, intent).value

    @staticmethod
    def _clean_text(value: Any) -> str:
        """移除 Unicode 代理字符，避免 HTTP 客户端编码 prompt 时崩溃。"""
        if value is None:
            return ""
        if not isinstance(value, str):
            value = str(value)
        return value.encode("utf-8", errors="ignore").decode("utf-8")

    @property
    def cache_stats(self) -> Dict[str, Any]:
        total = self.cache_hits + self.cache_misses
        return {
            "size": len(self._cache),
            "hits": self.cache_hits,
            "misses": self.cache_misses,
            "hit_rate": self.cache_hits / total if total else 0.0,
        }
