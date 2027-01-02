"""Per-user long-term memory with write quality and lifecycle controls.

This is intentionally separate from the KB-wide ``memories`` table: user
memories are private, scoped by ``user_id``, and never become document
evidence. They are recalled as soft context and can be forgotten by the user.
"""

from __future__ import annotations

import logging
import math
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from kb.textutil import embed_tokens

from .contracts import audit_metadata, validate_contract
from .db import connect, is_integrity_error
from .util import dump_json, iso, new_id

LOG = logging.getLogger("webchat.memory")

VALID_KINDS = {"fact", "preference", "task"}
VALID_SCOPES = {"personal", "department", "org"}
VALID_STATUSES = {"active", "pending", "rejected", "archived", "disputed", "deleted"}

# U2: centralized row-semantics contract for ``user_memories`` (declarative,
# zero behavior change in this step). All three writers (user_memory,
# memory_curator, user_profile) must obey this single table once U1 converges
# their write surfaces on UserMemoryService:
#
#   from  -> to        via           required row fields
#   -----   ----------  ------------  -------------------------
#   pending -> active   approve       approved_by, approved_at
#   pending -> rejected reject        approved_by, approved_at
#   *live* -> disputed  dispute       equal source_ts + same slot
#   *live* -> archived  archive       valid_to (curator also sets
#                                     superseded_by="curator:<reason>")
#   *live* -> deleted   forget        valid_to + superseded_by tombstone
#   active -> supersede (valid_to IS NULL on the successor) requires
#                                     superseded_by + valid_to on the old row
#   active/rejected -> pending undo   audit snapshot restore
#
# ``*live*`` = active / pending / disputed with valid_to IS NULL. Terminal
# ``deleted`` has no outgoing transition; undo of a delete re-inserts the
# snapshot instead of flipping status.
STATUS_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"active", "rejected", "disputed", "archived", "deleted"}),
    "active": frozenset({"pending", "disputed", "archived", "deleted"}),
    "rejected": frozenset({"pending", "deleted"}),
    "disputed": frozenset({"archived", "deleted"}),
    "archived": frozenset({"deleted"}),
    "deleted": frozenset(),
}
SUPERSEDE_REQUIRED_FIELDS = ("superseded_by", "valid_to")


def validate_transition(
    current: str,
    target: str,
    *,
    via: str = "",
    superseded_by: str = "",
    valid_to: str | None = None,
) -> None:
    """Validate one status transition against :data:`STATUS_TRANSITIONS`.

    Pure declaration for U2; no existing write path calls it yet, so runtime
    behavior is unchanged. U1's ``UserMemoryService`` methods will assert
    through it before issuing UPDATE.
    """
    if current not in VALID_STATUSES or target not in VALID_STATUSES:
        raise ValueError(f"unknown memory status: {current!r} -> {target!r}")
    if target not in STATUS_TRANSITIONS[current]:
        raise ValueError(
            f"illegal memory status transition: {current} -> {target} (via {via or 'unknown'})"
        )
    if via == "supersede" and (not superseded_by or not valid_to):
        raise ValueError("supersede requires both superseded_by and valid_to")
    if via in {"archive", "forget"} and not valid_to:
        raise ValueError(f"{via} requires valid_to")
    if via == "forget" and not superseded_by:
        raise ValueError("forget requires a tombstone superseded_by")


VALID_SOURCE_CATEGORIES = {"user_stated", "observed", "inferred"}
PREFERENCE_DIMENSIONS = frozenset(
    {
        "output_style",
        "language",
        "address",
        "detail_level",
        "format",
        "tools_pref",
        "general",
    }
)
MAX_CONTENT_CHARS = 300
MIN_AUTO_CONFIDENCE = 0.6
NEAR_DUPLICATE = 0.90
SEMANTIC_CANDIDATE = 0.15
MAX_RECALL_CHARS = 1200

_EXPLICIT = re.compile(r"(?:请)?记住[：:，,\s]*(.+)", re.S)
_NAME = re.compile(r"(?:我叫|我的名字是)\s*([^\s，。,.!?！？]{1,30})")
_PREFERENCE = re.compile(r"我(?:更|比较)?(?:喜欢|偏好)\s*([^。！？\n]{1,120})")
_ADDRESS = re.compile(r"以后(?:请)?(?:用|回答用|叫我)\s*([^。！？\n]{1,60})")

_LANGUAGE_WORDS = (
    "中文", "英文", "英语", "日文", "日语", "法文", "法语", "德文", "德语",
    "西班牙文", "西班牙语", "韩文", "韩语", "俄文", "俄语",
)
_FORMAT_WORDS = ("列表", "表格", "段落", "bullet", "markdown")
_DETAIL_WORDS = (
    "技术深度", "深入", "浅显", "底层", "原理", "专业术语", "初学者",
    "新手", "细节",
)
_OUTPUT_STYLE_WORDS = ("简洁", "简短", "精简", "简明", "详细", "冗长", "啰嗦")
_TOOL_WORDS = (
    "工具", "搜索", "联网", "插件", "mcp", "web search", "browser",
)


def _preference_dimension(text: str, *, default: str = "general") -> str:
    value = (text or "").lower()
    if any(word in value for word in ("称呼", "叫我", "喊我", "称我")):
        return "address"
    if any(word in value for word in _LANGUAGE_WORDS) or "回答语言" in value:
        return "language"
    if any(word in value for word in _OUTPUT_STYLE_WORDS):
        return "output_style"
    if any(word in value for word in _DETAIL_WORDS):
        return "detail_level"
    if any(word in value for word in _FORMAT_WORDS):
        return "format"
    if any(word in value for word in _TOOL_WORDS):
        return "tools_pref"
    return default if default in PREFERENCE_DIMENSIONS else "general"


