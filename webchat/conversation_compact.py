"""Rolling conversation-history compaction (auto-compact).

Long conversations grow the history block linearly.  When the history token
estimate crosses a configurable threshold, older turns (outside a protected
"fresh tail" of the most recent ``keep_turns`` turns) are merged into one
per-conversation rolling summary and only the summary plus the fresh tail are
kept in the assembled context.

Design constraints (see ``webchat/docs/backlog/task-auto-compact.md``):

* **Idempotent** — a per-conversation watermark (``covered_until``: the key of
  the last message already summarized) prevents re-summarizing the same turns.
* **Never blocks the answer** — missing ``chat`` provider, LLM error, empty
  reply, or missing table all degrade to a hard truncation (fresh tail only)
  and never raise.
* **Zero regression** — histories that already fit under the threshold are
  returned untouched by the caller.
"""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Any, Sequence

from kb.context_budget import estimate_messages, estimate_tokens

LOG = logging.getLogger("webchat.conversation_compact")

DEFAULT_THRESHOLD = 1200
DEFAULT_KEEP_TURNS = 6

_SUMMARY_SYSTEM = """你是对话历史摘要器：把较早的对话轮次压缩成一段中文摘要，供后续回答作为背景。
硬性约束：
1. 用一到三句话（不超过 200 字）概括；
2. 必须逐字保留：人名、数字/金额、日期、关键决定、未决问题与结论；
3. 不要编造，不要输出 Markdown 或列表；
4. 只输出摘要正文。"""

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS conversation_compacts (
    conversation_id   TEXT PRIMARY KEY,
    summary           TEXT NOT NULL DEFAULT '',
    covered_until     TEXT NOT NULL DEFAULT '',
    model             TEXT NOT NULL DEFAULT '',
    tokens_before     INTEGER NOT NULL DEFAULT 0,
    tokens_after      INTEGER NOT NULL DEFAULT 0,
    updated_at        TEXT NOT NULL DEFAULT ''
)
"""


def _now_iso() -> str:
    from .util import iso

    return iso()


def message_key(message: dict[str, Any]) -> str:
    """Stable identity for a message: its id, or a content hash fallback."""
    mid = str(message.get("id") or "").strip()
    if mid:
        return mid
    role = str(message.get("role") or "")
    content = str(message.get("content") or "")
    digest = hashlib.sha1(f"{role}\x00{content}".encode("utf-8")).hexdigest()
    return "h:" + digest[:16]


def history_tokens(history: Sequence[dict[str, Any]]) -> int:
    return estimate_messages(history)


def _clean_summary(raw: Any) -> str:
    text = str(raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return " ".join(text.split())


def _format_transcript(messages: Sequence[dict[str, Any]], limit_chars: int = 4000) -> str:
    lines: list[str] = []
    for message in messages:
        role = "用户" if message.get("role") == "user" else "助手"
        text = " ".join(str(message.get("content") or "").split())
        if text:
            lines.append(f"{role}：{text[:500]}")
    out = "\n".join(lines)
    if len(out) > limit_chars:
        out = out[-limit_chars:]
    return out


class HistoryCompactor:
    """Summarize older turns into a persisted rolling summary per conversation."""

    def __init__(self, conn: Any, chat: Any = None, model: str = "") -> None:
        self.conn = conn
        self.chat = chat
        self.model = model
        self._table_ready = False

    # ------------------------------------------------------------ storage

    def _ensure_table(self) -> bool:
        if self.conn is None:
            return False
        if self._table_ready:
            return True
        if getattr(self.conn, "is_postgres", False):
            # Runtime PG roles are non-DDL; the table is created by the owner
            # (same convention as query_cache / kb tables).
            self._table_ready = True
            return True
        try:
            with self.conn:
                self.conn.execute(_CREATE_TABLE)
            self._table_ready = True
            return True
        except Exception:  # noqa: BLE001 - missing DDL privilege must degrade, not fail
            return False

    def get(self, conversation_id: str) -> dict[str, Any] | None:
        if not conversation_id or not self._ensure_table():
            return None
        try:
            row = self.conn.execute(
                "SELECT * FROM conversation_compacts WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
        except Exception:  # noqa: BLE001 - storage is optional
            return None
        if row is None:
            return None
        data = dict(row)
        data["summary"] = str(data.get("summary") or "")
        data["covered_until"] = str(data.get("covered_until") or "")
        return data

    def _save(
        self,
        conversation_id: str,
        summary: str,
        covered_until: str,
        tokens_before: int,
        tokens_after: int,
    ) -> None:
        self._ensure_table()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO conversation_compacts
                    (conversation_id, summary, covered_until, model, tokens_before,
                     tokens_after, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(conversation_id) DO UPDATE SET
                    summary = excluded.summary,
                    covered_until = excluded.covered_until,
                    model = excluded.model,
                    tokens_before = excluded.tokens_before,
                    tokens_after = excluded.tokens_after,
                    updated_at = excluded.updated_at
                """,
                (
                    conversation_id,
                    summary,
                    covered_until,
                    self.model,
                    int(tokens_before),
                    int(tokens_after),
                    _now_iso(),
                ),
            )

    # ------------------------------------------------------------ compact

    def compact(
        self,
        conversation_id: str,
        history: Sequence[dict[str, Any]],
        *,
        threshold: int = DEFAULT_THRESHOLD,
        keep_turns: int = DEFAULT_KEEP_TURNS,
    ) -> dict[str, Any]:
        """Return a compaction outcome; never raises.

        Outcome keys: ``compacted`` (bool), ``summary`` (str), ``tail`` (list),
        ``tokens_before``/``tokens_after`` (int), ``watermark`` (str),
        ``llm_called`` (bool), ``degraded`` (bool).
        """
        items = [dict(item) for item in (history or []) if item.get("content")]
        tokens_before = history_tokens(items)
        keep_messages = max(2, int(keep_turns) * 2)
        tail = items[-keep_messages:] if keep_messages else items
        older = items[:-keep_messages] if len(items) > keep_messages else []

        if not older or tokens_before <= int(threshold):
            return {
                "compacted": False,
                "summary": "",
                "tail": items[-8:],
                "tokens_before": tokens_before,
                "tokens_after": tokens_before,
                "watermark": "",
                "llm_called": False,
                "degraded": False,
            }

        summary = ""
        watermark = message_key(older[-1]) if older else ""
        existing = self.get(str(conversation_id or "")) if conversation_id else None
        if existing:
            summary = existing.get("summary") or ""
            previous = existing.get("covered_until") or ""
            if previous:
                if previous == watermark:
                    return {
                        "compacted": True,
                        "summary": summary,
                        "tail": tail,
                        "tokens_before": tokens_before,
                        "tokens_after": history_tokens(tail) + estimate_tokens(summary),
                        "watermark": watermark,
                        "llm_called": False,
                        "degraded": False,
                    }
                # Incremental: only summarize turns after the previous watermark.
                keys = [message_key(item) for item in older]
                if previous in keys:
                    older = older[keys.index(previous) + 1 :]

        llm_called = False
        degraded = False
        if older:
            prompt_parts: list[str] = []
            if summary:
                prompt_parts.append("已有摘要：\n" + summary)
            prompt_parts.append("新增早期对话：\n" + _format_transcript(older))
            prompt = "\n\n".join(prompt_parts)
            new_summary = ""
            complete = getattr(self.chat, "complete", None) if self.chat is not None else None
            if complete is None:
                degraded = True
            else:
                llm_called = True
                try:
                    raw = complete(_SUMMARY_SYSTEM, prompt, max_tokens=300)
                    new_summary = _clean_summary(raw)
                except Exception as exc:  # noqa: BLE001 - compaction is best-effort
                    LOG.warning("history compaction failed for %s: %s", conversation_id, exc)
                    degraded = True
                if not degraded and not new_summary:
                    degraded = True
            if new_summary:
                summary = new_summary
                if conversation_id and not degraded:
                    try:
                        self._save(
                            str(conversation_id),
                            summary,
                            watermark,
                            tokens_before,
                            history_tokens(tail) + estimate_tokens(summary),
                        )
                    except Exception as exc:  # noqa: BLE001 - storage failure is soft
                        LOG.warning("history compact persist failed for %s: %s", conversation_id, exc)
            else:
                degraded = True

        tokens_after = history_tokens(tail) + estimate_tokens(summary)
        return {
            "compacted": True,
            "summary": summary,
            "tail": tail,
            "tokens_before": tokens_before,
            "tokens_after": tokens_after,
            "watermark": watermark,
            "llm_called": llm_called,
            "degraded": degraded,
        }


def compact_history(
    conn: Any,
    conversation_id: str,
    history: Sequence[dict[str, Any]],
    *,
    chat: Any = None,
    model: str = "",
    threshold: int = DEFAULT_THRESHOLD,
    keep_turns: int = DEFAULT_KEEP_TURNS,
) -> dict[str, Any]:
    """Best-effort helper: never raises."""
    try:
        return HistoryCompactor(conn, chat, model=model).compact(
            conversation_id, history, threshold=threshold, keep_turns=keep_turns
        )
    except Exception as exc:  # noqa: BLE001 - never break the chat flow
        LOG.warning("history compaction helper failed: %s", exc)
        items = [dict(item) for item in (history or []) if item.get("content")]
        keep_messages = max(2, int(keep_turns) * 2)
        return {
            "compacted": False,
            "summary": "",
            "tail": items[-keep_messages:],
            "tokens_before": history_tokens(items),
            "tokens_after": history_tokens(items[-keep_messages:]),
            "watermark": "",
            "llm_called": False,
            "degraded": True,
        }
