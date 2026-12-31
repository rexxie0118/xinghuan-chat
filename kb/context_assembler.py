"""Task-aware assembly for knowledge, memory, state, and history context.

The assembler owns *selection and priority*. Fetchers still own retrieval, and
``kb.context_budget`` remains the only token-packing primitive.  Consumers get
one deterministic object that can be audited without persisting prompt text.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from kb.context_budget import ContextBudget, Section, estimate_tokens
from kb.audit import record_corrective_events
from kb.rag import enabled


FOLLOWUP_RE = re.compile(
    r"(它|他们|她们|这个|这些|那个|那些|上面|刚才|继续|还有|再说说)"
)
PREFERENCE_RE = __import__("re").compile(
    r"(我喜欢|我偏好|以后|叫我|简洁|简短|详细|偏好)"
)
HISTORY_RE = __import__("re").compile(
    r"(上次|之前|以前|上周|上个月|那天|当时|历史记录|上次会话)"
)
WEB_LOOKUP_RE = re.compile(r"(天气|气温|新闻|现在|最新|今天)")
DEFAULT_REBUILD_THRESHOLD = 3
MEMORY_TOOL_MAX_CALLS = 4
MEMORY_TOOL_MAX_CHARS = 1200
WEB_LOOKUP_TEXT = (
    "如需联网（天气/新闻/时效性事实），走 Agent 层调用 scripts/xh-web"
    "（weather|search|fetch 子命令）；RAG 直答不带联网能力。"
)

LOG = logging.getLogger(__name__)


def _re(query: str) -> bool:
    return bool(query and query.strip())


@dataclass
class SessionState:
    facts: dict[str, str] = field(default_factory=dict)
    topic: str = ""
    preferences: dict[str, str] = field(default_factory=dict)
    pending_persistence: list[dict[str, Any]] = field(default_factory=list)
    observed_questions: list[str] = field(default_factory=list)

    def public(self) -> dict[str, Any]:
        return {
            "facts": dict(self.facts),
            "topic": self.topic,
            "preferences": dict(self.preferences),
            "pending_persistence": len(self.pending_persistence),
        }


@dataclass
class FrozenMemorySnapshot:
    """A stable L0 prefix plus explicit changes since that prefix."""

    state: SessionState
    rebuild_threshold: int = DEFAULT_REBUILD_THRESHOLD
    prefix: str = ""
    version: str = ""
    changes: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.prefix:
            self.rebuild()

    @staticmethod
    def render_state(state: SessionState) -> str:
        values = [f"{key}={value}" for key, value in sorted(state.preferences.items())]
        values.extend(f"{key}={value}" for key, value in sorted(state.facts.items()))
        return "用户核心记忆快照：" + ("；".join(values) if values else "（暂无）")

    def rebuild(self) -> None:
        self.prefix = self.render_state(self.state)
        digest = hashlib.sha256(self.prefix.encode("utf-8")).hexdigest()[:16]
        self.version = f"v1:{digest}"
        self.changes.clear()

    def apply_change(self, label: str, value: str) -> None:
        change = f"{label}={value}"
        if change not in self.changes:
            self.changes.append(change)
        if len(self.changes) >= max(1, int(self.rebuild_threshold)):
            self.rebuild()

    def render(self) -> str:
        return self.prefix

    def public(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "pending_changes": list(self.changes),
            "rebuild_threshold": int(self.rebuild_threshold),
        }


@dataclass
class SourceSpec:
    name: str
    label: str
    priority: int
    fetcher: Callable[[dict[str, Any]], list[dict[str, Any]] | dict[str, Any] | str]


@dataclass
class AssembledContext:
    question: str
    text: str
    report: Any
    sources_hit: list[str]
    signals: list[str]
    priorities: dict[str, int]
    source_items: dict[str, list[dict[str, Any]]]
    session_state: SessionState
    snapshot: FrozenMemorySnapshot
    settings: dict[str, Any] = field(default_factory=dict)

    def public(self) -> dict[str, Any]:
        return {
            "sources_hit": list(self.sources_hit),
            "signals": list(self.signals),
            "priorities": dict(self.priorities),
            "budget": self.report.public(),
            "session_state": self.session_state.public(),
            "snapshot": self.snapshot.public(),
            **self.settings,
        }


class ContextAssembler:
    """Register context sources and pack them by task signals."""

    def __init__(
        self,
        settings: Any,
        *,
        kb: Any | None = None,
        memory_store: Any | None = None,
        history_search: Callable[..., list[dict[str, Any]]] | None = None,
        summary_loader: Callable[[str], dict[str, Any] | None] | None = None,
        db_connector: Callable[[Any], Any] | None = None,
        candidate_extractor: Callable[[str], list[dict[str, Any]]] | None = None,
        chat_provider: Any | None = None,
    ) -> None:
        self.settings = settings
        self.kb = kb
        self.memory_store = memory_store
        self.history_search = history_search
        self.summary_loader = summary_loader
        self.db_connector = db_connector
        self.candidate_extractor = candidate_extractor
        self.chat_provider = chat_provider
        self._history_compact_meta: dict[str, Any] | None = None
        self._context_tree_meta: dict[str, Any] | None = None
        self.session_state = SessionState()
        self.snapshot = FrozenMemorySnapshot(self.session_state)
        self._sources: dict[str, SourceSpec] = {}
        self._retrieval_calls = 0
        self._register_sources()

    def _register_sources(self) -> None:
        self._sources = {
            "kb_evidence": SourceSpec(
                "kb_evidence", "知识库证据", 1, self._fetch_kb
            ),
            "org_overview": SourceSpec(
                "org_overview", "组织概览", 3, self._fetch_org_overview
            ),
            "user_memory": SourceSpec(
                "user_memory", "用户记忆", 2, self._fetch_user_memory
            ),
            "history_recent": SourceSpec(
                "history_recent", "近期历史", 3, self._fetch_recent_history
            ),
            "graph": SourceSpec("graph", "图谱", 4, self._fetch_graph),
            "memory_l1": SourceSpec("memory_l1", "会话目录", 4, self._fetch_memory_l1),
            "history_l2": SourceSpec(
                "history_l2", "历史原始证据", 4, self._fetch_history_l2
            ),
            "web_lookup": SourceSpec(
                "web_lookup", "联网能力说明", 6, self._fetch_web_lookup
            ),
        }

    # ------------------------------------------------------------- session

    def start_session(
        self,
        user: dict[str, Any] | None = None,
        conversation: dict[str, Any] | None = None,
        history: list[dict[str, str]] | None = None,
    ) -> SessionState:
        user_id = str((user or {}).get("id") or "")
        if user_id and self.memory_store is not None:
            for dimension in (
                "output_style", "language", "address", "detail_level",
                "format", "tools_pref", "general",
            ):
                try:
                    value = self.memory_store.get_preference(user_id, dimension)
                except Exception:
                    value = None
                if value:
                    self.session_state.preferences[dimension] = str(value)
            try:
                recalled = self.memory_store.list(user_id, limit=5, user=user)
            except TypeError:
                recalled = self.memory_store.list(user_id, limit=5)
            except Exception:
                recalled = []
            for item in recalled or []:
                if item.get("kind") == "preference":
                    continue
                if item.get("kind") == "fact" and item.get("predicate"):
                    key = str(item["predicate"])
                    self.session_state.facts.setdefault(key, str(item.get("object_text") or item.get("content") or ""))
        self.session_state.topic = " ".join(
            str(((history or [{}])[-1] if history else {}).get("content") or "").split()
        )[:160]
        self.snapshot.rebuild()
        return self.session_state

    def observe_question(
        self, question: str, *, conversation: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """Write user requests through to session state immediately.

        Persistent persistence is intentionally left to the Curator; failures
        therefore cannot affect the current turn.
        """
        normalized_question = " ".join(str(question or "").split())
        already_observed = normalized_question in self.session_state.observed_questions
        candidates = (
            [] if already_observed
            else list(self.candidate_extractor(question or ""))
            if self.candidate_extractor else []
        )
        for item in candidates:
            content = str(item.get("content") or "").strip()
            if not content:
                continue
            value = str(item.get("object_text") or content)
            if item.get("kind") == "preference":
                dimension = str(item.get("predicate") or "general")
                if dimension not in {
                    "output_style", "language", "address", "detail_level",
                    "format", "tools_pref", "general",
                }:
                    dimension = "general"
                self.session_state.preferences[dimension] = value
                self.snapshot.apply_change(dimension, value)
            elif item.get("predicate"):
                key = str(item["predicate"])
                self.session_state.facts[key] = value
                self.snapshot.apply_change(key, value)
            item = dict(item)
            item["source_conversation_id"] = str((conversation or {}).get("id") or "")
            self.session_state.pending_persistence.append(item)
        if self.session_state.topic != " ".join(str(question or "").split())[:160]:
            self.session_state.topic = " ".join(str(question or "").split())[:160]
        if normalized_question and normalized_question not in self.session_state.observed_questions:
            self.session_state.observed_questions.append(normalized_question)
        return self.session_state.pending_persistence

    # ------------------------------------------------------------- routing

    @staticmethod
    def signals_for(question: str, history: list[dict[str, str]] | None) -> list[str]:
        query = str(question or "").strip()
        signals: list[str] = []
        pronoun = bool(FOLLOWUP_RE.search(query))
        short = len(query) <= 18
        if (history and (pronoun or short)) or pronoun:
            signals.append("continuous_conversation")
        if PREFERENCE_RE.search(query):
            signals.append("user_preference")
        if HISTORY_RE.search(query):
            signals.append("history_recall")
        if WEB_LOOKUP_RE.search(query):
            signals.append("web_lookup")
        return signals

    @staticmethod
    def _route_priorities(signals: list[str]) -> dict[str, int]:
        priorities = {
            "kb_evidence": 1,
            "org_overview": 3,
            "user_memory": 2,
            "history_recent": 3,
            "graph": 4,
            "memory_l1": 4,
            "history_l2": 4,
            "web_lookup": 8,
            "web_fallback": 2,
        }
        if "continuous_conversation" in signals:
            priorities["history_recent"] = 1
        if "user_preference" in signals:
            priorities["user_memory"] = 1
        if "history_recall" in signals:
            priorities["memory_l1"] = 2
            priorities["history_l2"] = 2
            priorities["kb_evidence"] = 4
        if "web_lookup" in signals:
            priorities["web_lookup"] = 3
        return priorities

    def _fetch_web_lookup(self, _request: dict[str, Any]) -> dict[str, str]:
        return {"label": "联网能力说明", "text": WEB_LOOKUP_TEXT}

    def _fetch_web_fallback(self, request: dict[str, Any]) -> list[dict[str, Any]]:
        return list((request.get("result") or {}).get("web_evidence") or [])

    def _audit_corrective(self, request: dict[str, Any]) -> None:
        """Persist corrective metadata to the webchat audit ledger when available."""
        if not enabled("WEBCHAT_RAG_AUDIT", True):
            return
        result = request.get("result") or {}
        corrective = result.get("corrective") or {}
        events = [event for event in corrective.get("events") or [] if event.get("action") != "none"]
        if not events or corrective.get("audit_written"):
            return
        written = record_corrective_events(
            getattr(self.settings, "db_path", ""),
            events,
            user_id=str(request.get("user_id") or ""),
            conversation_id=str(request.get("conversation_id") or ""),
        )
        if written:
            corrective["audit_written"] = True

    # ------------------------------------------------------------ fetching

    def _fetch_kb(self, request: dict[str, Any]) -> list[dict[str, Any]]:
        result = request.get("result")
        if result is None and self.kb is not None:
            result = self.kb.retrieve(str(request.get("question") or ""))
        return list((result or {}).get("hits") or [])[:8]

    def _begin_tool_cycle(self) -> None:
        self._retrieval_calls = 0

    def _consume_retrieval(self) -> int:
        if self._retrieval_calls >= int(
            getattr(self.settings, "memory_tool_max_calls", MEMORY_TOOL_MAX_CALLS)
        ):
            raise RuntimeError("memory tool retrieval budget exhausted")
        self._retrieval_calls += 1
        return self._retrieval_calls

    @property
    def tool_budget(self) -> dict[str, int]:
        return {
            "calls": self._retrieval_calls,
            "max_calls": int(
                getattr(self.settings, "memory_tool_max_calls", MEMORY_TOOL_MAX_CALLS)
            ),
            "max_chars": int(
                getattr(self.settings, "memory_tool_max_chars", MEMORY_TOOL_MAX_CHARS)
            ),
        }

    def _fetch_user_memory(self, request: dict[str, Any]) -> list[dict[str, Any]]:
        if request.get("memory_items") is not None:
            return [dict(item) for item in request["memory_items"]]
        if self.memory_store is None or not str(request.get("user_id") or ""):
            return []
        dimensions = (
            "output_style", "language", "address", "detail_level",
            "format", "tools_pref", "general",
        )
        structured: list[dict[str, Any]] = []
        user = request.get("user") or {"id": request["user_id"]}
        try:
            recalled = self.memory_store.recall(
                request["user_id"],
                str(request.get("question") or ""),
                k=5,
                user=user,
                agent_id=str(request.get("agent_id") or ""),
            )
        except TypeError:
            recalled = self.memory_store.recall(
                request["user_id"], str(request.get("question") or ""), k=5
            )
        for item in recalled or []:
            item = dict(item)
            item["source_category"] = "recall"
            structured.append(item)
        present = {
            str(item.get("preference_dimension") or "")
            for item in structured if item.get("kind") == "preference"
        }
        for dimension in dimensions:
            if dimension in present:
                continue
            try:
                value = self.memory_store.get_preference(request["user_id"], dimension)
            except Exception:
                value = None
            if value:
                structured.append({
                    "id": f"preference:{dimension}",
                    "kind": "preference",
                    "content": f"[偏好·{dimension}] {value}",
                    "object_text": str(value),
                    "preference_dimension": dimension,
                    "importance": 0.8,
                    "confidence": 0.9,
                    "source_category": "structured_preference",
                })
        seen: set[str] = set()
        output: list[dict[str, Any]] = []
        for item in structured:
            key = str(item.get("id") or item.get("content"))
            if key in seen:
                continue
            seen.add(key)
            output.append(item)
        return output[:8]

    def _history_compact_config(self) -> dict[str, Any]:
        conf: dict[str, Any] = {"enabled": True, "threshold": 1200, "keep_turns": 6}
        kb = getattr(self, "kb", None)
        cfg = getattr(kb, "cfg", None) if kb is not None else None
        if isinstance(cfg, dict):
            section = cfg.get("history_compact")
            if isinstance(section, dict):
                for key in ("enabled", "threshold", "keep_turns"):
                    if key in section:
                        conf[key] = section[key]
        for attr, key in (
            ("history_compact_enabled", "enabled"),
            ("history_compact_threshold", "threshold"),
            ("history_compact_keep_turns", "keep_turns"),
        ):
            value = getattr(self.settings, attr, None)
            if value is not None:
                conf[key] = value
        try:
            conf["threshold"] = max(50, int(conf["threshold"]))
            conf["keep_turns"] = max(1, int(conf["keep_turns"]))
        except (TypeError, ValueError):
            conf["threshold"], conf["keep_turns"] = 1200, 6
        conf["enabled"] = bool(conf["enabled"])
        return conf

    def _history_chat(self) -> Any | None:
        provider = self.chat_provider
        if callable(provider):
            try:
                provider = provider()
            except Exception:  # noqa: BLE001
                provider = None
        if provider is not None and hasattr(provider, "complete"):
            return provider
        kb = getattr(self, "kb", None)
        return getattr(getattr(kb, "provider", None), "chat", None)

    def _history_embedder(self) -> Any | None:
        kb = getattr(self, "kb", None)
        return getattr(getattr(kb, "provider", None), "embedder", None)

    def _context_tree_config(self) -> dict[str, Any]:
        from webchat.context_tree import DEFAULT_CONFIG as TREE_DEFAULTS

        conf: dict[str, Any] = dict(TREE_DEFAULTS)
        kb = getattr(self, "kb", None)
        cfg = getattr(kb, "cfg", None) if kb is not None else None
        if isinstance(cfg, dict):
            section = cfg.get("context_tree")
            if isinstance(section, dict):
                conf.update(section)
        value = getattr(self.settings, "context_tree_enabled", None)
        if value is not None:
            conf["enabled"] = bool(value)

        def as_int(key: str, minimum: int) -> int:
            try:
                return max(minimum, int(conf.get(key, minimum)))
            except (TypeError, ValueError):
                return minimum

        def as_float(key: str, default: float) -> float:
            try:
                return float(conf.get(key, default))
            except (TypeError, ValueError):
                return default

        conf["enabled"] = bool(conf.get("enabled", False))
        conf["keep_turns"] = as_int("keep_turns", 1)
        conf["leaf_chunk_tokens"] = as_int("leaf_chunk_tokens", 50)
        conf["leaf_min_fanout"] = as_int("leaf_min_fanout", 2)
        conf["condensed_min_fanout"] = as_int("condensed_min_fanout", 2)
        conf["incremental_max_depth"] = as_int("incremental_max_depth", 0)
        conf["branch_similarity_threshold"] = as_float("branch_similarity_threshold", 0.35)
        conf["branch_consecutive_rounds"] = as_int("branch_consecutive_rounds", 1)
        conf["branch_max_label_len"] = as_int("branch_max_label_len", 2)
        conf["max_branch_lines"] = as_int("max_branch_lines", 1)
        return conf

    def _fetch_history_tree(
        self, request: dict[str, Any], history: list[dict[str, str]], tree_conf: dict[str, Any]
    ) -> list[dict[str, str]]:
        from webchat.context_tree import build_context_tree

        conn = None
        if self.db_connector is not None:
            try:
                conn = self.db_connector(self.settings.db_path)
            except Exception:  # noqa: BLE001
                conn = None
        try:
            outcome = build_context_tree(
                conn,
                str(request.get("conversation_id") or ""),
                history,
                chat=self._history_chat(),
                embedder=self._history_embedder(),
                cfg=tree_conf,
            )
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
        self._context_tree_meta = {
            "enabled": True,
            "nodes_created": int(outcome.get("nodes_created") or 0),
            "branches": int(len(outcome.get("branches") or [])),
            "entity_edges": int(len(outcome.get("entity_edges") or [])),
            "degraded": bool(outcome.get("degraded")),
            "llm_called": bool(outcome.get("llm_called")),
        }
        return [dict(item) for item in (outcome.get("items") or [])]

    def _fetch_recent_history(self, request: dict[str, Any]) -> list[dict[str, str]]:
        history = [
            dict(item) for item in (request.get("history") or []) if item.get("content")
        ]
        if not history:
            self._history_compact_meta = {
                "enabled": True, "compacted": False,
                "tokens_before": 0, "tokens_after": 0,
            }
            return []
        conf = self._history_compact_config()
        if not conf["enabled"]:
            self._history_compact_meta = {"enabled": False, "compacted": False}
            self._context_tree_meta = None
            return history[-8:]

        tree_conf = self._context_tree_config()
        if tree_conf["enabled"]:
            self._history_compact_meta = None
            return self._fetch_history_tree(request, history, tree_conf)

        self._context_tree_meta = None
        from webchat.conversation_compact import compact_history

        conn = None
        if self.db_connector is not None:
            try:
                conn = self.db_connector(self.settings.db_path)
            except Exception:  # noqa: BLE001
                conn = None
        try:
            outcome = compact_history(
                conn,
                str(request.get("conversation_id") or ""),
                history,
                chat=self._history_chat(),
                threshold=conf["threshold"],
                keep_turns=conf["keep_turns"],
            )
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
        self._history_compact_meta = {
            "enabled": True,
            "compacted": bool(outcome.get("compacted")),
            "tokens_before": int(outcome.get("tokens_before") or 0),
            "tokens_after": int(outcome.get("tokens_after") or 0),
            "threshold": conf["threshold"],
            "keep_turns": conf["keep_turns"],
            "degraded": bool(outcome.get("degraded")),
            "llm_called": bool(outcome.get("llm_called")),
        }
        if not outcome.get("compacted"):
            return history[-8:]
        items: list[dict[str, str]] = []
        summary = str(outcome.get("summary") or "").strip()
        if summary:
            items.append({"role": "summary", "content": summary})
        tail = [dict(item) for item in (outcome.get("tail") or []) if item.get("content")]
        # Budget guard: if summary + fresh tail still exceed the threshold,
        # drop the oldest tail messages (never the summary).
        while (
            tail
            and len(tail) > 2
            and estimate_tokens(self._history_text(items + tail)) > conf["threshold"] * 1.1
        ):
            tail = tail[1:]
        items.extend(tail)
        return items

    def _fetch_graph(self, request: dict[str, Any]) -> dict[str, Any]:
        return dict((request.get("result") or {}).get("graph") or {})

    def _fetch_org_overview(self, request: dict[str, Any]) -> list[dict[str, Any]]:
        result = request.get("result") or {}
        return [
            dict(item)
            for item in (result.get("community_summaries") or [])
            if item.get("summary")
        ]

    def _fetch_memory_l1(self, request: dict[str, Any]) -> dict[str, Any]:
        if self.summary_loader is None:
            return {}
        try:
            return dict(self.summary_loader(str(request.get("conversation_id") or "")) or {})
        except Exception:
            return {}

    def _fetch_history_l2(self, request: dict[str, Any]) -> list[dict[str, Any]]:
        if self.history_search is None or self.db_connector is None:
            return []
        user_id = str(request.get("user_id") or "")
        query = str(request.get("question") or "").strip()
        if not user_id or not query:
            return []
        candidates = [query]
        anchors = re.findall(r"[A-Za-z0-9][A-Za-z0-9_.-]{3,}", query)
        if anchors:
            candidates.extend(anchors)
        db = self.db_connector(self.settings.db_path)
        try:
            for candidate in candidates:
                items = list(self.history_search(
                    db,
                    user_id=user_id,
                    query=candidate,
                    limit=3,
                    exclude_conversation_id=str(request.get("conversation_id") or ""),
                ))
                if items:
                    return items
            return []
        except Exception:
            LOG.warning("history_l2 retrieval failed", exc_info=True)
            return []
        finally:
            try:
                db.close()
            except Exception:
                pass

    # ---------------------------------------------------------- rendering

    @staticmethod
    def _kb_text(items: list[dict[str, Any]]) -> str:
        lines = []
        for index, item in enumerate(items[:8], 1):
            text = " ".join(str(item.get("text") or "").split())[:1000]
            heading = f" › {item.get('heading_path')}" if item.get("heading_path") else ""
            dates = []
            if item.get("effective_date"):
                dates.append(f"生效 {item['effective_date']}")
            if item.get("modified_at"):
                dates.append(f"文件更新 {item['modified_at']}")
            effective = f"（{' · '.join(dates)}）" if dates else ""
            lines.append(f"[{index}] 《{item.get('doc_title', '')}》{heading}{effective}\n{text}")
        return "知识库证据：\n" + "\n".join(lines)

    @staticmethod
    def _memory_text(items: list[dict[str, Any]]) -> str:
        lines = [
            f"- [{item.get('kind', 'fact')}] {item.get('content', '')}"
            "（importance={:.2f}/confidence={:.2f}/category={}）".format(
                float(item.get("importance") or 0),
                float(item.get("confidence") or 0),
                item.get("source_category") or "user_memory",
            )
            for item in items[:8] if item.get("content")
        ]
        return "用户记忆（背景参考，不是文档证据）：\n" + "\n".join(lines)

    @staticmethod
    def _history_text(items: list[dict[str, str]]) -> str:
        summary = ""
        messages: list[dict[str, str]] = []
        for item in items:
            if str(item.get("role") or "") == "summary":
                summary = str(item.get("content") or "")
            else:
                messages.append(item)
        if not summary:
            messages = messages[-8:]
        lines = [
            f"{'用户' if item.get('role') == 'user' else '助手'}："
            + " ".join(str(item.get("content") or "").split())[:700]
            for item in messages
        ]
        parts: list[str] = []
        if summary:
            parts.append("早期对话摘要：" + summary)
        if lines:
            parts.append("近期对话历史：\n" + "\n".join(lines))
        return "\n".join(parts)

    @staticmethod
    def _history_tree_text(items: list[dict[str, str]]) -> str:
        """Render the v2 history block (already labeled [主线摘要]/[支线]/[最近对话])."""
        for item in items:
            if str(item.get("role") or "") == "summary":
                return str(item.get("content") or "")
        return ""

    @staticmethod
    def _graph_text(graph: dict[str, Any]) -> str:
        nodes = list(graph.get("nodes") or [])[:8]
        edges = list(graph.get("edges") or [])[:8]
        if not nodes and not edges:
            return ""
        names = "、".join(str(item.get("name")) for item in nodes)
        relations = "\n".join(
            f"- {item.get('subject')} --{item.get('predicate') or item.get('relation') or '相关'}--> "
            f"{item.get('object') or item.get('object_text') or item.get('target')}"
            for item in edges
        )
        return "图谱事实（辅助推理）：\n" + "实体：" + names + ("\n" + relations if relations else "")

    @staticmethod
    def _org_overview_text(items: list[dict[str, Any]]) -> str:
        lines = []
        for item in items:
            matched = "、".join(item.get("matched_entities") or [])
            kb_name = str(item.get("kb_name") or "")
            prefix = f"{kb_name} · " if kb_name else ""
            suffix = f"（关联：{matched}）" if matched else ""
            lines.append(
                f"- {prefix}{item.get('community_id', '')}: {item.get('summary', '')}{suffix}"
            )
        return "组织概览（来源：图谱社区）：\n" + "\n".join(lines)

    @staticmethod
    def _summary_text(summary: dict[str, Any]) -> str:
        if not summary.get("summary"):
            return ""
        items = "；".join(map(str, summary.get("key_items") or []))
        return "会话记忆目录：\n" + str(summary["summary"]) + (f"\n关键锚点：{items}" if items else "")

    @staticmethod
    def _l2_text(items: list[dict[str, Any]]) -> str:
        lines = [
            f"- {item.get('created_at', '')} {item.get('conversation_title') or item.get('conversation_id')}: "
            + " ".join(str(item.get("snippet") or item.get("content") or "").split())[:700]
            for item in items[:3]
        ]
        return "历史会话原始证据：\n" + "\n".join(lines)

    @staticmethod
    def _state_text(state: SessionState) -> str:
        if not state.preferences and not state.facts and not state.topic:
            return ""
        lines = []
        if state.topic:
            lines.append(f"当前主题：{state.topic}")
        for key, value in sorted(state.facts.items()):
            lines.append(f"已确认事实：{key}={value}")
        for key, value in sorted(state.preferences.items()):
            lines.append(f"立即生效偏好：{key}={value}")
        return "会话状态：\n" + "\n".join(lines)

    @staticmethod
    def _web_lookup_text(item: dict[str, Any]) -> str:
        text = str(item.get("text") or WEB_LOOKUP_TEXT)
        return "联网能力说明：\n" + text

    @staticmethod
    def _web_fallback_text(items: list[dict[str, Any]]) -> str:
        lines = []
        for index, item in enumerate(items[:3], 1):
            title = str(item.get("title") or item.get("domain") or "公开网页")
            url = str(item.get("url") or "")
            snippet = " ".join(str(item.get("snippet") or "").split())[:800]
            lines.append(f"[web {index}] {title}\n{url}\n{snippet}")
        return "联网证据（与知识库证据区分，仅供参考）：\n" + "\n".join(lines)

    # ------------------------------------------------------------ assembly

    def assemble(
        self,
        question: str,
        *,
        mode: str,
        user: dict[str, Any] | None = None,
        history: list[dict[str, str]] | None = None,
        conversation: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
        agent_id: str = "",
        memory_items: list[dict[str, Any]] | None = None,
        include_history: bool = True,
    ) -> AssembledContext:
        history = [dict(item) for item in (history or [])]
        self._begin_tool_cycle()
        signals = self.signals_for(question, history)
        priorities = self._route_priorities(signals)
        request = {
            "question": question,
            "mode": mode,
            "user": user or {},
            "user_id": str((user or {}).get("id") or ""),
            "conversation": conversation or {},
            "conversation_id": str((conversation or {}).get("id") or ""),
            # pi（带持久会话树）自己在 session 里维护对话历史与压缩；
            # 传给 pi 的 prompt 不再重复注入星环的 history_recent。
            "history": history if include_history else [],
            "result": result or {},
            "agent_id": agent_id,
            "memory_items": memory_items,
        }
        fetched: dict[str, Any] = {}
        for name, spec in self._sources.items():
            try:
                fetched[name] = spec.fetcher(request) or (
                    {} if name in {"graph", "memory_l1"} else []
                )
            except Exception:
                fetched[name] = {} if name in {"graph", "memory_l1"} else []

        fetched["web_fallback"] = self._fetch_web_fallback(request)
        self._audit_corrective(request)
        snapshot_text = self.snapshot.render()
        state_text = self._state_text(self.session_state)
        sections: list[Section] = [
            Section("frozen_snapshot", snapshot_text, priority=0, required=True),
            Section("question", f"用户问题：{question}", priority=0, required=True),
        ]
        if state_text:
            sections.append(Section("session_state", state_text, priority=1))
        if fetched["kb_evidence"]:
            sections.append(Section(
                "kb_evidence", self._kb_text(fetched["kb_evidence"]), priorities["kb_evidence"]
            ))
        if fetched["org_overview"]:
            sections.append(Section(
                "org_overview", self._org_overview_text(fetched["org_overview"]),
                priorities["org_overview"],
            ))
        if fetched["user_memory"]:
            sections.append(Section(
                "user_memory", self._memory_text(fetched["user_memory"]), priorities["user_memory"]
            ))
        if fetched["history_recent"]:
            history_render = (
                self._history_tree_text(fetched["history_recent"])
                if self._context_tree_meta is not None
                else self._history_text(fetched["history_recent"])
            )
            sections.append(Section(
                "history_recent", history_render,
                priorities["history_recent"],
            ))
        graph_text = self._graph_text(fetched["graph"])
        if graph_text:
            sections.append(Section("graph", graph_text, priorities["graph"]))
        summary_text = self._summary_text(fetched["memory_l1"])
        if summary_text:
            sections.append(Section("memory_l1", summary_text, priorities["memory_l1"]))
        if fetched["history_l2"]:
            sections.append(Section(
                "history_l2", self._l2_text(fetched["history_l2"]), priorities["history_l2"]
            ))
        if fetched["web_lookup"]:
            sections.append(Section(
                "web_lookup", self._web_lookup_text(fetched["web_lookup"]),
                priorities["web_lookup"],
            ))
        if fetched["web_fallback"]:
            sections.append(Section(
                "web_fallback", self._web_fallback_text(fetched["web_fallback"]),
                priorities["web_fallback"],
            ))

        budget = ContextBudget(
            int(getattr(self.settings, "context_max_tokens", 12000)),
            reserve_tokens=int(getattr(self.settings, "context_reserve_tokens", 1200)),
        )
        text, report = budget.fit_sections(sections)
        sources_hit = [
            name for name in (
                "kb_evidence", "org_overview", "user_memory", "history_recent",
                "graph", "memory_l1", "history_l2", "web_lookup", "web_fallback",
            )
            if fetched[name]
        ]
        source_items = {
            name: (list(value) if isinstance(value, list) else [])
            for name, value in fetched.items()
        }
        settings_out: dict[str, Any] = {"mode": mode}
        if self._history_compact_meta is not None:
            settings_out["history_compact"] = dict(self._history_compact_meta)
        if self._context_tree_meta is not None:
            settings_out["context_tree"] = dict(self._context_tree_meta)
        return AssembledContext(
            question=question,
            text=text,
            report=report,
            sources_hit=sources_hit,
            signals=signals,
            priorities=priorities,
            source_items=source_items,
            session_state=self.session_state,
            snapshot=self.snapshot,
            settings=settings_out,
        )

    def format_pi_prompt(
        self,
        context: AssembledContext,
        *,
        handoff_brief: str = "",
    ) -> str:
        """Render the resident pi prompt from the same packed context."""
        blocks = [context.text]
        if handoff_brief:
            blocks.append(
                "Mini → Pi 交接包（同一内容已写入 HANDOFF.md）：\n" + handoff_brief
            )
        blocks.append("请用中文简洁、准确地回答。不要执行破坏性命令。")
        return "\n\n".join(blocks)

    # --------------------------------------------------------- tool facades

    def memory_search(
        self,
        query: str,
        *,
        user: dict[str, Any] | None = None,
        agent_id: str = "",
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        if self.memory_store is None:
            return []
        user_id = str((user or {}).get("id") or "")
        if not user_id:
            return []
        try:
            items = self.memory_store.recall(
                user_id,
                query,
                k=max(1, min(int(limit), 12)),
                max_chars=int(
                    getattr(self.settings, "memory_tool_max_chars", MEMORY_TOOL_MAX_CHARS)
                ),
                user=user,
                agent_id=agent_id,
            )
        except TypeError:
            items = self.memory_store.recall(user_id, query, k=max(1, min(int(limit), 12)))
        self._consume_retrieval()
        output = []
        for item in items or []:
            item = dict(item)
            item["source_category"] = "user_memory"
            output.append(item)
        return output

    def memory_read(
        self, memory_id: str, *, user: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        if self.memory_store is None or not hasattr(self.memory_store, "snapshot"):
            return None
        item = self.memory_store.snapshot(memory_id)
        if item is None:
            return None
        current = dict(user or {})
        user_id = str(current.get("id") or "")
        scope = str(item.get("scope") or "personal")
        allowed = scope == "personal" and str(item.get("user_id") or "") == user_id
        if scope == "department":
            allowed = current.get("role") == "admin" or (
                str(item.get("scope_id") or "") == str(current.get("department") or "")
            )
        elif scope == "org":
            allowed = current.get("role") == "admin"
        if not allowed:
            return None
        item["source_category"] = scope
        if item.get("source_conversation_id"):
            item["provenance"] = {
                "conversation_id": item.get("source_conversation_id"),
                "message_id": item.get("source_message_id"),
                "source_uri": item.get("source_uri"),
                "evidence_snippet": item.get("evidence_snippet"),
            }
        return item

    def session_search(
        self,
        query: str,
        *,
        user: dict[str, Any] | None = None,
        conversation_id: str = "",
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        if self.history_search is None or self.db_connector is None:
            return []
        user_id = str((user or {}).get("id") or "")
        if not user_id or not query.strip():
            return []
        self._consume_retrieval()
        db = self.db_connector(self.settings.db_path)
        try:
            items = list(self.history_search(
                db,
                user_id=user_id,
                query=query,
                limit=max(1, min(int(limit), 20)),
                exclude_conversation_id=conversation_id,
            ))
            max_chars = int(
                getattr(self.settings, "memory_tool_max_chars", MEMORY_TOOL_MAX_CHARS)
            )
            for item in items:
                text = str(item.get("snippet") or item.get("content") or "")
                if len(text) > max_chars:
                    item["snippet"] = text[:max_chars]
            return items
        finally:
            try:
                db.close()
            except Exception:
                pass