def _normalise(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", (text or "").lower())


def _similarity(left: str, right: str) -> float:
    a = {token for token, _ in embed_tokens(_normalise(left))}
    b = {token for token, _ in embed_tokens(_normalise(right))}
    if not a or not b:
        return 1.0 if _normalise(left) == _normalise(right) and _normalise(left) else 0.0
    return len(a & b) / len(a | b)


def _quality(candidate: dict[str, Any]) -> tuple[bool, str]:
    content = str(candidate.get("content") or "").strip()
    if len(_normalise(content)) < 3:
        return False, "too_short"
    if float(candidate.get("confidence") or 0) < MIN_AUTO_CONFIDENCE:
        return False, "low_confidence"
    return True, ""


def extract_candidates(text: str) -> list[dict[str, Any]]:
    text = " ".join((text or "").split()).strip()
    if not text or len(text) > 500:
        return []
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(
        kind: str,
        content: str,
        *,
        subject="",
        predicate="",
        object_text="",
        importance: float | None = None,
    ) -> None:
        content = content.strip()[:MAX_CONTENT_CHARS]
        key = re.sub(r"\s+", "", content).lower()
        if content and key not in seen:
            seen.add(key)
            candidates.append(
                {
                    "kind": kind,
                    "content": content,
                    "subject": subject,
                    "predicate": predicate,
                    "object_text": object_text or content,
                    "importance": (
                        importance
                        if importance is not None
                        else (0.8 if kind == "preference" else 0.7)
                    ),
                    "confidence": 0.8,
                    "source_category": "user_stated",
                }
            )

    explicit = _EXPLICIT.search(text)
    if explicit:
        content = explicit.group(1).strip("。；; ")
        if content:
            if "喜欢" in content or "偏好" in content:
                dimension = _preference_dimension(content)
                add(
                    "preference",
                    content,
                    subject="用户",
                    predicate=dimension,
                    object_text=content,
                    importance=0.4 if dimension == "general" else 0.8,
                )
            else:
                add("fact", content)
    name = _NAME.search(text)
    if name:
        add("fact", f"我的名字是{name.group(1)}", subject="用户", predicate="名字", object_text=name.group(1))
    pref = _PREFERENCE.search(text)
    if pref:
        value = pref.group(1).strip("。；;：:，, ")
        if value:
            dimension = _preference_dimension(value)
            add(
                "preference",
                f"我偏好：{value}",
                subject="用户",
                predicate=dimension,
                object_text=value,
                importance=0.4 if dimension == "general" else 0.8,
            )
    address = _ADDRESS.search(text)
    if address:
        value = address.group(1).strip("。；;：:，, ")
        if value:
            dimension = _preference_dimension(value, default="address")
            add(
                "preference",
                f"称呼偏好：{value}",
                subject="用户",
                predicate=dimension,
                object_text=value,
                importance=0.4 if dimension == "general" else 0.8,
            )
    return candidates


class MemoryConflict(RuntimeError):
    """A lower-authority approval cannot override a higher-authority memory."""


def _preference_dimension_key(row: dict[str, Any] | sqlite3.Row) -> str:
    predicate = str(row["predicate"] or "")
    if predicate in PREFERENCE_DIMENSIONS:
        return predicate
    if predicate == "称呼":
        return "address"
    return "general"


def _preference_recall_content(item: dict[str, Any]) -> str:
    dimension = _preference_dimension_key(item)
    return f"[偏好·{dimension}] {item.get('object_text') or item['content']}"


def _timestamp(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or ""))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _record_audit(
    conn: Any,
    *,
    event_type: str,
    action: str,
    user_id: str = "",
    memory_id: str = "",
    status: str = "ok",
    metadata: dict[str, Any],
) -> None:
    """Persist a lifecycle event in the caller's transaction."""
    metadata_blob = audit_metadata({**metadata, "memory_id": memory_id})
    conn.execute(
        """
        INSERT INTO audit_events(
            id, user_id, event_type, component, action, status, metadata_json, created_at
        ) VALUES(?,?,?,?,?,?,?,?)
        """,
        (
            new_id("audit"),
            user_id,
            event_type,
            "memory",
            action,
            status,
            dump_json(metadata_blob),
            iso(),
        ),
    )


def _pg_advisory_lock(conn: Any, *parts: Any) -> None:
    """Serialize competing writes/deletes on one stable memory key."""
    if not getattr(conn, "is_postgres", False):
        return
    key = 1469598103934665603
    for part in parts:
        value = str(part or "").encode("utf-8")
        for byte in value:
            key = ((key ^ byte) * 1099511628211) % (1 << 63)
    conn.execute("SELECT pg_advisory_xact_lock(?)", (key,))


