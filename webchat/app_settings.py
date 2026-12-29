"""Persistent key/value application settings (admin-editable at runtime).

Kept intentionally tiny: a single table plus get/set/list. Admin-facing
settings such as the resident bot scripts directory live here so they can be
changed without restarting the service or touching environment variables.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .db import connect
from .util import iso


class AppSettingsStore:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)

    def _conn(self):
        return connect(self.db_path)

    def get(self, key: str, default: str = "") -> str:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key=?", (key,)
            ).fetchone()
            return str(row["value"]) if row else default
        finally:
            conn.close()

    def set(self, key: str, value: str, updated_by: str = "") -> None:
        conn = self._conn()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO app_settings(key, value, updated_at, updated_by)
                    VALUES(?,?,?,?)
                    ON CONFLICT(key) DO UPDATE SET
                        value=excluded.value,
                        updated_at=excluded.updated_at,
                        updated_by=excluded.updated_by
                    """,
                    (key, value, iso(), updated_by),
                )
        finally:
            conn.close()

    def all(self) -> dict[str, Any]:
        conn = self._conn()
        try:
            rows = conn.execute("SELECT * FROM app_settings ORDER BY key").fetchall()
            return {row["key"]: dict(row) for row in rows}
        finally:
            conn.close()
