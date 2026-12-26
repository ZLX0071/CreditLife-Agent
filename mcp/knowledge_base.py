"""
RAG 知识库 —— 基于 ChromaDB 的真实检索实现。

功能：
  1. 文档导入：将文本切片后存入 ChromaDB（自动生成 Embedding）
  2. 语义检索：根据 query 从知识库中检索最相关的文档片段
  3. 与 MCP 工具框架集成：作为 knowledge_search 工具的真实 handler

ChromaDB 在这里的角色：
  - memory/ 中用于存储对话记忆（情景记忆 + 用户画像）
  - 这里用于存储知识库文档（RAG 检索）
  两者是不同的 collection，互不干扰。
"""
import asyncio
import hashlib
import json
import logging
import pathlib
import re
import sqlite3
from collections import Counter
from contextlib import closing
from threading import Lock
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


class KnowledgeBase:
    """
    基于 ChromaDB 的 RAG 知识库。

    ChromaDB 内置了 Embedding 模型（all-MiniLM-L6-v2），
    调用 add() 时自动生成向量，query() 时自动做语义匹配。
    不需要额外调用 Anthropic Embeddings API。
    """

    COLLECTION_NAME = "knowledge_base"

    def __init__(
        self,
        chroma_host: str = "localhost",
        chroma_port: int = 8000,
        chroma_path: str = "./data/chroma",
        tenant: str = "default",
    ):
        import chromadb

        # 优先连接独立 ChromaDB 服务（服务端内置 embedding 模型，客户端无需下载）
        self._use_server = False
        try:
            # HttpClient 默认也会初始化 ChromaDB telemetry；显式关闭避免 posthog 兼容性错误日志。
            self._client = chromadb.HttpClient(
                host=chroma_host,
                port=chroma_port,
                settings=chromadb.Settings(anonymized_telemetry=False),
            )
            self._client.heartbeat()
            self._use_server = True
            logger.info(f"知识库 ChromaDB 已连接: {chroma_host}:{chroma_port}")
        except Exception:
            logger.info(f"知识库 ChromaDB 服务不可用，使用本地模式: {chroma_path}")
            self._client = chromadb.PersistentClient(
                path=chroma_path,
                settings=chromadb.Settings(anonymized_telemetry=False),
            )

        # 使用服务端时不传 embedding_function，让服务端处理
        # 本地模式时也不传，使用 ChromaDB 默认的（会触发模型下载）
        self._collection = self._client.get_or_create_collection(
            name=self.COLLECTION_NAME if tenant == "default" else f"knowledge_{tenant}_docs",
            metadata={"description": "CreditLife RAG 知识库"},
        )

        # 如果知识库为空，导入默认文档
        if self._collection.count() == 0:
            self._load_default_docs()

    # ── 文档管理 ──────────────────────────────────────────────────────────────

    def add_documents(self, documents: List[Dict[str, str]]) -> int:
        """
        批量导入文档到知识库。

        documents 格式: [{"title": "...", "content": "..."}, ...]
        长文档会自动切片（每片 500 字）。
        """
        ids, docs, metas = [], [], []
        seen = set()

        for doc in documents:
            title   = doc.get("title", "")
            content = doc.get("content", "")
            chunks  = self._chunk_text(content, chunk_size=500)

            for i, chunk in enumerate(chunks):
                doc_id = hashlib.md5(f"{title}_{i}_{chunk[:50]}".encode()).hexdigest()
                if doc_id in seen:
                    continue
                seen.add(doc_id)
                ids.append(doc_id)
                docs.append(chunk)
                metas.append({"title": title, "chunk_index": i, "total_chunks": len(chunks)})

        if ids:
            # ChromaDB 会自动生成 Embedding
            self._collection.upsert(ids=ids, documents=docs, metadatas=metas)
            logger.info(f"知识库导入 {len(ids)} 个文档片段")

        return len(ids)

    async def add_documents_async(self, documents: List[Dict[str, str]]) -> int:
        """异步导入文档；ChromaDB 客户端为同步实现，因此放入线程池执行。"""
        return await asyncio.to_thread(self.add_documents, documents)

    def search(self, query: str, top_k: int = 5) -> List[Dict[str, Any]]:
        """
        语义检索：根据 query 返回最相关的文档片段。

        ChromaDB 内部自动将 query 转为向量，与存储的文档向量做余弦相似度匹配。
        """
        if not query.strip() or top_k <= 0:
            return []
        results = self._collection.query(
            query_texts=[query],
            n_results=top_k,
        )

        items = []
        if results["documents"] and results["documents"][0]:
            for doc, meta, dist in zip(
                results["documents"][0],
                results["metadatas"][0],
                results["distances"][0],
            ):
                items.append({
                    "title":    meta.get("title", ""),
                    "content":  doc,
                    "score":    round(1.0 - dist, 4),  # ChromaDB 返回距离，转为相似度
                    "chunk":    meta.get("chunk_index", 0),
                })

        return items

    async def search_async(self, query: str, top_k: int = 5) -> List[Dict[str, Any]]:
        """异步检索；ChromaDB 客户端为同步实现，因此放入线程池执行。"""
        return await asyncio.to_thread(self.search, query, top_k)

    @property
    def doc_count(self) -> int:
        return self._collection.count()

    async def doc_count_async(self) -> int:
        """异步获取文档片段数量。"""
        return await asyncio.to_thread(lambda: self.doc_count)

    # ── MCP 工具 handler ─────────────────────────────────────────────────────

    async def search_handler(self, params: Dict[str, Any], context: Any) -> List[Dict]:
        """
        作为 MCP 工具的 handler 注册。

        MCPToolManager.register(Tool(
            name="knowledge_search",
            handler=kb.search_handler,
            ...
        ))
        """
        query = params.get("query", "")
        top_k = params.get("top_k", 5)
        return await self.search_async(query, top_k=top_k)

    # ── 内部方法 ──────────────────────────────────────────────────────────────

    def _chunk_text(self, text: str, chunk_size: int = 500) -> List[str]:
        """将长文本按 chunk_size 切片，保留语义完整性（按句号/换行切分）。"""
        if chunk_size < 1:
            raise ValueError("chunk_size must be positive")
        chunks = []
        start = 0
        while start < len(text):
            end = start + chunk_size
            if end < len(text):
                boundary = max(text.rfind(c, start, end) for c in "。！？\n")
                if boundary >= start:
                    end = boundary + 1
            chunk = text[start:end]
            if chunk.strip():
                chunks.append(chunk)
            start = end
        return chunks

    def _load_default_docs(self) -> None:
        """
        知识库为空时导入种子文档。

        文档从种子目录（KNOWLEDGE_SEED_DIR，默认 /app/data/demo_docs）读取，
        支持 .md（整篇一篇文档，标题取文件名）与 .json（[{"title", "content"}] 列表）。
        业务语料与代码分离：换业务场景只需替换种子目录内容，不改代码。
        目录不存在或为空时保持空知识库，由业务侧通过 /knowledge/upload 显式灌入。
        """
        import os

        seed_dir = pathlib.Path(os.getenv("KNOWLEDGE_SEED_DIR", pathlib.Path(__file__).resolve().parents[1] / "data/demo_docs"))
        default_docs: List[Dict[str, str]] = []

        if seed_dir.is_dir():
            for md_path in sorted(seed_dir.glob("*.md")):
                try:
                    content = md_path.read_text(encoding="utf-8").strip()
                    if content:
                        default_docs.append({"title": md_path.stem, "content": content})
                except Exception as ex:
                    logger.warning(f"读取种子文档失败 {md_path.name}: {ex}")
            for json_path in sorted(seed_dir.glob("*.json")):
                try:
                    items = json.loads(json_path.read_text(encoding="utf-8"))
                    for item in items if isinstance(items, list) else []:
                        if isinstance(item, dict) and all(
                            isinstance(item.get(key), str) and item[key].strip()
                            for key in ("title", "content")
                        ):
                            default_docs.append({"title": item["title"], "content": item["content"]})
                except Exception as ex:
                    logger.warning(f"读取种子文档失败 {json_path.name}: {ex}")

        if not default_docs:
            logger.warning(f"种子目录无可用文档 ({seed_dir})，知识库保持为空")
            return

        self.add_documents(default_docs)
        logger.info(f"已从 {seed_dir} 导入默认知识库: {len(default_docs)} 篇文档")


