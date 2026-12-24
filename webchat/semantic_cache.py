"""语义缓存：RAG 高频问句秒回 + 省钱（P6）。

RAG 模式在检索前先查 ``query_cache``：命中（相似问题已有答案）就直接返回
缓存答案，跳过检索 + LLM（SSE 状态标注「缓存命中」）。答案带原引用，前端
与正常回答同一渲染路径。

匹配策略（诚实面对当前 mock 向量的现状）：
  1. 精确归一化匹配：去空白/标点/大小写后全等；
  2. trigram 相似度 ≥ 阈值（默认 0.92，``WEBCHAT_SEMANTIC_CACHE_THRESHOLD``）。
     PostgreSQL 用 pg_trgm 的 ``similarity()``；SQLite 用同构的字符三元组
     Jaccard（与 pg_trgm 的集合定义一致，数值略有出入，阈值语义对齐）；
  3. 向量语义匹配：等真实 embedding 上线后启用——``semantic_cache_lookup``
     预留 ``query_vector`` 接口（``_vector_candidates`` 目前恒为空）。

存储：``query_cache(query_norm, kb_id, ...)``，其中 ``query_norm`` 是
``cache_query()`` 产出的“归一化问句 + answer_version”版本化键；DDL 在本模块内惰性创建（SQLite）。PostgreSQL
不做运行时 DDL（运行时角色无 DDL 权限），表由 owner 预建：

    CREATE EXTENSION IF NOT EXISTS pg_trgm;
    CREATE TABLE IF NOT EXISTS query_cache (
        query_norm     TEXT    NOT NULL,
        kb_id          TEXT    NOT NULL,
        answer         TEXT    NOT NULL,
        citations_json TEXT    NOT NULL DEFAULT '[]',
        model          TEXT    NOT NULL DEFAULT '',
        created_at     TEXT    NOT NULL,
        hit_count      INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (query_norm, kb_id)
    );
    CREATE INDEX IF NOT EXISTS idx_query_cache_kb
        ON query_cache(kb_id, created_at);
    CREATE INDEX IF NOT EXISTS idx_query_cache_trgm
        ON query_cache USING gin (query_norm gin_trgm_ops);

失效：答案 7 天过期（``WEBCHAT_SEMANTIC_CACHE_TTL_DAYS``）；KB reindex /
文档增删清空对应 ``kb_id`` 的缓存（钩子挂在 ``webchat/knowledge.py`` 的
``reindex`` / ``ingest_file`` / ``delete_document``）。

只缓存 RAG 模式的成功回答（有引用，且引用全部来自 KB 文档）。agent 模式、
无证据弃答（abstention）、通用知识兜底、引用含会话记忆（history）或联网
证据（web）的答案一律不缓存——后两者跨用户/时效不安全。命中与写入各记
audit（``event_type=semantic_cache``，只记摘要与计数，不落问答原文）。

开关：``WEBCHAT_SEMANTIC_CACHE=1``（默认开）；关闭时零开销（不连库）。
任何缓存故障都静默降级为未命中，绝不阻塞问答主流程。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .db import connect
from .observability import AuditLog
from .util import iso, utcnow

LOG = logging.getLogger("webchat.semantic_cache")

ENABLED_ENV = "WEBCHAT_SEMANTIC_CACHE"
THRESHOLD_ENV = "WEBCHAT_SEMANTIC_CACHE_THRESHOLD"
TTL_ENV = "WEBCHAT_SEMANTIC_CACHE_TTL_DAYS"

DEFAULT_ENABLED = True
DEFAULT_THRESHOLD = 0.92
DEFAULT_TTL_DAYS = 7.0
# Composed answers changed in the answer-composition revision.  Bumping this
# version changes every cache key, so legacy fragment answers cannot be hit.
ANSWER_VERSION = "v2"

# 单条缓存的引用 JSON 上限（正常 ~2KB；防御性拒绝超长异常值）
MAX_CITATIONS_JSON = 65536
# SQLite 相似度扫描的安全上界（PG 走 trgm 索引不受此限）
MAX_SCAN_ROWS = 2000

_COLUMNS = "query_norm, answer, citations_json, model, created_at, hit_count"

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS query_cache (
    query_norm     TEXT    NOT NULL,
    kb_id          TEXT    NOT NULL,
    answer         TEXT    NOT NULL,
    citations_json TEXT    NOT NULL DEFAULT '[]',
    model          TEXT    NOT NULL DEFAULT '',
    created_at     TEXT    NOT NULL,
    hit_count      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (query_norm, kb_id)
)
"""
_CREATE_INDEX = "CREATE INDEX IF NOT EXISTS idx_query_cache_kb ON query_cache(kb_id, created_at)"

