"""Memory Curator — background memory maintenance for the three memory layers.

Bitter-lesson boundary (must stay true in every future change): the Curator
NEVER modifies, deletes, summarizes or rewrites L2 raw logs (the ``messages``
table). It only maintains the derived L0/L1 structures: the user memory store
(``user_memories``), its dimension keys, dedup and increments. The raw record
stays the append-only source of truth; this module reads conversation turns
handed to it by the caller and writes nothing back to ``messages``.

Slice 1 (this file) implements the *event triggered* curation pipeline:

    Judge     classify conversation segments into transient / session / longterm
    Route     longterm -> ``UserMemoryService.remember()`` with a dimension key;
              session / transient are not persisted; L2 untouched
    Structure SPO + dimension key, reusing ``_preference_dimension`` whitelist
    Dedup     ``LLMSemanticJudge`` cross dimension merge refusal + supersede
    Increment supersede instead of delete (``remember`` already does this)

Plus the write-behind backfill of "immediate effect" session-state preferences
(collected by ``ContextAssembler.observe_question``) and the guard rails:

* provenance: Curator memories are ``source_category="observed"`` so a recalled
  memory re-observed in a later conversation can never inflate evidence; the
  store counts *independent* sources, and ``hits`` is retrieval frequency only.
* budget: every run has a ``TokenBudget``; over budget only the highest
  importance candidates are processed (the rest is reported as skipped).
* idempotency: an append-only ledger keyed by ``(conversation_id, message_id)``
  is stored in ``audit_events`` (event_type ``memory_curator``, action
  ``ledger``) so a retried run sees exactly the same messages and skips what
  was already curated; the memory store's own ``source_message_id`` partial
  unique index is the second backstop against duplicate writes.
* soft failure: any exception is logged and reported, never raised.

Slice 2 (this file, bottom half) adds the *time triggered* lifecycle sweep:

    TTL        ``kind=task`` rows older than 30 days are soft-expired
               (``status=archived`` + ``valid_to``, auditable and restorable);
               ``expires_at`` (owner migration) is honoured as an explicit TTL.
    Merge      same-user memory pairs scoring 0.85-0.90 lexical similarity (the
               residue that slipped under the write-time dedup line 0.90) are
               judged by the LLM: keep the earlier row, point the later row's
               ``superseded_by`` at it, and keep *both* evidence snippets.
    Archive    active + hits=0 + last_used_at older than 90 days -> archived;
               archived rows older than 180 days -> hard deleted (audit keeps a
               content digest, never the raw content).
    Profile    after a curated longterm write the user profile is refreshed
               lazily through ``UserProfiler.refresh`` (soft, throttled).

Sweep cadence is "once a day" implemented lazily: a ``last_sweep`` audit row
(``event_type='memory_curator'``, ``action='last_sweep'``) gates the sweep; it
only runs when the previous sweep is at least 20 hours old. The sweep is
piggybacked on the done-event curation (``maybe_sweep``) and never raises.
The Bitter-lesson boundary is unchanged: sweep maintains L0 rows only and
never reads or writes ``messages`` (L2 stays append-only).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from .cost_guard import TokenBudget, TokenBudgetExceeded
from .db import connect
from .util import dump_json, iso, load_json, new_id
from .user_memory import (
    MAX_CONTENT_CHARS,
    PREFERENCE_DIMENSIONS,
    STATUS_TRANSITIONS,  # noqa: F401 - U2 row-semantics contract reference
    _preference_dimension,
    _similarity,
)

LOG = logging.getLogger("webchat.memory_curator")

VALID_SEGMENTS = ("transient", "session", "longterm")
VALID_KINDS = ("fact", "preference", "task")

# Caps keeping one curation cheap; they are also what the budget guard trims.
MAX_CURATE_MESSAGES = 24
_MAX_MESSAGE_CHARS = 1200
_DEFAULT_MAX_TOKENS = 512
_DEFAULT_BUDGET_TOKENS = 4096

# Every Curator write is an observation, never a user statement: this is the
# feedback-loop guard (see module docstring, provenance).
CURATOR_SOURCE_CATEGORY = "observed"

# ---------------------------------------------------------------- sweep knobs
# Thresholds are configurable: pass ``sweep_config={"archive_days": 60}`` or
# set ``settings.memory_curator_sweep = {...}``.
_DEFAULT_SWEEP_CONFIG: dict[str, float] = {
    "task_ttl_days": 30.0,        # kind=task default TTL (or expires_at column)
    "archive_days": 90.0,         # active + hits=0 + unused this long -> archived
    "hard_delete_days": 180.0,    # archived this long -> hard delete (audit)
    "min_similarity": 0.85,       # merge sweep lower bound (write dedup is 0.90)
    "max_similarity": 0.90,       # exclusive: >= 0.90 is already a write-time dup
    "max_merge_pairs": 8,         # per-sweep LLM judge budget for merge pairs
    "sweep_interval_hours": 20.0,  # "daily" semantics: at least 20h between sweeps
    "profile_refresh_hours": 24.0,  # throttle the Curator -> profile hook
}

_SWEEP_SYSTEM = """你是记忆去重裁判。两条记忆相似度处于重复可疑区间（0.85-0.90）。
判断它们是否是同一件事实/偏好的不同说法（同义复述、细节补充）。
若其中一条含相对时间表述（昨天/最近/上周等）且两条指向同一事实或偏好，倾向 same=true
（用合并消解相对时间，让留下的条目时间可核查）。
只输出 JSON：{"same": true|false, "reason": "≤40字"}
不确定时输出 false；跨维度、跨类型、相反含义一律 false。"""


def _judge_system_prompt() -> str:
    """Judge prompt + today's date as the anchor for relative-time rewriting.

    C1: entries like「昨天升级了节点」decay silently (fact/preference rows have
    no TTL); the Judge must convert relative time into absolute dates using the
    date carried here. The user prompt stays the raw transcript (the capping
    window is asserted line-exact in tests), so the anchor rides in the system
    prompt instead.
    """
    return f"{_SYSTEM}\n当前日期：{_utcnow():%Y-%m-%d}。"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _ts_best(row: dict[str, Any], *keys: str) -> datetime | None:
    for key in keys:
        parsed = _parse_ts(row.get(key))
        if parsed is not None:
            return parsed
    return None


def _age_days(moment: datetime | None, now: datetime) -> float:
    if moment is None:
        return 0.0
    return max(0.0, (now - moment).total_seconds() / 86400.0)


def _digest(text: Any) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()[:12]


# C2: relative-time adverbs in a live memory are suspect once the anchoring
# conversation date is gone (C1 prevents new ones at write/merge time).
_RELATIVE_TIME_RE = re.compile(
    r"今天|昨天|前天|明天|后天|本周|这周|上周|下周|本月|这个月|上个月|下个月"
    r"|最近|近日|刚刚|刚才|前不久|这两天|这几天"
)

_SYSTEM = """你是记忆整理器（Memory Curator）。阅读一段会话，把其中有长期价值的内容摘成候选记忆。
只输出 JSON：{"items": [{"segment": "transient|session|longterm", "kind": "fact|preference|task",
"content": "≤80字的记忆内容", "subject": "主体，缺省为 用户", "predicate": "维度键或关系",
"object": "客体", "importance": 0.0-1.0, "confidence": 0.0-1.0, "message_id": "来源消息 id"}]}
规则：
1. transient=闲聊/噪音，session=仅本次会话有效，longterm=值得长期记住的偏好、事实、任务、可复用结论；
2. 只有 longterm 会被持久化，其余只为分类；
3. preference 的 predicate 必须取 output_style / language / address / detail_level / format / tools_pref / general 之一；
4. 不要编造会话里没有的内容；不要输出任何密钥或令牌；
5. longterm 条目禁止保留相对时间表述（今天/昨天/上周/上个月/最近等）：必须按系统提示末尾给出的当前日期换算为绝对日期，
   如「昨天升级了节点」→「2026-12-26 升级了节点」。"""


@dataclass
class CuratedItem:
    """One classified segment, before and after routing."""

    segment: str
    kind: str
    content: str
    subject: str = "用户"
    predicate: str = ""
    object_text: str = ""
    importance: float = 0.6
    confidence: float = 0.7
    message_id: str = ""
    dimension: str = ""
    route: str = "skipped"
    status: str = ""
    memory_id: str = ""
    reason: str = ""

    def public(self) -> dict[str, Any]:
        return {
            "segment": self.segment,
            "kind": self.kind,
            "content": self.content,
            "subject": self.subject,
            "predicate": self.predicate,
            "object_text": self.object_text,
            "dimension": self.dimension,
            "importance": self.importance,
            "confidence": self.confidence,
            "message_id": self.message_id,
            "route": self.route,
            "status": self.status,
            "memory_id": self.memory_id,
            "reason": self.reason,
        }


@dataclass
class CuratorReport:
    """Structured result of one ``curate_conversation`` call."""

    conversation_id: str = ""
    user_id: str = ""
    status: str = "ok"
    classified: list[CuratedItem] = field(default_factory=list)
    persisted: list[CuratedItem] = field(default_factory=list)
    skipped: list[CuratedItem] = field(default_factory=list)
    backfilled: list[CuratedItem] = field(default_factory=list)
    duplicates: int = 0
    superseded: int = 0
    deferred: int = 0
    budget_used: int = 0
    budget_max: int = 0
    ledger_available: bool = False
    profile_refreshed: bool = False
    profile_error: str = ""
    sweep: dict[str, Any] = field(default_factory=dict)
    error: str = ""

    def public(self) -> dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "user_id": self.user_id,
            "status": self.status,
            "classified": [item.public() for item in self.classified],
            "persisted": [item.public() for item in self.persisted],
            "skipped": [item.public() for item in self.skipped],
            "backfilled": [item.public() for item in self.backfilled],
            "duplicates": self.duplicates,
            "superseded": self.superseded,
            "deferred": self.deferred,
            "budget_used": self.budget_used,
            "budget_max": self.budget_max,
            "ledger_available": self.ledger_available,
            "profile_refreshed": self.profile_refreshed,
            "profile_error": self.profile_error,
            "sweep": dict(self.sweep),
            "error": self.error,
        }

    @property
    def summary(self) -> str:
        return (
            f"curated={len(self.classified)} persisted={len(self.persisted)} "
            f"skipped={len(self.skipped)} backfilled={len(self.backfilled)} "
            f"duplicates={self.duplicates} deferred={self.deferred}"
        )


@dataclass
class SweepReport:
    """Structured result of one ``sweep_user_memories`` call."""

    user_id: str = ""
    status: str = "ok"
    ttl_expired: list[dict[str, Any]] = field(default_factory=list)
    merged: list[dict[str, Any]] = field(default_factory=list)
    archived: list[dict[str, Any]] = field(default_factory=list)
    hard_deleted: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    budget_used: int = 0
    budget_max: int = 0
    error: str = ""

    def public(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "status": self.status,
            "ttl_expired": [dict(item) for item in self.ttl_expired],
            "merged": [dict(item) for item in self.merged],
            "archived": [dict(item) for item in self.archived],
            "hard_deleted": [dict(item) for item in self.hard_deleted],
            "skipped": [dict(item) for item in self.skipped],
            "budget_used": self.budget_used,
            "budget_max": self.budget_max,
            "error": self.error,
        }

    @property
    def changed(self) -> int:
        return (
            len(self.ttl_expired)
            + len(self.merged)
            + len(self.archived)
            + len(self.hard_deleted)
        )

    @property
    def summary(self) -> str:
        return (
            f"ttl={len(self.ttl_expired)} merged={len(self.merged)} "
            f"archived={len(self.archived)} "
            f"hard_deleted={len(self.hard_deleted)}"
        )

    def compact(self) -> dict[str, int]:
        return {
            "ttl_expired": len(self.ttl_expired),
            "merged": len(self.merged),
            "archived": len(self.archived),
            "hard_deleted": len(self.hard_deleted),
            "skipped": len(self.skipped),
        }


def _strip_fence(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def parse_curator_output(raw: Any) -> list[dict[str, Any]]:
    """Parse the Judge reply into a list of candidate dicts.

    Accepts a JSON object (possibly fenced / surrounded by prose), a JSON
    array, or ``{"segments": [...]}``. A non-JSON reply yields nothing.
    """
    text = _strip_fence(str(raw or ""))
    if not text:
        return []
    data: Any = None
    # Try the whole reply first, then the outer object, then an array slice:
    # a bare ``[{...}]`` array makes ``find('{')`` point inside the object.
    candidates: list[str] = [text]
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        candidates.append(text[start : end + 1])
    start, end = text.find("["), text.rfind("]")
    if start >= 0 and end > start:
        candidates.append(text[start : end + 1])
    for chunk in candidates:
        try:
            parsed = json.loads(chunk)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, (dict, list)):
            data = parsed
            break
    if isinstance(data, dict):
        items = data.get("items")
        if items is None:
            items = data.get("segments")
        if items is None:
            items = data.get("memories")
        data = items
    if not isinstance(data, list):
        return []
    return [dict(entry) for entry in data if isinstance(entry, dict)]


def _clamp(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(1.0, number))


def _clip(text: Any, limit: int = MAX_CONTENT_CHARS) -> str:
    return " ".join(str(text or "").split())[:limit]


def _transcript(messages: Iterable[dict[str, Any]]) -> str:
    lines: list[str] = []
    for item in messages:
        role = str(item.get("role") or "user")
        content = _clip(item.get("content"), _MAX_MESSAGE_CHARS)
        if not content:
            continue
        message_id = str(item.get("id") or "")
        tag = f"{role}#{message_id}" if message_id else role
        lines.append(f"[{tag}] {content}")
    return "\n".join(lines)


def _message_id(item: dict[str, Any], fallback_index: int) -> str:
    """Stable per-message key; a synthetic one keeps unsaved turns traceable."""
    existing = str(item.get("id") or item.get("message_id") or "").strip()
    if existing:
        return existing
    return f"anon-{fallback_index}"


class MemoryCurator:
    """Background memory curator for one webchat deployment."""

    def __init__(
        self,
        settings: Any,
        memory_store: Any,
        llm: Any = None,
        *,
        semantic_judge: Any = None,
        audit: Any = None,
        max_tokens: int = _DEFAULT_MAX_TOKENS,
        budget_tokens: int | None = None,
        backfill: bool = True,
        profile: Any = None,
        sweep_config: dict[str, Any] | None = None,
    ) -> None:
        self.settings = settings
        self.memory_store = memory_store
        self.llm = llm
        self.semantic_judge = semantic_judge
        self.audit = audit
        # Profile refresh hook (lazy, optional): any object exposing ``refresh``
        # (``UserProfiler``) or ``get(user_id)``/``payload(user_id)``.
        self.profile = profile
        self.max_tokens = max(64, int(max_tokens))
        configured = getattr(settings, "memory_curator_budget_tokens", None)
        self.budget_tokens = int(
            budget_tokens if budget_tokens is not None else (
                configured if configured is not None else _DEFAULT_BUDGET_TOKENS
            )
        )
        self.backfill = bool(backfill)
        self.db_path = getattr(settings, "db_path", None)
        self.budget_used = 0
        # Write-behind bookkeeping: a message whose preference was persisted
        # is downgraded out of session state and never offered twice.
        self._backfilled: set[tuple[str, str]] = set()
        # Sweep thresholds: defaults <- settings.memory_curator_sweep <- override.
        config = dict(_DEFAULT_SWEEP_CONFIG)
        configured_sweep = getattr(settings, "memory_curator_sweep", None)
        if isinstance(configured_sweep, dict):
            config.update(configured_sweep)
        if sweep_config:
            config.update(sweep_config)
        self.sweep_config = config
        self._profile_refreshed: dict[str, datetime] = {}
        self._marker_task = ""

    # ------------------------------------------------------------ public

    def curate_conversation(
        self,
        conversation_id: str,
        messages: list[dict[str, Any]],
        *,
        user_id: str = "",
        pending_preferences: list[dict[str, Any]] | None = None,
    ) -> CuratorReport:
        """Curate one finished conversation. Never raises.

        ``messages`` is the caller's copy of this conversation's turns; the
        Curator only reads it (L2 stays append-only).
        """
        report = CuratorReport(conversation_id=str(conversation_id or ""))
        try:
            self._curate_into(report, conversation_id, messages, user_id, pending_preferences)
        except Exception as exc:  # noqa: BLE001 - curator must never break chat
            report.status = "error"
            report.error = f"{type(exc).__name__}: {exc}"
            LOG.warning(
                "memory curator failed for %s (soft): %s", conversation_id, report.error
            )
            self._audit(report, "failed", failure_class=type(exc).__name__)
        return report

    # ------------------------------------------------------------ pipeline

    def _curate_into(
        self,
        report: CuratorReport,
        conversation_id: str,
        messages: list[dict[str, Any]],
        user_id: str,
        pending_preferences: list[dict[str, Any]] | None,
    ) -> None:
        turns = [dict(item) for item in (messages or [])]
        if not turns and not pending_preferences:
            report.status = "empty"
            return
        report.ledger_available = self._ensure_ledger()
        ledger = self._ledger_keys(conversation_id)
        for turn in turns:
            message_id = str(turn.get("id") or "")
            if message_id:
                turn["_curator_id"] = message_id
        fresh_turns, already_done = self._fresh_turns(turns, ledger)
        if not fresh_turns and not pending_preferences:
            report.status = "unchanged"
            return
        # Cap the Judge transcript so one run stays cheap. The most recent
        # turns carry the freshest signal; deferred turns stay out of the
        # ledger and are curated by later runs.
        if len(fresh_turns) > MAX_CURATE_MESSAGES:
            report.deferred = len(fresh_turns) - MAX_CURATE_MESSAGES
            fresh_turns = fresh_turns[-MAX_CURATE_MESSAGES:]
        if pending_preferences:
            self._backfill(report, conversation_id, user_id, pending_preferences)
        if not fresh_turns:
            # Even a backfill-only run persists longterm rows, so the profile
            # hook still fires (throttled, soft).
            if report.backfilled:
                self._note_profile_refresh(report, user_id)
            report.status = "backfilled" if report.backfilled else "unchanged"
            return

        candidates = self._judge(conversation_id, fresh_turns)
        if candidates is None:  # budget or LLM failure already recorded
            report.status = "skipped" if report.budget_max else "llm_unavailable"
            self._audit(report, "skipped")
            return
        if not candidates:
            # The Judge answered but produced no classification: treat it like
            # an unavailable Judge instead of settling every turn in the ledger,
            # so a later run still gets a chance to curate them.
            report.status = "noop"
            self._audit(report, report.status)
            return
        report.classified = candidates
        accepted = [item for item in candidates if item.segment == "longterm"]
        for item in candidates:
            if item.segment != "longterm":
                item.route = "dropped"
                item.reason = item.segment
                report.skipped.append(item)
        accepted = self._order_by_importance(accepted)
        # Each persisted candidate costs one budget unit; over budget only the
        # highest importance candidates are processed and the rest are recorded
        # as skipped instead of silently dropped.
        room = self._item_room()
        processed = 0
        for item in accepted:
            if processed >= room:
                item.route = "skipped"
                item.reason = "budget_exhausted"
                report.skipped.append(item)
                continue
            self._route(report, conversation_id, user_id, item)
            processed += 1
        report.budget_max = max(0, self.budget_tokens)
        report.budget_used = max(report.budget_used, self.budget_used)
        self._append_l1_anchors(conversation_id, report.persisted)
        self._note_profile_refresh(report, user_id)
        self._record_ledger(conversation_id, fresh_turns)
        report.status = "ok" if (processed or report.persisted) else "noop"
        self._audit(report, report.status)

    # ------------------------------------------------------------ L1 anchor

    def _append_l1_anchors(
        self, conversation_id: str, persisted: list[CuratedItem]
    ) -> None:
        """Append curated longterm content to the L1 directory key_items.

        Route step for L1: if a conversation summary already exists, its
        ``key_items`` gain the curated anchors. It never creates a summary and
        never touches the summary text (L1 is a directory of anchors).
        """
        if not conversation_id or not persisted or not self.db_path:
            return
        anchors: list[str] = []
        for item in persisted:
            value = item.content.strip()
            if value and value not in anchors:
                anchors.append(value)
        if not anchors:
            return
        conn = None
        try:
            conn = connect(self.db_path)
            row = conn.execute(
                "SELECT key_items FROM conversation_summaries WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if row is None:
                return
            existing = load_json(row["key_items"], [])
            if not isinstance(existing, list):
                existing = []
            merged = [str(entry) for entry in existing]
            added = [value for value in anchors if value not in merged]
            if not added:
                return
            merged.extend(added)
            with conn:
                conn.execute(
                    "UPDATE conversation_summaries SET key_items = ?, stale = 0"
                    " WHERE conversation_id = ?",
                    (dump_json(merged), conversation_id),
                )
        except Exception as exc:  # noqa: BLE001 - anchor append is soft
            LOG.debug("memory curator: L1 anchor append failed (%s)", exc)
        finally:
            if conn is not None:
                conn.close()

    # --------------------------------------------------------------- judge

    def _judge(
        self, conversation_id: str, turns: list[dict[str, Any]]
    ) -> list[CuratedItem] | None:
        if self.llm is None:
            LOG.info("memory curator: no LLM provider, skip judge (%s)", conversation_id)
            return None
        transcript = _transcript(turns)
        if not transcript:
            return None
        reply = self._call_llm(_judge_system_prompt(), transcript)
        if reply is None:
            return None
        items: list[CuratedItem] = []
        for index, entry in enumerate(parse_curator_output(reply)):
            segment = str(entry.get("segment") or entry.get("scope") or "").strip().lower()
            if segment not in VALID_SEGMENTS:
                segment = "transient"
            kind = str(entry.get("kind") or "fact").strip().lower()
            if kind not in VALID_KINDS:
                kind = "fact"
            content = _clip(entry.get("content"))
            if not content:
                continue
            message_id = str(entry.get("message_id") or "").strip()
            if not message_id and index < len(turns):
                message_id = _message_id(turns[index], index)
            items.append(
                CuratedItem(
                    segment=segment,
                    kind=kind,
                    content=content,
                    subject=_clip(entry.get("subject") or "用户", 80),
                    predicate=_clip(entry.get("predicate") or "", 80),
                    object_text=_clip(entry.get("object") or entry.get("object_text") or content),
                    importance=_clamp(entry.get("importance"), 0.6),
                    confidence=_clamp(entry.get("confidence"), 0.7),
                    message_id=message_id,
                )
            )
        return items

    def _call_llm(self, system: str, user: str) -> str | None:
        """One capped completion; budget overrun soft-fails to ``None``."""
        completion = self.max_tokens
        try:
            if hasattr(self.llm, "complete"):
                raw = self.llm.complete(system, user, max_tokens=completion)
            else:
                raw = self.llm(system, user, max_tokens=completion)
        except TokenBudgetExceeded as exc:
            LOG.info("memory curator: budget exceeded during judge: %s", exc)
            return None
        except Exception as exc:  # noqa: BLE001 - the LLM is always optional
            LOG.warning("memory curator: judge call failed (soft): %s", exc)
            return None
        self._charge(prompt=len(system) + len(user), completion=completion)
        return str(raw or "")

    def _budget(self) -> TokenBudget:
        budget = getattr(self, "_run_budget", None)
        if budget is None:
            budget = TokenBudget(self.budget_tokens)
            self._run_budget = budget
        return budget

    def _budget_allows(self, reserve: int = 0) -> bool:
        budget = self._budget()
        if budget.usage.max_total_tokens <= 0:  # 0 means explicitly unlimited
            return True
        return budget.usage.total_tokens + max(1, reserve) <= budget.usage.max_total_tokens

    def _charge(self, *, prompt: int, completion: int) -> None:
        budget = self._budget()
        try:
            budget.record(prompt_tokens=prompt, completion_tokens=completion, estimated=True)
        except TokenBudgetExceeded:
            LOG.info("memory curator: budget reached (%s)", budget.usage.total_tokens)
        self.budget_used = budget.usage.total_tokens

    def _item_room(self) -> int:
        """How many longterm candidates this run may persist.

        Starts from the token budget ceiling and shrinks by actual LLM report
        tokens, so a tight budget truncates the candidate list to the most
        important items instead of blowing the call cap.
        """
        if self.budget_tokens <= 0:
            return 10**6
        allowed = max(1, self.budget_tokens // max(1, self.max_tokens))
        spent_units = self.budget_used // max(1, self.max_tokens)
        return max(0, allowed - spent_units)

    def _order_by_importance(self, items: list[CuratedItem]) -> list[CuratedItem]:
        return sorted(
            items,
            key=lambda item: (-(item.importance), item.message_id, item.content[:40]),
        )

    # ------------------------------------------------------------- routing

    def _route(
        self,
        report: CuratorReport,
        conversation_id: str,
        user_id: str,
        item: CuratedItem,
    ) -> None:
        if not user_id or self.memory_store is None:
            item.route = "skipped"
            item.reason = "no_user" if not user_id else "no_store"
            report.skipped.append(item)
            return
        self._structure(item)
        # Dedup: the store merges lexical/near duplicates itself and supersedes
        # same subject+predicate slots. The Curator adds the semantic judgement
        # for preference candidates: a cross-dimension pair is never merged
        # (each dimension is its own slot), while a same-dimension paraphrase
        # reuses the canonical candidate so the store collapses them.
        if item.kind == "preference":
            canonical = self._same_dimension_duplicate(report, user_id, item)
            if canonical is not None:
                item.route = "skipped"
                item.reason = "duplicate_same_dimension"
                report.skipped.append(item)
                return
        if item.kind == "preference" and item.dimension == "general" and item.importance < 0.5:
            item.route = "skipped"
            item.reason = "low_value_general"
            report.skipped.append(item)
            return
        try:
            result = self.memory_store.remember(
                user_id,
                kind=item.kind,
                content=item.content,
                subject=item.subject,
                predicate=item.predicate,
                object_text=item.object_text,
                importance=item.importance,
                confidence=item.confidence,
                source_conversation_id=conversation_id,
                source_message_id=item.message_id,
                evidence_snippet=item.content,
                source_category=CURATOR_SOURCE_CATEGORY,
                auto=True,
            )
        except Exception as exc:  # noqa: BLE001 - one bad candidate is soft
            item.route = "skipped"
            item.reason = f"remember_failed:{type(exc).__name__}"
            LOG.warning("memory curator: remember failed for %s: %s", item.message_id, exc)
            report.skipped.append(item)
            return
        item.status = str(result.get("status") or "")
        item.memory_id = str(result.get("id") or "")
        if item.status in {"skipped", "error", ""}:
            item.route = "skipped"
            item.reason = str(result.get("reason") or item.status or "skipped")
            report.skipped.append(item)
            return
        item.route = "persisted"
        report.persisted.append(item)
        if item.status == "duplicate":
            report.duplicates += 1
        if item.status in {"superseded", "disputed"}:
            report.superseded += 1

    def _same_dimension_duplicate(
        self, report: CuratorReport, user_id: str, item: CuratedItem
    ) -> CuratedItem | None:
        """Return a previously accepted same-dimension candidate that is the same.

        Cross-dimension pairs are never compared: a preference dimension is a
        distinct slot, so merging two of them would silently delete a behaviour
        the user asked for.
        """
        for existing in report.persisted:
            if existing is item or existing.kind != "preference":
                continue
            if existing.dimension != item.dimension:
                continue
            similarity = _similarity(existing.content, item.content)
            if similarity >= 0.90:
                return existing
            if similarity < 0.15:
                continue
            judge = self.semantic_judge
            if judge is None:
                continue
            try:
                if hasattr(judge, "same") and judge.same(
                    existing.content, item.content, item.kind
                ):
                    return existing
            except Exception as exc:  # noqa: BLE001 - judgement is optional
                LOG.debug("memory curator: semantic judge failed (%s)", exc)
        return None

    # ----------------------------------------------------------- structure

    def _structure(self, item: CuratedItem) -> None:
        """SPO + dimension key, reusing the shared preference whitelist."""
        item.subject = _clip(item.subject or "用户", 80) or "用户"
        if item.kind == "preference":
            dimension = str(item.predicate or "").strip()
            if dimension not in PREFERENCE_DIMENSIONS:
                dimension = _preference_dimension(item.object_text or item.content)
            item.dimension = dimension
            item.predicate = dimension
            item.object_text = _clip(item.object_text or item.content)
            return
        if not item.predicate:
            item.predicate = _default_predicate(item.content)
        item.object_text = _clip(item.object_text or item.content)

    # ---------------------------------------------------------- write-behind

    def _backfill(
        self,
        report: CuratorReport,
        conversation_id: str,
        user_id: str,
        pending: list[dict[str, Any]],
    ) -> None:
        """Persist session-state immediate preferences (idempotent per message).

        A successful write (or one the store already has) downgrades the entry
        out of session state; any failure leaves it there for the next trigger.
        """
        if not self.backfill or not user_id or self.memory_store is None:
            return
        for entry in pending:
            if not isinstance(entry, dict):
                continue
            message_id = str(
                entry.get("source_message_id") or entry.get("message_id") or ""
            ).strip()
            if not message_id and entry.get("id"):
                message_id = str(entry.get("id")).strip()
            if not message_id:
                report.skipped.append(
                    CuratedItem(
                        segment="longterm",
                        kind=str(entry.get("kind") or "preference"),
                        content=_clip(entry.get("content")),
                        route="skipped",
                        reason="no_message_id",
                    )
                )
                continue
            key = (conversation_id, message_id)
            if key in self._backfilled:
                continue
            item = CuratedItem(
                segment="longterm",
                kind=str(entry.get("kind") or "preference"),
                content=_clip(entry.get("content")),
                subject=str(entry.get("subject") or "用户"),
                predicate=str(entry.get("predicate") or ""),
                object_text=_clip(entry.get("object_text") or entry.get("content")),
                importance=_clamp(entry.get("importance"), 0.6),
                confidence=_clamp(entry.get("confidence"), 0.7),
                message_id=message_id,
            )
            if not item.content:
                item.route = "skipped"
                item.reason = "empty"
                report.skipped.append(item)
                continue
            self._structure(item)
            try:
                result = self.memory_store.remember(
                    user_id,
                    kind=item.kind,
                    content=item.content,
                    subject=item.subject,
                    predicate=item.predicate,
                    object_text=item.object_text,
                    importance=item.importance,
                    confidence=item.confidence,
                    source_conversation_id=conversation_id,
                    source_message_id=message_id,
                    evidence_snippet=item.content,
                    source_category=CURATOR_SOURCE_CATEGORY,
                    auto=True,
                )
            except Exception as exc:  # noqa: BLE001 - session state keeps it for retry
                LOG.warning("memory curator: backfill failed for %s: %s", message_id, exc)
                report.skipped.append(item)
                continue
            status = str(result.get("status") or "")
            if status in {"skipped", "error", ""}:
                # Persistence failed: session state keeps it for the next run.
                item.status = status
                item.reason = str(result.get("reason") or status or "skipped")
                report.skipped.append(item)
                continue
            # created / superseded / duplicate / stale_write: the persistent
            # layer now covers it, so the session-state entry can be downgraded.
            self._backfilled.add(key)
            item.status = status
            item.memory_id = str(result.get("id") or "")
            report.backfilled.append(item)

    def downgrade_pending(
        self, conversation_id: str, pending: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Return the entries still needing persistence (caller drops the rest)."""
        if not self.backfill:
            return list(pending)
        remaining: list[dict[str, Any]] = []
        for entry in pending or []:
            message_id = str(
                entry.get("source_message_id") or entry.get("message_id") or ""
            ).strip()
            if message_id and (conversation_id, message_id) in self._backfilled:
                continue
            remaining.append(entry)
        return remaining

    # -------------------------------------------------------- profile hook

    def _note_profile_refresh(self, report: CuratorReport, user_id: str) -> None:
        """Lazy profile refresh after a curated longterm write (soft).

        The profile is derived from ``user_memories``; when the Curator just
        added/superseded longterm rows the profile is stale by definition.
        Refreshing is throttled per user, optional (no profile service -> noop)
        and can never fail the curation run.
        """
        refreshed = int(len(report.persisted) + len(report.backfilled))
        if refreshed <= 0 or not user_id:
            return
        self._refresh_profile(report, user_id)

    def _refresh_profile(self, report: CuratorReport, user_id: str) -> bool:
        profile = self.profile
        if profile is None:
            return False
        throttle_hours = float(self.sweep_config.get("profile_refresh_hours") or 0)
        last = self._profile_refreshed.get(user_id)
        if throttle_hours > 0 and last is not None:
            if (_utcnow() - last) < timedelta(hours=throttle_hours):
                return False
        self._profile_refreshed[user_id] = _utcnow()
        try:
            result: Any = None
            if hasattr(profile, "refresh_if_due"):
                # Write-side hook (slice 2 addition to UserProfiler): refreshes
                # only when the stored profile is stale; soft, never raises.
                result = profile.refresh_if_due(user_id)
            elif hasattr(profile, "refresh"):
                result = profile.refresh(user_id)
            elif hasattr(profile, "get"):
                result = profile.get(user_id, refresh_if_due=True)
            else:
                return False
            # ``refresh`` returns None when the LLM is unavailable; that is a
            # soft miss, not an error.
            if result is not None:
                report.profile_refreshed = True
            return True
        except Exception as exc:  # noqa: BLE001 - profile is always optional
            report.profile_error = f"{type(exc).__name__}: {exc}"
            LOG.warning("memory curator: profile refresh failed (soft): %s", exc)
            return False

    # ------------------------------------------------------------ lifecycle

    def sweep_user_memories(
        self, user_id: str, *, user: dict[str, Any] | None = None
    ) -> SweepReport:
        """Time-driven lifecycle maintenance for one user. Never raises.

        Order matters: expire TTL first (archived rows then age out of the
        retention window later), merge near-duplicates among *active* rows
        only, archive stale zero-hit rows, and finally hard delete archived
        rows past retention. Every mutation is audited.
        """
        report = SweepReport(user_id=str(user_id or ""))
        if not user_id:
            report.status = "no_user"
            return report
        try:
            self._sweep_into(report, user_id, user)
        except Exception as exc:  # noqa: BLE001 - sweep is soft by contract
            report.status = "error"
            report.error = f"{type(exc).__name__}: {exc}"
            LOG.warning("memory curator sweep failed for %s (soft): %s", user_id, exc)
            self._audit_sweep(report, "failed", failure_class=type(exc).__name__)
        return report

    def _sweep_into(
        self, report: SweepReport, user_id: str, user: dict[str, Any] | None
    ) -> None:
        if not self.db_path:
            report.status = "no_db"
            return
        now = _utcnow()
        self._sweep_ttl(report, user_id, now)
        self._sweep_merge(report, user_id, now)
        self._sweep_archive(report, user_id, now)
        self._sweep_hard_delete(report, user_id, now, user)
        report.budget_max = max(0, self.budget_tokens)
        report.budget_used = self.budget_used
        report.status = "ok"
        self._audit_sweep(report, "ok")

    def _sweep_rows(self, user_id: str, clause: str) -> list[dict[str, Any]]:
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT * FROM user_memories WHERE user_id=? AND " + clause,
                (user_id,),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def _expire_row(
        self, row: dict[str, Any], now_iso: str, reason: str
    ) -> bool:
        """Soft expire one active row: archived + valid_to; the row stays for audit."""
        conn = connect(self.db_path)
        try:
            with conn:
                updated = conn.execute(
                    "UPDATE user_memories SET status='archived', valid_to=?,"
                    " superseded_by=?, updated_at=?, last_used_at=?"
                    " WHERE id=? AND status IN ('active','disputed','pending')"
                    " AND valid_to IS NULL",
                    (now_iso, f"curator:{reason}", now_iso, now_iso, row["id"]),
                )
                return int(updated.rowcount) > 0
        finally:
            conn.close()

    def _sweep_ttl(self, report: SweepReport, user_id: str, now: datetime) -> None:
        """TTL: kind=task defaults to 30 days; ``expires_at`` is an explicit TTL."""
        config = self.sweep_config
        task_ttl_days = float(config.get("task_ttl_days") or 0)
        now_iso = iso(now)
        rows = self._sweep_rows(
            user_id, "valid_to IS NULL AND status IN ('active','disputed','pending')"
        )
        for row in rows:
            expires = _parse_ts(row.get("expires_at"))
            reason = "ttl_expired"
            expired = False
            if expires is not None:
                expired = expires <= now
            elif row.get("kind") == "task" and task_ttl_days > 0:
                created = _ts_best(row, "created_at")
                expired = _age_days(created, now) >= task_ttl_days
            if not expired:
                continue
            if not self._expire_row(row, now_iso, reason):
                continue
            report.ttl_expired.append(
                {
                    "id": row["id"],
                    "kind": row.get("kind"),
                    "created_at": row.get("created_at"),
                    "expires_at": row.get("expires_at") or "",
                    "age_days": round(_age_days(_ts_best(row, "created_at"), now), 1),
                    "digest": _digest(row.get("content")),
                    "reason": reason,
                }
            )

    def _sweep_merge(self, report: SweepReport, user_id: str, now: datetime) -> None:
        """Merge sweep: LLM-judged merge for pairs in [0.85, 0.90) similarity.

        Write-time dedup already collapses >= 0.90 (``NEAR_DUPLICATE``), so the
        residue is exactly this band. Keep the earlier row; the later row is
        superseded (valid_to + superseded_by -> earlier id) and keeps its
        evidence_snippet; the earlier row's evidence_snippet is only extended
        when it was empty, so neither snippet is ever lost.
        """
        config = self.sweep_config
        low = float(config.get("min_similarity") or 0.85)
        high = float(config.get("max_similarity") or 0.90)
        max_pairs = int(config.get("max_merge_pairs") or 0)
        rows = self._sweep_rows(user_id, "valid_to IS NULL AND status='active'")
        rows.sort(key=lambda row: (str(row.get("created_at") or ""), str(row.get("id") or "")))
        pairs: list[tuple[float, dict[str, Any], dict[str, Any]]] = []
        for index, earlier in enumerate(rows):
            for later in rows[index + 1 :]:
                if earlier.get("kind") != later.get("kind"):
                    continue
                # Preference dimensions are distinct slots: cross-dimension
                # pairs are never merged (same rule as the write pipeline).
                if (earlier.get("predicate") and later.get("predicate")
                        and earlier.get("predicate") != later.get("predicate")):
                    continue
                similarity = _similarity(earlier.get("content") or "", later.get("content") or "")
                if low <= similarity < high:
                    pairs.append((similarity, earlier, later))
        pairs.sort(key=lambda item: (-item[0], str(item[1].get("id")), str(item[2].get("id"))))
        consumed: set[str] = set()
        judged = 0
        for similarity, earlier, later in pairs:
            if later["id"] in consumed or earlier["id"] in consumed:
                continue
            if judged >= max_pairs:
                report.skipped.append(
                    {
                        "reason": "merge_budget_exhausted",
                        "earlier_id": earlier["id"],
                        "later_id": later["id"],
                        "similarity": round(similarity, 4),
                    }
                )
                continue
            if not self._budget_allows(self.max_tokens):
                report.skipped.append(
                    {
                        "reason": "budget_exhausted",
                        "earlier_id": earlier["id"],
                        "later_id": later["id"],
                        "similarity": round(similarity, 4),
                    }
                )
                continue
            same = self._judge_merge_pair(earlier, later)
            judged += 1
            if same is None:
                report.skipped.append(
                    {
                        "reason": "judge_unavailable",
                        "earlier_id": earlier["id"],
                        "later_id": later["id"],
                        "similarity": round(similarity, 4),
                    }
                )
                continue
            if not same:
                continue
            if self._merge_pair(earlier, later, now):
                consumed.add(later["id"])
                report.merged.append(
                    {
                        "kept_id": earlier["id"],
                        "superseded_id": later["id"],
                        "similarity": round(similarity, 4),
                        "evidence_kept": [
                            str(earlier.get("evidence_snippet") or ""),
                            str(later.get("evidence_snippet") or ""),
                        ],
                    }
                )

    def _judge_merge_pair(
        self, earlier: dict[str, Any], later: dict[str, Any]
    ) -> bool | None:
        """Ask the LLM (or the injected semantic judge) whether two rows are one.

        Returns True (merge), False (distinct) or None (no judge available).
        """
        if getattr(self, "semantic_judge", None) is not None:
            try:
                if hasattr(self.semantic_judge, "same"):
                    return bool(
                        self.semantic_judge.same(
                            str(earlier.get("content") or ""),
                            str(later.get("content") or ""),
                            str(earlier.get("kind") or ""),
                        )
                    )
            except Exception as exc:  # noqa: BLE001 - judgement is optional
                LOG.debug("memory curator: merge judge failed (%s)", exc)
                return None
        if self.llm is None:
            return None
        prompt = json.dumps(
            {
                "kind": earlier.get("kind"),
                "predicate": earlier.get("predicate"),
                "earlier": str(earlier.get("content") or ""),
                "later": str(later.get("content") or ""),
            },
            ensure_ascii=False,
        )
        reply = self._call_llm(_SWEEP_SYSTEM, prompt)
        if reply is None:
            return None
        text = _strip_fence(reply)
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            text = text[start : end + 1]
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            return None
        if not isinstance(parsed, dict):
            return None
        return bool(parsed.get("same"))

    def _merge_pair(
        self, earlier: dict[str, Any], later: dict[str, Any], now: datetime
    ) -> bool:
        """Supersede the later row with the earlier one; keep both snippets."""
        now_iso = iso(now)
        earlier_evidence = str(earlier.get("evidence_snippet") or "")
        later_evidence = str(later.get("evidence_snippet") or "")
        combined = earlier_evidence
        if not combined:
            combined = later_evidence
        conn = connect(self.db_path)
        try:
            with conn:
                updated = conn.execute(
                    "UPDATE user_memories SET valid_to=?, superseded_by=?, updated_at=?"
                    " WHERE id=? AND valid_to IS NULL AND status='active'",
                    (now_iso, earlier["id"], now_iso, later["id"]),
                )
                if int(updated.rowcount) == 0:
                    return False
                if combined and combined != earlier_evidence:
                    # Only fills an empty earlier snippet: an existing snippet
                    # is never overwritten, so both evidences remain readable
                    # (earlier row + superseded later row).
                    conn.execute(
                        "UPDATE user_memories SET evidence_snippet=? WHERE id=?",
                        (combined, earlier["id"]),
                    )
                self._record_audit_row(
                    conn,
                    event_type="memory_curator",
                    component="memory",
                    action="merge",
                    status="ok",
                    user_id=str(earlier.get("user_id") or ""),
                    metadata={
                        "kept_id": earlier["id"],
                        "superseded_id": later["id"],
                        "kept_digest": _digest(earlier.get("content")),
                        "superseded_digest": _digest(later.get("content")),
                        "similarity": round(
                            _similarity(
                                str(earlier.get("content") or ""),
                                str(later.get("content") or ""),
                            ),
                            4,
                        ),
                        "evidence_kept": [earlier_evidence, later_evidence],
                    },
                )
            return True
        finally:
            conn.close()

    def _sweep_archive(self, report: SweepReport, user_id: str, now: datetime) -> None:
        """Archive active rows never used (hits=0) for >= 90 days."""
        days = float(self.sweep_config.get("archive_days") or 0)
        if days <= 0:
            return
        now_iso = iso(now)
        rows = self._sweep_rows(user_id, "valid_to IS NULL AND status='active' AND hits=0")
        for row in rows:
            last_used = _ts_best(row, "last_used_at", "created_at", "updated_at")
            if _age_days(last_used, now) < days:
                continue
            if not self._expire_row(row, now_iso, "stale_unused"):
                continue
            report.archived.append(
                {
                    "id": row["id"],
                    "kind": row.get("kind"),
                    "hits": int(row.get("hits") or 0),
                    "last_used_at": str(row.get("last_used_at") or ""),
                    "age_days": round(_age_days(last_used, now), 1),
                    "digest": _digest(row.get("content")),
                    "reason": "stale_unused",
                }
            )

    def _sweep_hard_delete(
        self,
        report: SweepReport,
        user_id: str,
        now: datetime,
        user: dict[str, Any] | None = None,
    ) -> None:
        """Hard delete archived rows past the retention window (audit digest)."""
        days = float(self.sweep_config.get("hard_delete_days") or 0)
        if days <= 0:
            return
        rows = self._sweep_rows(user_id, "status='archived'")
        for row in rows:
            archived_at = _ts_best(row, "valid_to", "updated_at", "last_used_at", "created_at")
            age = _age_days(archived_at, now)
            if age < days:
                continue
            if not self._hard_delete_row(row, user):
                continue
            report.hard_deleted.append(
                {
                    "id": row["id"],
                    "kind": row.get("kind"),
                    "archived_at": str(row.get("valid_to") or ""),
                    "age_days": round(age, 1),
                    "digest": _digest(row.get("content")),
                    "content_chars": len(str(row.get("content") or "")),
                    "reason": "archived_retention_expired",
                }
            )

    def _hard_delete_row(
        self, row: dict[str, Any], user: dict[str, Any] | None = None
    ) -> bool:
        """Delete one archived row and audit the summary (never raw content).

        Attachments are removed explicitly (FK cascade is PostgreSQL-only in
        the SQLite schema)."""
        user_id = str(row.get("user_id") or "")
        conn = connect(self.db_path)
        try:
            with conn:
                if user is not None:
                    # Explicit deletion semantics: a non-admin user may only
                    # hard delete their own personal rows (department/org rows
                    # need the admin role).
                    role = str(user.get("role") or "member")
                    scope = str(row.get("scope") or "personal")
                    if scope == "personal" and user_id != str(user.get("id") or ""):
                        return False
                    if scope == "department" and role not in {"admin", "manager"}:
                        return False
                    if scope == "org" and role != "admin":
                        return False
                deleted = conn.execute(
                    "DELETE FROM user_memories WHERE id=? AND status='archived'",
                    (row["id"],),
                )
                if int(deleted.rowcount) == 0:
                    return False
                try:
                    conn.execute(
                        "DELETE FROM memory_attachments WHERE memory_id=?",
                        (row["id"],),
                    )
                except Exception:  # noqa: BLE001 - attachments table optional
                    pass
                self._record_audit_row(
                    conn,
                    event_type="memory_delete",
                    component="memory",
                    action="curator_hard_delete",
                    status="ok",
                    user_id=user_id,
                    metadata={
                        "memory_id": row["id"],
                        "kind": row.get("kind"),
                        "digest": _digest(row.get("content")),
                        "content_chars": len(str(row.get("content") or "")),
                        "created_at": str(row.get("created_at") or ""),
                        "archived_at": str(row.get("valid_to") or ""),
                        "reason": "archived_retention_expired",
                    },
                )
            return True
        finally:
            conn.close()

    def forget_memory(
        self,
        user_id: str,
        memory_id: str,
        *,
        user: dict[str, Any] | None = None,
        reason: str = "user_deleted",
        profile_report: CuratorReport | None = None,
    ) -> bool:
        """User-initiated deletion: immediate hard delete + profile refresh.

        PIPL: an active deletion request is honoured at once (never waiting for
        the 180-day retention). The audit row keeps a content digest and the
        pre-delete snapshot is the caller's responsibility if it needs one.
        """
        if not memory_id or not self.db_path:
            return False
        conn = connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT * FROM user_memories WHERE id=? AND user_id=?",
                (memory_id, user_id),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return False
        record = dict(row)
        if user is not None:
            role = str(user.get("role") or "member")
            scope = str(record.get("scope") or "personal")
            if scope == "org" and role != "admin":
                return False
            if scope == "department" and role not in {"admin", "manager"}:
                return False
        conn = connect(self.db_path)
        try:
            with conn:
                deleted = conn.execute(
                    "DELETE FROM user_memories WHERE id=? AND user_id=?",
                    (memory_id, user_id),
                )
                if int(deleted.rowcount) == 0:
                    return False
                try:
                    conn.execute(
                        "DELETE FROM memory_attachments WHERE memory_id=?", (memory_id,)
                    )
                except Exception:  # noqa: BLE001 - attachments table optional
                    pass
                self._record_audit_row(
                    conn,
                    event_type="memory_delete",
                    component="memory",
                    action="curator_hard_delete",
                    status="ok",
                    user_id=user_id,
                    metadata={
                        "memory_id": memory_id,
                        "kind": record.get("kind"),
                        "digest": _digest(record.get("content")),
                        "content_chars": len(str(record.get("content") or "")),
                        "reason": reason,
                    },
                )
        finally:
            conn.close()
        # Profile sync: the deleted memory must leave the summary at once.
        report = profile_report if profile_report is not None else CuratorReport(
            user_id=user_id
        )
        self._refresh_profile(report, user_id)
        return True

    def maybe_sweep(
        self, user_id: str, *, user: dict[str, Any] | None = None
    ) -> SweepReport | None:
        """Daily sweep, implemented lazily: only runs when >= 20h since last.

        The ``last_sweep`` marker is an ``audit_events`` row, so no new storage
        is introduced. Returns None while throttled. Never raises.
        """
        if not user_id:
            return None
        try:
            hours = float(self.sweep_config.get("sweep_interval_hours") or 0)
            due = True
            if hours > 0:
                last = self._last_sweep(user_id)
                due = last is None or (_utcnow() - last) >= timedelta(hours=hours)
            if not due:
                return None
            report = self.sweep_user_memories(user_id, user=user)
            self._record_last_sweep(user_id, report)
            return report
        except Exception as exc:  # noqa: BLE001 - sweep trigger is soft
            LOG.warning("memory curator: maybe_sweep failed (soft): %s", exc)
            return None

    def _last_sweep(self, user_id: str) -> datetime | None:
        if not self.db_path:
            return None
        conn = None
        try:
            conn = connect(self.db_path)
            row = conn.execute(
                "SELECT created_at FROM audit_events"
                " WHERE event_type='memory_curator' AND action='last_sweep'"
                " AND user_id=? ORDER BY created_at DESC LIMIT 1",
                (user_id,),
            ).fetchone()
        except Exception as exc:  # noqa: BLE001 - marker read is soft
            LOG.debug("memory curator: last_sweep read failed (%s)", exc)
            return None
        finally:
            if conn is not None:
                conn.close()
        if row is None:
            return None
        return _parse_ts(row["created_at"])

    def _record_last_sweep(self, user_id: str, report: SweepReport) -> None:
        if not self.db_path:
            return
        task = self._marker_task
        if task is None:
            task = self._marker_task = new_id("task")
        conn = connect(self.db_path)
        try:
            with conn:
                self._record_audit_row(
                    conn,
                    event_type="memory_curator",
                    component="memory",
                    action="last_sweep",
                    status=report.status,
                    user_id=user_id,
                    metadata=dict(
                        report.compact(),
                        sweep_id=task,
                        conversation_id=task,
                    ),
                    conversation_id=task,
                )
        except Exception as exc:  # noqa: BLE001 - marker write is soft
            LOG.debug("memory curator: last_sweep write failed (%s)", exc)
        finally:
            conn.close()

    def _record_audit_row(
        self,
        conn: Any,
        *,
        event_type: str,
        component: str,
        action: str,
        status: str,
        user_id: str,
        metadata: dict[str, Any],
        conversation_id: str = "",
    ) -> None:
        """Insert one audit row inside an existing transaction."""
        conn.execute(
            """
            INSERT INTO audit_events(id, request_id, user_id, conversation_id,
                run_id, event_type, component, action, status, duration_ms,
                failure_class, metadata_json, created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                new_id("evt"),
                "",
                user_id,
                conversation_id,
                "",
                event_type,
                component,
                action[:160],
                status,
                0,
                "",
                dump_json(metadata)[:8000],
                iso(),
            ),
        )

    def current_lifecycle_report(self, user_id: str) -> dict[str, int]:
        """Cheap read-only snapshot of the lifecycle state for one user."""
        if not user_id or not self.db_path:
            return {}
        conn = connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT"
                " SUM(CASE WHEN status='active' THEN 1 ELSE 0 END) AS active,"
                " SUM(CASE WHEN status='archived' THEN 1 ELSE 0 END) AS archived,"
                " SUM(CASE WHEN kind='task' AND valid_to IS NULL THEN 1 ELSE 0 END) AS open_tasks"
                " FROM user_memories WHERE user_id=?",
                (user_id,),
            ).fetchone()
            return {
                "active": int(row["active"] or 0),
                "archived": int(row["archived"] or 0),
                "open_tasks": int(row["open_tasks"] or 0),
            }
        except Exception as exc:  # noqa: BLE001 - report is optional
            LOG.debug("memory curator: lifecycle report failed (%s)", exc)
            return {}
        finally:
            conn.close()

    def memory_health_report(self, user_id: str) -> dict[str, Any]:
        """Read-only doctor view: four lists of entries worth a human look.

        C2: disputed undecided groups, active low-confidence entries, live
        entries carrying relative time, and supersede chains longer than two
        links. Uses ``_digest`` instead of raw content (no private text in
        admin/API surfaces), performs zero writes, and soft-fails like the
        other reports.
        """
        if not user_id or not self.db_path:
            return {}
        conn = connect(self.db_path)
        try:
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, kind, subject, predicate, content, confidence,"
                    " status, scope, scope_id, source_ts, created_at, superseded_by,"
                    " valid_to FROM user_memories WHERE user_id=?",
                    (user_id,),
                ).fetchall()
            ]
        except Exception as exc:  # noqa: BLE001 - report is optional
            LOG.debug("memory curator: health report failed (%s)", exc)
            return {}
        finally:
            conn.close()

        def item(row: dict[str, Any], **extra: Any) -> dict[str, Any]:
            return {
                "id": row["id"],
                "digest": _digest(row["content"]),
                "kind": row["kind"],
                "confidence": float(row["confidence"] or 0),
                "created_at": row["created_at"],
                **extra,
            }

        live = [r for r in rows if r["valid_to"] is None]
        active = [r for r in live if r["status"] == "active"]
        visible = [r for r in live if r["status"] in {"active", "pending", "disputed"}]

        # 1. Undecided disputed groups (same conflict slot and source timestamp).
        groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
        for row in visible:
            if row["status"] == "disputed":
                key = (
                    row["scope"], row["scope_id"], row["subject"],
                    row["predicate"], row["source_ts"],
                )
                groups.setdefault(key, []).append(row)
        disputed_groups = [
            {
                "slot": {
                    "scope": key[0], "scope_id": key[1], "subject": key[2],
                    "predicate": key[3], "source_ts": key[4],
                },
                "size": len(group),
                "items": [item(r) for r in sorted(group, key=lambda x: x["id"])],
            }
            for key, group in sorted(groups.items(), key=lambda kv: str(kv[0]))
        ]

        # 2. Active but low-confidence entries (candidates for human review).
        low_confidence = [
            item(r) for r in sorted(
                (r for r in active if float(r["confidence"] or 0) < 0.5),
                key=lambda x: (float(x["confidence"] or 0), x["id"]),
            )
        ]

        # 3. Live entries still expressing relative time.
        relative_time: list[dict[str, Any]] = []
        for row in sorted(visible, key=lambda x: x["id"]):
            matches = _RELATIVE_TIME_RE.findall(str(row["content"] or ""))
            if matches:
                relative_time.append(
                    item(row, expressions=sorted(set(matches)))
                )

        # 4. Supersede clusters with more than two links. Links are treated
        # undirected because remember() points old->new while sweep merge
        # points later->earlier; both forms describe one lineage.
        by_id = {r["id"]: r for r in rows}
        links = {
            r["id"]: target
            for r in rows
            for target in [str(r.get("superseded_by") or "")]
            if target and target in by_id and target != r["id"]
        }
        neighbours: dict[str, set[str]] = {}
        for src, dst in links.items():
            neighbours.setdefault(src, set()).add(dst)
            neighbours.setdefault(dst, set()).add(src)
        seen: set[str] = set()
        supersede_chains: list[dict[str, Any]] = []
        for node in sorted(by_id):
            if node in seen:
                continue
            seen.add(node)
            stack = [node]
            component: list[str] = []
            while stack:
                current = stack.pop()
                component.append(current)
                for nb in neighbours.get(current, ()):
                    if nb not in seen:
                        seen.add(nb)
                        stack.append(nb)
            comp_set = set(component)
            length = sum(1 for src, dst in links.items() if src in comp_set and dst in comp_set)
            if length > 2:
                ids = sorted(component)
                supersede_chains.append({
                    "root": ids[0],
                    "length": length,
                    "items": [{"id": rid, "digest": _digest(by_id[rid]["content"])} for rid in ids],
                })
        supersede_chains.sort(key=lambda c: (-c["length"], c["root"]))

        return {
            "disputed_groups": disputed_groups,
            "low_confidence": low_confidence,
            "relative_time": relative_time,
            "supersede_chains": supersede_chains,
        }

    def _audit_sweep(
        self, report: SweepReport, status: str, *, failure_class: str = ""
    ) -> None:
        if self.audit is None:
            return
        try:
            self.audit.record(
                event_type="memory_curator",
                component="memory",
                action="sweep",
                status=status,
                failure_class=failure_class,
                metadata={
                    "user_id": report.user_id,
                    **report.compact(),
                    "budget_used": report.budget_used,
                    "budget_max": report.budget_max,
                    "error": report.error,
                },
                user_id=report.user_id,
            )
        except Exception as exc:  # noqa: BLE001 - audit is optional
            LOG.debug("memory curator: sweep audit write failed (%s)", exc)

    # ------------------------------------------------------------ idempotency

    def _ensure_ledger(self) -> bool:
        """The ledger lives in ``audit_events``; no new table is introduced."""
        if self.audit is None or not self.db_path:
            return False
        try:
            conn = connect(self.db_path)
            try:
                with conn:
                    conn.execute("SELECT 1 FROM audit_events LIMIT 1")
                return True
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 - ledger optional, soft
            LOG.debug("memory curator: ledger unavailable (%s)", exc)
            return False

    def _ledger_keys(self, conversation_id: str) -> set[str]:
        if not self.audit or not self.db_path or not conversation_id:
            return set()
        conn = None
        try:
            conn = connect(self.db_path)
            rows = conn.execute(
                "SELECT metadata_json FROM audit_events"
                " WHERE event_type='memory_curator' AND action='ledger'"
                " AND conversation_id=?",
                (conversation_id,),
            ).fetchall()
        except Exception as exc:  # noqa: BLE001 - ledger reads are soft
            LOG.debug("memory curator: ledger read failed (%s)", exc)
            return set()
        finally:
            if conn is not None:
                conn.close()
        seen: set[str] = set()
        for row in rows:
            meta = load_json(row["metadata_json"], {})
            if not isinstance(meta, dict):
                continue
            for value in meta.get("message_ids") or []:
                if value:
                    seen.add(str(value))
        return seen

    def _record_ledger(self, conversation_id: str, turns: list[dict[str, Any]]) -> None:
        if not self.audit or not self.db_path or not conversation_id or not turns:
            return
        message_ids = [
            str(turn.get("_curator_id") or turn.get("id") or "")
            for turn in turns
        ]
        message_ids = [value for value in message_ids if value]
        if not message_ids:
            return
        try:
            conn = connect(self.db_path)
            try:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO audit_events(id, request_id, user_id, conversation_id,
                            run_id, event_type, component, action, status, duration_ms,
                            failure_class, metadata_json, created_at)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            new_id("evt"),
                            "",
                            "",
                            conversation_id,
                            "",
                            "memory_curator",
                            "memory",
                            "ledger",
                            "ok",
                            0,
                            "",
                            dump_json({"message_ids": message_ids}),
                            iso(),
                        ),
                    )
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 - ledger write is soft
            LOG.debug("memory curator: ledger write failed (%s)", exc)

    def _fresh_turns(
        self, turns: list[dict[str, Any]], ledger: set[str]
    ) -> tuple[list[dict[str, Any]], bool]:
        if not ledger:
            return turns, False
        fresh: list[dict[str, Any]] = []
        for index, turn in enumerate(turns):
            message_id = str(turn.get("_curator_id") or _message_id(turn, index))
            turn["_curator_id"] = message_id
            if message_id in ledger:
                continue
            fresh.append(turn)
        return fresh, bool(ledger)

    # --------------------------------------------------------------- audit

    def _audit(
        self, report: CuratorReport, status: str, *, failure_class: str = ""
    ) -> None:
        if self.audit is None:
            return
        try:
            self.audit.record(
                event_type="memory_curator",
                component="memory",
                action="curate",
                status=status,
                failure_class=failure_class,
                metadata={
                    "conversation_id": report.conversation_id,
                    "persisted": len(report.persisted),
                    "skipped": len(report.skipped),
                    "backfilled": len(report.backfilled),
                    "duplicates": report.duplicates,
                    "superseded": report.superseded,
                    "budget_used": report.budget_used,
                    "budget_max": report.budget_max,
                    "profile_refreshed": report.profile_refreshed,
                },
                conversation_id=report.conversation_id,
            )
        except Exception as exc:  # noqa: BLE001 - audit is optional
            LOG.debug("memory curator: audit write failed (%s)", exc)


def _default_predicate(content: str) -> str:
    """Cheap SPO fallback for facts/tasks that carry no predicate."""
    text = (content or "").strip()
    for marker in ("是", ":", "：", "="):
        head, sep, tail = text.partition(marker)
        if sep and head.strip() and tail.strip():
            return _clip(head.strip(), 80)
    return "内容"