def _terms(text: str) -> set[str]:
    """中文连续二字词与英文/数字整词。过滤常见问句，避免只因“怎么”召回。"""
    terms = set()
    for token in re.findall(r"[一-鿿]+|[a-z0-9]+", text.casefold()):
        if token.isascii():
            terms.add(token)
        else:
            terms.update(token[i:i + 2] for i in range(len(token) - 1))
    return terms - {"怎么", "如何", "什么", "可以", "请问", "办理", "我的", "是否", "演示"}


# Query-only expansions. Preserve original terms and avoid adding aliases to uploaded bodies.
_QUERY_ALIASES = (
    (r"手头紧|还不起|周转不开", "还款困难 协商还款"),
    (r"借.{0,5}钱.{0,10}(资料|材料|证明|准备)", "消费贷 收入证明 用途说明"),
    (r"(这月|这个月|卡上|本期).{0,8}(欠多少|还多少|多少钱)", "本月 已入账 应还"),
    (r"提前.{0,8}(还清|还完|结清)", "提前结清 剩余本金"),
    (r"没刷过|被别人刷|没买过|不认识的消费", "盗刷 争议交易"),
    (r"末笔|末期|尾款|最后一笔", "还款计划 尾差 最后一期"),
    (r"(晚|迟|拖).{0,8}(记录|征信|报送)", "逾期记录 报送结果 宽限期"),
    (r"(消费贷|贷款).{0,10}(结果|到哪|几时|进度)", "贷款进度 审批结果 到账时间"),
)


