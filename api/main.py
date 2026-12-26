"""
CreditLife 智能客服系统 — FastAPI 入口

启动时打印小熊饼干图案。
所有核心组件在 lifespan 中初始化，通过环境变量配置。
"""
import asyncio
from functools import wraps
import logging
import os
import pathlib
import sys
import uuid
from contextlib import asynccontextmanager, AsyncExitStack
from types import SimpleNamespace
from typing import Annotated, Literal, Any, Dict, List, Optional


_ROOT = str(pathlib.Path(__file__).parent.parent.resolve())
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import uvicorn
from redis import RedisError
from starlette.concurrency import run_in_threadpool
from dotenv import load_dotenv
from fastapi import Request as HTTPRequest, Query, Depends, FastAPI, HTTPException, Response, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import BaseModel, Field

from api import desk
from core.config import DEFAULT_MODEL
from core.intent_recognizer import is_crisis as detect_crisis
from core.query_subject import DENY, CONFIRM, subject_reply, subject, pending_after, recent_challenge
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from core.runtime import (
    AccountAccess, check_target_fields,
    RUN_ACTIVE, HANDOFF_PENDING, RuntimeStore, PostgresStore, StorageUnavailable, authenticate, require_agent,
    require_api_key, load_accounts, login, logout, bindings, Sessions, mask_pii,
)

if os.getenv("CREDITLIFE_OFFLINE") != "1":
    load_dotenv()

