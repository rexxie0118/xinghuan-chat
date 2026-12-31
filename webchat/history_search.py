"""L2 conversation-history retrieval backed by PostgreSQL full-text search.

The production database uses a generated ``messages.search_vector`` column and
GIN indexes.  ``zhparser`` is selected automatically when its text-search
configuration is present; otherwise the deployment stays on PostgreSQL's
``simple`` configuration plus ``pg_trgm``.  That is the current xh-pg image:
``pg_trgm`` is installed while ``zhparser`` is not, so trigram matching keeps
Chinese substring recall without adding an unmanaged extension dependency.
Portable LIKE-based matching below exists only for local SQLite application
tests; PostgreSQL is the only supported production path.
"""

from __future__ import annotations

import html
import re
from typing import Any

MAX_QUERY_CHARS = 200
DEFAULT_LIMIT = 10
MAX_LIMIT = 50
HIGHLIGHT_START = "@@HISTORY_HIT@@"
HIGHLIGHT_END = "@@HISTORY_HIT_END@@"
_GIN_INDEXES = (
    ("idx_messages_search_vector_gin", "CREATE INDEX IF NOT EXISTS"
     " idx_messages_search_vector_gin ON messages USING GIN (search_vector)"),
    ("idx_messages_content_trgm", "CREATE INDEX IF NOT EXISTS"
     " idx_messages_content_trgm ON messages USING GIN (content gin_trgm_ops)"),
)


def _quoted_identifier(value: str) -> str:
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", value or ""):
        raise ValueError("invalid PostgreSQL text-search configuration name")
    return value


def _is_postgres(conn: Any) -> bool:
    return bool(getattr(conn, "is_postgres", False)) or type(conn).__module__.startswith("psycopg")


def _text_search_config(conn: Any) -> str:
    """Return an existing zhparser configuration, or PostgreSQL ``simple``."""
    rows = conn.execute(
        "SELECT c.cfgname FROM pg_ts_config c"
        " JOIN pg_ts_parser p ON p.oid = c.cfgparser"
        " WHERE p.prsname = 'zhparser' AND c.cfgname IN ('chinese_zh', 'zhparser')"
    ).fetchall()
    names = {str(row["cfgname"]) for row in rows}
    for name in ("chinese_zh", "zhparser"):
        if name in names:
            return name
    return "simple"


def _search_column_expression(conn: Any) -> tuple[str, str] | None:
    """Return (expression, config) for an existing generated search column."""
    rows = conn.execute(
        "SELECT pg_get_expr(ad.adbin, ad.adrelid) AS expression"
        " FROM pg_attrdef ad"
        " JOIN pg_attribute a ON a.attrelid = ad.adrelid AND a.attnum = ad.adnum"
        " WHERE ad.adrelid = 'public.messages'::regclass AND a.attname = 'search_vector'"
    ).fetchall()
    if not rows:
        return None
    expression = str(rows[0]["expression"])
    match = re.search(r"to_tsvector\('([^']+)'", expression)
    return expression, (match.group(1) if match else "simple")


def install_history_search(conn: Any) -> dict[str, str]:
    """Idempotently create/update L2 indexes. Must run as the table owner.

    If ``zhparser`` later becomes available, dropping/re-adding the generated
    column rebuilds every stored token with the better Chinese analyzer.
    """
    if not _is_postgres(conn):
        return {"strategy": "sqlite-test-fallback", "configuration": ""}

    conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    available = conn.execute(
        "SELECT name FROM pg_available_extensions"
        " WHERE name = 'zhparser'"
    ).fetchall()
    if available:
        conn.execute("SAVEPOINT install_zhparser")
        try:
            conn.execute("CREATE EXTENSION IF NOT EXISTS zhparser")
            conn.execute("RELEASE SAVEPOINT install_zhparser")
        except Exception as exc:  # noqa: BLE001 - degrade if owner cannot install
            if type(exc).__name__ not in {"InsufficientPrivilege", "FeatureNotSupported"}:
                raise
            conn.execute("ROLLBACK TO SAVEPOINT install_zhparser")
            conn.execute("RELEASE SAVEPOINT install_zhparser")
            available = []
        config = _text_search_config(conn)
        if available and config == "simple":
            conn.execute(
                "CREATE TEXT SEARCH CONFIGURATION chinese_zh (PARSER = zhparser)"
            )
            aliases = [
                _quoted_identifier(str(row["alias"]))
                for row in conn.execute(
                    "SELECT alias FROM ts_token_type('zhparser')"
                ).fetchall()
            ]
            conn.execute(
                "ALTER TEXT SEARCH CONFIGURATION chinese_zh ADD MAPPING FOR"
                f" {', '.join(aliases)} WITH simple"
            )
    else:
        config = "simple"

    if not available:
        config = "simple"

    wanted = f"to_tsvector('{config}', content)"
    current = _search_column_expression(conn)
    if current is not None and current[0] != wanted:
        conn.execute("ALTER TABLE messages DROP COLUMN search_vector")
        current = None
    if current is None:
        conn.execute(
            "ALTER TABLE messages ADD COLUMN search_vector tsvector"
            f" GENERATED ALWAYS AS ({wanted}) STORED"
        )
    for _name, statement in _GIN_INDEXES:
        conn.execute(statement)
    commit = getattr(conn, "commit", None)
    if callable(commit):
        commit()

    return {
        "strategy": "zhparser+trigram" if config != "simple" else "simple+trigram",
        "configuration": config,
    }