_EXACT_SQL = (
    f"SELECT {_COLUMNS} FROM query_cache "
    "WHERE kb_id = ? AND query_norm = ? AND created_at >= ?"
)
_TRGM_SQL = (
    f"SELECT {_COLUMNS}, similarity(query_norm, ?) AS sim "
    "FROM query_cache "
    "WHERE kb_id = ? AND created_at >= ? AND similarity(query_norm, ?) >= ? "
    "ORDER BY sim DESC LIMIT 1"
)
_SCAN_SQL = (
    f"SELECT {_COLUMNS} FROM query_cache "
    "WHERE kb_id = ? AND created_at >= ? LIMIT ?"
)
_BUMP_SQL = "UPDATE query_cache SET hit_count = hit_count + 1 WHERE query_norm = ? AND kb_id = ?"
_INSERT_SQL = (
    "INSERT INTO query_cache(query_norm, kb_id, answer, citations_json, model, created_at, hit_count) "
    "VALUES(?, ?, ?, ?, ?, ?, 0) "
    "ON CONFLICT(query_norm, kb_id) DO UPDATE SET "
    "answer = excluded.answer, citations_json = excluded.citations_json, "
    "model = excluded.model, created_at = excluded.created_at, hit_count = 0"
)
_PURGE_SQL = "DELETE FROM query_cache WHERE kb_id = ? AND created_at < ?"
_INVALIDATE_SQL = "DELETE FROM query_cache WHERE kb_id = ?"

_STRIP_RE = re.compile(r"[\W_]+", re.UNICODE)
_SUMMARY_WS_RE = re.compile(r"\s+")

# 惰性建表只需一次；按 db 路径去重，进程内生效
_ENSURED_LOCK = threading.Lock()
_ENSURED: set[str] = set()

# 同类故障只告警一次，避免刷屏
_WARNED: set[str] = set()
_WARNED_LOCK = threading.Lock()


def _warn_once(stage: str, exc: BaseException) -> None:
    with _WARNED_LOCK:
        if stage in _WARNED:
            return
        _WARNED.add(stage)
    LOG.warning(
        "semantic cache degraded at %s (falling back to no-cache): %s: %s",
        stage, type(exc).__name__, exc,
    )


def cache_enabled() -> bool:
    raw = os.getenv(ENABLED_ENV)
    if raw is None:
        return DEFAULT_ENABLED
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def similarity_threshold() -> float:
    raw = (os.getenv(THRESHOLD_ENV) or "").strip()
    if not raw:
        return DEFAULT_THRESHOLD
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_THRESHOLD
    if not 0.0 <= value <= 1.0:
        return DEFAULT_THRESHOLD
    return value


def ttl_days() -> float:
    raw = (os.getenv(TTL_ENV) or "").strip()
    if not raw:
        return DEFAULT_TTL_DAYS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TTL_DAYS
    return value if value > 0 else DEFAULT_TTL_DAYS


def normalize_query(text: str) -> str:
    """去空白/标点/大小写：只保留字母数字与 CJK，用于匹配键。"""
    return _STRIP_RE.sub("", text or "").casefold()


def cache_query(text: str) -> str:
    """Cache key scoped by answer format so old answers cannot be replayed."""
    return f"{normalize_query(text)}::answer-{ANSWER_VERSION}"


def _trigrams(text: str) -> set[str]:
    # 与 pg_trgm 一致：词首尾各补两个空格再切字符三元组
    padded = f"  {text}  "
    return {padded[i : i + 3] for i in range(len(padded) - 2)}


def _trigram_similarity(a: str, b: str) -> float:
    """pg_trgm similarity 的同构近似：共享三元组 / 并集三元组。"""
    left, right = _trigrams(a), _trigrams(b)
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _summarize(text: str, limit: int = 100) -> str:
    """Audit 只留可回放的标签，不留完整用户问句。"""
    value = _SUMMARY_WS_RE.sub(" ", (text or "").strip())
    return value[:limit] + ("…" if len(value) > limit else "")