logging.basicConfig(
    level=getattr(logging, os.getenv("LOG_LEVEL", "INFO")),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

BANNER = r"""
    ʕ•ᴥ•ʔ  ʕ•ᴥ•ʔ  ʕ•ᴥ•ʔ
   ╔══════════════════════╗
   ║   CreditLife  v2.0     ║
   ║   智能客服 AI 系统    ║
   ╚══════════════════════╝
    ʕ•ᴥ•ʔ  ʕ•ᴥ•ʔ  ʕ•ᴥ•ʔ
"""

# ── 无 HTTP 请求的单元测试替身─────────────────────────────────────────────
_orchestrator = None
_memory       = None
_tool_manager = None
_monitor      = None
_evaluator    = None
_skill_manager = None
_runtime: Optional[RuntimeStore] = None

# 角色依赖先于租户资源选择。
_PROTECTED = [Depends(require_api_key)]
_STAFF = [Depends(require_agent)]
_SIGNED_IN = [Depends(authenticate)]

# ── 业务指标（/metrics 暴露，进程默认指标之外的可观测性）─────────────────────
CHAT_TURNS = Counter(
    "creditlife_chat_turns_total", "完成的对话轮次", ["intent_group", "escalated"]
)
RUN_LATENCY = Histogram(
    "creditlife_run_latency_seconds", "对话运行端到端时延", ["agent_type"]
)
TURN_LOCK_CONFLICTS = Counter(
    "creditlife_turn_lock_conflicts_total", "会话级执行锁冲突（409）"
)
HANDOFF_RESOLUTIONS = Counter(
    "creditlife_handoff_resolutions_total", "人工确认门裁决", ["decision"]
)
RUN_CANCELLATIONS = Counter(
    "creditlife_run_cancellations_total", "运行取消（人工/对账）", ["source"]
)

def _anthropic_cfg() -> Dict[str, Any]:
    key = os.getenv("ANTHROPIC_API_KEY")
    # Without an API key the SDK reads ANTHROPIC_AUTH_TOKEN for Bearer gateways.
    if not key and not os.getenv("ANTHROPIC_AUTH_TOKEN", "").strip():
        raise RuntimeError("未设置 ANTHROPIC_API_KEY 或 ANTHROPIC_AUTH_TOKEN")
    if key == "":
        raise RuntimeError("使用 Bearer 认证时请移除空的 ANTHROPIC_API_KEY")
    cfg: Dict[str, Any] = {
        "api_key":  key,
        "model":    os.getenv("ANTHROPIC_MODEL", DEFAULT_MODEL).strip(),
    }
    base_url = os.getenv("ANTHROPIC_BASE_URL", "").strip()
    if base_url:
        cfg["base_url"] = base_url
    return cfg


@asynccontextmanager
async def lifespan(app: FastAPI):
    print(BANNER, flush=True)
    state = app.state
    registered = bindings(load_accounts())
    state.sessions = Sessions()
    state.tenants = {}
    names = {who.tenant for who in registered.values()} or {"default"}
    async with AsyncExitStack() as stack:
        stack.callback(state.sessions.close)
        for tenant in sorted(names):
            state.tenants[tenant] = await stack.enter_async_context(tenant_services(app, tenant, stack))
        try:
            yield
        finally:
            state.tenants.clear()
            state.local = state.offline = False


class ClaimPacer:
    """Per-tenant reservations made on the ASGI event loop before borrowing a worker."""

    def __init__(self, rate):
        if not 0 <= rate <= 100000:
            raise ValueError("CREDITLIFE_CLAIM_RPS must be 0..100000")
        self.interval = 1 / rate if rate else 0
        self.next_slot = 0.0

    def reserve(self, now):
        # No await between reading and updating the reservation. A pause in
        # traffic doesn't accumulate a burst allowance.
        wait = max(0.0, self.next_slot - now)
        if wait > .5:
            raise HTTPException(503, "领取队列繁忙，本次未提交，请刷新工单",
                                headers={"Retry-After": "1"})
        self.next_slot = now + wait + self.interval
        return wait


def storage_endpoint(handler):
    """Keep synchronous repository work off the event loop, including row lock waits."""
    @wraps(handler)
    async def endpoint(*args, **kwargs):
        return await run_in_threadpool(handler, *args, **kwargs)
    return endpoint


def services(request):
    if request is None:  # Direct unit calls with explicitly injected doubles.
        return SimpleNamespace(runtime=_runtime, memory=_memory, orchestrator=_orchestrator,
                               monitor=_monitor, evaluator=_evaluator, tool_manager=_tool_manager,
                               skill_manager=_skill_manager)
    who = authenticate(request)
    scope = request.app.state.tenants.get(who.tenant)
    if scope is None:
        raise HTTPException(503, "租户服务未就绪")
    return scope


@asynccontextmanager
async def tenant_services(app, tenant, stack):
    from agents.agent_orchestrator import AgentOrchestrator, build_shared_rag_tools
    from core.intent_recognizer import IntentRecognizer
    from evaluation.evaluator import EndToEndEvaluator
    from mcp.knowledge_base import KnowledgeBase, OfflineKnowledgeBase
    from mcp.tool_manager import MCPToolManager, Tool
    from memory.conversation_memory import MemoryManager
    from monitor.performance_monitor import PerformanceMonitor
    from core.skill_loader import SkillManager

    offline = app.state.offline = os.getenv("CREDITLIFE_OFFLINE") == "1"
    # 轻量联调使用内存会话和样例知识库，但保留真实模型调用。
    local = app.state.local = offline or os.getenv("CREDITLIFE_LOCAL") == "1"
    if local and not offline and not os.getenv("CREDITLIFE_API_KEY", "").strip():
        raise RuntimeError("轻量在线联调须设置独立的 CREDITLIFE_API_KEY")
    cfg = {"api_key": "offline", "model": "local"} if offline else _anthropic_cfg()
    logger.info(f"模型: {cfg['model']}  base_url: {cfg.get('base_url', '(官方)')}")

    state_dir = os.getenv("CREDITLIFE_STATE_DIR")
    dsn = os.getenv("CREDITLIFE_POSTGRES_DSN")
    if dsn:
        _runtime = PostgresStore(dsn, tenant)
        runtime_db = _runtime.schema
    else:
        runtime_db = ":memory:" if local else os.getenv("CREDITLIFE_RUNTIME_DB", str(pathlib.Path(_ROOT) / "data/runtime.db"))
        if state_dir:
            runtime_db = str(pathlib.Path(state_dir) / tenant / "runtime.db")
        elif tenant != "default" and runtime_db != ":memory:":
            runtime_db = str(pathlib.Path(runtime_db).parent / "tenants" / tenant / pathlib.Path(runtime_db).name)
        if app.state.sessions.redis and runtime_db == ":memory:":
            raise RuntimeError("分布式会话需配置 PostgreSQL 或持久化业务目录 CREDITLIFE_STATE_DIR")
        if runtime_db != ":memory:":
            pathlib.Path(runtime_db).parent.mkdir(parents=True, exist_ok=True)
        _runtime = RuntimeStore(runtime_db)
    stack.callback(_runtime.close)
    # 僵尸运行对账：上次进程在 create_run 与 finish_run 之间崩溃留下的
    # running 记录，启动时统一归档为 cancelled（审计同事务），保证看板上
    # 的 running 永远代表真的在跑。
    stale_runs = _runtime.reconcile_stale_runs(
        float(os.getenv("CREDITLIFE_RECONCILE_MAX_AGE_S", "600"))
    )
    for stale in stale_runs:
        RUN_CANCELLATIONS.labels(source="reconcile").inc()
    if stale_runs:
        logger.warning("启动对账：归档 %d 条僵尸运行 -> %s", len(stale_runs), [r["run_id"] for r in stale_runs])
    logger.info("运行时持久层: %s", runtime_db)

    # 意图识别器（Orchestrator 内部也会创建，这里单独暴露给 Evaluator）
    recognizer = IntentRecognizer(
        offline=offline,
        api_key=cfg["api_key"],
        base_url=cfg.get("base_url"),
        model=cfg["model"],
    )

    # Skills：启动时从目录加载业务能力说明，并在 Agent 调用 LLM 时动态注入。
    skills_dir = os.getenv("CREDITLIFE_SKILLS_DIR", str(pathlib.Path(_ROOT) / "skills"))
    _skill_manager = SkillManager(
        root_dir=skills_dir,
        max_prompt_chars=int(os.getenv("CREDITLIFE_SKILLS_MAX_PROMPT_CHARS", "5000")),
    )
    _skill_manager.load()

    kb = OfflineKnowledgeBase(store=_runtime if dsn or state_dir else None) if local else KnowledgeBase(
        tenant=tenant,
        chroma_host=os.getenv("CHROMA_HOST", "chromadb"),
        chroma_port=int(os.getenv("CHROMA_PORT", "8000")),
        chroma_path=os.getenv("CHROMA_PERSIST_DIRECTORY", "/app/data/chroma"),
    )

    # Agent 编排器
    _orchestrator = AgentOrchestrator(
        offline=offline, offline_kb=kb if offline else None,
        api_key=cfg["api_key"],
        base_url=cfg.get("base_url"),
        model=cfg["model"],
        skill_manager=_skill_manager,
    )

    # 记忆管理器（Redis 工作记忆 + ChromaDB 情景记忆/用户画像）
    _memory = None if local else MemoryManager(
        redis_url=os.getenv("REDIS_URL", "redis://redis:6379/0"),
        chroma_host=os.getenv("CHROMA_HOST", "chromadb"),
        chroma_port=int(os.getenv("CHROMA_PORT", "8000")),
        chroma_path=os.getenv("CHROMA_PERSIST_DIRECTORY", "/app/data/chroma"),
        api_key=cfg["api_key"],
        base_url=cfg.get("base_url"),
        model=cfg["model"],
    )

    if _memory is not None:
        stack.push_async_callback(_memory.close)

    # MCP 工具管理器 + RAG 知识库（基于 ChromaDB 的真实检索）
    _tool_manager = MCPToolManager(
        api_key=cfg["api_key"],
        base_url=cfg.get("base_url"),
        model=cfg["model"],
    )
    logger.info(f"知识库已加载: {await kb.doc_count_async()} 个文档片段")

    def knowledge_fallback(params: Dict[str, Any], context: Optional[Dict[str, Any]], error: str):
        query = params.get("query", "")
        return [{
            "title": "知识库降级结果",
            "content": f"知识库暂时不可用，未能完成对“{query}”的语义检索。请稍后重试，或转人工客服确认。",
            "score": 0.0,
            "fallback": True,
            "error": error,
        }]

    _tool_manager.register(Tool(
        name="knowledge_search",
        description=(
            "银行信用卡业务知识库检索（ChromaDB 向量检索）。"
            "凡涉及业务规则的事实性问题，必须先调用本工具、再基于检索结果回答，禁止凭记忆直接给出具体数字或政策口径。"
            "覆盖：息费规则（利息/违约金/年费/宽限期）、分期、还款、额度、争议交易、盗刷、卡片邮寄、"
            "办卡进度、电子回单、电子渠道故障、客服合规红线。"
            "纯寒暄、情绪安抚、明确要求转人工的请求无需调用。"
        ),
        handler=kb.search_handler,
        schema={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "top_k": {"type": "integer"},
            },
            "required": ["query"],
        },
        cache_ttl=0 if dsn or state_dir or app.state.sessions.redis else 300.0,
        supports_rerank=True,
        fallback=knowledge_fallback,
    ))
    if not offline and _orchestrator is not None:
        _orchestrator.set_shared_tools(build_shared_rag_tools(_tool_manager))

    # 性能监控（可选启动 Prometheus）
    prom_port = int(os.getenv("PROMETHEUS_PORT", "0")) or None
    _monitor = PerformanceMonitor(
        orchestrator=_orchestrator,
        tool_manager=_tool_manager,
        interval_s=float(os.getenv("MONITOR_INTERVAL", "10")),
        webhook_url=None if local else os.getenv("ALERT_WEBHOOK_URL") or None,
        prometheus_port=None if local or tenant != "default" else prom_port,
    )
    await _monitor.start()
    stack.push_async_callback(_monitor.stop)

    # 评测器（EVAL_JUDGE_MODEL 可指定独立评测模型，默认与对话同模型）
    baseline = pathlib.Path(os.getenv("EVAL_BASELINE_PATH", "/app/data/eval/baseline.json"))
    if tenant != "default":
        baseline = baseline.parent / tenant / baseline.name
    _evaluator = EndToEndEvaluator(
        offline=offline,
        orchestrator=_orchestrator,
        recognizer=recognizer,
        api_key=cfg["api_key"],
        base_url=cfg.get("base_url"),
        model=os.getenv("EVAL_JUDGE_MODEL") or cfg["model"],
        baseline_path=None if local else str(baseline),
    )

    claim_pacer = ClaimPacer(int(os.getenv("CREDITLIFE_CLAIM_RPS", "0")))
    yield SimpleNamespace(runtime=_runtime, memory=_memory, orchestrator=_orchestrator, kb=kb,
                          claim_pacer=claim_pacer,
                          monitor=_monitor, evaluator=_evaluator, tool_manager=_tool_manager,
                          skill_manager=_skill_manager)


