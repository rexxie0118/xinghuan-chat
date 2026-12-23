"""Small audit adapter for corrective-retrieval events.

The webchat runtime owns ``audit_events``.  This adapter keeps ``kb`` decoupled
from the web application while using the same schema and connection settings;
any transport/schema failure is swallowed so retrieval remains available.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LOG = logging.getLogger(__name__)

_INSERT = """
INSERT INTO audit_events(id, request_id, user_id, conversation_id,
    run_id, event_type, component, action, status, duration_ms,
    failure_class, metadata_json, created_at)
VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
"""


def _connect(db_path: Path | str):
    dsn = os.getenv("WEBCHAT_DB_URL", "").strip()
    if dsn.startswith(("postgres://", "postgresql://")):
        from webchat.db import connect  # imported lazily to keep kb standalone
        return connect(db_path)
    path = Path(db_path)
    if not path.exists():
        return None
    conn = sqlite3.connect(str(path), timeout=2)
    conn.row_factory = sqlite3.Row
    return conn


def record_corrective_events(
    db_path: Path | str,
    events: list[dict[str, Any]] | None,
    *,
    user_id: str = "",
    conversation_id: str = "",
    request_id: str = "",
) -> int:
    """Persist already-redacted corrective events; return the number written."""
    if not events:
        return 0
    try:
        conn = _connect(db_path)
        if conn is None:
            return 0
    except Exception:  # noqa: BLE001 - audit must not break retrieval
        LOG.debug("corrective audit connection failed", exc_info=True)
        return 0
    written = 0
    placeholders = "%s" if getattr(conn, "is_postgres", False) else "?"
    sql = _INSERT.replace("?", placeholders)
    try:
        with conn:
            for event in events or []:
                metadata = event.get("metadata") or {
                    key: value
                    for key, value in event.items()
                    if key in {"original_query", "rewritten_query", "score_distribution", "action", "web_status"}
                }
                conn.execute(
                    sql,
                    (
                        f"evt-{uuid.uuid4()}",
                        request_id,
                        user_id,
                        conversation_id,
                        "",
                        "rag_corrective",
                        "kb_retrieval",
                        str(event.get("action") or "")[:160],
                        "ok",
                        max(0, int(event.get("duration_ms") or 0)),
                        str(event.get("failure_class") or "")[:80],
                        json.dumps(metadata, ensure_ascii=False)[:8000],
                        datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    ),
                )
                written += 1
    except Exception:  # noqa: BLE001 - audit must not break retrieval
        LOG.debug("corrective audit write failed", exc_info=True)
        written = 0
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return written
