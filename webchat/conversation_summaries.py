"""L1 memory directory: conversation summaries as a directory of raw memory.

A summary is **not** a replacement for the raw conversation, it is a directory
entry pointing at it. The hard requirement is therefore to keep the retrieval
anchors (key commands, file paths, error codes, artifact names) verbatim in
both the summary text and a structured ``key_items`` JSON column.

Generation is lazy: the chat "done" path calls :func:`maybe_generate_summary`,
which skips when a non-stale summary already exists. Any new message marks the
existing summary stale (``stale = 1``) so the next done event refreshes it.
LLM failures are soft: nothing is stored, a warning is logged, no exception.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from .util import iso

LOG = logging.getLogger("webchat.conversation_summaries")

# Anchors we keep verbatim. Structured output is requested as JSON.
_SYSTEM = """你是会话摘要生成器：为一个工作会话生成"目录条目"，供未来检索定位原始会话。
硬性约束（必须遵守）：
1. 概述用不超过 3 句话说明：做了什么、结论是什么。
2. 必须逐字保留（原文照抄，不得改写、翻译、缩写或省略）：
   - 关键命令（如 pytest / docker build / python -m ...）
   - 文件路径（如 webchat/db.py）
   - 错误码（如 E501、HTTP 502、exit code 1）
   - 工件名（如 report.json、schema.sql）
