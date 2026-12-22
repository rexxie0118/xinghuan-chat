"""Usage report CLI for SQLite or PostgreSQL pi metering rows.

Usage:
    python -m webchat.pi_report --db webchat/data/webchat.sqlite3 --window-hours 24
    WEBCHAT_DB_URL=postgresql://... python -m webchat.pi_report --db postgresql
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

from .db import DB_URL_ENV, connect
from .util import iso, utcnow


def report(db_target: str, *, window_hours: int = 24, user_id: str = "") -> dict[str, Any]:
    """Return aggregate token/cost usage without prompts or model output."""
    window_hours = max(1, int(window_hours))
    cutoff = iso(utcnow() - timedelta(hours=window_hours))
    previous_url = os.environ.get(DB_URL_ENV)
    if db_target.startswith(("postgres://", "postgresql://")):
        os.environ[DB_URL_ENV] = db_target
    try:
        conn = connect(Path("unused.sqlite3") if db_target.startswith(("postgres://", "postgresql://")) else db_target)
        try:
            clauses = ["created_at >= ?"]
            params: list[Any] = [cutoff]
            if user_id:
                clauses.append("user_id = ?")
                params.append(user_id)
            where = " WHERE " + " AND ".join(clauses)
            rows = [
                dict(row)
                for row in conn.execute(
                    f"""
                    SELECT user_id,
                           COUNT(*) AS runs,
                           COALESCE(SUM(input_tokens), 0) AS input_tokens,
                           COALESCE(SUM(output_tokens), 0) AS output_tokens,
                           COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                           COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
                           COALESCE(SUM(total_tokens), 0) AS total_tokens,
                           COALESCE(SUM(cost_total), 0.0) AS cost_total,
                           MIN(created_at) AS first_run_at,
                           MAX(created_at) AS last_run_at
                    FROM pi_usage_events{where}
                    GROUP BY user_id
                    ORDER BY total_tokens DESC, user_id
                    """,
                    tuple(params),
                ).fetchall()
            ]
            totals = {
                "runs": int(sum(int(row["runs"]) for row in rows)),
                "input_tokens": int(sum(int(row["input_tokens"]) for row in rows)),
                "output_tokens": int(sum(int(row["output_tokens"]) for row in rows)),
                "cache_read_tokens": int(sum(int(row["cache_read_tokens"]) for row in rows)),
                "cache_write_tokens": int(sum(int(row["cache_write_tokens"]) for row in rows)),
                "total_tokens": int(sum(int(row["total_tokens"]) for row in rows)),
                "cost_total": round(float(sum(float(row["cost_total"]) for row in rows)), 6),
            }
        finally:
            conn.close()
    finally:
        if db_target.startswith(("postgres://", "postgresql://")):
            if previous_url is None:
                os.environ.pop(DB_URL_ENV, None)
            else:
                os.environ[DB_URL_ENV] = previous_url
    return {
        "backend": "postgres" if db_target.startswith(("postgres://", "postgresql://")) else "sqlite",
        "window_hours": window_hours,
        "window_started_at": cutoff,
        "user_id": user_id,
        "totals": totals,
        "users": rows,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report pi token usage from SQLite or PostgreSQL")
    parser.add_argument(
        "--db",
        default=os.getenv(DB_URL_ENV, "webchat/data/webchat.sqlite3"),
        help="SQLite path or PostgreSQL DSN (defaults to WEBCHAT_DB_URL)",
    )
    parser.add_argument("--window-hours", type=int, default=24)
    parser.add_argument("--user", default="", help="filter by user id")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = report(args.db, window_hours=args.window_hours, user_id=args.user)
    except Exception as exc:  # noqa: BLE001
        print(f"报表失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"window_hours={result['window_hours']} backend={result['backend']}")
        print(
            "TOTAL runs={runs} tokens={total_tokens} cost=¥{cost_total:.4f}".format(
                **result["totals"]
            )
        )
        for row in result["users"]:
            print(
                f"USER {row['user_id']} runs={row['runs']} tokens={row['total_tokens']} "
                f"cost=¥{float(row['cost_total']):.4f}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
