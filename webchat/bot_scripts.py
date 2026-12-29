"""Server-side script directory for resident bots.

Scripts live on the filesystem under a dedicated root, partitioned by scope:

    <root>/personal/<user_id>/     owner-only
    <root>/department/<dept>/      visible to that department (and admins)
    <root>/org/                    visible to everyone (and admins)

A script is a single file with an allowed extension (.py/.sh/.js/.mjs).
Bots reference a script by its path relative to the root, e.g.
``personal/u_abc/release_watch.py``. The content is read from disk at
execution time, never stored in the database.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .agent_defs import SAFE_NAME

ALLOWED_EXTENSIONS = {".py", ".sh", ".js", ".mjs"}
RUNTIME_BY_EXT = {".py": "python", ".sh": "bash", ".js": "node", ".mjs": "node"}


class ScriptError(ValueError):
    pass


def runtime_for(name: str) -> str:
    return RUNTIME_BY_EXT.get(Path(name).suffix.lower(), "python")


def _clean_filename(name: str) -> str:
    name = (name or "").strip()
    if not name or len(name) > 120 or not SAFE_NAME.match(name):
        raise ScriptError("脚本文件名非法")
    if Path(name).suffix.lower() not in ALLOWED_EXTENSIONS:
        raise ScriptError("脚本只支持 .py / .sh / .js / .mjs")
    if Path(name).name != name or "/" in name or "\\" in name:
        raise ScriptError("脚本文件名不能包含路径")
    return name


def _scope_dir(root: Path, scope: str, user: dict[str, Any]) -> Path:
    if scope == "personal":
        return root / "personal" / str(user.get("id") or "anonymous")
    if scope == "department":
        return root / "department" / str(user.get("department") or "未分组")
    if scope == "org":
        return root / "org"
    raise ScriptError(f"未知 scope: {scope}")


class ScriptStore:
    def __init__(self, root: Path | str, settings_store: Any | None = None) -> None:
        self._default_root = Path(root)
        self._settings = settings_store

    def root(self) -> Path:
        """Current scripts root: admin-configured path wins over the default."""
        if self._settings is not None:
            configured = str(self._settings.get("bot_scripts_dir", "") or "").strip()
            if configured:
                return Path(configured).expanduser()
        return self._default_root

    def is_readonly(self) -> bool:
        """A controlled repo (has .git) is read-only: no UI/API uploads."""
        return (self.root() / ".git").exists()

    # ---------------------------------------------------------------- list

    def list_scripts(self, user: dict[str, Any]) -> list[dict[str, Any]]:
        role = str(user.get("role") or "member")
        uid = str(user.get("id") or "")
        dept = str(user.get("department") or "")
        out: list[dict[str, Any]] = []
        if role == "admin":
            for scope in ("personal", "department"):
                base = self.root() / scope
                if not base.exists():
                    continue
                for child in sorted(base.iterdir()):
                    if child.is_dir():
                        out.extend(self._scan(child, scope, child.name))
            out.extend(self._scan(self.root() / "org", "org", ""))
        else:
            out.extend(self._scan(self.root() / "personal" / uid, "personal", uid))
            out.extend(self._scan(self.root() / "department" / dept, "department", dept))
            out.extend(self._scan(self.root() / "org", "org", ""))
        out.sort(key=lambda item: (item["scope"], item["path"]))
        return out

    def _scan(self, directory: Path, scope: str, scope_id: str) -> list[dict[str, Any]]:
        if not directory.exists():
            return []
        out: list[dict[str, Any]] = []
        for path in sorted(directory.iterdir()):
            if not path.is_file() or path.suffix.lower() not in ALLOWED_EXTENSIONS:
                continue
            stat = path.stat()
            out.append(
                {
                    "path": path.relative_to(self.root()).as_posix(),
                    "name": path.name,
                    "scope": scope,
                    "scope_id": scope_id,
                    "size": stat.st_size,
                    "mtime": int(stat.st_mtime),
                }
            )
        return out

    # --------------------------------------------------------------- files

    def resolve(self, user: dict[str, Any], relpath: str) -> Path:
        """Validate visibility and return a safe absolute path. Raises ScriptError."""
        relpath = (relpath or "").replace("\\", "/").strip().strip("/")
        if not relpath or relpath.startswith("/"):
            raise ScriptError("脚本路径非法")
        parts = [p for p in relpath.split("/") if p not in ("", ".")]
        if any(p == ".." for p in parts):
            raise ScriptError("脚本路径不能包含 ..")
        full = (self.root() / Path(*parts)).resolve()
        root_resolved = self.root().resolve()
        try:
            full.relative_to(root_resolved)
        except ValueError as exc:
            raise ScriptError("脚本路径越界") from exc
        if not full.is_file():
            raise ScriptError("脚本不存在")

        role = str(user.get("role") or "member")
        if role == "admin":
            return full
        scope = parts[0] if parts else ""
        if scope == "personal":
            if len(parts) < 2 or parts[1] != str(user.get("id") or ""):
                raise ScriptError("没有权限访问该脚本")
        elif scope == "department":
            if len(parts) < 2 or parts[1] != str(user.get("department") or ""):
                raise ScriptError("没有权限访问该脚本")
        elif scope == "org":
            pass
        else:
            raise ScriptError("脚本路径非法")
        return full

    def read(self, user: dict[str, Any], relpath: str) -> str:
        return self.resolve(user, relpath).read_text(encoding="utf-8")

    def upload(
        self,
        user: dict[str, Any],
        *,
        scope: str,
        filename: str,
        content: str,
    ) -> dict[str, Any]:
        if self.is_readonly():
            raise ScriptError("脚本目录是受控 repo（只读），请通过 repo 提交脚本")
        role = str(user.get("role") or "member")
        if scope == "org" and role != "admin":
            raise ScriptError("只有管理员能上传全公司脚本")
        filename = _clean_filename(filename)
        directory = _scope_dir(self.root(), scope, user)
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / filename
        target.write_text(content, encoding="utf-8")
        relpath = target.relative_to(self.root()).as_posix()
        return {"path": relpath, "name": filename, "scope": scope}

    def delete(self, user: dict[str, Any], relpath: str) -> bool:
        full = self.resolve(user, relpath)
        full.unlink(missing_ok=True)
        return True