3. 这些锚点同时写入 key_items 数组，原样出现在 summary 中。
只输出 JSON：{"summary": "≤3句概述", "key_items": ["逐字锚点", ...]}"""

_MAX_TRANSCRIPT_CHARS = 6000
_DEFAULT_MAX_TOKENS = 400


def _strip_fence(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def parse_summary_output(raw: Any) -> tuple[str, list[str]]:
    """Parse the LLM reply into ``(summary, key_items)``.

    Accepts a JSON object (possibly wrapped in a code fence or surrounded by
    prose). A non-JSON reply is still usable as a plain summary with no items.
    """
    text = _strip_fence(str(raw or ""))
    if not text:
        return "", []
    data: Any = None
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        try:
            data = json.loads(text[start : end + 1])
        except (ValueError, TypeError):
            data = None
    if not isinstance(data, dict):
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            data = None
    if isinstance(data, dict):
        summary = str(data.get("summary") or data.get("overview") or "").strip()
        items_raw = data.get("key_items")
        if items_raw is None:
            items_raw = data.get("anchors")
        items: list[str] = []
        if isinstance(items_raw, str):
            items_raw = [items_raw]
        if isinstance(items_raw, (list, tuple)):
            for item in items_raw:
                value = str(item).strip() if item is not None else ""
                if value and value not in items:
                    items.append(value)
        return summary, items
    return text, []


def _transcript(messages: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for item in messages:
        role = str(item.get("role") or "user")
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        lines.append(f"[{role}] {content}")
    text = "\n".join(lines)
    if len(text) > _MAX_TRANSCRIPT_CHARS:
        # Keep the tail: conclusions and anchors usually live there.
        text = "…\n" + text[-_MAX_TRANSCRIPT_CHARS:]
    return text


class SummaryGenerator:
    """Generate and persist one summary row per conversation."""

    def __init__(self, conn: Any, chat: Any = None, model: str = "") -> None:
        self.conn = conn
        self.chat = chat
        self.model = model or str(getattr(chat, "model", "") or "")
        self.calls = 0

    # ------------------------------------------------------------ storage

    def get(self, conversation_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM conversation_summaries WHERE conversation_id = ?",
            (conversation_id,),
        ).fetchone()
        if row is None:
            return None
        return self._row(row)

    @staticmethod
    def _row(row: Any) -> dict[str, Any]:
        data = dict(row)
        raw_items = data.get("key_items")
        if isinstance(raw_items, str):
            try:
                parsed = json.loads(raw_items or "[]")
            except (ValueError, TypeError):
                parsed = []
        else:
            parsed = raw_items
        data["key_items"] = [str(x) for x in parsed] if isinstance(parsed, list) else []
        data["stale"] = 1 if int(data.get("stale") or 0) else 0
        return data

    def is_fresh(self, conversation_id: str) -> bool:
        existing = self.get(conversation_id)
        return existing is not None and not existing["stale"]

    def mark_stale(self, conversation_id: str) -> bool:
        """Mark an existing summary stale (no-op when there is none)."""
        existing = self.get(conversation_id)
        if existing is None:
            return False
        if existing["stale"]:
            return True
        with self.conn:
            self.conn.execute(
                "UPDATE conversation_summaries SET stale = 1 WHERE conversation_id = ?",
                (conversation_id,),
            )
        return True

    def _save(self, conversation_id: str, summary: str, items: list[str]) -> dict[str, Any]:
        created = iso()
        payload = json.dumps(items, ensure_ascii=False)
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO conversation_summaries
                    (conversation_id, summary, key_items, model, created_at, stale)
                VALUES (?, ?, ?, ?, ?, 0)
                ON CONFLICT(conversation_id) DO UPDATE SET
                    summary = excluded.summary,
                    key_items = excluded.key_items,
                    model = excluded.model,
                    created_at = excluded.created_at,
                    stale = 0
                """,
                (conversation_id, summary, payload, self.model, created),
            )
        return {
            "conversation_id": conversation_id,
            "summary": summary,
            "key_items": items,
            "model": self.model,
            "created_at": created,
            "stale": 0,
        }

    # ------------------------------------------------------------ generate

    def _keep_anchors_in_summary(
        self, summary: str, items: list[str], transcript: str
    ) -> str:
        """Never silently drop an anchor the model forgot to write into the text.

        Anchors that really occur in the transcript are appended verbatim (the
        hard constraint of this layer); hallucinated ones are simply not added.
        """
        missing = [
            item for item in items
            if item and item not in summary and item in transcript
        ]
        if not missing:
            return summary
        return f"{summary}\n关键锚点：" + "；".join(missing)

    def generate(
        self, conversation_id: str, messages: list[dict[str, Any]] | None
    ) -> dict[str, Any] | None:
        """Generate a summary row. Soft-fails to ``None`` on any error."""
        if not conversation_id:
            return None
        transcript = _transcript(list(messages or []))
        if not transcript:
            LOG.info("summary skipped (no messages): %s", conversation_id)
            return None
        if self.chat is None:
            LOG.info("summary skipped (no chat provider): %s", conversation_id)
            return None
        self.calls += 1
        try:
            raw = self.chat.complete(
                _SYSTEM, transcript, max_tokens=_DEFAULT_MAX_TOKENS
            )
        except Exception as exc:  # noqa: BLE001 - summaries are optional
            LOG.warning("summary generation failed for %s: %s", conversation_id, exc)
            return None
        summary, items = parse_summary_output(raw)
        if not summary:
            LOG.warning("summary empty for %s", conversation_id)
            return None
        summary = self._keep_anchors_in_summary(summary, items, transcript)
        try:
            return self._save(conversation_id, summary, items)
        except Exception as exc:  # noqa: BLE001 - storage failure is soft too
            LOG.warning("summary persist failed for %s: %s", conversation_id, exc)
            return None

    def maybe_generate(
        self, conversation_id: str, messages: list[dict[str, Any]] | None
    ) -> dict[str, Any] | None:
        """Idempotent entry point: skip when a fresh summary already exists."""
        if not conversation_id:
            return None
        if self.is_fresh(conversation_id):
            return None
        return self.generate(conversation_id, messages)


def maybe_generate_summary(
    conn: Any,
    chat: Any,
    conversation_id: str,
    messages: list[dict[str, Any]] | None,
) -> dict[str, Any] | None:
    """Best-effort helper for callers: never raises."""
    try:
        generator = SummaryGenerator(conn, chat)
        return generator.maybe_generate(conversation_id, messages)
    except Exception as exc:  # noqa: BLE001 - never break the chat flow
        LOG.warning("summary hook failed for %s: %s", conversation_id, exc)
        return None
