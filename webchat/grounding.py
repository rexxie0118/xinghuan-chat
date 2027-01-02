"""Sentence-level grounding checks for generated RAG answers.

The validator is advisory: an embedding failure or an unusable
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

from kb.rag import enabled
from kb.textutil import split_sentences
from kb.util import truncate
from webchat.contracts import audit_metadata
from webchat.observability import request_id_var, user_id_var

_MARK = "（模型扩展）"
_LEXICAL_MARK_THRESHOLD = 0.20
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
    threshold: float = 0.45,
) -> list[bool]:
    """Return advisory support flags without another chat round-trip.

    The generative answer is already the user-visible result.  We therefore
    compares each sentence to the retrieved evidence directly (embedding cosine
    when the runtime has an embedder; a lexical fallback otherwise). Unsupported
    sentences are marked downstream, never deleted.
    """
    sentences = [sentence.strip() for sentence in split_sentences(answer_text) if sentence.strip()]
    if not sentences:
        return []
    documents: list[str] = []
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
        documents.append(truncate(text, max_chars))
    del question, max_tokens  # kept for API compatibility; no model call is made
    try:
        limit = min(1.0, max(0.0, float(threshold)))
    except (TypeError, ValueError):
        limit = 0.45

    semantic_scores = _semantic_scores(provider, sentences, documents)
    if semantic_scores is not None:
        return [score >= limit for score in semantic_scores]
    lexical_limit = max(_LEXICAL_MARK_THRESHOLD, min(0.35, limit / 2))
    return [
        max(
            _lexical_similarity(sentence, document)
            for document in documents
        ) >= lexical_limit
        for sentence in sentences
    ]


def _semantic_scores(
    provider: Any, sentences: Sequence[str], evidence: Sequence[str]
) -> list[float] | None:
    """Return best evidence cosine per sentence, or None when unavailable."""
    embedder = getattr(provider, "embedder", None)
    embed = getattr(embedder, "embed", None)
    if not callable(embed) or not evidence:
        return None
    try:
        import numpy as np

        vectors = np.asarray(embed(list(sentences) + list(evidence)), dtype=float)
        if vectors.ndim != 2 or len(vectors) != len(sentences) + len(evidence):
            return None
        vectors = vectors / np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-12)
        answer_vectors = vectors[: len(sentences)]
        evidence_vectors = vectors[len(sentences) :]
        similarities = answer_vectors @ evidence_vectors.T
        return [float(row.max()) for row in similarities]
    except Exception:  # noqa: BLE001 - soft validation falls back to lexical
        return None


def _lexical_similarity(left: str, right: str) -> float:
    """A conservative overlap score used only when embeddings are unavailable."""
    def units(text: str) -> tuple[set[str], set[str]]:
        clean = re.sub(r"\[[0-9,，\s]+\]|\s+", "", text or "")
        unigrams = set(clean)
        bigrams = {clean[i : i + 2] for i in range(len(clean) - 1)}
        return unigrams, bigrams

    left_uni, left_bi = units(left)
    right_uni, right_bi = units(right)
    if not left_uni or not right_uni:
        return 0.0
    uni = len(left_uni & right_uni) / len(left_uni | right_uni)
    bi_denom = len(left_bi | right_bi)
    bi = len(left_bi & right_bi) / bi_denom if bi_denom else 0.0
    return 0.4 * uni + 0.6 * bi


def render_marked_sentences(answer_text: str, supported: Sequence[bool]) -> str:
    """Append the extension marker to every unsupported sentence."""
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
    threshold: float | None = None,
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
        "unsupported_indexes": [
            index for index, value in enumerate(flags, 1) if not value
        ],
    }
    if threshold is not None:
        report["threshold"] = round(float(threshold), 3)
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
    """Persist one count-only grounding event; DB failures never bubble up.

    J2 schema validation runs before the soft-fail block and raises explicitly.
    """
    if not enabled("WEBCHAT_RAG_AUDIT", True):
        return 0
    user_id = user_id or user_id_var.get()
    request_id = request_id or request_id_var.get()
    metadata = audit_metadata({
        "status": str(report.get("status") or "ok"),
        "sentence_count": int(report.get("sentence_count") or 0),
        "supported_count": int(report.get("supported_count") or 0),
        "supported_ratio": report.get("ratio"),
        "marked": bool(report.get("marked")),
        "regenerated": bool(report.get("regenerated")),
    })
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