def _connect(settings: Any):
    db_path = getattr(settings, "db_path", None)
    if db_path is None:
        raise RuntimeError("settings.db_path missing")
    return connect(Path(db_path))


def _ensure_table(conn: Any) -> None:
    if getattr(conn, "is_postgres", False):
        # PG：运行时角色无 DDL 权限。表/索引/pg_trgm 由 owner 预建（见模块 docstring）。
        return
    with conn:
        conn.execute(_CREATE_TABLE)
        conn.execute(_CREATE_INDEX)


def _ensure_table_once(settings: Any, conn: Any) -> None:
    key = str(getattr(settings, "db_path", ""))
    with _ENSURED_LOCK:
        if key in _ENSURED:
            return
        _ensure_table(conn)
        _ENSURED.add(key)


def _kb_identity(kb: Any) -> tuple[str, str]:
    info = getattr(kb, "info", None)
    kb_id = str(getattr(info, "id", "") or "")
    kb_name = str(getattr(info, "name", "") or "")
    return kb_id, kb_name


def _provider_model(kb: Any) -> str:
    provider = getattr(kb, "provider", None)
    kind = str(getattr(provider, "kind", "") or "")
    chat = getattr(provider, "chat", None)
    model = str(getattr(chat, "model", "") or "")
    return f"{kind}/{model}".strip("/") if (kind or model) else ""


def _audit(
    audit: Any,
    *,
    action: str,
    user: dict[str, Any] | None,
    conversation: dict[str, Any] | None,
    duration_ms: int,
    metadata: dict[str, Any],
) -> None:
    if audit is None:
        return
    try:
        audit.record(
            event_type="semantic_cache",
            component="semantic_cache",
            action=action,
            status="ok",
            duration_ms=max(0, int(duration_ms)),
            metadata=metadata,
            user_id=str((user or {}).get("id") or ""),
            conversation_id=str((conversation or {}).get("id") or ""),
        )
    except Exception:  # noqa: BLE001 - audit must never break the request
        LOG.debug("semantic cache audit write failed", exc_info=True)


def _row_to_hit(row: Any, *, match: str, similarity: float) -> dict[str, Any]:
    try:
        citations = json.loads(row["citations_json"] or "[]")
    except (TypeError, ValueError):
        citations = []
    return {
        "query_norm": str(row["query_norm"]),
        "answer": str(row["answer"] or ""),
        "citations": citations if isinstance(citations, list) else [],
        "model": str(row["model"] or ""),
        "created_at": str(row["created_at"] or ""),
        "hit_count": int(row["hit_count"] or 0),
        "match": match,
        "similarity": float(similarity),
    }


def _exact_row(conn: Any, query_norm: str, kb_id: str, cutoff: str) -> dict[str, Any] | None:
    row = conn.execute(_EXACT_SQL, (kb_id, query_norm, cutoff)).fetchone()
    return _row_to_hit(row, match="exact", similarity=1.0) if row is not None else None


def _trgm_row(
    conn: Any, query_norm: str, kb_id: str, cutoff: str, threshold: float
) -> dict[str, Any] | None:
    if getattr(conn, "is_postgres", False):
        try:
            row = conn.execute(
                _TRGM_SQL, (query_norm, kb_id, cutoff, query_norm, threshold)
            ).fetchone()
        except Exception as exc:  # noqa: BLE001 - pg_trgm 缺失时降级为精确匹配
            _warn_once("pg_trgm", exc)
            return None
        if row is not None:
            return _row_to_hit(row, match="trgm", similarity=float(row["sim"]))
        return None
    # SQLite：拉取本 KB 未过期条目，在 Python 里算同构三元组相似度
    rows = conn.execute(_SCAN_SQL, (kb_id, cutoff, MAX_SCAN_ROWS)).fetchall()
    best_row, best_sim = None, 0.0
    for row in rows:
        sim = _trigram_similarity(query_norm, str(row["query_norm"]))
        if sim > best_sim:
            best_row, best_sim = row, sim
    if best_row is not None and best_sim >= threshold:
        return _row_to_hit(best_row, match="trgm", similarity=best_sim)
    return None


def _vector_candidates(
    conn: Any, query_vector: list[float] | None, kb_id: str, cutoff: str
) -> list[Any]:
    """向量语义匹配接口：等真实 embedding 上线后实现（存 embedding 列 +
    余弦/点积近邻）。当前 mock 向量无语义，恒返回空，绝不启用假向量匹配。
    """
    if not query_vector:
        return []
    return []


