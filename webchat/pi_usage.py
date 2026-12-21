"""Persisted usage and windowed quota for resident pi runs.

Usage rows are intentionally narrow and attributed to a user/conversation.
They contain token/cost summaries, not prompts or model output.
"""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

from .db import connect
from .util import iso, new_id, utcnow


class PiUsageStore:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)

    def record(
        self,
        *,
        user_id: str,
        conversation_id: str,
        session_id: str = "",
        session_file: str = "",
        provider: str = "",
        model: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        total_tokens: int = 0,
        cost_total: float = 0.0,
        status: str = "ok",
        error: str = "",
        request_id: str = "",
    ) -> dict[str, Any]:
        row = {
            "id": new_id("piu"),
            "request_id": request_id,
            "user_id": user_id,
            "conversation_id": conversation_id,
            "session_id": session_id,
            "session_file": session_file,
            "provider": provider,
            "model": model,
            "input_tokens": max(0, int(input_tokens)),
            "output_tokens": max(0, int(output_tokens)),
            "cache_read_tokens": max(0, int(cache_read_tokens)),
            "cache_write_tokens": max(0, int(cache_write_tokens)),
            "total_tokens": max(0, int(total_tokens)),
            "cost_total": max(0.0, float(cost_total)),
            "status": status[:40],
            "error": error[:500],
            "created_at": iso(),
        }
        conn = connect(self.db_path)
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO pi_usage_events(
                        id, request_id, user_id, conversation_id, session_id, session_file,
                        provider, model, input_tokens, output_tokens, cache_read_tokens,
                        cache_write_tokens, total_tokens, cost_total, status, error, created_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        row["id"], row["request_id"], row["user_id"], row["conversation_id"],
                        row["session_id"], row["session_file"], row["provider"], row["model"],
                        row["input_tokens"], row["output_tokens"], row["cache_read_tokens"],
                        row["cache_write_tokens"], row["total_tokens"], row["cost_total"],
                        row["status"], row["error"], row["created_at"],
                    ),
                )
        finally:
            conn.close()
        return row

    def summary(self, user_id: str, *, window_seconds: int, now: Any | None = None) -> dict[str, Any]:
        current = now or utcnow()
        cutoff = iso(current - timedelta(seconds=max(1, int(window_seconds))))
        conn = connect(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS runs,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                    COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(cost_total), 0) AS cost_total
                FROM pi_usage_events
                WHERE user_id=? AND created_at >= ?
                """,
                (user_id, cutoff),
            ).fetchone()
        finally:
            conn.close()
        return {
            "user_id": user_id,
            "window_seconds": max(1, int(window_seconds)),
            "runs": int(row["runs"] or 0),
            "input_tokens": int(row["input_tokens"] or 0),
            "output_tokens": int(row["output_tokens"] or 0),
            "cache_read_tokens": int(row["cache_read_tokens"] or 0),
            "cache_write_tokens": int(row["cache_write_tokens"] or 0),
            "total_tokens": int(row["total_tokens"] or 0),
            "cost_total": float(row["cost_total"] or 0.0),
            "window_started_at": cutoff,
        }

    def summary_by_user(self, *, window_seconds: int, now: Any | None = None) -> list[dict[str, Any]]:
        current = now or utcnow()
        cutoff = iso(current - timedelta(seconds=max(1, int(window_seconds))))
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT
                    user_id,
                    COUNT(*) AS runs,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                    COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(cost_total), 0) AS cost_total,
                    MAX(created_at) AS last_run_at
                FROM pi_usage_events
                WHERE created_at >= ?
                GROUP BY user_id
                ORDER BY total_tokens DESC
                """,
                (cutoff,),
            ).fetchall()
            return [
                {
                    "user_id": row["user_id"],
                    "runs": int(row["runs"] or 0),
                    "input_tokens": int(row["input_tokens"] or 0),
                    "output_tokens": int(row["output_tokens"] or 0),
                    "cache_read_tokens": int(row["cache_read_tokens"] or 0),
                    "cache_write_tokens": int(row["cache_write_tokens"] or 0),
                    "total_tokens": int(row["total_tokens"] or 0),
                    "cost_total": float(row["cost_total"] or 0.0),
                    "last_run_at": row["last_run_at"] or "",
                }
                for row in rows
            ]
        finally:
            conn.close()

    def check_quota(
        self,
        user_id: str,
        *,
        window_seconds: int,
        max_total_tokens: int,
        max_cost_total: float,
        projected_tokens: int = 0,
        extra_tokens: int = 0,
        now: Any | None = None,
    ) -> dict[str, Any]:
        """Return a quota decision; zero limits disable that dimension."""
        summary = self.summary(user_id, window_seconds=window_seconds, now=now)
        token_limit = max(0, int(max_total_tokens) + max(0, int(extra_tokens)))
        projected = summary["total_tokens"] + max(0, int(projected_tokens))
        allowed = True
        reason = ""
        if max_total_tokens > 0 and projected > token_limit:
            allowed = False
            reason = (
                f"pi token 配额不足：窗口已用 {summary['total_tokens']} tokens，"
                f"本次预计 {projected_tokens} tokens，上限 {token_limit} tokens。"
            )
        if allowed and max_cost_total > 0 and summary["cost_total"] >= float(max_cost_total):
            allowed = False
            reason = (
                f"pi 成本配额已用尽：窗口已花 ¥{summary['cost_total']:.4f}，"
                f"上限 ¥{float(max_cost_total):.4f}。"
            )
        return {
            "allowed": allowed,
            "reason": reason,
            "summary": summary,
            "max_total_tokens": max_total_tokens,
            "token_limit_with_bonus": token_limit,
            "projected_total_tokens": projected,
            "max_cost_total": float(max_cost_total),
            "extra_tokens": max(0, int(extra_tokens)),
        }

    def recent(self, user_id: str | None = None, *, limit: int = 50) -> list[dict[str, Any]]:
        conn = connect(self.db_path)
        try:
            if user_id:
                rows = conn.execute(
                    """
                    SELECT * FROM pi_usage_events WHERE user_id=?
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (user_id, max(1, min(int(limit), 500))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM pi_usage_events ORDER BY created_at DESC LIMIT ?",
                    (max(1, min(int(limit), 500)),),
                ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def get_escalation(self, conversation_id: str) -> dict[str, Any] | None:
        conn = connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT * FROM pi_escalations WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def record_escalation(
        self,
        *,
        conversation_id: str,
        user_id: str,
        reason: str,
        mini_exit_status: str = "",
        mini_tokens: int = 0,
        session_id: str = "",
    ) -> dict[str, Any]:
        row = {
            "conversation_id": conversation_id,
            "user_id": user_id,
            "reason": reason[:1000],
            "mini_exit_status": mini_exit_status[:80],
            "mini_tokens": max(0, int(mini_tokens)),
            "session_id": session_id,
            "created_at": iso(),
        }
        conn = connect(self.db_path)
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO pi_escalations(
                        conversation_id, user_id, reason, mini_exit_status,
                        mini_tokens, session_id, created_at
                    ) VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(conversation_id) DO NOTHING
                    """,
                    (
                        row["conversation_id"], row["user_id"], row["reason"],
                        row["mini_exit_status"], row["mini_tokens"],
                        row["session_id"], row["created_at"],
                    ),
                )
        finally:
            conn.close()
        return self.get_escalation(conversation_id) or row
