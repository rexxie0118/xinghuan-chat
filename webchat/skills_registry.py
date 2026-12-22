"""SQLite-backed registry for procedural-memory skills.

Two-track governance (see docs/backlog/task-procedural-memory.md):

* Git keeps the reviewed skill files and their history;
* SQLite keeps **which version is effective at runtime**.

A file change in the Git worktree never changes the effective version by
itself: only ``register()``/``enable()``/``disable()`` update the registry.

Loading (procedural-memory slice 2) is progressive disclosure: only
``enabled=1`` skills of the requested scope are surfaced as a name + five-
headings digest inside ``## 可用技能``; the full ``SKILL.md`` body is read on
demand via :func:`load_skill_text`, which enforces the
``webchat/skills/generated/<name>/SKILL.md`` path whitelist.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .db import connect, init_db
from .util import iso

DEFAULT_SCOPE = "selfiter"
DEFAULT_AUTHORIZED_BY = "selfiter"

# 技能文件根目录：webchat/skills/generated，SKILL.md 固定文件名
GENERATED_SKILLS_DIR = Path(__file__).resolve().parent / "skills" / "generated"
SKILL_FILENAME = "SKILL.md"
SKILLS_SECTION_TITLE = "## 可用技能"

# 五要素简表（顺序即提示词顺序，与 procedural_memory.REQUIRED_SECTIONS 一致）
SKILL_DIGEST_SECTIONS = (
    "适用环境",
    "前置条件",
    "操作步骤",
    "验证方式",
    "成功判据",
)

_SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class SkillRegistryError(RuntimeError):
    """Raised when a registry entry is invalid."""


class SkillPathError(SkillRegistryError):
    """Raised when a skill name would escape the generated-skills directory."""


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

    def list_enabled(
        self, *, scope: str = DEFAULT_SCOPE, authorized_only: bool = False
    ) -> list[SkillRecord]:
        """Enabled skills of ``scope``, deterministically ordered by name.

        Draft/unregistered skills never appear (they have no registry row) and
        disabled rows are filtered in SQL.  ``authorized_only`` additionally
        skips rows without an ``authorized_by`` stamp (unauthorized).
        """
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM skills_registry "
                "WHERE enabled=1 AND scope=? ORDER BY name",
                (str(scope or DEFAULT_SCOPE),),
            ).fetchall()
        finally:
            conn.close()
        records = [_row_to_record(row) for row in rows]
        if authorized_only:
            records = [item for item in records if item.authorized_by.strip()]
        return records

    def get_effective(self, name: str) -> SkillRecord | None:
        """Return the registry-pinned version of an enabled skill.

        Draft/unregistered skills and disabled entries are never effective;
        the file system is not consulted here on purpose.
        """
        record = self.get(name)
        if record is None or not record.enabled:
            return None
        return record


# ------------------------------------------------------------ skill file io


def skill_dir_for(
    name: str, *, base_dir: Path | str | None = None
) -> Path:
    """Resolve ``generated/<name>`` and enforce the directory whitelist.

    Only flat, whitelist-shaped names (``[A-Za-z0-9._-]``, no leading dot, no
    separator) are accepted; anything else raises :class:`SkillPathError`
    before the filesystem is touched.  ``base_dir`` is injectable for tests.
    """
    raw = str(name or "").strip()
    if not raw:
        raise SkillPathError("技能名不能为空")
    if "/" in raw or "\\" in raw or "\x00" in raw or raw in (".", ".."):
        raise SkillPathError(f"非法技能名（疑似目录穿越）：{raw!r}")
    if not _SKILL_NAME_RE.match(raw):
        raise SkillPathError(f"技能名不在白名单内：{raw!r}")
    root = Path(base_dir) if base_dir else GENERATED_SKILLS_DIR
    root_resolved = root.expanduser().resolve()
    candidate = (root_resolved / raw).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:  # pragma: no cover - guarded by the name checks
        raise SkillPathError(f"技能路径越界：{raw!r}") from exc
    if candidate == root_resolved:
        raise SkillPathError(f"非法技能名：{raw!r}")
    return candidate


def skill_file_for(name: str, *, base_dir: Path | str | None = None) -> Path:
    """Absolute path of ``generated/<name>/SKILL.md`` (whitelist checked)."""
    return skill_dir_for(name, base_dir=base_dir) / SKILL_FILENAME


def load_skill_text(
    name: str, *, base_dir: Path | str | None = None
) -> str:
    """Read the full ``SKILL.md`` of a skill (on-demand body loading).

    Raises ``SkillPathError`` when the name escapes the whitelist and
    ``FileNotFoundError`` when the skill file does not exist.
    """
    path = skill_file_for(name, base_dir=base_dir)
    return path.read_text(encoding="utf-8")


def _strip_front_matter(text: str) -> str:
    lines = str(text or "").splitlines()
    if lines and lines[0].strip() == "---":
        for index in range(1, len(lines)):
            if lines[index].strip() == "---":
                return "\n".join(lines[index + 1 :])
    return str(text or "")


_HEADING_RE = re.compile(r"^\s{0,3}(#{1,3})\s+(.+?)\s*$")


def parse_skill_sections(text: str) -> dict[str, str]:
    """Split a ``SKILL.md`` body into ``{二级标题: 正文}``."""
    sections: dict[str, list[str]] = {}
    current = ""
    for line in _strip_front_matter(text).splitlines():
        match = _HEADING_RE.match(line)
        if match:
            level = len(match.group(1))
            title = match.group(2).strip().strip("#").strip()
            if level >= 2:
                current = title
                sections.setdefault(current, [])
                continue
            current = ""
            continue
        if current:
            sections[current].append(line)
    return {key: "\n".join(value).strip() for key, value in sections.items()}


def _one_line(value: str, limit: int = 160) -> str:
    """Collapse a section body to a single bullet-free plain line."""
    parts = []
    for raw in str(value or "").splitlines():
        line = raw.strip()
        line = re.sub(r"^[-*+]\s+", "", line)
        line = re.sub(r"^\d+[.)、]\s*", "", line)
        if line:
            parts.append(line.strip())
    text = " ".join(parts)
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def skill_digest(name: str, text: str) -> str:
    """Name + five-elements digest for a single skill (progressive disclosure)."""
    sections = parse_skill_sections(text)
    lines = [f"### {name}"]
    for heading in SKILL_DIGEST_SECTIONS:
        body = _one_line(sections.get(heading, ""))
        if not body:
            lines.append(f"- {heading}：（未填写）")
            continue
        lines.append(f"- {heading}：{body}")
    lines.append(
        "- 全文（按需加载）："
        f"webchat/skills/generated/{name}/{SKILL_FILENAME}"
    )
    return "\n".join(lines)


def available_skills_section(
    skills: list[tuple[str, str]],
) -> str:
    """Render the ``## 可用技能`` prompt section (empty string when no skills)."""
    rows = [(str(name), str(text)) for name, text in skills if str(name).strip()]
    if not rows:
        return ""
    rows.sort(key=lambda item: item[0])
    blocks = [
        SKILLS_SECTION_TITLE,
        "",
        "以下是已经注册并生效的可复用技能（仅摘要；按需读取全文后再照做）：",
    ]
    for name, text in rows:
        blocks.append("")
        blocks.append(skill_digest(name, text))
    return "\n".join(blocks).strip()