def _bump_hit_count(conn: Any, query_norm: str, kb_id: str) -> None:
    with conn:
        conn.execute(_BUMP_SQL, (query_norm, kb_id))


def _age_seconds(created_at: str) -> float:
    try:
        dt = datetime.fromisoformat(created_at)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (utcnow() - dt).total_seconds())
    except (TypeError, ValueError):
        return 0.0


def _lookup_row(
    settings: Any, *, question: str, kb_id: str, query_vector: list[float] | None = None
) -> dict[str, Any] | None:
    query_norm = cache_query(question)
    if not query_norm:
        return None
    cutoff = iso(utcnow() - timedelta(days=ttl_days()))
    conn = None
    try:
        try:
            conn = _connect(settings)
        except Exception as exc:  # noqa: BLE001
            _warn_once("connect", exc)
            return None
        _ensure_table_once(settings, conn)
        hit = _exact_row(conn, query_norm, kb_id, cutoff)
        if hit is None:
            # 预留的向量接口（当前恒空，见 _vector_candidates）
            for row in _vector_candidates(conn, query_vector, kb_id, cutoff):
                candidate = _row_to_hit(row, match="vector", similarity=1.0)
                if candidate is not None:
                    hit = candidate
                    break
        if hit is None:
            hit = _trgm_row(conn, query_norm, kb_id, cutoff, similarity_threshold())
        if hit is None:
            return None
        _bump_hit_count(conn, hit["query_norm"], kb_id)
        hit["hit_count"] += 1
        return hit
    except Exception as exc:  # noqa: BLE001 - 缓存故障一律按未命中处理
        _warn_once("lookup", exc)
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


def semantic_cache_lookup(
    settings: Any,
    *,
    question: str,
    kb: Any,
    user: dict[str, Any] | None = None,
    conversation: dict[str, Any] | None = None,
    audit: Any = None,
    query_vector: list[float] | None = None,
):
    """查缓存；命中返回可直接使用的 AgentResult，未命中返回 None。

    agent.py 的 RAG 分支入口调用（mode/imported_agent/live 已在上游判定）。
    """
    if not cache_enabled():
        return None
    kb_id, kb_name = _kb_identity(kb)
    if not kb_id:
        return None
    started = time.perf_counter()
    hit = _lookup_row(settings, question=question, kb_id=kb_id, query_vector=query_vector)
    if hit is None:
        return None
    elapsed_ms = int((time.perf_counter() - started) * 1000)

    # 延迟导入避免与 webchat.agent 的模块级循环
    from .agent import AgentResult, _step

    age = _age_seconds(hit["created_at"])
    match = hit["match"]
    if match == "exact":
        detail = "完全相同的问题已有答案，跳过检索与生成"
    elif match == "vector":
        detail = "语义相同的问题已有答案，跳过检索与生成"
    else:
        detail = f"相似问题已有答案（相似度 {hit['similarity']:.2f}），跳过检索与生成"
    result = AgentResult(
        answer=hit["answer"],
        citations=list(hit["citations"]),
        trace=[
            _step(
                "缓存命中",
                detail,
                kind="check",
                duration_ms=elapsed_ms,
                data={
                    "match": match,
                    "similarity": round(hit["similarity"], 4),
                    "hit_count": hit["hit_count"],
                    "model": hit["model"],
                    "age_seconds": int(age),
                },
                logic=(
                    "问题归一化（去空白/标点/大小写）后先查 query_cache："
                    "精确全等或 trigram 相似度 ≥ 阈值即复用既有答案与引用，"
                    "跳过检索与 LLM 生成；按 kb_id 隔离，7 天过期。"
                ),
                code=(
                    "q = normalize(question)\n"
                    "hit = cache.get(q, kb_id)  # exact | trgm >= 0.92\n"
                    "if hit: return hit.answer, hit.citations"
                ),
            )
        ],
        engine="local",
        mode="rag",
        meta={
            "answer_mode": "cache",
            "cache_hit": True,
            "cache": {
                "hit": True,
                "match": match,
                "similarity": round(hit["similarity"], 4),
                "hit_count": hit["hit_count"],
                "model": hit["model"],
                "age_seconds": int(age),
                "detail": detail,
            },
            "kb_id": kb_id,
            "kb_name": kb_name,
        },
    )
    _audit(
        audit,
        action="hit",
        user=user,
        conversation=conversation,
        duration_ms=elapsed_ms,
        metadata={
            "kb_id": kb_id,
            "match": match,
            "similarity": round(hit["similarity"], 4),
            "hit_count": hit["hit_count"],
            "model": hit["model"],
            "question_summary": _summarize(question),
        },
    )
    return result


