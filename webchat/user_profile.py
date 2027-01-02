"""User profile aggregation, transparent summaries and opt-in controls.

This module intentionally keeps its schema local so it can evolve without
touching the shared database migration list.  The L1 SQL view will be created
by the database owner during the PostgreSQL rollout; until then the equivalent
aggregation is exposed as :func:`get_profile_aggregate`.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db import connect
from .util import iso
from .user_memory import PREFERENCE_DIMENSIONS, STATUS_TRANSITIONS  # noqa: F401 - U2 contract

LOG = logging.getLogger("webchat.profile")

PROFILE_TABLE = """
CREATE TABLE IF NOT EXISTS user_profile (
    user_id            TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    summary            TEXT NOT NULL DEFAULT '',
    sentences_json     TEXT NOT NULL DEFAULT '[]',
    sources_json       TEXT NOT NULL DEFAULT '[]',
    refreshed_at       TEXT NOT NULL DEFAULT '',
    model              TEXT NOT NULL DEFAULT '',
    behavior_opt_in    INTEGER NOT NULL DEFAULT 0
)
"""
PROFILE_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_user_profile_refreshed "
    "ON user_profile(refreshed_at DESC)"
)

HALF_LIFE_DAYS = 90.0
MAX_AGGREGATE_MEMORIES = 200
MAX_SUMMARY_MEMORIES = 12
MIN_SENTENCES = 3
MAX_SENTENCES = 5

_SYSTEM_PROMPT = """你是用户画像摘要器。输出 JSON，不要输出其它内容。
画像只能用于改善当前用户获得的服务，禁止用于绩效、考核、监控或其它人员评价。
根据结构化聚合和用户本人的 active 记忆生成 3 到 5 句可解释画像。
每句必须通过 memory_ids 明确引用支撑它的记忆条目 id；不得引用输入之外的 id。
如果证据不足，明确说证据有限，不要推断敏感属性。只输出：
{"sentences":[{"text":"...","memory_ids":["..."]}]}"""

_TOPIC_STOPWORDS = {
    "一下", "一些", "这个", "那个", "什么", "怎么", "如何", "为什么", "可以",
    "需要", "应该", "请问", "帮我", "我们", "你们", "他们", "现在", "这里",
    "而且", "但是", "如果", "那么", "就是", "不是", "没有", "自己",
}


def _ensure_schema(conn: Any) -> None:
    """Create the local profile storage lazily.

    PostgreSQL app roles are non-DDL. A failed attempt is logged and callers
    degrade softly; the owner migration can create this table before rollout.
    """
    try:
        with conn:
            conn.execute(PROFILE_TABLE)
            conn.execute(PROFILE_INDEX)
    except Exception as exc:  # noqa: BLE001 - storage must not break chat
        LOG.warning("user_profile schema bootstrap failed: %s", exc)


def _json_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    try:
        parsed = json.loads(str(value or "[]"))
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _parse_datetime(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def weighted_profile_confidence(
    memories: list[dict[str, Any]], *, now: datetime | None = None
) -> float:
    """Return importance × confidence, weighted by recency."""
    current = now or datetime.now(timezone.utc)
    weighted_sum = 0.0
    weights = 0.0
    for row in memories[:MAX_AGGREGATE_MEMORIES]:
        created = _parse_datetime(row.get("updated_at") or row.get("created_at"))
        if created is None:
            continue
        age_days = max(0.0, (current - created).total_seconds() / 86400)
        weight = math.exp(-math.log(2) * age_days / HALF_LIFE_DAYS)
        try:
            score = float(row.get("importance") or 0) * float(row.get("confidence") or 0)
        except (TypeError, ValueError):
            score = 0.0
        weighted_sum += max(0.0, score) * weight
        weights += weight
    # Divide by item count (not by summed decay weights) so age directly
    # reduces a single item's aggregate confidence.
    return round(weighted_sum / len(memories[:MAX_AGGREGATE_MEMORIES]), 3) if weights else 0.0


def _topic_tokens(content: str) -> list[str]:
    value = (content or "").lower()
    tokens: list[str] = []
    for match in re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", value):
        if not match:
            continue
        if match.isascii():
            if len(match) > 1:
                tokens.append(match)
            continue
        for index in range(len(match) - 1):
            token = match[index : index + 2]
            if token not in _TOPIC_STOPWORDS:
                tokens.append(token)
    return tokens


def _preference_dimensions(memory_service: Any, user_id: str) -> dict[str, str | None]:
    result: dict[str, str | None] = {}
    for dimension in sorted(PREFERENCE_DIMENSIONS):
        try:
            result[dimension] = memory_service.get_preference(user_id, dimension)
        except Exception as exc:  # noqa: BLE001 - one dimension cannot break L1
            LOG.warning("profile preference %s failed: %s", dimension, exc)
            result[dimension] = None
    return result


def _personal_memory_stats(conn: Any, user_id: str) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT importance, confidence, updated_at, created_at FROM user_memories"
        " WHERE user_id=? AND scope='personal' AND valid_to IS NULL"
        " AND status='active' ORDER BY updated_at DESC LIMIT ?",
        (user_id, MAX_AGGREGATE_MEMORIES),
    ).fetchall()
    memories = [dict(row) for row in rows]
    return {
        "memory_count": len(memories),
        "average_confidence": round(
            sum(float(row.get("confidence") or 0) for row in memories) / len(memories),
            3,
        )
        if memories
        else 0.0,
        "weighted_confidence": weighted_profile_confidence(memories),
    }


def _top_topics(conn: Any, user_id: str, limit: int = 8) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT content FROM messages WHERE user_id=? AND role='user'"
        " ORDER BY created_at DESC LIMIT 300",
        (user_id,),
    ).fetchall()
    counts = Counter()
    for row in rows:
        counts.update(_topic_tokens(str(row["content"] or "")))
    return [{"topic": topic, "count": count} for topic, count in counts.most_common(limit)]


def _interaction_modes(conn: Any, user_id: str) -> dict[str, int]:
    rows = conn.execute(
        "SELECT mode, COUNT(*) AS count FROM conversations"
        " WHERE user_id=? AND status='active' GROUP BY mode",
        (user_id,),
    ).fetchall()
    return {str(row["mode"] or "unknown"): int(row["count"]) for row in rows}


def _monthly_usage(conn: Any, user_id: str, limit: int = 6) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT substr(created_at,1,7) AS month, SUM(total_tokens) AS total_tokens,"
        " SUM(cost_total) AS cost_total FROM pi_usage_events WHERE user_id=?"
        " GROUP BY substr(created_at,1,7) ORDER BY month DESC LIMIT ?",
        (user_id, max(1, min(int(limit), 24))),
    ).fetchall()
    return [
        {
            "month": str(row["month"] or ""),
            "total_tokens": int(row["total_tokens"] or 0),
            "cost_total": round(float(row["cost_total"] or 0), 6),
        }
        for row in rows
    ]


def _active_hours(conn: Any, user_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT substr(created_at,12,2) AS hour, COUNT(*) AS count"
        " FROM messages WHERE user_id=? AND role='user'"
        " GROUP BY substr(created_at,12,2) ORDER BY count DESC, hour",
        (user_id,),
    ).fetchall()
    return [
        {"hour": str(row["hour"] or ""), "count": int(row["count"] or 0)}
        for row in rows
    ]


def get_profile_aggregate(
    db_path: Path | str,
    user_id: str,
    *,
    memory_service: Any = None,
    behavior_opt_in: bool = False,
) -> dict[str, Any]:
    """SQL-computable equivalent of the planned ``user_profile_view``."""
    conn = connect(db_path)
    try:
        _ensure_schema(conn)
        result: dict[str, Any] = {
            "user_id": user_id,
            "preferences": (
                _preference_dimensions(memory_service, user_id)
                if memory_service is not None
                else {dimension: None for dimension in sorted(PREFERENCE_DIMENSIONS)}
            ),
            "memory": _personal_memory_stats(conn, user_id),
        }
        if behavior_opt_in:
            result["top_topics"] = _top_topics(conn, user_id)
            result["interaction_modes"] = _interaction_modes(conn, user_id)
            result["monthly_usage"] = _monthly_usage(conn, user_id)
            result["active_hours"] = _active_hours(conn, user_id)
        return result
    finally:
        conn.close()


def _parse_sentences(raw: Any, allowed_ids: set[str]) -> list[dict[str, Any]]:
    """Validate and normalise the LLM's cited profile sentences."""
    data: Any = raw
    text = str(raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    if isinstance(data, str):
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            try:
                data = json.loads(text[start : end + 1])
            except (TypeError, ValueError):
                data = None
        else:
            try:
                data = json.loads(text)
            except (TypeError, ValueError):
                data = None
    if not isinstance(data, dict):
        raise ValueError("profile reply is not JSON")
    values = data.get("sentences")
    if not isinstance(values, list):
        raise ValueError("profile reply has no sentences")
    parsed: list[dict[str, Any]] = []
    for value in values:
        if isinstance(value, str):
            sentence_text, ids = value.strip(), []
        elif isinstance(value, dict):
            sentence_text = str(value.get("text") or "").strip()
            ids = value.get("memory_ids", value.get("ids", []))
        else:
            continue
        if not sentence_text:
            continue
        if not isinstance(ids, list):
            ids = [ids]
        memory_ids = [str(item) for item in ids if str(item) in allowed_ids]
        if not memory_ids:
            raise ValueError("a profile sentence has no valid memory reference")
        parsed.append({"text": sentence_text, "memory_ids": list(dict.fromkeys(memory_ids))})
    if not MIN_SENTENCES <= len(parsed) <= MAX_SENTENCES:
        raise ValueError("profile reply must contain 3-5 sentences")
    return parsed


class UserProfiler:
    """Generate and persist an explainable, evidence-backed profile."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        memory_service: Any,
        chat: Any = None,
        model: str = "",
    ) -> None:
        self.db_path = Path(db_path)
        self.memory_service = memory_service
        self.chat = chat
        self.model = model or str(getattr(chat, "model", "") or "")

    def _conn(self) -> Any:
        conn = connect(self.db_path)
        _ensure_schema(conn)
        return conn

    @staticmethod
    def _row(row: Any) -> dict[str, Any]:
        data = dict(row)
        data["behavior_opt_in"] = bool(int(data.get("behavior_opt_in") or 0))
        data["sources"] = [str(item) for item in _json_list(data.get("sources_json"))]
        data["sentences"] = [
            {
                "text": str(item.get("text") or ""),
                "memory_ids": [str(id) for id in _json_list(item.get("memory_ids"))],
            }
            for item in _json_list(data.get("sentences_json"))
            if isinstance(item, dict)
        ]
        data.pop("sentences_json", None)
        data.pop("sources_json", None)
        return data

    def get(self, user_id: str, *, refresh_if_due: bool = False) -> dict[str, Any] | None:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM user_profile WHERE user_id=?", (user_id,)
            ).fetchone()
        finally:
            conn.close()
        current = self._row(row) if row is not None else None
        if refresh_if_due and self._should_refresh(current, user_id):
            refreshed = self.refresh(user_id)
            return refreshed or current
        return current

    def _should_refresh(self, profile: dict[str, Any] | None, user_id: str) -> bool:
        stats = self.get_profile_aggregate(user_id)["memory"]
        if stats["memory_count"] < 5:
            return False
        if profile is None:
            return True
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT MAX(updated_at) AS changed_at FROM user_memories"
                " WHERE user_id=? AND scope='personal' AND valid_to IS NULL"
                " AND status='active'",
                (user_id,),
            ).fetchone()
        finally:
            conn.close()
        changed_at = str(row["changed_at"] if row is not None else "") or ""
        return changed_at > str(profile.get("refreshed_at") or "")

    def get_profile_aggregate(self, user_id: str) -> dict[str, Any]:
        profile = self.get(user_id) or {}
        return get_profile_aggregate(
            self.db_path,
            user_id,
            memory_service=self.memory_service,
            behavior_opt_in=bool(profile.get("behavior_opt_in")),
        )

    def _recent_memories(self, user_id: str) -> list[dict[str, Any]]:
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT * FROM user_memories WHERE user_id=? AND scope='personal'"
                " AND valid_to IS NULL AND status='active'"
                " ORDER BY updated_at DESC, created_at DESC, id DESC LIMIT ?",
                (user_id, MAX_SUMMARY_MEMORIES),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def _memory_prompt(self, memories: list[dict[str, Any]]) -> str:
        items: list[str] = []
        for row in memories:
            evidence = " ".join(str(row.get("evidence_snippet") or "").split())
            source_uri = str(row.get("source_uri") or "")
            source_message = str(row.get("source_message_id") or "")
            items.append(
                json.dumps(
                    {
                        "id": row["id"],
                        "kind": row.get("kind", ""),
                        "content": row.get("content", ""),
                        "predicate": row.get("predicate", ""),
                        "object_text": row.get("object_text", ""),
                        "evidence": evidence[:500],
                        "source_uri": source_uri,
                        "source_message_id": source_message,
                    },
                    ensure_ascii=False,
                )
            )
        return "\n".join(items)

    def _save(
        self,
        user_id: str,
        *,
        summary: str,
        sentences: list[dict[str, Any]],
        sources: list[str],
        model: str,
    ) -> dict[str, Any]:
        now = iso()
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT behavior_opt_in FROM user_profile WHERE user_id=?", (user_id,)
            ).fetchone()
            behavior_opt_in = bool(int(row["behavior_opt_in"])) if row is not None else False
            with conn:
                conn.execute(
                    """
                    INSERT INTO user_profile(
                        user_id, summary, sentences_json, sources_json,
                        refreshed_at, model, behavior_opt_in
                    ) VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        summary=excluded.summary,
                        sentences_json=excluded.sentences_json,
                        sources_json=excluded.sources_json,
                        refreshed_at=excluded.refreshed_at,
                        model=excluded.model
                    """,
                    (
                        user_id,
                        summary,
                        json.dumps(sentences, ensure_ascii=False),
                        json.dumps(sources, ensure_ascii=False),
                        now,
                        model,
                        int(behavior_opt_in),
                    ),
                )
        finally:
            conn.close()
        return self.get(user_id)

    def refresh_if_due(self, user_id: str) -> dict[str, Any] | None:
        """Refresh entry point for background callers (Curator hook).

        Unlike the read path (``get(..., refresh_if_due=True)``) this is the
        write-side hook: it refreshes only when the stored profile is actually
        stale, never raises, and returns the saved profile. ``None`` means no
        refresh was needed or the LLM was unavailable -- both are soft
        outcomes; callers such as the Memory Curator therefore never fail on
        a profile refresh.
        """
        try:
            current = self.get(user_id)
            if not self._should_refresh(current, user_id):
                return None
            return self.refresh(user_id)
        except Exception as exc:  # noqa: BLE001 - profile is always optional
            LOG.warning("profile refresh hook failed (soft): %s", exc)
            return None

    def refresh(self, user_id: str) -> dict[str, Any] | None:
        """Refresh the summary; all failures are soft and logged."""
        try:
            memories = self._recent_memories(user_id)
            if not memories:
                return self._save(
                    user_id,
                    summary="",
                    sentences=[],
                    sources=[],
                    model=self.model,
                )
            if self.chat is None or not hasattr(self.chat, "complete"):
                return None
            aggregate = self.get_profile_aggregate(user_id)
            prompt = json.dumps(
                {
                    "aggregate": aggregate,
                    "active_memories": self._memory_prompt(memories),
                    "constraints": {
                        "min_sentences": MIN_SENTENCES,
                        "max_sentences": MAX_SENTENCES,
                        "purpose": "service_improvement_only",
                    },
                },
                ensure_ascii=False,
            )
            raw = self.chat.complete(
                _SYSTEM_PROMPT,
                prompt,
                json_mode=True,
                max_tokens=700,
            )
            allowed_ids = {str(row["id"]) for row in memories}
            sentences = _parse_sentences(raw, allowed_ids)
            sources = [
                memory_id
                for sentence in sentences
                for memory_id in sentence["memory_ids"]
            ]
            return self._save(
                user_id,
                summary="\n".join(sentence["text"] for sentence in sentences),
                sentences=sentences,
                sources=list(dict.fromkeys(sources)),
                model=self.model,
            )
        except Exception as exc:  # noqa: BLE001 - profile is optional
            LOG.warning("profile refresh failed: %s", exc)
            return None

    def set_behavior_opt_in(self, user_id: str, enabled: bool) -> bool:
        conn = self._conn()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO user_profile(user_id, behavior_opt_in)
                    VALUES(?,?)
                    ON CONFLICT(user_id) DO UPDATE SET behavior_opt_in=excluded.behavior_opt_in
                    """,
                    (user_id, int(bool(enabled))),
                )
        finally:
            conn.close()
        return bool(enabled)

    def delete_memory(self, user_id: str, memory_id: str) -> dict[str, Any] | None:
        """Soft-delete a personal memory used by this user's profile."""
        now = iso()
        conn = connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT * FROM user_memories WHERE id=?", (memory_id,)
            ).fetchone()
            if row is None:
                return None
            if str(row["user_id"]) != user_id or str(row["scope"] or "") != "personal":
                return None
            if str(row["valid_to"] or ""):
                return None
            with conn:
                conn.execute(
                    "UPDATE user_memories SET status='archived', valid_to=?,"
                    " updated_at=? WHERE id=?",
                    (now, now, memory_id),
                )
            snapshot = dict(row)
            snapshot.update({"status": "archived", "valid_to": now, "updated_at": now})
            return snapshot
        finally:
            conn.close()

    def memory_entries(self, user_id: str, memory_ids: list[str]) -> list[dict[str, Any]]:
        if not memory_ids:
            return []
        marks = ",".join("?" for _ in memory_ids)
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT id, kind, content, predicate, object_text, importance,"
                " confidence, created_at, updated_at, evidence_snippet,"
                " source_uri, source_conversation_id, source_message_id"
                f" FROM user_memories WHERE user_id=? AND scope='personal'"
                f" AND valid_to IS NULL AND status='active' AND id IN ({marks})",
                (user_id, *memory_ids),
            ).fetchall()
        finally:
            conn.close()
        by_id = {str(row["id"]): dict(row) for row in rows}
        return [by_id[item] for item in memory_ids if item in by_id]

    def invalidate(self, user_id: str) -> None:
        """Remove an unreadable/stale stored profile without deleting memories."""
        conn = self._conn()
        try:
            with conn:
                conn.execute(
                    "UPDATE user_profile SET summary='', sentences_json='[]',"
                    " sources_json='[]', refreshed_at=?, model=? WHERE user_id=?",
                    (iso(), self.model, user_id),
                )
        finally:
            conn.close()

    def payload(self, user_id: str, *, refresh_if_due: bool = False) -> dict[str, Any]:
        profile = self.get(user_id, refresh_if_due=refresh_if_due) or {}
        behavior_opt_in = bool(profile.get("behavior_opt_in"))
        aggregate = get_profile_aggregate(
            self.db_path,
            user_id,
            memory_service=self.memory_service,
            behavior_opt_in=behavior_opt_in,
        )
        sentences = profile.get("sentences") or []
        sources = [str(item) for item in profile.get("sources") or []]
        return {
            "summary": str(profile.get("summary") or ""),
            "summary_sentences": sentences,
            "sources": sources,
            "memory_entries": self.memory_entries(user_id, sources),
            "refreshed_at": str(profile.get("refreshed_at") or ""),
            "model": str(profile.get("model") or ""),
            "behavior_opt_in": behavior_opt_in,
            "aggregate": aggregate,
            "compliance": {
                "purpose": "仅用于改善当前用户获得的服务",
                "prohibited_uses": "禁止绩效、考核、监控或其它人员评价用途",
                "visibility": "仅本人可见；管理员也无权查看他人画像",
                "control": "用户可查看、删除引用记忆，并可关闭行为推断",
                "behavior_opt_in_default": False,
            },
        }
