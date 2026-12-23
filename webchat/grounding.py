"""Sentence-level grounding checks for generated RAG answers.

The validator is advisory: a provider failure, malformed JSON, or an unusable
audit database never replaces the answer with an exception.  The caller receives
an explicit report so the webchat result structure can expose the outcome while
the audit ledger only stores counts and status.
"""

from __future__ import annotations

import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence
from uuid import uuid4

from kb.rag import enabled, parse_json_object
from kb.textutil import split_sentences
from kb.util import truncate
from webchat.observability import request_id_var, user_id_var

GROUNDING_SYSTEM_PROMPT = """你是回答接地校验器，只输出 JSON。

规则：
1. 只根据证据判断每句是否由证据直接支撑。
2. supported：事实可以逐字或近似地从证据推导。
3. unsupported：推测、外部知识、超过证据范围的比较或结论。
4. 证据编号在回答里只是来源提示；没有证据内容支撑时仍然判定 unsupported。
5. 不要改写句子，不要解释。"""

_MARK = "（推测）"
_RENDER_SENTENCE_RE = re.compile(r"(?<=[。！？!?；;])")
_INSERT = """
INSERT INTO audit_events(id, request_id, user_id, conversation_id,
    run_id, event_type, component, action, status, duration_ms,
    failure_class, metadata_json, created_at)
VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
"""


def enabled_grounding(*_config: Any) -> bool:
    """WEBCHAT_RAG_GROUNDING defaults on and can be disabled without setup."""
    return enabled("WEBCHAT_RAG_GROUNDING", True)


def judge_grounding(
    provider: Any,
    answer_text: str,
    evidence: Sequence[Any],
    *,
    question: str = "",
    max_chars: int = 340,
    max_tokens: int = 900,
) -> list[bool]:
    """Return a supported flag for each sentence in ``answer_text``.

    Missing indices are treated conservatively as unsupported.  No partial
    answer is produced when the model response is malformed.
    """
    sentences = [sentence.strip() for sentence in split_sentences(answer_text) if sentence.strip()]
    if not sentences:
        return []
    blocks: list[str] = []
    for index, item in enumerate(evidence, 1):
        if isinstance(item, dict):
            text = (
                item.get("text")
                or item.get("content")
                or item.get("snippet")
                or item.get("label")
                or ""
            )
        else:
            text = str(item)
        blocks.append(f"[{index}] {truncate(text, max_chars)}")
    listing = "\n".join(f"{index}. {sentence}" for index, sentence in enumerate(sentences, 1))
    prompt = (
        f"问题：{question}\n\n回答句子：\n{listing}\n\n证据：\n{chr(10).join(blocks)}\n\n"
        '逐句判断。只输出 JSON：'
        '{"sentences":[{"i":1,"label":"supported"}]}。'
    )
    raw = provider.chat.complete(
        GROUNDING_SYSTEM_PROMPT,
        prompt,
        json_mode=True,
        max_tokens=max_tokens,
    )
    data = parse_json_object(raw)
    values = data.get("sentences") or data.get("items") or []
    if not isinstance(values, list):
        raise ValueError("grounding response is not a list")
    labels: dict[int, str] = {}
    for value in values:
        if not isinstance(value, dict):
            continue
        try:
            index = int(value.get("i") or value.get("index") or 0)
        except (TypeError, ValueError):
            continue
        if 1 <= index <= len(sentences):
            labels[index] = str(value.get("label") or "").strip().lower()
    return [labels.get(index) == "supported" for index in range(1, len(sentences) + 1)]


def render_marked_sentences(answer_text: str, supported: Sequence[bool]) -> str:
    """Append the speculation marker to every unsupported sentence."""
    flags = list(supported)
    rendered_lines: list[str] = []
    for raw_line in (answer_text or "").splitlines():
        line = raw_line.rstrip()
        if not line.strip():
            rendered_lines.append("")
            continue
        matches = [
            part.strip()
            for part in _RENDER_SENTENCE_RE.split(line)
            if part.strip()
        ]
        if not matches:
            matches = [line]
        while len(flags) < len(matches):
            flags.append(True)
        marked: list[str] = []
        for index, sentence in enumerate(matches):
            if index < len(flags) and not flags[index] and not sentence.endswith(_MARK):
                sentence = sentence + _MARK
            marked.append(sentence)
        rendered_lines.append(" ".join(marked))
    return "\n".join(rendered_lines).strip()


