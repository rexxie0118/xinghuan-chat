"""Execution-level checkpoints for queued Agent jobs.

A job persists its progress at phase boundaries, so that after a worker
crash the retry resumes from the last completed phase instead of paying
for every LLM call and sandbox execution again.

Phases, in execution order (a job stores only the latest completed phase):

- ``rag_done``      Retrieval + routing finished. State carries the
                    retrieval result, skill match and complexity
                    classification so the retry skips ``kb.retrieve``.
- ``pipeline_done`` Pipeline-Skill content generation finished (LLM call).
                    State carries the generated HTML.
- ``sandbox_done``  Sandbox script execution finished. State carries the
                    execution dict (stdout / exit code / artifacts).
- ``final_done``    AgentResult complete. State carries the whole answer;
                    a retry only writes the message and completes the job.

Resume contract with ``AgentRunner.run``: pass ``resume={"phase": ...,
"state": {...}}`` and every phase at or before the stored one is skipped.

The store is deliberately dumb: one upsert per phase keyed by job_id, on
the same SQLite/Postgres surface as the rest of WebChat. Checkpoint
failures must never break a run, so callers wrap them.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .complexity import DEFAULT_LEVEL, ComplexityResult
from .db import connect
from .skill_router import SkillMatch
from .util import iso

if TYPE_CHECKING:
    from .agent import AgentResult

LOG = logging.getLogger("webchat.run_checkpoints")

PHASE_RAG = "rag_done"
PHASE_PIPELINE = "pipeline_done"
PHASE_SANDBOX = "sandbox_done"
PHASE_FINAL = "final_done"

PHASE_ORDER = {
    PHASE_RAG: 0,
    PHASE_PIPELINE: 1,
    PHASE_SANDBOX: 2,
    PHASE_FINAL: 3,
}


def phase_reached(resume_phase: str, phase: str) -> bool:
    """True when ``resume_phase`` is at or beyond ``phase``."""
    return PHASE_ORDER.get(resume_phase, -1) >= PHASE_ORDER.get(phase, 0)


def skill_match_to_state(match: SkillMatch | None) -> dict[str, Any] | None:
    if match is None:
        return None
    return {
        "id": match.id,
        "name": match.name,
        "score": float(match.score),
        "source": match.source,
        "method": match.method,
        "markdown": match.markdown,
        "department": match.department,
    }


def skill_match_from_state(raw: Any) -> SkillMatch | None:
    if not isinstance(raw, dict) or not raw.get("id"):
        return None
    try:
        return SkillMatch(
            id=str(raw.get("id") or ""),
            name=str(raw.get("name") or ""),
            score=float(raw.get("score") or 0.0),
            source=str(raw.get("source") or ""),
            method=str(raw.get("method") or ""),
            markdown=str(raw.get("markdown") or ""),
            department=str(raw.get("department") or ""),
        )
    except (TypeError, ValueError):
        return None


def classification_to_state(result: ComplexityResult | None) -> dict[str, Any] | None:
    if result is None:
        return None
    return {
        "level": result.level,
        "source": result.source,
        "reason": result.reason,
        "model": result.model,
        "duration_ms": int(result.duration_ms),
        "cached": bool(result.cached),
    }


def classification_from_state(raw: Any) -> ComplexityResult | None:
    if not isinstance(raw, dict):
        return None
    try:
        return ComplexityResult(
            level=str(raw.get("level") or DEFAULT_LEVEL),
            source=str(raw.get("source") or "fallback"),
            reason=str(raw.get("reason") or ""),
            model=str(raw.get("model") or ""),
            duration_ms=int(raw.get("duration_ms") or 0),
            cached=bool(raw.get("cached") or False),
        )
    except (TypeError, ValueError):
        return None


def result_to_state(result: "AgentResult") -> dict[str, Any]:
    return {
        "answer": result.answer,
        "citations": result.citations,
        "trace": result.trace,
        "suggestions": result.suggestions,
        "engine": result.engine,
        "mode": result.mode,
        "graph": result.graph,
        "warnings": result.warnings,
        "meta": result.meta,
    }


def result_from_state(state: dict[str, Any]) -> "AgentResult":
    from .agent import AgentResult

    return AgentResult(
        answer=str(state.get("answer") or ""),
        citations=list(state.get("citations") or []),
        trace=list(state.get("trace") or []),
        suggestions=list(state.get("suggestions") or []),
        engine=str(state.get("engine") or "local"),
        mode=str(state.get("mode") or "agent"),
        graph=dict(state.get("graph") or {}),
        warnings=list(state.get("warnings") or []),
        meta=dict(state.get("meta") or {}),
    )


class RunCheckpointStore:
    """Durable per-job progress, keyed by job_id.

    One row per job holding the latest completed phase; a retry resumes
    from it. Rows are deleted once the job leaves ``processing`` for good
    (completed or dead-lettered).
    """

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = db_path

    def _conn(self):
        return connect(self.db_path)

    def save(
        self,
        *,
        job_id: str,
        user_id: str,
        conversation_id: str,
        phase: str,
        state: dict[str, Any] | None = None,
    ) -> None:
        conn = self._conn()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO run_checkpoints(job_id, user_id, conversation_id,"
                    " phase, state_json, updated_at) VALUES(?,?,?,?,?,?)"
                    " ON CONFLICT(job_id) DO UPDATE SET"
                    " phase=excluded.phase, state_json=excluded.state_json,"
                    " updated_at=excluded.updated_at",
                    (
                        job_id,
                        user_id,
                        conversation_id,
                        phase,
                        json.dumps(state or {}, ensure_ascii=False, default=str),
                        iso(),
                    ),
                )
        finally:
            conn.close()

    def load(self, job_id: str) -> dict[str, Any] | None:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM run_checkpoints WHERE job_id=?", (job_id,)
            ).fetchone()
            if row is None:
                return None
            data = dict(row)
            try:
                state = json.loads(data.pop("state_json") or "{}")
            except ValueError:
                state = {}
            return {"phase": str(data.get("phase") or ""), "state": state or {}}
        finally:
            conn.close()

    def clear(self, job_id: str) -> None:
        conn = self._conn()
        try:
            with conn:
                conn.execute("DELETE FROM run_checkpoints WHERE job_id=?", (job_id,))
        finally:
            conn.close()