def _safe_headline(value: str) -> str:
    """Escape stored text while keeping only the marker-derived highlight."""
    parts = value.split(HIGHLIGHT_START)
    output: list[str] = []
    for index, part in enumerate(parts):
        if index:
            output.append("<mark>")
        nested = part.split(HIGHLIGHT_END)
        for nested_index, piece in enumerate(nested):
            if nested_index:
                output.append("</mark>")
            output.append(html.escape(piece, quote=False))
    return "".join(output)


def _fallback_snippet(content: str, query: str, *, width: int = 180) -> str:
    text = " ".join(content.split())
    lower_text = text.lower()
    lower_query = query.lower()
    position = lower_text.find(lower_query)
    if position < 0:
        return html.escape(text[:width], quote=False)
    start = max(0, position - width // 3)
    end = min(len(text), position + len(query) + width * 2 // 3)
    prefix = "…" if start else ""
    suffix = "…" if end < len(text) else ""
    middle = html.escape(text[start:position], quote=False)
    hit = html.escape(text[position:position + len(query)], quote=False)
    tail = html.escape(text[position + len(query):end], quote=False)
    return f"{prefix}{middle}<mark>{hit}</mark>{tail}{suffix}"


def _row_payload(row: dict[str, Any], query: str) -> dict[str, Any]:
    snippet = str(row.get("snippet") or row.get("content") or "")
    snippet = _safe_headline(snippet)
    if "<mark>" not in snippet:
        snippet = _fallback_snippet(str(row.get("content") or ""), query)
    return {
        "conversation_id": row["conversation_id"],
        "conversation_title": row.get("title") or "",
        "message_id": row["message_id"],
        "role": row["role"],
        "snippet": snippet,
        "created_at": row["created_at"],
        "score": round(float(row.get("score") or 0.0), 6),
        "source_type": "history",
    }


def _pg_search(conn: Any, user_id: str, query: str, limit: int) -> list[dict[str, Any]]:
    config = _quoted_identifier(_text_search_config(conn))
    sql = f"""
        SELECT m.id AS message_id, m.conversation_id, m.user_id, m.role,
               m.content, m.created_at, c.title,
               ts_rank(m.search_vector, q) * 0.55
                 + CASE WHEN position(lower(%s) IN lower(m.content)) > 0
                        THEN 0.45 ELSE 0 END AS score,
               ts_headline('{config}', m.content, q,
                           'MaxFragments=1, MaxWords=36, MinWords=16, ShortWord=0,'
                           ' StartSel={HIGHLIGHT_START}, StopSel={HIGHLIGHT_END}') AS snippet
        FROM messages m
        JOIN conversations c ON c.id = m.conversation_id
        CROSS JOIN websearch_to_tsquery('{config}', %s) q
        WHERE m.user_id = %s
          AND c.status = 'active'
          AND (m.search_vector @@ q OR m.content ILIKE %s)
        ORDER BY score DESC, m.created_at DESC, m.id DESC
        LIMIT %s
    """
    rows = conn.execute(
        sql, (query, query, user_id, f"%{query}%", limit)
    ).fetchall()
    return [_row_payload(dict(row), query) for row in rows]


def _portable_search(
    conn: Any, user_id: str, query: str, limit: int
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT m.id AS message_id, m.conversation_id, m.role, m.content,"
        " m.created_at, c.title, 0.0 AS score"
        " FROM messages m JOIN conversations c ON c.id = m.conversation_id"
        " WHERE m.user_id = ? AND c.status = 'active'"
        " AND instr(lower(m.content), lower(?)) > 0"
        " ORDER BY m.created_at DESC, m.id DESC LIMIT ?",
        (user_id, query, limit),
    ).fetchall()
    return [_row_payload({**dict(row), "snippet": ""}, query) for row in rows]


def search_messages(
    conn: Any,
    *,
    user_id: str,
    query: str,
    limit: int = DEFAULT_LIMIT,
    exclude_conversation_id: str = "",
) -> list[dict[str, Any]]:
    """Search only one user's messages; never widen this predicate."""
    query = " ".join((query or "").strip().split())[:MAX_QUERY_CHARS]
    limit = max(1, min(MAX_LIMIT, int(limit)))
    if not query:
        return []

    if _is_postgres(conn):
        try:
            rows = _pg_search(conn, user_id, query, limit)
        except Exception as exc:  # noqa: BLE001 - migrate-not-yet-run fallback
            if type(exc).__name__ not in {"UndefinedColumn", "UndefinedObject"}:
                raise
            conn.rollback()
            rows = _portable_search(conn, user_id, query, limit)
    else:
        rows = _portable_search(conn, user_id, query, limit)
    if exclude_conversation_id:
        rows = [row for row in rows if row["conversation_id"] != exclude_conversation_id]
    return rows[:limit]


def session_evidence(
    conn: Any, *, user_id: str, query: str, conversation_id: str, limit: int = 3
) -> list[dict[str, Any]]:
    """Top three history hits for RAG, excluding the active conversation."""
    return search_messages(
        conn,
        user_id=user_id,
        query=query,
        limit=limit,
        exclude_conversation_id=conversation_id,
    )
