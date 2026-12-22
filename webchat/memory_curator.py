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

Out of scope for this slice: the lifecycle sweep (TTL / merge sweep / archival)
and the user-profile refresh hook, which arrive in slice 2.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from .cost_guard import TokenBudget, TokenBudgetExceeded
from .db import connect
from .util import dump_json, iso, load_json, new_id
from .user_memory import (
    MAX_CONTENT_CHARS,
    PREFERENCE_DIMENSIONS,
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

_SYSTEM = """你是记忆整理器（Memory Curator）。阅读一段会话，把其中有长期价值的内容摘成候选记忆。
只输出 JSON：{"items": [{"segment": "transient|session|longterm", "kind": "fact|preference|task",
"content": "≤80字的记忆内容", "subject": "主体，缺省为 用户", "predicate": "维度键或关系",
"object": "客体", "importance": 0.0-1.0, "confidence": 0.0-1.0, "message_id": "来源消息 id"}]}
规则：
1. transient=闲聊/噪音，session=仅本次会话有效，longterm=值得长期记住的偏好、事实、任务、可复用结论；
2. 只有 longterm 会被持久化，其余只为分类；
3. preference 的 predicate 必须取 output_style / language / address / detail_level / format / tools_pref / general 之一；
4. 不要编造会话里没有的内容；不要输出任何密钥或令牌。"""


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
            "error": self.error,
        }

    @property
    def summary(self) -> str:
        return (
            f"curated={len(self.classified)} persisted={len(self.persisted)} "
            f"skipped={len(self.skipped)} backfilled={len(self.backfilled)} "
            f"duplicates={self.duplicates} deferred={self.deferred}"
        )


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
    ) -> None:
        self.settings = settings
        self.memory_store = memory_store
        self.llm = llm
        self.semantic_judge = semantic_judge
        self.audit = audit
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
        reply = self._call_llm(_SYSTEM, transcript)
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