class UserMemoryService:
    def __init__(self, db_path: Path | str, *, semantic_judge: Any = None) -> None:
        self.db_path = Path(db_path)
        self.semantic_judge = semantic_judge

    def _conn(self) -> sqlite3.Connection:
        return connect(self.db_path)

    def _validate_row(
        self,
        row: dict[str, Any],
        *,
        previous_status: str = "",
        via: str = "",
        superseded_by: str = "",
        valid_to: str | None = None,
    ) -> None:
        """Single J20 validation entry on the U1-converged write surface.

        Field-level semantics come from ``user_memory_row.schema.json``; status
        transitions delegate to U2's ``validate_transition`` (no duplicated
        state machine). Invalid rows raise ``ContractValidationError`` (P2).
        """
        validate_contract("user_memory_row", row)
        if via == "supersede":
            # U2 declares supersede as an in-place valid_to/superseded_by
            # transition on an active row; enforce its required fields from the
            # same SUPERSEDE_REQUIRED_FIELDS declaration (no new state machine).
            missing = [f for f in SUPERSEDE_REQUIRED_FIELDS if not row.get(f)]
            if missing:
                raise ContractValidationError(
                    f"contract {row.get('id', '')}: supersede requires {'/'.join(missing)}"
                )
        elif previous_status:
            validate_transition(
                previous_status,
                str(row["status"]),
                via=via,
                superseded_by=superseded_by or str(row.get("superseded_by") or ""),
                valid_to=valid_to if valid_to is not None else row.get("valid_to"),
            )

    def _semantically_same(self, left: str, right: str, kind: str) -> bool:
        if self.semantic_judge is None:
            return False
        try:
            return bool(self.semantic_judge.same(left, right, kind))
        except Exception as exc:  # noqa: BLE001
            LOG.warning("semantic memory merge failed: %s", exc)
            return False

    def _semantic_relation(self, left: str, right: str) -> str:
        judge = self.semantic_judge
        if judge is None:
            return "different"
        try:
            if hasattr(judge, "relation"):
                return str(judge.relation(left, right))
            return "same" if judge.same(left, right) else "different"
        except Exception as exc:  # noqa: BLE001
            LOG.warning("semantic relation failed: %s", exc)
            return "different"

    def remember(
        self,
        user_id: str,
        *,
        kind: str,
        content: str,
        subject: str = "",
        predicate: str = "",
        object_text: str = "",
        importance: float = 0.6,
        confidence: float = 0.7,
        source_conversation_id: str = "",
        source_message_id: str = "",
        source_ts: str = "",
        scope: str = "personal",
        scope_id: str = "",
        agent_id: str = "",
        source_uri: str = "",
        evidence_snippet: str = "",
        status: str = "active",
        source_category: str = "user_stated",
        use_authorized: int | bool = 0,
        auto: bool = False,
    ) -> dict[str, Any]:
        if kind not in VALID_KINDS:
            raise ValueError(f"未知记忆类型：{kind}")
        if scope not in VALID_SCOPES:
            raise ValueError(f"未知记忆范围：{scope}")
        if status not in VALID_STATUSES:
            raise ValueError(f"未知记忆状态：{status}")
        if scope != "personal" and status == "active":
            status = "pending"
        if source_category not in VALID_SOURCE_CATEGORIES:
            raise ValueError(f"未知记忆来源类别：{source_category}")
        if source_category == "inferred":
            status = "pending"
        agent_id = str(agent_id or "").strip()[:80]
        if scope == "personal":
            scope_id = user_id
        elif not scope_id:
            raise ValueError("department/org 记忆必须指定 scope_id")
        content = " ".join((content or "").split())[:MAX_CONTENT_CHARS]
        if not content:
            raise ValueError("记忆内容不能为空")
        subject = (subject or "").strip()[:80]
        predicate = (predicate or "").strip()[:80]
        object_text = (object_text or content).strip()[:MAX_CONTENT_CHARS]
        if auto:
            ok, reason = _quality({"content": content, "confidence": confidence})
            if not ok:
                return {"status": "skipped", "reason": reason}
        now = iso()
        if source_ts.strip():
            source_ts = source_ts.strip()
        elif source_message_id:
            source_conn = self._conn()
            try:
                source = source_conn.execute(
                    "SELECT created_at FROM messages WHERE id=?", (source_message_id,)
                ).fetchone()
                source_ts = str(source["created_at"] or "") if source else now
            finally:
                source_conn.close()
        else:
            source_ts = now
        use_authorized = 1 if int(bool(use_authorized)) else 0
        conn = self._conn()
        result: dict[str, Any] | None = None
        try:
            with conn:
                _pg_advisory_lock(conn, user_id, source_message_id, predicate)
                # A user deletion is authoritative. Validate it in the same
                # transaction as the attempted retry/write-through backfill.
                if source_message_id:
                    tombstone_values: tuple[Any, ...] = (source_message_id, predicate)
                    tombstone_clause = "source_message_id=? AND predicate=?"
                else:
                    tombstone_values = (subject, predicate, object_text)
                    tombstone_clause = "subject=? AND predicate=? AND object_text=?"
                tombstone = conn.execute(
                    "SELECT * FROM user_memories WHERE user_id=? AND scope=?"
                    " AND scope_id=? AND status='deleted' AND " + tombstone_clause,
                    (user_id, scope, scope_id, *tombstone_values),
                ).fetchone()
                if tombstone is not None:
                    _record_audit(
                        conn,
                        event_type="memory_write",
                        action="deleted_write_blocked",
                        user_id=user_id,
                        memory_id=str(tombstone["id"]),
                        metadata={
                            "source_message_id": source_message_id,
                            "subject": subject,
                            "predicate": predicate,
                        },
                    )
                    result = {
                        "status": "deleted_write_blocked",
                        "id": tombstone["id"],
                        "snapshot": dict(tombstone),
                    }
                elif source_message_id:
                    # The pre-check covers both dialects. The PG partial unique
                    # index is the concurrency backstop when two writers race.
                    keyed = conn.execute(
                        "SELECT * FROM user_memories WHERE user_id=?"
                        " AND source_message_id=? AND predicate=?"
                        " ORDER BY valid_to IS NOT NULL, created_at DESC LIMIT 1",
                        (user_id, source_message_id, predicate),
                    ).fetchone()
                    if keyed is not None and keyed["valid_to"] is None:
                        conn.execute(
                            "UPDATE user_memories SET hits=hits+1, last_used_at=?,"
                            " updated_at=? WHERE id=?",
                            (now, now, keyed["id"]),
                        )
                        fresh = conn.execute(
                            "SELECT * FROM user_memories WHERE id=?", (keyed["id"],)
                        ).fetchone()
                        result = {
                            "status": "duplicate",
                            "id": keyed["id"],
                            "snapshot": dict(fresh or keyed),
                        }
                    elif keyed is not None:
                        result = {
                            "status": "stale_write",
                            "id": keyed["id"],
                            "snapshot": dict(keyed),
                        }

                if result is None:
                    if scope == "personal":
                        active = conn.execute(
                            "SELECT * FROM user_memories WHERE user_id=?"
                            " AND scope='personal' AND valid_to IS NULL"
                            " AND status IN ('active','pending','disputed')",
                            (user_id,),
                        ).fetchall()
                    else:
                        active = conn.execute(
                            "SELECT * FROM user_memories WHERE scope=? AND scope_id=?"
                            " AND valid_to IS NULL"
                            " AND status IN ('active','pending','disputed')",
                            (scope, scope_id),
                        ).fetchall()

                    # Near-duplicate / exact duplicate merges into the existing
                    # row. A second independent message can promote an inference.
                    for row in active:
                        similarity = _similarity(row["content"], content)
                        semantic = (
                            similarity >= SEMANTIC_CANDIDATE
                            and row["kind"] == kind
                            and self._semantically_same(row["content"], content, kind)
                        )
                        duplicate = (
                            (
                                subject and predicate
                                and row["subject"] == subject
                                and row["predicate"] == predicate
                                and row["object_text"] == object_text
                            )
                            or _normalise(row["content"]) == _normalise(content)
                            or similarity >= NEAR_DUPLICATE
                            or semantic
                        )
                        if not duplicate:
                            continue
                        promotion = (
                            row["status"] == "pending"
                            and row["source_category"] == "inferred"
                            and bool(source_message_id)
                            and row["source_message_id"] != source_message_id
                        )
                        conn.execute(
                            "UPDATE user_memories SET hits=hits+1, last_used_at=?, updated_at=?,"
                            " status=CASE WHEN ? THEN 'active' ELSE status END,"
                            " approved_by=CASE WHEN ? THEN 'second_evidence' ELSE approved_by END,"
                            " approved_at=CASE WHEN ? THEN ? ELSE approved_at END,"
                            " importance=CASE WHEN importance > ? THEN importance ELSE ? END,"
                            " confidence=CASE WHEN confidence > ? THEN confidence ELSE ? END"
                            " WHERE id=?",
                            (
                                now, now, promotion, promotion, promotion, now,
                                float(importance), float(importance), float(confidence),
                                float(confidence), row["id"],
                            ),
                        )
                        if promotion:
                            _record_audit(
                                conn,
                                event_type="memory_write",
                                action="inferred_promoted",
                                user_id=user_id,
                                memory_id=row["id"],
                                metadata={"source_message_id": source_message_id},
                            )
                        fresh = conn.execute(
                            "SELECT * FROM user_memories WHERE id=?", (row["id"],)
                        ).fetchone()
                        result = {
                            "status": "duplicate",
                            "id": row["id"],
                            "snapshot": dict(fresh or row),
                        }
                        break

                if result is None:
                    memory_id = new_id("umem")
                    superseded: list[str] = []
                    superseded_snapshots: list[dict[str, Any]] = []
                    matching = [
                        row for row in active
                        if scope == "personal" and subject and predicate
                        and row["subject"] == subject
                        and row["predicate"] == predicate
                    ]
                    incoming_can_supersede = (
                        source_category != "inferred" and status != "pending"
                    )
                    conflicting_same_ts = (
                        incoming_can_supersede
                        and bool(matching)
                        and all(row["source_category"] == "user_stated" for row in matching)
                        and all(str(row["source_ts"] or "") == source_ts for row in matching)
                        and any(row["object_text"] != object_text for row in matching)
                    )
                    stale_write = False
                    disputed = False
                    for row in matching:
                        row_dt = _timestamp(row["source_ts"])
                        incoming_dt = _timestamp(source_ts)
                        if row_dt is not None and incoming_dt is not None and incoming_dt < row_dt:
                            stale_write = True
                            break
                    if incoming_can_supersede and not conflicting_same_ts and not stale_write:
                        for row in matching:
                            row_dt = _timestamp(row["source_ts"])
                            incoming_dt = _timestamp(source_ts)
                            if row_dt is not None and incoming_dt is not None and incoming_dt < row_dt:
                                stale_write = True
                                break
                            superseded_snapshots.append(dict(row))
                            updated = conn.execute(
                                "UPDATE user_memories SET valid_to=?, superseded_by=?, updated_at=?"
                                " WHERE id=? AND updated_at=?",
                                (now, memory_id, now, row["id"], row["updated_at"]),
                            )
                            if int(updated.rowcount) == 0:
                                # PG optimistic-lock guard: another writer won the
                                # slot, so this late value must not overwrite it.
                                latest = conn.execute(
                                    "SELECT * FROM user_memories WHERE id=?", (row["id"],)
                                ).fetchone()
                                stale_write = True
                                superseded_snapshots.pop()
                                if latest is not None:
                                    result = {
                                        "status": "stale_write",
                                        "id": memory_id,
                                        "snapshot": dict(latest),
                                    }
                                break
                            superseded.append(row["id"])

                    if result is not None:
                        _record_audit(
                            conn,
                            event_type="memory_write",
                            action="stale_write",
                            user_id=user_id,
                            memory_id=memory_id,
                            metadata={"reason": "optimistic_lock_conflict"},
                        )
                    else:
                        if stale_write:
                            effective_valid_to: str | None = now
                        elif conflicting_same_ts:
                            disputed = True
                            effective_valid_to = None
                            for row in matching:
                                conn.execute(
                                    "UPDATE user_memories SET status='disputed', updated_at=?"
                                    " WHERE id=? AND valid_to IS NULL",
                                    (now, row["id"]),
                                )
                            status = "disputed"
                        else:
                            effective_valid_to = None
                        conn.execute(
                            """
                            INSERT INTO user_memories(id, user_id, kind, content, subject,
                                predicate, object_text, importance, confidence, hits,
                                source_conversation_id, source_message_id, source_ts,
                                created_at, updated_at, last_used_at, valid_from, scope,
                                scope_id, agent_id, source_uri, evidence_snippet, created_by,
                                status, approved_by, approved_at, authority,
                                source_category, use_authorized, valid_to, superseded_by)
                            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                            """,
                            (
                                memory_id, user_id, kind, content, subject, predicate,
                                object_text, max(0.0, min(1.0, float(importance))),
                                max(0.0, min(1.0, float(confidence))), 0,
                                source_conversation_id, source_message_id, source_ts,
                                now, now, now, now, scope, scope_id, agent_id,
                                source_uri or (
                                    f"conversation:{source_conversation_id}"
                                    if source_conversation_id else ""
                                ),
                                evidence_snippet[:MAX_CONTENT_CHARS], user_id, status,
                                "", "", 0, source_category, use_authorized,
                                effective_valid_to, "",
                            ),
                        )
                        inserted = conn.execute(
                            "SELECT * FROM user_memories WHERE id=?", (memory_id,)
                        ).fetchone()
                        # J20: validate the persisted row before commit; a
                        # violation rolls back the transaction (P2).
                        self._validate_row(dict(inserted))
                        if stale_write:
                            old = superseded_snapshots or [dict(item) for item in matching]
                            _record_audit(
                                conn,
                                event_type="memory_write",
                                action="stale_write",
                                user_id=user_id,
                                memory_id=memory_id,
                                metadata={
                                    "source_ts": source_ts,
                                    "existing_source_ts": str(old[0].get("source_ts") or "") if old else "",
                                },
                            )
                            result = {
                                "status": "stale_write",
                                "id": memory_id,
                                "superseded": [],
                                "superseded_snapshots": superseded_snapshots,
                                "snapshot": dict(inserted),
                            }
                        else:
                            result = {
                                "status": "disputed" if disputed else (
                                    "superseded" if superseded else "created"
                                ),
                                "id": memory_id,
                                "superseded": superseded,
                                "superseded_snapshots": superseded_snapshots,
                                "snapshot": dict(inserted),
                            }
        except Exception as exc:
            if is_integrity_error(exc):
                conn.rollback()
                retry = conn.execute(
                    "SELECT * FROM user_memories WHERE user_id=?"
                    " AND source_message_id=? AND predicate=? AND valid_to IS NULL",
                    (user_id, source_message_id, predicate),
                ).fetchone() if source_message_id else None
                if retry is not None:
                    return {
                        "status": "duplicate",
                        "id": retry["id"],
                        "snapshot": dict(retry),
                    }
            raise
        finally:
            conn.close()
        return result

    def extract_and_remember(
        self,
        user_id: str,
        text: str,
        *,
        conversation_id: str = "",
        message_id: str = "",
        agent_id: str = "",
    ) -> list[dict[str, Any]]:
        results = []
        for candidate in extract_candidates(text):
            results.append(
                self.remember(
                    user_id,
                    source_conversation_id=conversation_id,
                    source_message_id=message_id,
                    source_uri=f"conversation:{conversation_id}" if conversation_id else "",
                    evidence_snippet=text,
                    agent_id=agent_id,
                    auto=True,
                    **candidate,
                )
            )
        return results

    def get_preference(self, user_id: str, dimension: str) -> str | None:
        """Return the current personal preference value for a dimension."""
        dimension = str(dimension or "").strip()
        if dimension not in PREFERENCE_DIMENSIONS:
            raise ValueError(f"未知偏好维度：{dimension}")
        predicates = [dimension]
        if dimension == "address":
            predicates.append("称呼")
        elif dimension == "general":
            predicates.append("偏好")
        placeholders = ",".join("?" for _ in predicates)
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT object_text FROM user_memories"
                " WHERE user_id=? AND scope='personal' AND kind='preference'"
                f" AND predicate IN ({placeholders})"
                " AND valid_to IS NULL AND status='active'"
                " ORDER BY updated_at DESC, created_at DESC, id DESC LIMIT 1",
                (user_id, *predicates),
            ).fetchone()
            value = str(row["object_text"] or "").strip() if row else ""
            return value or None
        finally:
            conn.close()

    @staticmethod
    def _visible_clause(
        user_id: str, user: dict[str, Any] | None, *, agent_id: str | None = None
    ) -> tuple[str, list[Any]]:
        conditions: list[str] = []
        params: list[Any] = []

        def add(condition: str, values: list[Any]) -> None:
            if agent_id is not None:
                condition = f"({condition}) AND (agent_id='' OR agent_id=?)"
                values = values + [agent_id]
            conditions.append(condition)
            params.extend(values)

        add("user_id=? AND scope='personal'", [user_id])
        if user:
            role = str(user.get("role") or "member")
            department = str(user.get("department") or "")
            if role == "admin":
                add("scope='department'", [])
            elif department:
                add("scope='department' AND scope_id=?", [department])
            add("scope='org'", [])
        return "(" + " OR ".join(conditions) + ")", params

    def recall(
        self,
        user_id: str,
        query: str,
        *,
        k: int = 5,
        max_chars: int = MAX_RECALL_CHARS,
        user: dict[str, Any] | None = None,
        agent_id: str = "",
    ) -> list[dict[str, Any]]:
        query = (query or "").strip()
        conn = self._conn()
        try:
            visible, params = self._visible_clause(user_id, user, agent_id=agent_id)
            rows = conn.execute(
                "SELECT * FROM user_memories WHERE " + visible
                + " AND valid_to IS NULL AND status IN ('active','disputed')"
                " ORDER BY last_used_at DESC LIMIT 200",
                tuple(params),
            ).fetchall()
            if not rows:
                return []
            q_tokens = {t for t, _ in embed_tokens(query)}
            scored = []
            now = datetime.now(timezone.utc)
            for row in rows:
                item = dict(row)
                tokens = {t for t, _ in embed_tokens(item["content"])}
                lexical = (
                    len(q_tokens & tokens) / len(q_tokens | tokens)
                    if q_tokens and tokens
                    else 0.0
                )
                try:
                    last = datetime.fromisoformat(item["last_used_at"])
                    if last.tzinfo is None:
                        last = last.replace(tzinfo=timezone.utc)
                    idle_days = max(0.0, (now - last).total_seconds() / 86400)
                except (TypeError, ValueError):
                    idle_days = 0.0
                if lexical <= 0 and item["kind"] != "preference":
                    continue
                recency = math.exp(-0.01 * idle_days)
                score = (
                    0.55 * lexical
                    + 0.20 * float(item["importance"])
                    + 0.15 * float(item["confidence"])
                    + 0.10 * recency
                    + (0.03 if item["kind"] == "preference" else 0.0)
                )
                item["score"] = round(score, 4)
                scored.append(item)
            scored.sort(key=lambda x: (-x["score"], x["last_used_at"]))

            selected: list[dict[str, Any]] = []
            used_chars = 0
            for item in scored:
                if len(selected) >= max(1, min(int(k), 12)):
                    break
                if any(_similarity(item["content"], prev["content"]) >= NEAR_DUPLICATE for prev in selected):
                    continue
                rendered = (
                    _preference_recall_content(item)
                    if item["kind"] == "preference"
                    else item["content"]
                )
                if item["status"] == "disputed":
                    item["disputed"] = True
                    item["dispute_group"] = "|".join((
                        str(item["user_id"]), str(item["scope"]), str(item["scope_id"]),
                        str(item["subject"]), str(item["predicate"]),
                    ))
                    rendered = "[争议·未裁决] " + rendered
                    item["content"] = rendered
                if item["kind"] == "preference" and len(rendered) <= int(max_chars):
                    item["preference_dimension"] = _preference_dimension_key(item)
                    item["content"] = rendered
                    rendered = item["content"]
                if used_chars + len(rendered) > max(120, int(max_chars)):
                    continue
                selected.append(item)
                used_chars += len(rendered)

            for item in selected:
                if item["kind"] == "preference":
                    item.setdefault("preference_dimension", _preference_dimension_key(item))

            if selected:
                with conn:
                    conn.executemany(
                        "UPDATE user_memories SET hits=hits+1, last_used_at=? WHERE id=?",
                        [(iso(), item["id"]) for item in selected],
                    )
                for item in selected:
                    item["hits"] = int(item["hits"]) + 1
            return selected
        finally:
            conn.close()

    def snapshot(
        self, memory_id: str, *, include_deleted: bool = False
    ) -> dict[str, Any] | None:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM user_memories WHERE id=?", (memory_id,)
            ).fetchone()
            if row is None or (row["status"] == "deleted" and not include_deleted):
                return None
            return dict(row)
        finally:
            conn.close()

    def _restore_snapshot(self, snapshot: dict[str, Any]) -> None:
        validate_contract("user_memory_row", snapshot)
        columns = [
            "id", "user_id", "kind", "content", "subject", "predicate",
            "object_text", "importance", "confidence", "hits",
            "source_conversation_id", "source_message_id", "source_ts", "created_at",
            "updated_at", "last_used_at", "valid_from", "scope", "scope_id",
            "agent_id", "source_uri", "evidence_snippet", "created_by", "status",
            "approved_by", "approved_at", "authority", "source_category",
            "use_authorized", "valid_to", "superseded_by",
        ]
        values = [snapshot.get(column) for column in columns]
        conn = self._conn()
        try:
            with conn:
                conn.execute("DELETE FROM user_memories WHERE id=?", (snapshot.get("id"),))
                placeholders = ",".join("?" for _ in columns)
                conn.execute(
                    f"INSERT INTO user_memories({','.join(columns)}) VALUES({placeholders})",
                    tuple(values),
                )
        finally:
            conn.close()

    def approve(
        self, memory_id: str, *, approver: str, user: dict[str, Any]
    ) -> dict[str, Any] | None:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM user_memories WHERE id=?", (memory_id,)
            ).fetchone()
            if row is None or row["status"] != "pending":
                return None
            scope = str(row["scope"] or "personal")
            role = str(user.get("role") or "member")
            allowed = role == "admin" or (
                role == "manager"
                and scope == "department"
                and row["scope_id"] == str(user.get("department") or "")
            )
            if not allowed:
                return None
            authority = 2 if role == "admin" else 1
            now = iso()
            with conn:
                conflicts = conn.execute(
                    "SELECT * FROM user_memories WHERE scope=? AND scope_id=?"
                    " AND subject=? AND predicate=? AND valid_to IS NULL"
                    " AND status IN ('active','disputed') AND id<>?",
                    (scope, row["scope_id"], row["subject"], row["predicate"], memory_id),
                ).fetchall() if row["subject"] and row["predicate"] else []
                for conflict in conflicts:
                    conflict_dt = _timestamp(conflict["source_ts"])
                    row_dt = _timestamp(row["source_ts"])
                    if (
                        row["source_category"] == "inferred"
                        and conflict_dt is not None and row_dt is not None
                        and row_dt < conflict_dt
                    ):
                        return None
                for conflict in conflicts:
                    if int(conflict["authority"] or 0) > authority:
                        raise MemoryConflict(
                            f"现有记忆权威性更高（{conflict['authority']} > {authority}）"
                        )
                if self.semantic_judge is not None:
                    others = conn.execute(
                        "SELECT content FROM user_memories WHERE scope=? AND scope_id=?"
                        " AND valid_to IS NULL AND status='active' AND id<>? LIMIT 10",
                        (scope, row["scope_id"], memory_id),
                    ).fetchall()
                    for other in others:
                        relation = self._semantic_relation(
                            other["content"], row["content"]
                        )
                        if relation == "conflict":
                            raise MemoryConflict("与已有共享记忆语义冲突")
                for conflict in conflicts:
                    conn.execute(
                        "UPDATE user_memories SET valid_to=?, superseded_by=?, updated_at=?"
                        " WHERE id=? AND updated_at=?",
                        (now, memory_id, now, conflict["id"], conflict["updated_at"]),
                    )
                self._validate_row(
                    {
                        **dict(row),
                        "status": "active",
                        "approved_by": approver,
                        "approved_at": now,
                        "authority": authority,
                        "updated_at": now,
                    },
                    previous_status=str(row["status"]),
                    via="approve",
                )
                conn.execute(
                        "UPDATE user_memories SET status='active', approved_by=?,"
                        " approved_at=?, authority=?, updated_at=? WHERE id=?"
                        " AND updated_at=?",
                        (approver, now, authority, now, memory_id, row["updated_at"]),
                )
            return self.snapshot(memory_id)
        finally:
            conn.close()

    def reject(
        self, memory_id: str, *, approver: str, user: dict[str, Any], note: str = ""
    ) -> dict[str, Any] | None:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM user_memories WHERE id=?", (memory_id,)
            ).fetchone()
            if row is None or row["status"] != "pending":
                return None
            scope = str(row["scope"] or "personal")
            role = str(user.get("role") or "member")
            allowed = role == "admin" or (
                role == "manager"
                and scope == "department"
                and row["scope_id"] == str(user.get("department") or "")
            )
            if not allowed:
                return None
            now = iso()
            with conn:
                self._validate_row(
                    {
                        **dict(row),
                        "status": "rejected",
                        "approved_by": approver,
                        "approved_at": now,
                        "authority": 0,
                        "updated_at": now,
                    },
                    previous_status=str(row["status"]),
                    via="reject",
                )
                conn.execute(
                    "UPDATE user_memories SET status='rejected', approved_by=?,"
                    " approved_at=?, authority=0, updated_at=? WHERE id=?"
                    " AND updated_at=?",
                    (approver, now, now, memory_id, row["updated_at"]),
                )
            return self.snapshot(memory_id)
        finally:
            conn.close()

    def pending(self, *, user: dict[str, Any]) -> list[dict[str, Any]]:
        conn = self._conn()
        try:
            role = str(user.get("role") or "member")
            if role == "admin":
                rows = conn.execute(
                    "SELECT * FROM user_memories WHERE status='pending'"
                    " AND valid_to IS NULL ORDER BY created_at DESC"
                ).fetchall()
            elif role == "manager":
                rows = conn.execute(
                    "SELECT * FROM user_memories WHERE status='pending'"
                    " AND valid_to IS NULL AND scope='department' AND scope_id=?"
                    " ORDER BY created_at DESC",
                    (str(user.get("department") or ""),),
                ).fetchall()
            else:
                return []
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def undo_event(self, metadata: dict[str, Any]) -> dict[str, Any] | None:
        """Undo a memory audit event using its stored snapshots."""
        snapshot = metadata.get("snapshot")
        if not isinstance(snapshot, dict) or not snapshot.get("id"):
            return None
        action = str(metadata.get("op") or "")
        if action == "delete":
            self._restore_snapshot(snapshot)
            return {"action": "restore", "memory_id": snapshot["id"]}
        if action == "create":
            conn = self._conn()
            try:
                with conn:
                    conn.execute("DELETE FROM user_memories WHERE id=?", (snapshot["id"],))
            finally:
                conn.close()
            for old in metadata.get("superseded_snapshots") or []:
                if isinstance(old, dict) and old.get("id"):
                    self._restore_snapshot(old)
            return {"action": "delete", "memory_id": snapshot["id"]}
        if action in {"approve", "reject"} and metadata.get("previous_status"):
            conn = self._conn()
            try:
                with conn:
                    conn.execute(
                        "UPDATE user_memories SET status=?, approved_by='', approved_at='',"
                        " updated_at=? WHERE id=?",
                        (metadata["previous_status"], iso(), snapshot["id"]),
                    )
            finally:
                conn.close()
            return {"action": "status", "memory_id": snapshot["id"], "status": metadata["previous_status"]}
        return None

    def team(
        self,
        *,
        user: dict[str, Any],
        scope: str = "",
        status: str = "",
        agent_id: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        role = str(user.get("role") or "member")
        if role not in {"admin", "manager"}:
            return []
        clauses = ["scope IN ('department','org')", "valid_to IS NULL"]
        params: list[Any] = []
        if scope in {"department", "org"}:
            clauses.append("scope=?")
            params.append(scope)
        if status in {"active", "pending", "rejected"}:
            clauses.append("status=?")
            params.append(status)
        if agent_id:
            clauses.append("agent_id=?")
            params.append(agent_id)
        if role != "admin":
            clauses.append("(scope='org' OR scope_id=?)")
            params.append(str(user.get("department") or ""))
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT * FROM user_memories WHERE " + " AND ".join(clauses)
                + " ORDER BY created_at DESC LIMIT ?",
                (*params, max(1, min(int(limit), 500))),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def consolidate_all(self, *, expire_days: int = 180) -> dict[str, Any]:
        conn = self._conn()
        try:
            users = [
                row["user_id"]
                for row in conn.execute(
                    "SELECT DISTINCT user_id FROM user_memories WHERE valid_to IS NULL"
                    " AND scope='personal'"
                ).fetchall()
            ]
        finally:
            conn.close()
        merged = 0
        expired = 0
        for user_id in users:
            result = self.consolidate(user_id, expire_days=expire_days)
            merged += int(result.get("merged") or 0)
            expired += int(result.get("expired") or 0)
        return {"users": len(users), "merged": merged, "expired": expired}

    def temporal_graph(
        self,
        user_id: str,
        *,
        user: dict[str, Any] | None = None,
        agent_id: str = "",
        as_of: str = "",
        query: str = "",
        limit: int = 200,
    ) -> dict[str, Any]:
        visible, params = self._visible_clause(user_id, user, agent_id=agent_id)
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT * FROM user_memories WHERE " + visible
                + " AND status <> 'deleted'"
                + " ORDER BY created_at ASC LIMIT ?",
                (*params, max(1, min(int(limit), 500))),
            ).fetchall()
        finally:
            conn.close()
        needle = (query or "").strip().lower()

        def timestamp(value: str) -> datetime | None:
            try:
                parsed = datetime.fromisoformat(value)
                return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                return None

        cutoff = timestamp(as_of) if as_of else None
        nodes: dict[str, dict[str, Any]] = {}
        edges: list[dict[str, Any]] = []
        for row in rows:
            start = str(row["valid_from"] or row["created_at"] or "")
            end = str(row["valid_to"] or "")
            start_dt = timestamp(start)
            end_dt = timestamp(end) if end else None
            if cutoff is not None:
                if start_dt is not None and start_dt > cutoff:
                    continue
                if end_dt is not None and end_dt <= cutoff:
                    continue
            subject = str(row["subject"] or "").strip()
            predicate = str(row["predicate"] or "").strip()
            object_text = str(row["object_text"] or "").strip()
            if not subject and not predicate:
                continue
            if needle and needle not in (
                subject + " " + predicate + " " + object_text + " " + row["content"]
            ).lower():
                continue
            for name in (subject, object_text):
                if name:
                    nodes.setdefault(f"entity:{name}", {
                        "id": f"entity:{name}", "name": name, "type": "entity",
                    })
            if subject and object_text:
                nodes.setdefault(f"entity:{subject}", {
                    "id": f"entity:{subject}", "name": subject, "type": "entity",
                })
                status = (
                    "current" if not end and row["status"] == "active"
                    else "pending" if row["status"] == "pending"
                    else "disputed" if row["status"] == "disputed"
                    else "rejected" if row["status"] == "rejected"
                    else "deleted" if row["status"] == "deleted"
                    else "historical"
                )
                edges.append({
                    "id": row["id"],
                    "subject": subject,
                    "predicate": predicate or "相关",
                    "object": object_text,
                    "valid_from": start,
                    "valid_to": end,
                    "status": status,
                    "scope": row["scope"],
                    "agent_id": row["agent_id"],
                    "confidence": row["confidence"],
                    "authority": row["authority"],
                })
        counts: dict[str, int] = {}
        for edge in edges:
            counts[edge["status"]] = counts.get(edge["status"], 0) + 1
        return {
            "as_of": as_of,
            "nodes": list(nodes.values()),
            "edges": edges,
            "counts": counts,
        }

    def add_attachment(
        self,
        memory_id: str,
        *,
        user_id: str,
        kind: str,
        filename: str,
        mime: str,
        path: str,
        caption: str = "",
    ) -> dict[str, Any]:
        attachment_id = new_id("matt")
        now = iso()
        conn = self._conn()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO memory_attachments(id, memory_id, user_id, kind, filename,"
                    " mime, path, caption, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (attachment_id, memory_id, user_id, kind, filename, mime, path, caption[:500], now),
                )
        finally:
            conn.close()
        return {
            "id": attachment_id,
            "memory_id": memory_id,
            "kind": kind,
            "filename": filename,
            "mime": mime,
            "caption": caption[:500],
            "created_at": now,
        }

    def get_attachment(self, attachment_id: str) -> dict[str, Any] | None:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM memory_attachments WHERE id=?", (attachment_id,)
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def attachments(self, memory_id: str) -> list[dict[str, Any]]:
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT * FROM memory_attachments WHERE memory_id=? ORDER BY created_at DESC",
                (memory_id,),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def consolidate(self, user_id: str, *, expire_days: int = 0) -> dict[str, Any]:
        """Merge near-duplicate active memories and optionally expire stale low-value ones."""
        conn = self._conn()
        merged = 0
        expired = 0
        now = iso()
        try:
            with conn:
                rows = conn.execute(
                    "SELECT * FROM user_memories WHERE user_id=? AND valid_to IS NULL"
                    " AND status IN ('active','disputed')",
                    (user_id,),
                ).fetchall()
                rows = sorted(
                    rows,
                    key=lambda row: (
                        float(row["confidence"]) * 0.6 + float(row["importance"]) * 0.4,
                        row["updated_at"],
                    ),
                    reverse=True,
                )
                discarded: set[str] = set()
                for index, row in enumerate(rows):
                    if row["id"] in discarded:
                        continue
                    for other in rows[index + 1:]:
                        if other["id"] in discarded:
                            continue
                        same_slot = (
                            row["subject"]
                            and row["subject"] == other["subject"]
                            and row["predicate"] == other["predicate"]
                        )
                        if same_slot and "disputed" in {row["status"], other["status"]}:
                            continue
                        similarity = _similarity(row["content"], other["content"])
                        semantic = (
                            not same_slot
                            and row["kind"] == other["kind"]
                            and similarity >= SEMANTIC_CANDIDATE
                            and similarity < NEAR_DUPLICATE
                            and self._semantically_same(row["content"], other["content"], row["kind"])
                        )
                        if not same_slot and similarity < NEAR_DUPLICATE and not semantic:
                            continue
                        conn.execute(
                            "UPDATE user_memories SET valid_to=?, superseded_by=?, updated_at=?"
                            " WHERE id=?",
                            (now, row["id"], now, other["id"]),
                        )
                        discarded.add(other["id"])
                        merged += 1

                if expire_days > 0:
                    cutoff = datetime.now(timezone.utc).timestamp() - expire_days * 86400
                    for row in rows:
                        if row["id"] in discarded:
                            continue
                        try:
                            created = datetime.fromisoformat(row["created_at"]).timestamp()
                        except (TypeError, ValueError):
                            continue
                        if created < cutoff and float(row["importance"]) < 0.3:
                            conn.execute(
                                "UPDATE user_memories SET valid_to=?, updated_at=? WHERE id=?",
                                (now, now, row["id"]),
                            )
                            expired += 1
        finally:
            conn.close()
        return {"merged": merged, "expired": expired, "stats": self.stats(user_id)}

    def stats(self, user_id: str, *, user: dict[str, Any] | None = None) -> dict[str, Any]:
        conn = self._conn()
        try:
            visible, params = self._visible_clause(user_id, user)
            active = conn.execute(
                "SELECT COUNT(*) AS c FROM user_memories WHERE " + visible
                + " AND valid_to IS NULL AND status='active'",
                tuple(params),
            ).fetchone()["c"]
            total = conn.execute(
                "SELECT COUNT(*) AS c FROM user_memories WHERE " + visible,
                tuple(params),
            ).fetchone()["c"]
            pending = conn.execute(
                "SELECT COUNT(*) AS c FROM user_memories WHERE " + visible
                + " AND valid_to IS NULL AND status='pending'",
                tuple(params),
            ).fetchone()["c"]
            kinds = {
                row["kind"]: row["c"]
                for row in conn.execute(
                    "SELECT kind, COUNT(*) AS c FROM user_memories"
                    " WHERE " + visible + " AND valid_to IS NULL AND status='active'"
                    " GROUP BY kind",
                    tuple(params),
                ).fetchall()
            }
            avg = conn.execute(
                "SELECT AVG(confidence) AS c FROM user_memories"
                " WHERE " + visible + " AND valid_to IS NULL AND status='active'",
                tuple(params),
            ).fetchone()["c"]
            return {
                "active": int(active),
                "pending": int(pending),
                "disputed": int(conn.execute(
                    "SELECT COUNT(*) AS c FROM user_memories WHERE " + visible
                    + " AND valid_to IS NULL AND status='disputed'",
                    tuple(params),
                ).fetchone()["c"]),
                "superseded": int(total - active),
                "kinds": kinds,
                "avg_confidence": round(float(avg or 0), 3),
            }
        finally:
            conn.close()

    def list(
        self,
        user_id: str,
        *,
        limit: int = 50,
        user: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        conn = self._conn()
        try:
            visible, params = self._visible_clause(user_id, user)
            rows = conn.execute(
                "SELECT * FROM user_memories WHERE " + visible
                + " AND valid_to IS NULL AND status IN ('active','pending','disputed')"
                " ORDER BY created_at DESC LIMIT ?",
                (*params, max(1, min(int(limit), 200))),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def forget(
        self,
        user_id: str,
        memory_id: str,
        *,
        user: dict[str, Any] | None = None,
    ) -> bool:
        conn = self._conn()
        tombstone_row: dict[str, Any] | None = None
        updated_count = 0
        try:
            row = conn.execute(
                "SELECT * FROM user_memories WHERE id=?", (memory_id,)
            ).fetchone()
            if row is None or row["status"] == "deleted":
                return False
            scope = str(row["scope"] or "personal")
            allowed = row["user_id"] == user_id and scope == "personal"
            if user:
                role = str(user.get("role") or "member")
                if scope == "org":
                    allowed = role == "admin"
                elif scope == "department":
                    allowed = role == "admin" or (
                        role == "manager"
                        and row["scope_id"] == str(user.get("department") or "")
                    )
            if not allowed:
                return False
            now = iso()
            with conn:
                _pg_advisory_lock(
                    conn, row["user_id"], row["source_message_id"], row["predicate"]
                )
                row = conn.execute(
                    "SELECT * FROM user_memories WHERE id=?", (memory_id,)
                ).fetchone()
                if row is None or row["status"] == "deleted":
                    updated_count = 0
                    tombstone_row = None
                else:
                    targets = [row]
                    if row["source_message_id"] and row["predicate"]:
                        targets.extend(conn.execute(
                            "SELECT * FROM user_memories WHERE user_id=?"
                            " AND source_message_id=? AND predicate=?"
                            " AND status <> 'deleted' AND id<>?",
                            (
                                row["user_id"], row["source_message_id"],
                                row["predicate"], memory_id,
                            ),
                        ).fetchall())
                    for target in targets:
                        updated = conn.execute(
                            "UPDATE user_memories SET status='deleted', valid_to=?,"
                            " use_authorized=0, superseded_by=?, updated_at=?"
                            " WHERE id=? AND updated_at=?",
                            (
                                now, f"tombstone:{memory_id}", now,
                                target["id"], target["updated_at"],
                            ),
                        )
                    updated_count = int(updated.rowcount)
                    if updated_count > 0:
                        tombstone_row = dict(row)
                        _record_audit(
                            conn,
                            event_type="memory_delete",
                            action="tombstone",
                            user_id=row["user_id"],
                            memory_id=memory_id,
                            metadata={
                                "source_conversation_id": row["source_conversation_id"],
                                "derived_cleanup": "queued",
                            },
                        )
        finally:
            conn.close()
        if tombstone_row is not None:
            self._mark_derived_stale(tombstone_row)
        return tombstone_row is not None

    def _mark_derived_stale(self, row: dict[str, Any]) -> None:
        """Asynchronously invalidate derived artifacts (separate transaction).

        The tombstone itself is committed first. L1 summaries are invalidated so
        the next generation excludes the deleted memory. Memory evidence remains
        on the tombstone for audit and is excluded from injection by status.
        Profile/pi snapshot tables are optional and have no built-in references
        in this schema; when they are added they must honor the same tombstone.
        """
        conversation_id = str(row.get("source_conversation_id") or "")
        if not conversation_id:
            return
        conn = self._conn()
        try:
            with conn:
                updated = conn.execute(
                    "UPDATE conversation_summaries SET stale=1 WHERE conversation_id=?",
                    (conversation_id,),
                )
                _record_audit(
                    conn,
                    event_type="memory_delete",
                    action="derived_cleanup",
                    user_id=str(row.get("user_id") or ""),
                    memory_id=str(row.get("id") or ""),
                    status="ok" if int(updated.rowcount) > 0 else "noop",
                    metadata={"conversation_id": conversation_id},
                )
        except Exception as exc:  # noqa: BLE001 - derived cleanup is soft
            LOG.warning("memory derived cleanup failed: %s", exc)
        finally:
            conn.close()

    # ------------------------------------------------- U1 converged write surface

    def archive(
        self,
        memory_id: str,
        *,
        now: str = "",
        user_id: str = "",
        scope: str = "",
        superseded_by: str = "",
        touch_last_used: bool = False,
    ) -> dict[str, Any] | None:
        """Single archive surface for ``user_memories`` (U1).

        Replaces direct ``UPDATE user_memories SET status='archived'`` in
        UserProfiler.delete_memory and MemoryCurator._expire_row. Audit rows
        stay at the API/sweep boundary so event provenance is single-sourced.
        """
        if not memory_id:
            return None
        now = now or iso()
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM user_memories WHERE id=?", (memory_id,)
            ).fetchone()
            if row is None:
                return None
            rec = dict(row)
            if user_id and str(rec["user_id"]) != user_id:
                return None
            if scope and str(rec.get("scope") or "") != scope:
                return None
            if str(rec.get("valid_to") or ""):
                return None
            self._validate_row(
                {
                    **rec,
                    "status": "archived",
                    "valid_to": now,
                    "updated_at": now,
                    **({"superseded_by": superseded_by} if superseded_by else {}),
                },
                previous_status=str(rec["status"]),
                via="archive",
                valid_to=now,
            )
            sets = ["status='archived'", "valid_to=?", "updated_at=?"]
            params: list[Any] = [now, now]
            if superseded_by:
                sets.append("superseded_by=?")
                params.append(superseded_by)
            if touch_last_used:
                sets.append("last_used_at=?")
                params.append(now)
            params.append(memory_id)
            with conn:
                updated = conn.execute(
                    "UPDATE user_memories SET " + ", ".join(sets)
                    + " WHERE id=? AND status IN ('active','pending','disputed')"
                    " AND valid_to IS NULL",
                    tuple(params),
                )
                if int(updated.rowcount) == 0:
                    return None
            rec.update({"status": "archived", "valid_to": now, "updated_at": now})
            if superseded_by:
                rec["superseded_by"] = superseded_by
            if touch_last_used:
                rec["last_used_at"] = now
            return rec
        finally:
            conn.close()

    def merge_supersede(
        self,
        superseded_id: str,
        kept_row: dict[str, Any],
        *,
        now: str = "",
        evidence: str = "",
    ) -> bool:
        """Supersede one sweep-merged row in favour of ``kept_row``.

        Both ``superseded_by`` and ``valid_to`` are always written (U2 contract).
        """
        now = now or iso()
        conn = self._conn()
        try:
            with conn:
                # kept_row may be a remember() result dict; validate the real
                # stored successor row on the U1 surface (J20).
                kept = conn.execute(
                    "SELECT * FROM user_memories WHERE id=?", (kept_row["id"],)
                ).fetchone()
                if kept is not None:
                    self._validate_row(dict(kept))
                old = conn.execute(
                    "SELECT * FROM user_memories WHERE id=? AND valid_to IS NULL"
                    " AND status='active'",
                    (superseded_id,),
                ).fetchone()
                if old is not None:
                    self._validate_row(
                        {
                            **dict(old),
                            "status": "active",
                            "valid_to": now,
                            "superseded_by": kept_row["id"],
                            "updated_at": now,
                        },
                        via="supersede",
                    )
                updated = conn.execute(
                    "UPDATE user_memories SET valid_to=?, superseded_by=?, updated_at=?"
                    " WHERE id=? AND valid_to IS NULL AND status='active'",
                    (now, kept_row["id"], now, superseded_id),
                )
                if int(updated.rowcount) == 0:
                    return False
                if evidence and evidence != str(kept_row.get("evidence_snippet") or ""):
                    conn.execute(
                        "UPDATE user_memories SET evidence_snippet=? WHERE id=?",
                        (evidence, kept_row["id"]),
                    )
            return True
        finally:
            conn.close()

    def hard_delete(
        self,
        memory_id: str,
        *,
        expected_status: str = "archived",
    ) -> bool:
        """Hard delete one row and its attachments (sweep / user-initiated)."""
        if not memory_id:
            return False
        conn = self._conn()
        try:
            with conn:
                sql = "DELETE FROM user_memories WHERE id=?"
                params: list[Any] = [memory_id]
                if expected_status:
                    sql += " AND status=?"
                    params.append(expected_status)
                deleted = conn.execute(sql, tuple(params))
                if int(deleted.rowcount) == 0:
                    return False
                try:
                    conn.execute(
                        "DELETE FROM memory_attachments WHERE memory_id=?", (memory_id,)
                    )
                except Exception:  # noqa: BLE001 - attachments table optional
                    pass
            return True
        finally:
            conn.close()
