"""SQLite persistence for accounts, sessions, conversations and messages."""

from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path
from typing import Any

SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS users (
        id            TEXT PRIMARY KEY,
        username      TEXT NOT NULL UNIQUE,
        display_name  TEXT NOT NULL,
        password_hash TEXT NOT NULL,
        department    TEXT NOT NULL DEFAULT '产品部',
        role          TEXT NOT NULL DEFAULT 'member',
        created_at    TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY,
        user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS conversations (
        id         TEXT PRIMARY KEY,
        user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        title      TEXT NOT NULL,
        mode       TEXT NOT NULL DEFAULT 'agent',
        kb_id      TEXT NOT NULL DEFAULT 'product',
        status     TEXT NOT NULL DEFAULT 'active',
        deleted_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS messages (
        id              TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        user_id         TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        role            TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
        content         TEXT NOT NULL,
        citations_json  TEXT NOT NULL DEFAULT '[]',
        meta_json       TEXT NOT NULL DEFAULT '{}',
        created_at      TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_conversations_user ON conversations(user_id, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id, created_at)",
    """
    CREATE TABLE IF NOT EXISTS agents (
        id          TEXT PRIMARY KEY,
        user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        name        TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        markdown    TEXT NOT NULL,
        entrypoint  TEXT NOT NULL DEFAULT '',
        runtime     TEXT NOT NULL DEFAULT 'python',
        timeout     REAL NOT NULL DEFAULT 10,
        files_json  TEXT NOT NULL DEFAULT '[]',
        created_at  TEXT NOT NULL,
        kind        TEXT NOT NULL DEFAULT 'agent',
        source_url  TEXT NOT NULL DEFAULT '',
        source_ref  TEXT NOT NULL DEFAULT '',
        source_path TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_agents_user ON agents(user_id, created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS agent_runs (
        id             TEXT PRIMARY KEY,
        user_id        TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        agent_id       TEXT NOT NULL DEFAULT '',
        agent_name     TEXT NOT NULL DEFAULT '',
        created_at     TEXT NOT NULL,
        execution_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_user ON agent_runs(user_id, created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS user_runtimes (
        user_id        TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        runtime_key    TEXT NOT NULL UNIQUE,
        container_name TEXT NOT NULL,
        volume_name    TEXT NOT NULL,
        image          TEXT NOT NULL,
        state          TEXT NOT NULL DEFAULT 'missing',
        created_at     TEXT NOT NULL,
        last_active_at TEXT NOT NULL,
        updated_at     TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS container_workspaces (
        conversation_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
        user_id         TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        runtime_key     TEXT NOT NULL,
        workspace_path  TEXT NOT NULL,
        created_at      TEXT NOT NULL,
        last_active_at  TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_container_workspaces_user ON container_workspaces(user_id, last_active_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS container_checkpoints (
        conversation_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
        user_id         TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        runtime_key     TEXT NOT NULL,
        workspace_path  TEXT NOT NULL,
        last_message_id TEXT NOT NULL DEFAULT '',
        last_run_id     TEXT NOT NULL DEFAULT '',
        state_json      TEXT NOT NULL DEFAULT '{}',
        updated_at      TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_container_checkpoints_user ON container_checkpoints(user_id, updated_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS run_checkpoints (
        job_id          TEXT PRIMARY KEY,
        user_id         TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        phase           TEXT NOT NULL,
        state_json      TEXT NOT NULL DEFAULT '{}',
        updated_at      TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_run_checkpoints_conversation ON run_checkpoints(conversation_id, updated_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS user_memories (
        id                     TEXT PRIMARY KEY,
        user_id                TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        kind                   TEXT NOT NULL,
        content                TEXT NOT NULL,
        subject                TEXT NOT NULL DEFAULT '',
        predicate              TEXT NOT NULL DEFAULT '',
        object_text            TEXT NOT NULL DEFAULT '',
        importance             REAL NOT NULL DEFAULT 0.5,
        confidence             REAL NOT NULL DEFAULT 0.7,
        hits                   INTEGER NOT NULL DEFAULT 0,
        source_conversation_id TEXT NOT NULL DEFAULT '',
        source_message_id      TEXT NOT NULL DEFAULT '',
        source_ts              TEXT NOT NULL DEFAULT '',
        created_at             TEXT NOT NULL,
        valid_from             TEXT NOT NULL DEFAULT '',
        updated_at             TEXT NOT NULL,
        last_used_at           TEXT NOT NULL,
        scope                  TEXT NOT NULL DEFAULT 'personal',
        scope_id               TEXT NOT NULL DEFAULT '',
        agent_id               TEXT NOT NULL DEFAULT '',
        source_uri             TEXT NOT NULL DEFAULT '',
        evidence_snippet       TEXT NOT NULL DEFAULT '',
        created_by             TEXT NOT NULL DEFAULT '',
        status                 TEXT NOT NULL DEFAULT 'active',
        approved_by            TEXT NOT NULL DEFAULT '',
        approved_at            TEXT NOT NULL DEFAULT '',
        authority              INTEGER NOT NULL DEFAULT 0,
        source_category        TEXT NOT NULL DEFAULT 'user_stated',
        use_authorized         INTEGER NOT NULL DEFAULT 0,
        valid_to               TEXT,
        superseded_by          TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_user_memories_user ON user_memories(user_id, valid_to, last_used_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS connectors (
        id          TEXT PRIMARY KEY,
        user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        name        TEXT NOT NULL UNIQUE,
        description TEXT NOT NULL DEFAULT '',
        spec_json   TEXT NOT NULL,
        status      TEXT NOT NULL DEFAULT 'draft',
        source      TEXT NOT NULL DEFAULT 'manual',
        created_at  TEXT NOT NULL,
        updated_at  TEXT NOT NULL,
        approved_at TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_connectors_user ON connectors(user_id, updated_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS audit_events (
        id              TEXT PRIMARY KEY,
        request_id      TEXT NOT NULL DEFAULT '',
        user_id         TEXT NOT NULL DEFAULT '',
        conversation_id TEXT NOT NULL DEFAULT '',
        run_id          TEXT NOT NULL DEFAULT '',
        event_type      TEXT NOT NULL,
        component       TEXT NOT NULL DEFAULT '',
        action          TEXT NOT NULL DEFAULT '',
        status          TEXT NOT NULL DEFAULT 'ok',
        duration_ms     INTEGER NOT NULL DEFAULT 0,
        failure_class   TEXT NOT NULL DEFAULT '',
        metadata_json   TEXT NOT NULL DEFAULT '{}',
        created_at      TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pi_usage_events (
        id                 TEXT PRIMARY KEY,
        request_id         TEXT NOT NULL DEFAULT '',
        user_id            TEXT NOT NULL DEFAULT '',
        conversation_id    TEXT NOT NULL DEFAULT '',
        session_id         TEXT NOT NULL DEFAULT '',
        session_file       TEXT NOT NULL DEFAULT '',
        provider           TEXT NOT NULL DEFAULT '',
        model              TEXT NOT NULL DEFAULT '',
        input_tokens       INTEGER NOT NULL DEFAULT 0,
        output_tokens      INTEGER NOT NULL DEFAULT 0,
        cache_read_tokens  INTEGER NOT NULL DEFAULT 0,
        cache_write_tokens INTEGER NOT NULL DEFAULT 0,
        total_tokens       INTEGER NOT NULL DEFAULT 0,
        cost_total         REAL NOT NULL DEFAULT 0,
        status             TEXT NOT NULL DEFAULT 'ok',
        error              TEXT NOT NULL DEFAULT '',
        created_at         TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_pi_usage_user_created ON pi_usage_events(user_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_pi_usage_conversation ON pi_usage_events(conversation_id, created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS pi_escalations (
        conversation_id  TEXT PRIMARY KEY,
        user_id          TEXT NOT NULL DEFAULT '',
        reason           TEXT NOT NULL DEFAULT '',
        mini_exit_status TEXT NOT NULL DEFAULT '',
        mini_tokens      INTEGER NOT NULL DEFAULT 0,
        session_id       TEXT NOT NULL DEFAULT '',
        created_at       TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_pi_escalations_user ON pi_escalations(user_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_audit_request ON audit_events(request_id)",
    "CREATE INDEX IF NOT EXISTS idx_audit_user_created ON audit_events(user_id, created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS memory_attachments (
        id          TEXT PRIMARY KEY,
        memory_id   TEXT NOT NULL REFERENCES user_memories(id) ON DELETE CASCADE,
        user_id     TEXT NOT NULL DEFAULT '',
        kind        TEXT NOT NULL DEFAULT 'document',
        filename    TEXT NOT NULL,
        mime        TEXT NOT NULL DEFAULT 'application/octet-stream',
        path        TEXT NOT NULL,
        caption     TEXT NOT NULL DEFAULT '',
        created_at  TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_memory_attachments_memory ON memory_attachments(memory_id, created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS department_agents (
        id          TEXT PRIMARY KEY,
        department  TEXT NOT NULL,
        name        TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        markdown    TEXT NOT NULL,
        entrypoint  TEXT NOT NULL DEFAULT '',
        runtime     TEXT NOT NULL DEFAULT 'python',
        timeout     REAL NOT NULL DEFAULT 10,
        files_json  TEXT NOT NULL DEFAULT '[]',
        created_at  TEXT NOT NULL,
        kind        TEXT NOT NULL DEFAULT 'skill',
        enabled     INTEGER NOT NULL DEFAULT 1
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_department_agents_dept ON department_agents(department, enabled)",
    """
    CREATE TABLE IF NOT EXISTS conversation_summaries (
        conversation_id TEXT PRIMARY KEY,
        summary         TEXT NOT NULL DEFAULT '',
        key_items       TEXT NOT NULL DEFAULT '[]',
        model           TEXT NOT NULL DEFAULT '',
        created_at      TEXT NOT NULL,
        stale           INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_conversation_summaries_stale"
    " ON conversation_summaries(stale, created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS conversation_compacts (
        conversation_id   TEXT PRIMARY KEY,
        summary           TEXT NOT NULL DEFAULT '',
        covered_until     TEXT NOT NULL DEFAULT '',
        model             TEXT NOT NULL DEFAULT '',
        tokens_before     INTEGER NOT NULL DEFAULT 0,
        tokens_after      INTEGER NOT NULL DEFAULT 0,
        updated_at        TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_nodes (
        node_id                  TEXT PRIMARY KEY,
        conversation_id          TEXT NOT NULL,
        depth                    INTEGER NOT NULL DEFAULT 0,
        kind                     TEXT NOT NULL DEFAULT 'leaf',
        parent_id                TEXT NOT NULL DEFAULT '',
        child_ids                TEXT NOT NULL DEFAULT '[]',
        source_message_ids       TEXT NOT NULL DEFAULT '[]',
        branch_id                TEXT NOT NULL DEFAULT '0',
        summary_text             TEXT NOT NULL DEFAULT '',
        tokens                   INTEGER NOT NULL DEFAULT 0,
        topic_label              TEXT NOT NULL DEFAULT '',
        entities                 TEXT NOT NULL DEFAULT '[]',
        covered_until_message_id TEXT NOT NULL DEFAULT '',
        created_at               TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_conversation_nodes_conv"
    " ON conversation_nodes(conversation_id, depth)",
    """
    CREATE TABLE IF NOT EXISTS conversation_branches (
        conversation_id  TEXT NOT NULL,
        branch_id        TEXT NOT NULL,
        label            TEXT NOT NULL DEFAULT '',
        parent_branch_id TEXT NOT NULL DEFAULT '',
        opened_at        TEXT NOT NULL DEFAULT '',
        last_active_at   TEXT NOT NULL DEFAULT '',
        status           TEXT NOT NULL DEFAULT 'active',
        PRIMARY KEY (conversation_id, branch_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_conversation_branches_status"
    " ON conversation_branches(conversation_id, status)",
    """
    CREATE TABLE IF NOT EXISTS skills_registry (
        name          TEXT PRIMARY KEY UNIQUE,
        git_version   TEXT NOT NULL DEFAULT '',
        enabled       INTEGER NOT NULL DEFAULT 0,
        scope         TEXT NOT NULL DEFAULT 'selfiter',
        authorized_by TEXT NOT NULL DEFAULT '',
        created_at    TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bots (
        id                 TEXT PRIMARY KEY,
        name               TEXT NOT NULL,
        description        TEXT NOT NULL DEFAULT '',
        persona            TEXT NOT NULL DEFAULT '',
        skill_md           TEXT NOT NULL DEFAULT '',
        greeting           TEXT NOT NULL DEFAULT '',
        scope              TEXT NOT NULL DEFAULT 'personal',
        scope_id           TEXT NOT NULL DEFAULT '',
        owner_id           TEXT NOT NULL DEFAULT '',
        state_json         TEXT NOT NULL DEFAULT '{}',
        script_path        TEXT NOT NULL DEFAULT '',
        runtime            TEXT NOT NULL DEFAULT 'python',
        timeout            REAL NOT NULL DEFAULT 10,
        status             TEXT NOT NULL DEFAULT 'active',
        approved_by        TEXT NOT NULL DEFAULT '',
        approved_at        TEXT NOT NULL DEFAULT '',
        script_status      TEXT NOT NULL DEFAULT 'none',
        script_approved_by TEXT NOT NULL DEFAULT '',
        script_approved_at TEXT NOT NULL DEFAULT '',
        created_at         TEXT NOT NULL,
        updated_at         TEXT NOT NULL,
        enabled            INTEGER NOT NULL DEFAULT 1
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_bots_scope ON bots(scope, scope_id, enabled)",
    # ---- Workflow engine (task-workflow-bots.md §2, SQLite/PG isomorphic) ----
    # definitions: versioned JSON DSL; instances: pinned-version runs;
    # events: append-only truth layer (P5); journal: prefix-replay checkpoints (P9).
    # No cross-table FK constraints here on purpose: events/journal also carry
    # definition-level rows (instance_id='') which would violate any FK, and the
    # tables are append-only audit structures with app-level integrity.
    """
    CREATE TABLE IF NOT EXISTS workflow_definitions (
        id              TEXT PRIMARY KEY,
        name            TEXT NOT NULL,
        description     TEXT NOT NULL DEFAULT '',
        scope           TEXT NOT NULL DEFAULT 'personal',
        scope_id        TEXT NOT NULL DEFAULT '',
        owner_id        TEXT NOT NULL DEFAULT '',
        version         INTEGER NOT NULL DEFAULT 1,
        dsl_json        TEXT NOT NULL DEFAULT '{}',
        status          TEXT NOT NULL DEFAULT 'draft',
        eval_scenarios  TEXT NOT NULL DEFAULT '[]',
        approved_by     TEXT NOT NULL DEFAULT '',
        approved_at     TEXT NOT NULL DEFAULT '',
        promoted_by     TEXT NOT NULL DEFAULT '',
        promoted_at     TEXT NOT NULL DEFAULT '',
        tool_whitelist_json TEXT NOT NULL DEFAULT '[]',
        created_at      TEXT NOT NULL,
        updated_at      TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_workflow_definitions_name_version"
    " ON workflow_definitions(name, version)",
    "CREATE INDEX IF NOT EXISTS idx_workflow_definitions_scope"
    " ON workflow_definitions(scope, scope_id, status)",
    """
    CREATE TABLE IF NOT EXISTS workflow_instances (
        id                 TEXT PRIMARY KEY,
        definition_id      TEXT NOT NULL,
        definition_version INTEGER NOT NULL DEFAULT 1,
        status             TEXT NOT NULL DEFAULT 'running',
        current_node_id    TEXT NOT NULL DEFAULT '',
        node_states_json   TEXT NOT NULL DEFAULT '{}',
        suspend_reason     TEXT NOT NULL DEFAULT '',
        budget_json        TEXT NOT NULL DEFAULT '{}',
        usage_json         TEXT NOT NULL DEFAULT '{}',
        idempotency_key    TEXT NOT NULL DEFAULT '',
        dsl_json           TEXT NOT NULL DEFAULT '{}',
        scope_snapshot_json TEXT NOT NULL DEFAULT '{}',
        created_by         TEXT NOT NULL DEFAULT '',
        conversation_id    TEXT NOT NULL DEFAULT '',
        created_at         TEXT NOT NULL,
        started_at         TEXT NOT NULL DEFAULT '',
        completed_at       TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_workflow_instances_definition"
    " ON workflow_instances(definition_id, status)",
    # Business idempotency (P9): a repeated submit with the same key must hit
    # the same instance. '' (unset) rows stay unconstrained. Same partial-index
    # pattern as uq_user_memories_active_idempotency, PG-compatible.
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_workflow_instances_idempotency"
    " ON workflow_instances(idempotency_key) WHERE idempotency_key <> ''",
    """
    CREATE TABLE IF NOT EXISTS workflow_events (
        id            TEXT PRIMARY KEY,
        instance_id   TEXT NOT NULL DEFAULT '',
        definition_id TEXT NOT NULL DEFAULT '',
        seq           INTEGER NOT NULL DEFAULT 0,
        ts            TEXT NOT NULL,
        actor         TEXT NOT NULL DEFAULT 'system',
        event_type    TEXT NOT NULL,
        payload_json  TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_workflow_events_instance"
    " ON workflow_events(instance_id, seq)",
    "CREATE INDEX IF NOT EXISTS idx_workflow_events_definition"
    " ON workflow_events(definition_id, seq)",
    # Event seq uniqueness (P9): concurrent trigger/resume could race the
    # max(seq)+1 read-then-write. The engine serializes allocation in-process;
    # this index is the cross-process backstop that turns a silent duplicate
    # into a loud constraint error (job-level retry heals). instance_id is ''
    # for definition-level events, so the triple key covers both streams.
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_workflow_events_seq"
    " ON workflow_events(instance_id, definition_id, seq)",
    """
    CREATE TABLE IF NOT EXISTS workflow_journal (
        id           TEXT PRIMARY KEY,
        instance_id  TEXT NOT NULL,
        position     INTEGER NOT NULL,
        node_id      TEXT NOT NULL,
        input_hash   TEXT NOT NULL,
        output_json  TEXT NOT NULL DEFAULT '{}',
        status       TEXT NOT NULL DEFAULT 'done',
        ts           TEXT NOT NULL
    )
    """,
    # Journal double key (P9): append-ordinal position is unique per instance;
    # replay matches (node_id, input_hash) at the cursor — see webchat/workflow.py.
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_workflow_journal_position"
    " ON workflow_journal(instance_id, position)",
    """
    CREATE TABLE IF NOT EXISTS app_settings (
        key        TEXT PRIMARY KEY,
        value      TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL DEFAULT '',
        updated_by TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_skills_registry_enabled"
    " ON skills_registry(enabled, scope)",
    # Keep one active write for each retry key before creating the constraint.
    """
    UPDATE user_memories SET
        valid_to = updated_at,
        superseded_by = 'idempotency-migration',
        updated_at = updated_at
    WHERE valid_to IS NULL AND source_message_id <> '' AND id NOT IN (
        SELECT max(id) FROM user_memories
        WHERE valid_to IS NULL AND source_message_id <> ''
        GROUP BY user_id, source_message_id, predicate
    )
    """,
    # Memory write idempotency is enforced by the database for PostgreSQL and
    # is also checked before insertion for SQLite racing writers.
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_user_memories_active_idempotency
    ON user_memories(user_id, source_message_id, predicate)
    WHERE valid_to IS NULL AND source_message_id <> ''
    """,
]


DB_URL_ENV = "WEBCHAT_DB_URL"


def is_integrity_error(exc: BaseException) -> bool:
    if isinstance(exc, sqlite3.IntegrityError):
        return True
    try:
        import psycopg
        return isinstance(exc, psycopg.errors.UniqueViolation)
    except Exception:  # pragma: no cover - optional driver
        return False


def _pg_sql(sql: str) -> str:
    # The repository intentionally uses SQLite-style qmark placeholders; this
    # translation keeps both backends on one SQL surface.
    return sql.replace("?", "%s")


class _PgCursor:
    def __init__(self, cursor: Any) -> None:
        self._cursor = cursor

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()

    def __iter__(self):
        return iter(self._cursor)

    @property
    def rowcount(self) -> int:
        return int(getattr(self._cursor, "rowcount", -1))


class PgConnection:
    """Small DB-API facade over psycopg with dict rows.

    Code uses only ``execute`` / ``executemany`` / ``with conn`` / row mapping,
    so this wrapper keeps the existing repository unchanged.
    """

    is_postgres = True

    def __init__(self, dsn: str) -> None:
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:  # pragma: no cover - optional infra
            raise RuntimeError(
                "使用 WEBCHAT_DB_URL=postgresql:// 需要安装 psycopg[binary]"
            ) from exc
        self._raw = psycopg.connect(dsn, row_factory=dict_row)

    def execute(self, sql: str, params: Any = ()) -> _PgCursor:
        return _PgCursor(self._raw.execute(_pg_sql(sql), params))

    def executemany(self, sql: str, seq: Any) -> _PgCursor:
        return _PgCursor(self._raw.executemany(_pg_sql(sql), seq))

    def __enter__(self):
        # psycopg's native connection context manager closes the connection on
        # exit. The application uses ``with conn:`` as a transaction boundary,
        # so the facade must commit/rollback without closing it.
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self._raw.commit()
        else:
            self._raw.rollback()
        return False

    def commit(self) -> None:
        self._raw.commit()

    def rollback(self) -> None:
        self._raw.rollback()

    def close(self) -> None:
        self._raw.close()


def database_url() -> str:
    return (os.getenv(DB_URL_ENV) or "").strip()


def connect(path: Path | str) -> Any:
    dsn = database_url()
    if dsn.startswith(("postgres://", "postgresql://")):
        return PgConnection(dsn)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _ensure_columns(conn: Any, table: str, columns: dict[str, str]) -> None:
    if getattr(conn, "is_postgres", False):
        rows = conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name=?",
            (table,),
        ).fetchall()
        existing = {row["column_name"] for row in rows}
    else:
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    for name, ddl in columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


def init_db(path: Path | str) -> None:
    conn = connect(path)
    try:
        if getattr(conn, "is_postgres", False):
            # Runtime roles are intentionally non-owner/non-DDL. Owner-led
            # migrations create these; a complete PG schema is ready to serve.
            required = (
                "public.users", "public.sessions", "public.conversations",
                "public.messages", "public.audit_events", "public.pi_usage_events",
            )
            ready = conn.execute(
                "SELECT COUNT(*) AS c FROM unnest(%s::text[]) AS t(name)"
                " WHERE to_regclass(name) IS NULL",
                (list(required),),
            ).fetchone()["c"]
            if int(ready) == 0:
                return
        with conn:
            for stmt in SCHEMA:
                conn.execute(stmt)
            # Lightweight migrations for databases created before department KBs.
            _ensure_columns(
                conn,
                "users",
                {
                    "department": "TEXT NOT NULL DEFAULT '产品部'",
                    "role": "TEXT NOT NULL DEFAULT 'member'",
                },
            )
            _ensure_columns(
                conn,
                "conversations",
                {
                    "kb_id": "TEXT NOT NULL DEFAULT 'product'",
                    # Soft-delete tombstone (P5): delete_conversation flips
                    # ``status`` and stamps ``deleted_at`` instead of issuing a
                    # physical DELETE, so raw messages/summaries survive.
                    #
                    # PostgreSQL owner migration (NOT runtime DDL): the app
                    # role is non-owner/non-DDL, so the database owner runs
                    # ``ALTER TABLE conversations ADD COLUMN IF NOT EXISTS
                    # status TEXT NOT NULL DEFAULT 'active'`` and
                    # ``ALTER TABLE conversations ADD COLUMN IF NOT EXISTS
                    # deleted_at TEXT`` once by hand before rollout. SQLite has
                    # no ``IF NOT EXISTS`` on ADD COLUMN; this migration list
                    # entry is its idempotent equivalent.
                    "status": "TEXT NOT NULL DEFAULT 'active'",
                    "deleted_at": "TEXT",
                },
            )
            _ensure_columns(
                conn,
                "user_memories",
                {
                    "valid_from": "TEXT NOT NULL DEFAULT ''",
                    "scope": "TEXT NOT NULL DEFAULT 'personal'",
                    "scope_id": "TEXT NOT NULL DEFAULT ''",
                    "agent_id": "TEXT NOT NULL DEFAULT ''",
                    "source_uri": "TEXT NOT NULL DEFAULT ''",
                    "evidence_snippet": "TEXT NOT NULL DEFAULT ''",
                    "source_ts": "TEXT NOT NULL DEFAULT ''",
                    "created_by": "TEXT NOT NULL DEFAULT ''",
                    "status": "TEXT NOT NULL DEFAULT 'active'",
                    "approved_by": "TEXT NOT NULL DEFAULT ''",
                    "approved_at": "TEXT NOT NULL DEFAULT ''",
                    "authority": "INTEGER NOT NULL DEFAULT 0",
                    "source_category": "TEXT NOT NULL DEFAULT 'user_stated'",
                    "use_authorized": "INTEGER NOT NULL DEFAULT 0",
                    # Curator lifecycle sweep (slice 2): explicit TTL for a
                    # memory row. ``''`` means "no explicit expiry"; a
                    # ``kind=task`` row without a value falls back to the
                    # Curator's 30-day default TTL.
                    #
                    # PostgreSQL owner migration (NOT runtime DDL): the app
                    # role is non-owner/non-DDL, so the database owner runs
                    # ``ALTER TABLE user_memories ADD COLUMN IF NOT EXISTS
                    # expires_at TEXT DEFAULT ''`` once by hand before rollout.
                    # SQLite has no ``IF NOT EXISTS`` on ADD COLUMN; this
                    # migration list entry is its idempotent equivalent
                    # (``_ensure_columns`` skips a column that already exists).
                    "expires_at": "TEXT DEFAULT ''",
                },
            )
            conn.execute(
                """
                UPDATE user_memories SET source_ts = (
                    SELECT m.created_at FROM messages m
                    WHERE m.id = user_memories.source_message_id
                )
                WHERE source_ts = '' AND source_message_id <> ''
                """
            )
            _ensure_columns(
                conn,
                "agents",
                {
                    "kind": "TEXT NOT NULL DEFAULT 'agent'",
                    "source_url": "TEXT NOT NULL DEFAULT ''",
                    "source_ref": "TEXT NOT NULL DEFAULT ''",
                    "source_path": "TEXT NOT NULL DEFAULT ''",
                },
            )
            _ensure_columns(
                conn,
                "bots",
                {"skill_md": "TEXT NOT NULL DEFAULT ''"},
            )
            # Workflow 白名单冻结（阶段一接线项 2）：tool 白名单随审批冻结进定义
            # 版本，scope 快照随实例持久化（挂起恢复/重放按快照执行，不随当前
            # 审批态漂移）。SQLite has no IF NOT EXISTS on ADD COLUMN; this is
            # the idempotent equivalent.
            #
            # PostgreSQL owner migration (NOT runtime DDL): the app role is
            # non-owner/non-DDL, so the database owner runs once by hand before
            # rollout:
            #   ALTER TABLE workflow_definitions ADD COLUMN IF NOT EXISTS
            #     tool_whitelist_json TEXT NOT NULL DEFAULT '[]';
            #   ALTER TABLE workflow_instances ADD COLUMN IF NOT EXISTS
            #     scope_snapshot_json TEXT NOT NULL DEFAULT '{}';
            _ensure_columns(
                conn,
                "workflow_definitions",
                {"tool_whitelist_json": "TEXT NOT NULL DEFAULT '[]'"},
            )
            _ensure_columns(
                conn,
                "workflow_instances",
                {"scope_snapshot_json": "TEXT NOT NULL DEFAULT '{}'"},
            )
            _ensure_columns(
                conn,
                "conversation_summaries",
                {
                    "summary": "TEXT NOT NULL DEFAULT ''",
                    "key_items": "TEXT NOT NULL DEFAULT '[]'",
                    "model": "TEXT NOT NULL DEFAULT ''",
                    "created_at": "TEXT NOT NULL DEFAULT ''",
                    "stale": "INTEGER NOT NULL DEFAULT 0",
                },
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_conversations_user_kb"
                " ON conversations(user_id, kb_id, updated_at DESC)"
            )
    finally:
        conn.close()