def _resolve_db_path(db_path: Path | str | None = None) -> Path | None:
    if db_path is not None:
        return Path(db_path)
    import os

    env = os.getenv("WEBCHAT_DB")
    if env:
        return Path(env)
    data_dir = os.getenv("WEBCHAT_DATA_DIR")
    if data_dir:
        return Path(data_dir) / "webchat.sqlite3"
    default = Path(__file__).resolve().parent / "data" / "webchat.sqlite3"
    return default if default.exists() else None


def load_available_skills(
    db_path: Path | str | None = None,
    *,
    scope: str = DEFAULT_SCOPE,
    base_dir: Path | str | None = None,
    authorized_only: bool = False,
    cwd: Path | str | None = None,
) -> list[tuple[str, str]]:
    """Return ``(name, skill_md_text)`` for enabled skills of ``scope``.

    Registry is the single source of truth: draft files sitting on disk are
    only read when an enabled registry row points at them.  Any per-skill
    problem (bad name, missing/unreadable file) is skipped, never fatal.

    ``cwd`` (optional, e.g. the selfiter worktree) is consulted first: a
    worktree carries its own reviewed ``webchat/skills/generated`` snapshot,
    so that copy wins over the main repository's directory.
    """
    path = _resolve_db_path(db_path)
    if path is None or not Path(path).exists():
        return []
    try:
        registry = SkillRegistry(path)
        records = registry.list_enabled(scope=scope, authorized_only=authorized_only)
    except Exception:  # noqa: BLE001 - registry unavailable means no skills
        return []
    roots: list[Path | str | None] = []
    if base_dir is not None:
        roots.append(base_dir)
    else:
        if cwd is not None:
            candidate = Path(cwd) / "webchat" / "skills" / "generated"
            if candidate.is_dir():
                roots.append(candidate)
        roots.append(GENERATED_SKILLS_DIR)
    skills: list[tuple[str, str]] = []
    for record in records:
        text = _read_first(record.name, roots)
        if not text or not text.strip():
            continue
        skills.append((record.name, text))
    return skills


def _read_first(name: str, roots: list[Path | str | None]) -> str:
    for root in roots:
        try:
            text = load_skill_text(name, base_dir=root)
        except (SkillRegistryError, OSError, UnicodeDecodeError):
            continue
        if text.strip():
            return text
    return ""
