"""SQLite-backed registry for procedural-memory skills.

Two-track governance (see docs/backlog/task-procedural-memory.md):

* Git keeps the reviewed skill files and their history;
* SQLite keeps **which version is effective at runtime**.

A file change in the Git worktree never changes the effective version by
itself: only ``register()``/``enable()``/``disable()`` update the registry.
Loading of skill text into a pi session is a separate slice and lives
elsewhere.
"""

from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .db import connect, init_db
from .util import iso

DEFAULT_SCOPE = "selfiter"
DEFAULT_AUTHORIZED_BY = "selfiter"


class SkillRegistryError(RuntimeError):
    """Raised when a registry entry is invalid."""


@dataclass
class SkillRecord:
    name: str
    git_version: str
    enabled: int
    scope: str
    authorized_by: str
    created_at: str

    def public(self) -> dict[str, Any]:
        return asdict(self)


def _row_to_record(row: Any) -> SkillRecord:
    return SkillRecord(
        name=str(row["name"]),
        git_version=str(row["git_version"] or ""),
        enabled=int(row["enabled"] or 0),
        scope=str(row["scope"] or ""),
        authorized_by=str(row["authorized_by"] or ""),
        created_at=str(row["created_at"] or ""),
    )


class SkillRegistry:
    """Thin store over the ``skills_registry`` table."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)

    # ------------------------------------------------------------- helpers

    def _connect(self) -> sqlite3.Connection:
        return connect(self.db_path)

    def ensure_schema(self) -> None:
        """Idempotently make sure the registry table exists."""
        init_db(self.db_path)

    def _normalize_name(self, name: str) -> str:
        value = str(name or "").strip()
        if not value:
            raise SkillRegistryError("技能名不能为空")
        if "/" in value or "\\" in value or value in (".", ".."):
            raise SkillRegistryError(f"非法技能名：{value!r}")
        return value

    # -------------------------------------------------------------- writes

    def register(
        self,
        name: str,
        git_version: str = "",
        *,
        enabled: bool = False,
        scope: str = DEFAULT_SCOPE,
        authorized_by: str = "",
    ) -> SkillRecord:
        """Register (or re-register) a skill, pinning the effective version.

        Re-registering is intentional: an operator reviewing a new file
        revision registers it explicitly, which is the only way the effective
        version moves forward.
        """
        clean = self._normalize_name(name)
        version = str(git_version or "").strip()
        record = SkillRecord(
            name=clean,
            git_version=version,
            enabled=1 if enabled else 0,
            scope=str(scope or DEFAULT_SCOPE),
            authorized_by=str(authorized_by or ""),
            created_at=iso(),
        )
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO skills_registry(
                        name, git_version, enabled, scope, authorized_by, created_at
                    ) VALUES(?,?,?,?,?,?)
                    ON CONFLICT(name) DO UPDATE SET
                        git_version = excluded.git_version,
                        enabled = excluded.enabled,
                        scope = excluded.scope,
                        authorized_by = excluded.authorized_by
                    """,
                    (
                        record.name,
                        record.git_version,
                        record.enabled,
                        record.scope,
                        record.authorized_by,
                        record.created_at,
                    ),
                )
            row = conn.execute(
                "SELECT * FROM skills_registry WHERE name=?", (clean,)
            ).fetchone()
        finally:
            conn.close()
        return _row_to_record(row) if row is not None else record

    def enable(self, name: str, *, authorized_by: str = "") -> SkillRecord | None:
        return self._set_enabled(name, True, authorized_by=authorized_by)

    def disable(self, name: str, *, authorized_by: str = "") -> SkillRecord | None:
        return self._set_enabled(name, False, authorized_by=authorized_by)

    def _set_enabled(
        self, name: str, enabled: bool, *, authorized_by: str = ""
    ) -> SkillRecord | None:
        clean = self._normalize_name(name)
        conn = self._connect()
        try:
            with conn:
                if authorized_by:
                    conn.execute(
                        "UPDATE skills_registry SET enabled=?, authorized_by=? WHERE name=?",
                        (1 if enabled else 0, authorized_by, clean),
                    )
                else:
                    conn.execute(
                        "UPDATE skills_registry SET enabled=? WHERE name=?",
                        (1 if enabled else 0, clean),
                    )
            row = conn.execute(
                "SELECT * FROM skills_registry WHERE name=?", (clean,)
            ).fetchone()
        finally:
            conn.close()
        return _row_to_record(row) if row is not None else None

    # --------------------------------------------------------------- reads

    def get(self, name: str) -> SkillRecord | None:
        clean = str(name or "").strip()
        if not clean:
            return None
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM skills_registry WHERE name=?", (clean,)
            ).fetchone()
        finally:
            conn.close()
        return _row_to_record(row) if row is not None else None

    def list(self, *, include_disabled: bool = True) -> list[SkillRecord]:
        conn = self._connect()
        try:
            if include_disabled:
                rows = conn.execute(
                    "SELECT * FROM skills_registry ORDER BY created_at, name"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM skills_registry WHERE enabled=1 ORDER BY created_at, name"
                ).fetchall()
        finally:
            conn.close()
        return [_row_to_record(row) for row in rows]

    def get_effective(self, name: str) -> SkillRecord | None:
        """Return the registry-pinned version of an enabled skill.

        Draft/unregistered skills and disabled entries are never effective;
        the file system is not consulted here on purpose.
        """
        record = self.get(name)
        if record is None or not record.enabled:
            return None
        return record