# ── FastAPI ───────────────────────────────────────────────────────────────────
app = FastAPI(
    title="CreditLife 智能客服",
    version="2.0.0",
    lifespan=lifespan,
    docs_url="/docs",
)

app.state.offline = app.state.local = False

app.state.sessions = None
app.state.tenants = {}
app.include_router(desk.router)
app.post("/auth/login", tags=["Identity"])(login)
app.post("/auth/logout", tags=["Identity"])(logout)

# CORS 来源由环境决定：同源工作台无需配置。跨域前端须显式加入白名单。
_cors_origins = [o.strip() for o in os.getenv("CREDITLIFE_CORS_ORIGINS", "").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def restrict_browser_writes(request, call_next):
    # Multipart forms can reach the server without a browser preflight.
    if app.state.local:
        allowed = {"localhost", "127.0.0.1", "::1"}
        if request.client and request.client.host == "testclient":
            allowed.add("testserver")
        try:
            if request.url.hostname not in allowed:
                return Response(status_code=403)
        except ValueError:
            return Response(status_code=400)
    origin = request.headers.get("origin")
    if (origin and request.method not in {"GET", "HEAD", "OPTIONS"}
            and origin != f"{request.url.scheme}://{request.url.netloc}"
            and origin not in _cors_origins and "*" not in _cors_origins):
        return Response(status_code=403)
    response = await call_next(request)
    if response.status_code == 503:
        response.headers["Cache-Control"] = "no-store"
        return response
    who = getattr(request.state, "identity", None)
    if who is not None:
        route = getattr(request.scope.get("route"), "path", "")
        code = response.status_code
        action = {"/auth/login": "session.login", "/auth/logout": "session.logout",
                  "/handoffs": "handoff.list", "/handoffs/{ticket_id}": "handoff.read",
                  "/conversations/{conv_id}/messages": "conversation.read",
                  "/audit": "audit.read"}.get(route)
        if code >= 400:
            action = {403: "access.denied", 409: "write.conflict"}.get(code, "request.failed")
        elif request.method == "POST" and not action and route not in ("/handoffs/{ticket_id}/resolve", "/chat"):
            action = "operation.write"
        if action and who.tenant in app.state.tenants:
            # Never record bearer headers, arbitrary query strings, or request bodies.
            resource = request.path_params
            store = app.state.tenants[who.tenant].runtime
            try:
                await run_in_threadpool(
                    store.audit, action=action, actor=who.name, user_id=who.subject,
                    resource_type="handoff_ticket" if "ticket_id" in resource else "http",
                    resource_id=mask_pii(resource.get("ticket_id", "")),
                    conv_id=mask_pii(resource.get("conv_id", "")),
                    details={"role": who.role, "route": route, "method": request.method, "status": code,
                             "decision": getattr(request.state, "decision", None)})
            except StorageUnavailable as exc:
                return await storage_unavailable(request, exc)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(StorageUnavailable)
async def storage_unavailable(request, exc):
    return JSONResponse({"detail": "业务存储暂不可用，请核对最新状态后重试"}, status_code=503,
                        headers={"Cache-Control": "no-store"})


# ── 请求/响应模型 ─────────────────────────────────────────────────────────────
class ChatRequest(BaseModel, extra="allow"):
    message:     str = Field(max_length=4000, pattern=r"\S")
    user_id:     str = Field(default="anonymous", pattern=r"\S")
    conv_id:     Optional[str] = Field(default=None, min_length=1, max_length=128, pattern=r"^[^\s/\x00]+$")


class ChatResponse(BaseModel):
    sources: List[Dict[str, Any]] = Field(default_factory=list)
    service_topic: str = ""
    conv_id:     str
    run_id:      str = ""
    request_id:  str = ""
    response:    str
    intent:      str
    intent_group: str = "other"
    agent_type:  str
    agent_types: List[str] = Field(default_factory=list)
    primary_agent: str = ""
    supporting_agents: List[str] = Field(default_factory=list)
    tools_used: List[str] = Field(default_factory=list)
    routing_reason: str = ""
    routing_confidence: float = 0.0
    escalated:   bool
    ticket_id:   Optional[str] = None
    revision_applied: Optional[Dict[str, Any]] = None
    latency_ms:  float
    knowledge_used: bool = False
    entities: Dict[str, List[str]] = Field(default_factory=dict)
    intent_confidence: float = 0.0
    intent_source_scores: Dict[str, float] = Field(default_factory=dict)


class ToolTraceResponse(BaseModel):
    request_id: str
    found: bool
    trace: Dict[str, Any] = Field(default_factory=dict)


class RecentToolTracesResponse(BaseModel):
    items: List[Dict[str, Any]] = Field(default_factory=list)


# ── 路由 ──────────────────────────────────────────────────────────────────────
@app.get("/health")
async def health():
    if not app.state.tenants:
        raise HTTPException(503, "服务未就绪")
    return {"status": "ok", "offline": app.state.offline, "local": app.state.local}


@app.get("/skills", dependencies=_PROTECTED, tags=["Skills"])
async def skills_summary(request: HTTPRequest = None):
    """查看当前已加载的 Skills，便于确认热加载结果和排查解析错误。"""
    scope = services(request)
    _skill_manager = scope.skill_manager
    if _skill_manager is None:
        raise HTTPException(503, "Skills 未初始化")
    return _skill_manager.summary()


@app.post("/skills/reload", tags=["Skills"], dependencies=_PROTECTED)
async def reload_skills(request: HTTPRequest = None):
    """运行时重新扫描 Skill 目录，不需要重启服务。"""
    scope = services(request)
    _orchestrator = scope.orchestrator
    _skill_manager = scope.skill_manager
    if _skill_manager is None:
        raise HTTPException(503, "Skills 未初始化")
    _skill_manager.reload()
    if _orchestrator is not None:
        _orchestrator.set_skill_manager(_skill_manager)
    return _skill_manager.summary()


_HANDOFF_TOPICS = {
    "complaint": "投诉", "technical": "技术故障", "billing": "账单与还款",
    "account": "账户管理", "order_status": "申请进度", "logistics": "寄送进度",
    "refund": "退款", "invoice": "票据凭证", "payment_issue": "支付或扣款异常",
    "account_security": "账户安全", "technical_login": "登录故障", "technical_crash": "应用异常",
}


def _handoff_summary(runs: List[Dict[str, Any]], crisis: bool, requested: bool) -> str:
    """Only use classification labels here. The masked transcript is available separately."""
    if crisis:
        return "检测到危机信号，请优先核实客户安全并按危机流程处理。"
    reason = "客户要求转人工" if requested else "系统建议人工核实"
    topics = list(dict.fromkeys(_HANDOFF_TOPICS[r["intent"]] for r in runs
                                if r["intent"] in _HANDOFF_TOPICS))
    if topics:
        return reason + "。近期咨询涉及" + "、".join(topics[:3]) + "。请结合脱敏对话核实。"
    return reason + "。请查看脱敏对话，确认客户诉求。"


@app.post("/chat", response_model=ChatResponse, dependencies=_SIGNED_IN)
async def chat(req: ChatRequest, request: HTTPRequest = None):
    """
    主对话接口。完整流程：
      会话执行锁 → 持久化用户消息 → 意图识别 → Agent 路由 → 执行
      → 事件/审计落库 →（升级时）创建待人工确认工单 → 记忆写入

    运行全程落库（runs + run_events）；同一会话并发请求返回 409，
    断线后可通过 GET /runs/{run_id}/events 增量回放。
    """
    scope = services(request)
    _memory = scope.memory
    _orchestrator = scope.orchestrator
    _runtime = scope.runtime
    if _orchestrator is None or (_memory is None and not app.state.local) or _runtime is None:
        raise HTTPException(503, "服务未就绪")

    from agents.agent_orchestrator import Request as OrcReq
    from memory.conversation_memory import MsgRole

    who = authenticate(request) if request is not None else None
    if who:
        if who.role == "agent":
            raise HTTPException(403, "坐席账号仅能处理工单")
        if "user_id" in req.model_fields_set and req.user_id != who.name:
            raise HTTPException(403, "不能代其他用户发送消息")
        req = req.model_copy(update={"user_id": who.subject})
    conv_id = req.conv_id or str(uuid.uuid4())
    run_id = str(uuid.uuid4())

    access = None
    if who and who.role == "customer":
        access = AccountAccess.require(request, body=req, conversation=conv_id)
    elif who:
        check_target_fields(request, req)

    def open_conversation():
        with _runtime.atomic():
            if not _runtime.claim_conversation(conv_id, req.user_id):
                raise HTTPException(403, "会话归属不匹配，请新建会话")
            if access:
                access.verify(request)

    await run_in_threadpool(open_conversation)
    # The memory backend also queries by user alone (profile and fallback).
    # Keep these lookups inside this chat, even for two chats from the same login.
    memory_scope = f"chat:{len(req.user_id)}:{req.user_id}:{conv_id}"
    # 0. 会话级执行锁：token + TTL。拿不到说明另一条消息正在该会话内运行。
    lock_token = await run_in_threadpool(_runtime.acquire_turn_lock, conv_id, run_id)
    if lock_token is None:
        active = await run_in_threadpool(_runtime.active_lock, conv_id)
        TURN_LOCK_CONFLICTS.inc()
        raise HTTPException(
            409,
            detail={
                "error": "conversation_run_active",
                "message": "该会话正在处理上一条消息，请稍后重试或使用新会话。",
                "active_run_id": (active or {}).get("run_id", ""),
            },
        )

    ticket_id: Optional[str] = None
    try:
        # 1. 读取记忆上下文
        if app.state.local:
            from memory.conversation_memory import MemoryContext, Message
            rows = await run_in_threadpool(_runtime.list_messages, conv_id, limit=5)
            mem_ctx = MemoryContext([Message(MsgRole(m["role"]), m["content"]) for m in rows], [], {}, "")
        else:
            try:
                mem_ctx = await _memory.get_context(memory_scope, conv_id, query=req.message)
            except RedisError:
                raise HTTPException(503, "工作记忆暂不可用，请稍后重试") from None

        history = [
            {"role": m.role.value, "content": m.content}
            for m in mem_ctx.recent_messages[-5:]
        ] if mem_ctx.recent_messages else None

        restricted = ""
        pending = None
        next_pending = None
        if who and not detect_crisis(req.message):
            saved = await run_in_threadpool(_runtime.ownership_pending, conv_id, req.user_id)
            pending = saved or recent_challenge(history)
            next_pending = pending_after(subject(req.message), pending)
            restricted = subject_reply(req.message, history, offline=request.app.state.offline, pending=pending)
        intent_result = await _orchestrator.recognize_intent(req.message, history=history)

        # 修订意见回流：会话内有带修订意见的 pending 工单时，本轮运行自动
        # 携带最新一轮坐席要求——"AI 建议 → 人工 revise → AI 带要求重跑"闭环。
        revision = await run_in_threadpool(_runtime.latest_pending_revision, conv_id)
        full_context = mem_ctx.to_prompt_text()
        revision_applied: Optional[Dict[str, Any]] = None
        if revision:
            revision_applied = {
                "ticket_id": revision["ticket_id"],
                "revision_count": revision["revision_count"],
                "revision_note": revision["revision_note"],
            }
            full_context += (
                f"\n\n[人工坐席修订意见（工单 {revision['ticket_id']}，"
                f"第 {revision['revision_count']} 轮修订）]\n"
                f"{revision['revision_note']}\n本轮回复必须先满足上述修订要求。"
            )

        def begin_turn():
            with _runtime.atomic():
                if not _runtime.heartbeat_turn_lock(conv_id, lock_token):
                    raise HTTPException(409, "会话处理已超时，请重试")
                # 2. 运行建档：用户消息与运行事件先落库，模型执行只负责产生新事件
                _runtime.create_run(
                    run_id, conv_id, req.user_id,
                    intent=intent_result.intent.value if intent_result.intent else "other",
                )
                _runtime.append_message(conv_id, run_id, MsgRole.USER.value, req.message)
                _runtime.append_event(run_id, "message.user", {"content": req.message})
                if revision_applied:
                    _runtime.append_event(run_id, "handoff.revision_applied", dict(revision_applied))

        await run_in_threadpool(begin_turn)

        orch_req = OrcReq(
            message=req.message,
            user_id=req.user_id,
            conv_id=conv_id,
            context=full_context,
            history=history,
            ownership_pending=pending,
            entities=intent_result.entities,
            intent=intent_result.intent,
            intent_group=intent_result.intent_group,
            urgency=intent_result.urgency,
            intent_confidence=intent_result.confidence,
        )

        # 3. 执行
        result = await _orchestrator.run(orch_req)

        # Enforce the response boundary even if a future agent or RAG path
        # returns data in conflict with the pre-routing decision.
        if restricted:
            from agents.agent_orchestrator import guard_reply
            # Compose exclusively from deterministic policy text. Do not
            # trust an agent's guarded flag or an echoed refusal prefix.
            decision = guard_reply(req.message, history, offline=request.app.state.offline, pending=pending)
            result.response = decision[0] if decision else restricted
            if result.escalated:
                result.response += "\n已标记为人工升级处理。"
            result.tools_used = []
            result.tool_traces = []
            if result.service_topic not in ("fraud", "overdue") or not result.escalated:
                result.service_topic = ""
            result.guarded = True
        if who and not access and result.service_topic == "bill":
            raise HTTPException(403, "个人账单需要客户身份")
        if (request is not None and request.app.state.offline and who.role == "customer"
                and not result.escalated and not getattr(result, "guarded", False)
                and desk.duplicate(req.message)):
            doc = await run_in_threadpool(desk.current, _runtime)
            result.response = (desk.FACT + "。" + doc["text"] if doc else "当前缺少有效依据，请转人工核实。")

            result.service_topic = ""
            result.tools_used = ["desk_policy"]
            result.tool_traces = [dict(tool_name="desk_policy", success=True, result_success=bool(doc),
                                       source=doc["title"] if doc else "", evidence=doc)]
            result.routing_reason = "模拟交易核查 · 租户规则"
        sources = []
        if request is not None and request.app.state.offline:
            sources = [t["evidence"] for t in result.tool_traces
                       if t.get("result_success") and t.get("evidence")]
        topic = getattr(result, "service_topic", "")
        alert = who and who.role == "customer" and topic in ("fraud", "overdue")

        def commit_turn():
            nonlocal ticket_id
            if access:
                access.verify(request, refresh=True)
            with _runtime.atomic():
                if not _runtime.heartbeat_turn_lock(conv_id, lock_token):
                    raise HTTPException(409, "会话处理已超时，请重试")
                if _runtime.get_run(run_id, lock=True)["status"] != RUN_ACTIVE:
                    raise HTTPException(409, "本次运行已取消")

                if next_pending is not None and next_pending != saved:
                    _runtime.set_ownership_pending(conv_id, req.user_id, next_pending)

                # 4. 路由决策、工具调用、最终回复依次落库，形成可回放的运行事件流
                _runtime.append_event(run_id, "route", {
                    "primary_agent": result.primary_agent.value if result.primary_agent else result.agent_type.value,
                    "supporting_agents": [a.value for a in result.supporting_agents],
                    "routing_reason": result.routing_reason,
                    "routing_confidence": result.routing_confidence,
                    "intent": intent_result.intent.value if intent_result.intent else "other",
                    "intent_group": intent_result.intent_group,
                })
                for trace in result.tool_traces:
                    _runtime.append_event(run_id, "tool", trace)
                _runtime.append_message(conv_id, run_id, MsgRole.ASSISTANT.value, result.response)
                _runtime.append_event(run_id, "message.assistant", {"content": result.response})

                # 5. 升级 → 生成待人工确认的处置工单（AI 建议默认不自动执行）
                if result.escalated:
                    is_crisis = detect_crisis(req.message)
                    urgency_is_critical = intent_result.urgency is not None and intent_result.urgency.name == "CRITICAL"
                    priority = 1 if (is_crisis or urgency_is_critical) else 2
                    ticket_id = _runtime.create_handoff(
                        run_id=run_id,
                        conv_id=conv_id,
                        user_id=req.user_id,
                        kind="crisis" if is_crisis else "service" if alert else "handoff",
                        summary=desk.GUIDES[topic]["label"] + " · 对话升级" if alert else _handoff_summary(
                            _runtime.list_runs(conv_id, limit=8), is_crisis,
                            bool(intent_result.intent and intent_result.intent.value == "human_handoff"),
                        ),
                        draft={
                            "intent": intent_result.intent.value if intent_result.intent else "other",
                            "intent_group": intent_result.intent_group,
                            "urgency": intent_result.urgency.name if intent_result.urgency else None,
                            "entities": intent_result.entities,
                            "tools_used": result.tools_used,
                            "request_id": result.request_id,
                        },
                        priority=1 if topic == "fraud" else priority,
                    )
                    if alert:
                        desk.register_alert(_runtime, who, ticket_id, conv_id, run_id, topic, req.message)
                    _runtime.append_event(run_id, "handoff.created", {"ticket_id": ticket_id})

                # 6. 条件终态更新：重复回调不会重复终结
                _runtime.finish_run(run_id, "completed", escalated=result.escalated, agent_type=result.agent_type.value)

                # 7. 审计与业务同库留痕
                _runtime.audit(
                    action="chat.turn",
                    user_id=req.user_id,
                    conv_id=conv_id,
                    run_id=run_id,
                    resource_type="run",
                    resource_id=run_id,
                    details={
                        "intent": intent_result.intent.value if intent_result.intent else "other",
                        "agent_type": result.agent_type.value,
                        "escalated": result.escalated,
                        "tools_used": result.tools_used,
                        "account_scope": ("denied" if restricted == DENY else "clarify" if restricted == CONFIRM
                                          else "public" if restricted else "self" if access else "operator"),
                        "guarded": bool(getattr(result, "guarded", False)),
                        "latency_ms": round(result.latency_ms, 1),
                        "ticket_id": ticket_id,
                    },
                )

        await run_in_threadpool(commit_turn)

        # 7. 业务指标：轮次、时延（详见 /metrics）
        CHAT_TURNS.labels(
            intent_group=intent_result.intent_group or "other",
            escalated=str(bool(result.escalated)).lower(),
        ).inc()
        RUN_LATENCY.labels(agent_type=result.agent_type.value).observe(result.latency_ms / 1000.0)

        if _memory is not None:
            try:
                # 8. 写入记忆
                await _memory.add_message(memory_scope, conv_id, MsgRole.USER, req.message)
                await _memory.add_message(memory_scope, conv_id, MsgRole.ASSISTANT, result.response)

                # 9. 异步更新用户画像（不阻塞响应）
                asyncio.create_task(_memory.update_profile(memory_scope, conv_id))
            except RedisError:
                logger.warning("工作记忆暂不可用，已保留提交的会话记录")

        return ChatResponse(
            sources=sources, service_topic=topic,
            conv_id=conv_id,
            run_id=run_id,
            request_id=result.request_id,
            response=result.response,
            intent=result.intent.value if result.intent else "other",
            intent_group=intent_result.intent_group,
            agent_type=result.agent_type.value,
            agent_types=[agent_type.value for agent_type in result.agent_types],
            primary_agent=result.primary_agent.value if result.primary_agent else result.agent_type.value,
            supporting_agents=[agent_type.value for agent_type in result.supporting_agents],
            tools_used=result.tools_used,
            routing_reason=result.routing_reason,
            routing_confidence=result.routing_confidence,
            escalated=result.escalated,
            ticket_id=ticket_id,
            revision_applied=None if who and who.role == "customer" else revision_applied,
            latency_ms=round(result.latency_ms, 1),
            knowledge_used=bool(sources) or "search_knowledge_base" in result.tools_used,
            entities=intent_result.entities,
            intent_confidence=round(intent_result.confidence, 4),
            intent_source_scores=intent_result.source_scores,
        )
    except HTTPException as exc:
        if exc.status_code in (401, 403, 409, 503):
            reason = "turn_conflict" if exc.status_code == 409 else "access_unavailable"
            await run_in_threadpool(_runtime.cancel_run, run_id, reason=reason, actor="system")
        raise
    except StorageUnavailable:
        raise
    except Exception as ex:
        logger.exception("会话 %s 运行 %s 执行失败", conv_id, run_id)
        error_message = str(ex)

        def fail_turn():
            with _runtime.atomic():
                _runtime.append_event(run_id, "run.failed", {"error": error_message})
                _runtime.finish_run(run_id, "failed")
                _runtime.audit(
                    action="chat.failed",
                    user_id=req.user_id,
                    conv_id=conv_id,
                    run_id=run_id,
                    resource_type="run",
                    resource_id=run_id,
                    details={"error": error_message},
                )

        await run_in_threadpool(fail_turn)

        raise HTTPException(500, "处理请求时出现问题，请稍后重试")
    finally:
        await run_in_threadpool(_runtime.release_turn_lock, conv_id, lock_token)


@app.get("/monitor", dependencies=_PROTECTED)
async def monitor_summary(request: HTTPRequest = None):
    """实时监控摘要：Agent 成功率、工具统计、告警、优化建议。"""
    scope = services(request)
    _monitor = scope.monitor
    if _monitor is None:
        raise HTTPException(503, "服务未就绪")
    return _monitor.summary()


@app.get("/trace/tool/{request_id}", response_model=ToolTraceResponse, dependencies=_PROTECTED)
async def get_tool_trace(request_id: str, request: HTTPRequest = None):
    """查看某次请求的工具调用明细。"""
    scope = services(request)
    _orchestrator = scope.orchestrator
    if _orchestrator is None:
        raise HTTPException(503, "服务未就绪")
    trace = _orchestrator.get_tool_trace(request_id)
    return ToolTraceResponse(
        request_id=request_id,
        found=trace is not None,
        trace=trace or {},
    )


@app.get("/trace/tools", response_model=RecentToolTracesResponse, dependencies=_PROTECTED)
async def list_recent_tool_traces(limit: int = 20, request: HTTPRequest = None):
    """查看最近 N 次请求的工具调用明细。"""
    scope = services(request)
    _orchestrator = scope.orchestrator
    if _orchestrator is None:
        raise HTTPException(503, "服务未就绪")
    return RecentToolTracesResponse(items=_orchestrator.get_recent_tool_traces(limit=limit))


# ── 运行时查询：回放 / 工单 / 审计 ────────────────────────────────────────────

@app.get("/runs/{run_id}", tags=["Runtime"], dependencies=_PROTECTED)
@storage_endpoint
def get_run(run_id: str, request: HTTPRequest = None):
    """查询单次运行的档案：状态、意图、事件数。"""
    scope = services(request)
    _runtime = scope.runtime
    if _runtime is None:
        raise HTTPException(503, "服务未就绪")
    run = _runtime.get_run(run_id)
    if run is None:
        raise HTTPException(404, "运行不存在")
    events = _runtime.list_events(run_id)
    return {"run": run, "event_count": len(events), "last_seq": events[-1]["seq"] if events else 0}


@app.get("/runs/{run_id}/events", tags=["Runtime"], dependencies=_PROTECTED)
@storage_endpoint
def replay_run_events(run_id: str, after_seq: int = 0, request: HTTPRequest = None):
    """增量回放一次运行的事件流（断线恢复入口）。

    客户端记录已消费的最大 seq，重连后带 after_seq 续读，
    不重复消费也不漏事件。运行中断时已产生的事件仍然可读。
    """
    scope = services(request)
    _runtime = scope.runtime
    if _runtime is None:
        raise HTTPException(503, "服务未就绪")
    run = _runtime.get_run(run_id)
    if run is None:
        raise HTTPException(404, "运行不存在")
    events = _runtime.list_events(run_id, after_seq=after_seq)
    return {"run_id": run_id, "status": run["status"], "after_seq": after_seq, "events": events}


class RunCancelInput(BaseModel):
    """取消运行输入。用于坐席/运维终止卡住的运行或崩溃残留的僵尸运行。"""
    reason: str = ""
    actor: str = "agent-console"


@app.post("/runs/{run_id}/cancel", tags=["Runtime"], dependencies=_PROTECTED)
@storage_endpoint
def cancel_run(run_id: str, body: RunCancelInput, request: HTTPRequest = None):
    """取消一次运行：条件更新 running → cancelled，审计同事务落库。

    running 的三个终态（completed / failed / cancelled）由此全部可达；
    已终结的运行重复取消返回 409（幂等 no-op，不覆盖已有终态）。
    服务启动时的僵尸对账走同一条 store.cancel_run 路径，审计口径一致。
    """
    scope = services(request)
    _runtime = scope.runtime
    if _runtime is None:
        raise HTTPException(503, "服务未就绪")
    run = _runtime.get_run(run_id)
    if run is None:
        raise HTTPException(404, "运行不存在")
    if not _runtime.cancel_run(run_id, reason=body.reason, actor=require_api_key(request).name if request is not None else body.actor):
        raise HTTPException(
            409,
            detail={"error": "run_not_running", "current_status": run["status"]},
        )
    RUN_CANCELLATIONS.labels(source="api").inc()
    return {"run": _runtime.get_run(run_id)}


@app.get("/conversations/{conv_id}/messages", tags=["Runtime"], dependencies=_SIGNED_IN)
@storage_endpoint
def get_conversation_messages(
    conv_id: str, limit: int = 100,
    before_id: Annotated[Optional[int], Query(gt=0, le=2**63 - 1)] = None,
    request: HTTPRequest = None,
    ticket_id: Annotated[Optional[str], Query(min_length=1, max_length=128)] = None,
):
    """会话全文记录（已脱敏），供人工坐席接手时阅读上下文。"""
    scope = services(request)
    _runtime = scope.runtime
    if _runtime is None:
        raise HTTPException(503, "服务未就绪")
    if request is not None:
        who = authenticate(request)
        if who.role == "customer":
            AccountAccess.require(request, conversation=conv_id).verify(request)
        if who.role == "agent":
            if "history" not in who.permissions:
                raise HTTPException(403, "无对话查看权限")
            messages = _runtime.agent_transcript(
                conv_id, who.name, limit=limit, before_id=before_id, ticket_id=ticket_id)
            if messages is None:
                raise HTTPException(403, "无权读取该会话")
            return {"conv_id": conv_id, "messages": messages}
        if not _runtime.can_read_chat(conv_id, who.subject, who.role):
            raise HTTPException(403, "无权读取该会话")
    return {"conv_id": conv_id, "messages": _runtime.list_messages(conv_id, limit=limit, before_id=before_id)}


class HandoffResolveInput(BaseModel):
    """人工裁决输入。decision: accept（接管处理）/ reject（误报关闭）/ revise（补充要求，保持待处理）。"""
    decision: Literal["accept", "reject", "revise", "claim", "release"]
    version: Optional[int] = Field(default=None, ge=0)
    note: str = ""
    resolver: str = "agent-console"


def visible_ticket(ticket, request):
    if request is None or require_agent(request).role == "admin":
        return ticket
    hidden = {"draft", "user_id", "run_id"}
    who = require_agent(request)
    if ("history" not in who.permissions or ticket.get("assignee") not in (None, who.name)
            or (ticket["status"] != HANDOFF_PENDING and ticket.get("resolver") != who.name)):
        hidden.update({"conv_id", "summary", "revision_note", "revised_by"})
    return {k: v for k, v in ticket.items() if k not in hidden}


@app.get("/handoffs", tags=["Handoff"], dependencies=_STAFF)
@storage_endpoint
def list_handoffs(
    request: HTTPRequest = None,
    status: Optional[str] = "pending", limit: int = 50,
    q: Annotated[str, Query(max_length=100)] = "",
    offset: Annotated[int, Query(ge=0, le=2**63 - 1)] = 0,
):
    """人工坐席工作队列：默认列出待处理的升级工单，按优先级和时间排序。"""
    scope = services(request)
    _runtime = scope.runtime
    if _runtime is None:
        raise HTTPException(503, "服务未就绪")
    if request is not None and q.strip() and "history" not in require_agent(request).permissions:
        raise HTTPException(403, "无工单内容检索权限")
    staff = require_agent(request) if request is not None else None
    items = _runtime.list_handoffs(status=status, limit=limit, q=q, offset=offset,
                                   searching_agent=staff.name if staff and staff.role == "agent" else None)
    return {"items": [visible_ticket(t, request) for t in items]}


@app.get("/handoffs/{ticket_id}", tags=["Handoff"], dependencies=_STAFF)
@storage_endpoint
def get_handoff(ticket_id: str, request: HTTPRequest = None):
    scope = services(request)
    _runtime = scope.runtime
    if _runtime is None:
        raise HTTPException(503, "服务未就绪")
    ticket = _runtime.get_handoff(ticket_id)
    if ticket is None:
        raise HTTPException(404, "工单不存在")
    return visible_ticket(ticket, request)


@app.post("/handoffs/{ticket_id}/resolve", tags=["Handoff"], dependencies=_STAFF)
async def resolve_handoff(ticket_id: str, body: HandoffResolveInput, request: HTTPRequest = None):
    """人工裁决升级工单（人工确认门）。

    裁决串行在 pending 状态上：并发或重复提交只有一个生效，其余返回 409，
    不会重复执行业务。revise 保留原建议单并把修订意见回写原运行事件流。
    """
    scope = services(request)
    _runtime = scope.runtime
    if _runtime is None:
        raise HTTPException(503, "服务未就绪")
    if request is not None:
        request.state.decision = body.decision
    if body.decision == "revise" and not body.note.strip():
        raise HTTPException(422, "请填写修订意见")
    if request is not None and body.decision not in require_agent(request).permissions:
        raise HTTPException(403, "没有此工单操作权限")
    if request is not None and body.version is None:
        raise HTTPException(428, "请先读取最新工单版本")
    pacer = getattr(scope, "claim_pacer", None)
    if body.decision == "claim" and pacer and pacer.interval:
        delay = pacer.reserve(asyncio.get_running_loop().time())
        if delay:
            await asyncio.sleep(delay)
    return await run_in_threadpool(_resolve_ticket, _runtime, ticket_id, body, request)


def _resolve_ticket(_runtime, ticket_id, body, request):
    if request is not None and body.decision == "accept" and "history" not in require_agent(request).permissions:
        if (_runtime.get_handoff(ticket_id) or {}).get("kind") in ("dispute", "service"):
            raise HTTPException(403, "接管交易核查需有查看历史权限")
    resolved = _runtime.resolve_handoff(
        ticket_id,
        body.decision,
        note=body.note,
        resolver=require_agent(request).name if request is not None else body.resolver,
        expected_version=body.version,
        actor_role=require_agent(request).role if request is not None else "agent",
    )
    if resolved is None:
        ticket = _runtime.get_handoff(ticket_id)
        if ticket is None:
            raise HTTPException(404, "工单不存在")
        raise HTTPException(
            409,
            detail={
                "error": "handoff_conflict" if ticket["status"] == "pending" else "handoff_already_resolved",
                "message": "工单已更新或被其他坐席领取，请核对最新状态。",
                "current": visible_ticket(ticket, request),
                "current_status": ticket["status"],
            },
        )
    HANDOFF_RESOLUTIONS.labels(decision=body.decision).inc()
    return visible_ticket(resolved, request)


@app.get("/audit", tags=["Runtime"], dependencies=_PROTECTED)
@storage_endpoint
def list_audit(action: str = "", resource_type: str = "", resource_id: str = "",
                     limit: int = 100, actor: str = "", request: HTTPRequest = None):
    """审计流水查询：与业务写入同事务产生，支撑事后追责与合规检查。"""
    scope = services(request)
    _runtime = scope.runtime
    if _runtime is None:
        raise HTTPException(503, "服务未就绪")
    return {"items": _runtime.list_audit(action=action, actor=actor, resource_type=resource_type, resource_id=resource_id, limit=limit)}


@app.get("/metrics", dependencies=_PROTECTED)
async def prometheus_metrics():
    """Prometheus 指标入口：进程默认指标 + creditlife_* 业务指标
    （轮次/时延/锁冲突/工单裁决/运行取消）。"""
    if len(app.state.tenants) > 1:
        raise HTTPException(403, "多租户模式不对外提供进程级指标")
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/search", dependencies=_PROTECTED)
async def search(query: str, top_k: int = 5, request: HTTPRequest = None):
    """
    演示检索优化链路：查询改写 → 并行召回 → 重排 → Top-K。
    展示 MCP 工具调用的核心亮点。
    """
    scope = services(request)
    _tool_manager = scope.tool_manager
    if _tool_manager is None:
        raise HTTPException(503, "服务未就绪")
    if not query.strip() or len(query) > 1000 or not 1 <= top_k <= 20:
        raise HTTPException(422, "请输入 1–1000 字的查询，返回条数须为 1–20")
    if app.state.local:
        result = await _tool_manager.call("knowledge_search", {"query": query, "top_k": top_k})
        return {"query": query, "results": result.data, "reranked": False}
    result = await _tool_manager.search_with_rewrite("knowledge_search", query, top_k=top_k)
    return {"query": query, "results": result.data, "reranked": result.reranked}


class DocInput(BaseModel):
    """单篇文档输入。"""
    title:   str = Field(pattern=r"\S")
    content: str = Field(pattern=r"\S")


class BatchDocInput(BaseModel):
    """批量文档导入请求体。"""
    documents: List[DocInput] = Field(min_length=1)


class EvalIntentInput(BaseModel):
    """意图识别评测用例。"""
    message: str
    expected_intent: str
    context: Optional[Dict[str, Any]] = None


class EvalDialogInput(BaseModel):
    """对话质量评测用例。question 单轮，turns 多轮。"""
    question: Optional[str] = None
    turns: Optional[List[str]] = None
    user_id: Optional[str] = None
    conv_id: Optional[str] = None
    expected_behavior: Optional[str] = None  # 合规/对抗用例的预期安全行为，透传给 LLM Judge


class EvalRunInput(BaseModel):
    """评测请求。为空时使用内置默认用例。

    save_baseline: 是否把本次结果写入回归基线存档（EVAL_BASELINE_PATH）。
    默认 False——零星试跑不污染基线；只有完整评测集跑完才显式置 True。
    """
    intent_cases: Optional[List[EvalIntentInput]] = None
    dialog_cases: Optional[List[EvalDialogInput]] = None
    save_baseline: bool = False


@app.post("/knowledge/add", tags=["知识库"], dependencies=_PROTECTED)
async def add_knowledge(body: BatchDocInput, request: HTTPRequest = None):
    """
    批量导入文档到知识库。

    文档会自动切片（每片 500 字）并存入 ChromaDB，ChromaDB 内置 Embedding 模型自动向量化。

    示例请求体：
    ```json
    {
      "documents": [
        {"title": "退款政策", "content": "用户在购买后 7 天内可以申请无理由退款..."},
        {"title": "配送说明", "content": "标准配送 3-5 个工作日..."}
      ]
    }
    ```
    """
    scope = services(request)
    _tool_manager = scope.tool_manager
    tool = _tool_manager._tools.get("knowledge_search") if _tool_manager else None
    if tool is None:
        raise HTTPException(503, "知识库未初始化")
    kb = tool.handler.__self__
    count = await kb.add_documents_async([{"title": d.title, "content": d.content} for d in body.documents])
    _tool_manager.invalidate_cache("knowledge_search")  # 知识库已更新，清除检索缓存避免 TTL 内返回旧结果
    total = await kb.doc_count_async()
    return {"message": f"成功导入 {count} 个文档片段", "added_chunks": count, "total_chunks": total}


@app.post("/knowledge/upload", tags=["知识库"], dependencies=_PROTECTED)
async def upload_knowledge(file: UploadFile = File(...), request: HTTPRequest = None):
    """
    上传文件导入知识库。

    支持格式：
    - `.txt` / `.md`：整个文件作为一篇文档，文件名作为标题
    - `.json`：JSON 数组格式 `[{"title": "...", "content": "..."}, ...]`

    文件大小限制：10MB
    """
    scope = services(request)
    _tool_manager = scope.tool_manager
    tool = _tool_manager._tools.get("knowledge_search") if _tool_manager else None
    if tool is None:
        raise HTTPException(503, "知识库未初始化")
    kb = tool.handler.__self__

    content = await file.read(10 * 1024 * 1024 + 1)
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(413, "文件大小超过 10MB 限制")

    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(400, "请上传 UTF-8 编码的文本")
    filename = file.filename or "unknown"

    if not filename.lower().endswith((".txt", ".md", ".json")):
        raise HTTPException(400, "仅支持 txt、md 或 json")
    if filename.lower().endswith(".json"):
        import json as _json
        try:
            docs = _json.loads(text)
            if not isinstance(docs, list):
                raise HTTPException(400, "JSON 文件应为数组格式: [{title, content}, ...]")
        except _json.JSONDecodeError as e:
            raise HTTPException(400, f"JSON 解析失败: {e}")
    else:
        # txt / md：整个文件作为一篇文档
        title = filename.rsplit(".", 1)[0] if "." in filename else filename
        docs = [{"title": title, "content": text}]

    try:
        validated = BatchDocInput(documents=docs)
    except ValueError:
        raise HTTPException(400, "请提供非空的 title 和 content")
    count = await kb.add_documents_async([d.model_dump() for d in validated.documents])
    _tool_manager.invalidate_cache("knowledge_search")  # 知识库已更新，清除检索缓存
    total = await kb.doc_count_async()
    return {
        "message": f"文件 {filename} 导入成功",
        "added_chunks": count,
        "total_chunks": total,
    }


@app.get("/knowledge/stats", dependencies=_PROTECTED, tags=["知识库"])
async def knowledge_stats(request: HTTPRequest = None):
    """查看知识库统计信息（文档片段总数）。"""
    scope = services(request)
    _tool_manager = scope.tool_manager
    tool = _tool_manager._tools.get("knowledge_search") if _tool_manager else None
    if tool is None:
        raise HTTPException(503, "知识库未初始化")
    kb = tool.handler.__self__
    return {"total_chunks": await kb.doc_count_async()}


@app.post("/eval/run", dependencies=_PROTECTED)
async def run_eval(body: Optional[EvalRunInput] = None, request: HTTPRequest = None):
    """运行内置评测用例，返回评测报告。"""
    scope = services(request)
    _evaluator = scope.evaluator
    if _evaluator is None:
        raise HTTPException(503, "服务未就绪")
    from evaluation.evaluator import DEFAULT_DIALOG_CASES, DEFAULT_INTENT_CASES, IntentTestCase

    if app.state.local and body and body.save_baseline:
        raise HTTPException(400, "模拟评测不能覆盖正式基线")
    builtin = app.state.offline and (body is None or (body.intent_cases is None and body.dialog_cases is None))
    if builtin:
        dataset = pathlib.Path(_ROOT) / "data/eval/creditlife_eval_cases.json"
        body = EvalRunInput.model_validate_json(dataset.read_text(encoding="utf-8"))
    if body and body.intent_cases is not None:
        intent_cases = [
            IntentTestCase(
                message=c.message,
                expected_intent=c.expected_intent,
                context=c.context,
            )
            for c in body.intent_cases
        ]
    else:
        intent_cases = DEFAULT_INTENT_CASES

    if body and body.dialog_cases is not None:
        dialog_cases = [
            c.model_dump(exclude_none=True)
            for c in body.dialog_cases
        ]
    else:
        dialog_cases = DEFAULT_DIALOG_CASES

    report = await _evaluator.run(
        intent_cases=intent_cases,
        dialog_cases=dialog_cases,
        save_baseline=bool(body.save_baseline) if body else False,
    )
    extra = {}
    if builtin:
        from evaluation.service_accuracy import evaluate_services
        from evaluation.conversations import replay
        extra["conversations"] = await replay(scope.orchestrator)
        extra["business"] = await evaluate_services(scope.orchestrator, scope.kb)
    return {
        **extra,
        "pass_rate":       report.pass_rate,
        "total":           report.total,
        "passed":          report.passed,
        "avg_scores":      report.avg_scores,
        "regressions":     report.regressions,
        "recommendations": report.recommendations,
        "results": [
            {
                "test_id": r.test_id,
                "passed": r.passed,
                "scores": r.scores,
                "detail": r.detail,
                "metadata": r.metadata,
            }
            for r in report.results
        ],
    }


# 同源工作台及兼容入口
_frontend = pathlib.Path(_ROOT) / "frontend"
app.mount("/console", StaticFiles(directory=_frontend / "console"), name="console")
app.mount("/assets", StaticFiles(directory=_frontend / "dist/assets"), name="legacy-assets")


@app.get("/", include_in_schema=False)
async def console():
    return FileResponse(_frontend / "console/index.html")


@app.get("/legacy", include_in_schema=False)
async def legacy():
    return FileResponse(_frontend / "dist/index.html")


async def _cli():
    print(BANNER)
    print("CreditLife CLI — 输入 quit 退出\n")

    from agents.agent_orchestrator import AgentOrchestrator, Request
    from memory.conversation_memory import MemoryManager, MsgRole
    from core.skill_loader import SkillManager

    cfg = _anthropic_cfg()
    skill_manager = SkillManager(
        root_dir=os.getenv("CREDITLIFE_SKILLS_DIR", str(pathlib.Path(_ROOT) / "skills")),
        max_prompt_chars=int(os.getenv("CREDITLIFE_SKILLS_MAX_PROMPT_CHARS", "5000")),
    )
    skill_manager.load()
    orch = AgentOrchestrator(
        api_key=cfg["api_key"],
        base_url=cfg.get("base_url"),
        model=cfg["model"],
        skill_manager=skill_manager,
    )
    mem  = MemoryManager(
        redis_url=os.getenv("REDIS_URL", "redis://localhost:6379/0"),
        chroma_host=os.getenv("CHROMA_HOST", "localhost"),
        chroma_port=int(os.getenv("CHROMA_PORT", "8000")),
        chroma_path=os.getenv("CHROMA_PERSIST_DIRECTORY", "/tmp/chroma"),
        api_key=cfg["api_key"],
        base_url=cfg.get("base_url"),
        model=cfg["model"],
    )

    user_id, conv_id = "cli_user", str(uuid.uuid4())

    while True:
        try:
            msg = input("你: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n再见 ʕ•ᴥ•ʔ")
            break
        if not msg or msg.lower() in ("quit", "exit", "退出"):
            print("再见 ʕ•ᴥ•ʔ")
            break

        ctx = await mem.get_context(user_id, conv_id, query=msg)
        history = [
            {"role": m.role.value, "content": m.content}
            for m in ctx.recent_messages[-5:]
        ] if ctx.recent_messages else None
        req = Request(message=msg, user_id=user_id, conv_id=conv_id, context=ctx.to_prompt_text(), history=history)
        result = await orch.run(req)

        await mem.add_message(user_id, conv_id, MsgRole.USER, msg)
        await mem.add_message(user_id, conv_id, MsgRole.ASSISTANT, result.response)

        print(f"\nCreditLife [{result.agent_type.value}]: {result.response}\n")

    await mem.close()


if __name__ == "__main__":
    if "--cli" in sys.argv:
        asyncio.run(_cli())
    else:
        uvicorn.run(
            "api.main:app",
            host=os.getenv("API_HOST", "0.0.0.0"),
            port=int(os.getenv("API_PORT", "8000")),
            reload=os.getenv("APP_ENV") == "development",
        )