def _cacheable_result(result: Any, memories: list[Any] | None) -> bool:
    """只缓存 RAG 模式的成功回答（有引用且引用全部来自 KB 文档）。"""
    if result is None:
        return False
    if str(getattr(result, "mode", "") or "") != "rag":
        return False  # agent 模式不缓存
    answer = str(getattr(result, "answer", "") or "").strip()
    citations = list(getattr(result, "citations", []) or [])
    if not answer or not citations:
        return False  # 弃答/无引用不缓存
    meta = getattr(result, "meta", {}) or {}
    answer_mode = str(meta.get("answer_mode") or "")
    if answer_mode in {"no-answer", "error"}:
        return False  # 无证据弃答不缓存
    if memories:
        # 用户记忆参与生成的答案可能携带个人偏好，不跨用户复用
        return False
    for citation in citations:
        if str((citation or {}).get("source_type") or "kb") != "kb":
            return False  # 会话记忆（history）/联网（web）引用不进缓存
    return True


def semantic_cache_store(
    settings: Any,
    *,
    question: str,
    kb: Any,
    result: Any,
    memories: list[Any] | None = None,
    user: dict[str, Any] | None = None,
    conversation: dict[str, Any] | None = None,
    audit: Any = None,
) -> bool:
    """RAG 成功回答写入缓存；返回是否写入。失败静默（不阻塞主流程）。"""
    if not cache_enabled() or not _cacheable_result(result, memories):
        return False
    kb_id, _kb_name = _kb_identity(kb)
    if not kb_id:
        return False
    query_norm = cache_query(question)
    if not query_norm:
        return False
    citations_json = json.dumps(
        list(result.citations), ensure_ascii=False, separators=(",", ":")
    )
    if len(citations_json) > MAX_CITATIONS_JSON:
        return False
    model = _provider_model(kb)
    started = time.perf_counter()
    conn = None
    try:
        try:
            conn = _connect(settings)
        except Exception as exc:  # noqa: BLE001
            _warn_once("connect", exc)
            return False
        _ensure_table_once(settings, conn)
        with conn:
            # 顺手清掉本 KB 已过期条目，缓存表保持有界
            conn.execute(_PURGE_SQL, (kb_id, iso(utcnow() - timedelta(days=ttl_days()))))
            conn.execute(
                _INSERT_SQL,
                (query_norm, kb_id, str(result.answer), citations_json, model, iso()),
            )
    except Exception as exc:  # noqa: BLE001 - 写缓存失败不影响回答
        _warn_once("store", exc)
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
    _audit(
        audit,
        action="write",
        user=user,
        conversation=conversation,
        duration_ms=int((time.perf_counter() - started) * 1000),
        metadata={
            "kb_id": kb_id,
            "model": model,
            "citations": len(result.citations),
            "question_summary": _summarize(question),
        },
    )
    return True


def semantic_cache_invalidate(
    settings: Any,
    kb_id: str,
    *,
    reason: str = "reindex",
    audit: Any = None,
) -> int:
    """清空某个 KB 的缓存（reindex/文档变更钩子调用）；返回删除行数。"""
    if not cache_enabled():
        return 0
    kb_id = str(kb_id or "").strip()
    if not kb_id:
        return 0
    conn = None
    try:
        try:
            conn = _connect(settings)
        except Exception as exc:  # noqa: BLE001
            _warn_once("connect", exc)
            return 0
        _ensure_table_once(settings, conn)
        with conn:
            cursor = conn.execute(_INVALIDATE_SQL, (kb_id,))
        removed = int(getattr(cursor, "rowcount", 0) or 0)
    except Exception as exc:  # noqa: BLE001
        _warn_once("invalidate", exc)
        return 0
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
    if removed:
        if audit is None:
            # 钩子调用方（knowledge.py）不携带 audit 实例，就地补一个轻量记录器
            audit = AuditLog(Path(getattr(settings, "db_path", "") or ""))
        _audit(
            audit,
            action="invalidate",
            user=None,
            conversation=None,
            duration_ms=0,
            metadata={"kb_id": kb_id, "removed": removed, "reason": reason},
        )
    return removed