def grounding_report(
    supported: Sequence[bool],
    *,
    status: str = "ok",
    marked: bool = False,
    regenerated: bool = False,
    first_ratio: float | None = None,
) -> dict[str, Any]:
    flags = [bool(value) for value in supported]
    sentence_count = len(flags)
    supported_count = sum(flags)
    ratio = supported_count / sentence_count if sentence_count else 1.0
    report: dict[str, Any] = {
        "status": status,
        "failed": status != "ok",
        "sentence_count": sentence_count,
        "supported_count": supported_count,
        "ratio": round(ratio, 3),
        "marked": bool(marked),
        "regenerated": bool(regenerated),
    }
    if first_ratio is not None:
        report["first_ratio"] = round(float(first_ratio), 3)
    return report


def audit_db_path(config: Any = None) -> Path | str | None:
    """Resolve the webchat audit ledger without importing webchat runtime deps."""
    override = ""
    if isinstance(config, dict):
        override = str(
            config.get("answer", {}).get("grounding_audit_path")
            or config.get("grounding_audit_path")
            or ""
        )
    if override:
        return override
    dsn = os.getenv("WEBCHAT_DB_URL", "").strip()
    if dsn.startswith(("postgres://", "postgresql://")):
        return dsn
    explicit = os.getenv("WEBCHAT_DB", "").strip()
    if explicit:
        return Path(explicit)
    data_dir = os.getenv("WEBCHAT_DATA_DIR", "").strip()
    if not data_dir:
        candidate = Path.cwd() / "webchat" / "data"
        if candidate.exists():
            data_dir = str(candidate)
    if not data_dir:
        return None
    return Path(data_dir) / "webchat.sqlite3"


def record_grounding_check(
    db_path: Path | str | None,
    report: dict[str, Any],
    *,
    user_id: str = "",
    conversation_id: str = "",
    request_id: str = "",
    duration_ms: int = 0,
) -> int:
    """Persist one count-only grounding event; failures never bubble up."""
    if not enabled("WEBCHAT_RAG_AUDIT", True):
        return 0
    user_id = user_id or user_id_var.get()
    request_id = request_id or request_id_var.get()
    metadata = {
        "status": str(report.get("status") or "ok"),
        "sentence_count": int(report.get("sentence_count") or 0),
        "supported_count": int(report.get("supported_count") or 0),
        "supported_ratio": report.get("ratio"),
        "marked": bool(report.get("marked")),
        "regenerated": bool(report.get("regenerated")),
    }
    status = "ok" if str(report.get("status")) == "ok" else "failed"
    try:
        conn = _connect(db_path)
        if conn is None:
            return 0
        placeholders = "%s" if getattr(conn, "is_postgres", False) else "?"
        sql = _INSERT.replace("?", placeholders)
        with conn:
            conn.execute(
                sql,
                (
                    f"evt-{uuid4()}",
                    request_id,
                    user_id,
                    conversation_id,
                    "",
                    "grounding_check",
                    "kb_answer",
                    "sentence_grounding",
                    status,
                    max(0, int(duration_ms or 0)),
                    str(report.get("failure_class") or "")[:80],
                    _sqlite_json(metadata),
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                ),
            )
        return 1
    except Exception:  # noqa: BLE001 - audit is intentionally non-blocking
        return 0
    finally:
        try:
            if "conn" in locals() and conn is not None:
                conn.close()
        except Exception:
            pass


def _sqlite_json(value: dict[str, Any]) -> str:
    import json

    return json.dumps(value, ensure_ascii=False)[:8000]


def _connect(db_path: Path | str | None):
    if db_path is None:
        return None
    if isinstance(db_path, str) and db_path.startswith(("postgres://", "postgresql://")):
        from webchat.db import connect  # imported lazily to keep kb standalone

        return connect(db_path)
    path = Path(str(db_path))
    if not path.exists():
        return None
    conn = sqlite3.connect(str(path), timeout=2)
    conn.row_factory = sqlite3.Row
    return conn