def query_terms(query):
    compact = re.sub(r"[\W_]+", "", query)
    terms = _terms(query)
    for pattern, expansion in _QUERY_ALIASES:
        if re.search(pattern, compact):
            terms.update(_terms(expansion))
    return terms


class OfflineKnowledgeBase(KnowledgeBase):
    """Local index with optional per-tenant SQLite overrides shared by workers."""

    def __init__(self, db_path=None, *, store=None):
        self._store = None
        self._db = None
        self._lock = Lock()
        self._documents = {}
        self._load_default_docs()

        self._store = store
        self._db = db_path
        if self._db:
            with closing(sqlite3.connect(self._db)) as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS local_docs(title TEXT PRIMARY KEY, content TEXT NOT NULL)")

    def _snapshot(self):
        with self._lock:
            current = self._documents.copy()
        if self._db:
            with closing(sqlite3.connect(self._db)) as conn:
                rows = conn.execute("SELECT title,content FROM local_docs ORDER BY title").fetchall()
            for title, body in rows:
                current[title] = self._index(title, body)
        if self._store is not None:
            for title, body in self._store.load_docs():
                current[title] = self._index(title, body)
        return current

    def _index(self, title, body):
        return [(chunk, _terms(chunk), _terms(title + " " + chunk.splitlines()[0]))
                for chunk in self._chunk_text(body)]

    def add_documents(self, documents: List[Dict[str, str]]) -> int:
        docs = {d["title"].strip(): d["content"] for d in documents
                if d["title"].strip() and d["content"].strip()}
        updates = {title: self._index(title, content) for title, content in docs.items()}
        if self._store is not None:
            self._store.save_docs(docs)
        elif self._db:
            with closing(sqlite3.connect(self._db)) as conn, conn:
                conn.executemany("INSERT OR REPLACE INTO local_docs VALUES(?,?)", docs.items())
        else:
            with self._lock:
                self._documents.update(updates)
        return sum(map(len, updates.values()))

    @property
    def doc_count(self) -> int:
        return sum(map(len, self._snapshot().values()))

    def search(self, query: str, top_k: int = 5) -> List[Dict[str, Any]]:
        terms = query_terms(query)
        if not terms or top_k <= 0:
            return []
        snapshot = list(self._snapshot().items())
        # 降低“信用卡”等高频词对业务主题的干扰。仅统计本次查询词。
        frequency = Counter(term for _, chunks in snapshot for _, body, heading in chunks
                            for term in terms & (body | heading))
        weights = {term: 1 / (1 + count) for term, count in frequency.items()}
        total = sum(weights.values())
        items = []
        for title, chunks in snapshot:
            for i, (chunk, body, heading) in enumerate(chunks):
                hits = terms & (body | heading)
                if hits:
                    score = sum(weights[t] * (1.5 if t in heading else 1) for t in hits) / (1.5 * total)
                    items.append({"title": title, "content": chunk,
                                  "score": round(score, 4), "chunk": i})
        return sorted(items, key=lambda item: -item["score"])[:top_k]
