"""Plain-text CLI for the personal Obsidian vault.

The mini agent calls this command through ``scripts/xh-vault``.  stdout is
kept free of logs and JSON decorations so a model can quote the output
directly.  All note paths are resolved and checked before touching disk.

Freshness: vault reads see a write immediately.  A new xh-note enters the
RAG index only after the next service restart's bootstrap re-ingest.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Iterable


DEFAULT_VAULT_ROOT = Path(__file__).resolve().parent / "knowledge-personal" / "personal"
WIKILINK_RE = re.compile(r"!?\[\[([^\[\]]+?)\]\]", re.DOTALL)
HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")


class VaultError(RuntimeError):
    """A user-facing vault operation or safety check failed."""


def _resolve_vault_root() -> Path:
    configured = os.getenv("XH_VAULT_ROOT")
    root = Path(configured).expanduser() if configured else DEFAULT_VAULT_ROOT
    root = root.resolve()
    if not root.is_dir():
        raise VaultError(f"vault root 不存在或不是目录：{root}")
    return root


def _safe_path(vault_root: Path, relative_path: str | Path) -> Path:
    """Resolve a vault-relative path and reject any escape from the vault."""

    raw = Path(relative_path)
    if raw.is_absolute():
        raise VaultError("拒绝绝对路径")
    if any(part == ".." for part in raw.parts):
        raise VaultError("拒绝路径穿越")
    resolved = (vault_root / raw).resolve(strict=False)
    root_text = str(vault_root)
    candidate_text = str(resolved)
    if candidate_text != root_text and not candidate_text.startswith(root_text + os.sep):
        raise VaultError("拒绝 vault 外路径")
    return resolved


def _markdown_path(vault_root: Path, relative_path: str | Path) -> Path:
    path = _safe_path(vault_root, relative_path)
    if path.suffix.lower() != ".md":
        raise VaultError("只支持 markdown（.md）文件")
    return path


def _read_text(path: Path) -> str:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise VaultError(f"读取文件失败：{path}") from exc
    if b"\0" in raw:
        raise VaultError("拒绝二进制文件")
    return raw.decode("utf-8", errors="replace")


def _existing_markdown(vault_root: Path, relative_path: str) -> Path:
    path = _markdown_path(vault_root, relative_path)
    if not path.is_file():
        raise VaultError(f"文件不存在：{relative_path}")
    return path


def _relative_path(vault_root: Path, path: Path) -> str:
    return path.relative_to(vault_root).as_posix()


def _iter_markdown_files(vault_root: Path) -> Iterable[Path]:
    for current, dir_names, file_names in os.walk(vault_root, followlinks=False):
        dir_names[:] = [
            name for name in dir_names if not os.path.islink(os.path.join(current, name))
        ]
        for file_name in file_names:
            if not file_name.lower().endswith(".md"):
                continue
            current_path = Path(current)
            relative = current_path.relative_to(vault_root)
            relative_file = relative / file_name if relative.parts else Path(file_name)
            try:
                path = _safe_path(vault_root, relative_file)
            except VaultError:
                # 符号链接指向 vault 外时跳过，而不是让整个搜索失败。
                continue
            if path.is_file():
                yield path


def _format_search_match(path: Path, line_number: int, line: str) -> str:
    return f"{path}:{line_number}: {line.rstrip()}"


def _normalize_ripgrep_line(line: str) -> tuple[str, int, str]:
    try:
        relative, number, text = line.rsplit(":", 2)
    except ValueError:
        return "", 0, ""
    return relative, int(number), text


def _search_with_ripgrep(
    executable: str,
    vault_root: Path,
    pattern: str,
    *,
    regex: bool,
    limit: int,
) -> list[str]:
    command = [
        executable,
        "-n",
        "--no-heading",
        "--no-follow",
        "--hidden",
        "--no-ignore",
        "--color",
        "never",
        "--glob",
        "*.md",
    ]
    if not regex:
        command.append("--fixed-strings")
    command.extend(["-e", pattern, str(vault_root)])
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError:
        return []
    if proc.returncode not in (0, 1):
        raise VaultError("ripgrep 搜索失败")
    root_prefix = str(vault_root) + os.sep
    matches: list[str] = []
    for line in proc.stdout.splitlines():
        if line.startswith(root_prefix):
            line = line[len(root_prefix) :]
        relative, number, text = _normalize_ripgrep_line(line)
        if not relative or number <= 0:
            continue
        matches.append(_format_search_match(Path(relative), number, text))
        if len(matches) >= limit:
            break
    return matches


def _search_with_python(
    vault_root: Path,
    query: str,
    *,
    regex: bool,
    limit: int,
) -> list[str]:
    matcher = re.compile(query) if regex else None
    matches: list[str] = []
    for path in _iter_markdown_files(vault_root):
        relative = _relative_path(vault_root, path)
        content = _read_text(path)
        for line_number, line in enumerate(content.splitlines(), 1):
            if matcher is None:
                hit = query in line
            else:
                hit = matcher.search(line) is not None
            if hit:
                matches.append(_format_search_match(relative, line_number, line))
                if len(matches) >= limit:
                    return matches
    return matches


def _search_text(
    vault_root: Path,
    query: str,
    *,
    limit: int,
) -> list[str]:
    rg = shutil.which("rg")
    if rg:
        return _search_with_ripgrep(
            rg,
            vault_root,
            query,
            regex=False,
            limit=limit,
        )
    return _search_with_python(vault_root, query, regex=False, limit=limit)


def _search_link_backlinks(
    vault_root: Path,
    targets: Iterable[str],
    *,
    exclude: Path | None = None,
) -> list[str]:
    patterns: list[str] = []
    for target in targets:
        target = target.strip()
        if target:
            patterns.append(r"\[\[" + re.escape(target) + r"[\]|#^]")
    if not patterns:
        return []
    pattern = "(?:" + "|".join(patterns) + ")"
    rg = shutil.which("rg")
    if rg:
        matches = _search_with_ripgrep(
            rg,
            vault_root,
            pattern,
            regex=True,
            limit=10_000,
        )
    else:
        matches = _search_with_python(vault_root, pattern, regex=True, limit=10_000)

    excluded = str(exclude) if exclude else None
    result: list[str] = []
    for match in matches:
        relative, _number, _text = _normalize_ripgrep_line(match)
        path = vault_root / relative
        if excluded and str(path.resolve()) == str(exclude):
            continue
        result.append(match)
    return result


def _extract_heading(content: str, heading: str) -> str:
    lines = content.splitlines()
    fenced = False
    fence_marker: str | None = None
    selected_start: int | None = None
    selected_level = 0

    for index, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            marker = stripped[:3]
            if not fenced:
                fenced = True
                fence_marker = marker
            elif fence_marker is not None and marker == fence_marker:
                fenced = False
                fence_marker = None
            continue
        if fenced:
            continue
        match = HEADING_RE.match(line)
        if not match:
            continue
        level, title = match.groups()
        if title.strip() == heading:
            selected_start = index
            selected_level = len(level)
            break

    if selected_start is None:
        raise VaultError(f"未找到标题：{heading}")

    fenced = False
    fence_marker = None
    for index in range(selected_start + 1, len(lines)):
        line = lines[index]
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            marker = stripped[:3]
            if not fenced:
                fenced = True
                fence_marker = marker
            elif fence_marker is not None and marker == fence_marker:
                fenced = False
                fence_marker = None
            continue
        if not fenced:
            match = HEADING_RE.match(line)
            if match and len(match.group(1)) <= selected_level:
                return "\n".join(lines[selected_start:index]).rstrip() + "\n"
    return "\n".join(lines[selected_start:]).rstrip() + "\n"


def _parse_wikilink_target(raw: str) -> str:
    target = raw.strip().split("|", 1)[0].strip().rstrip("\\")
    if target.startswith("#") or target.startswith("^"):
        return ""
    return target.split("#", 1)[0].strip()


def _outlinks(content: str) -> list[str]:
    targets: list[str] = []
    for match in WIKILINK_RE.finditer(content):
        target = _parse_wikilink_target(match.group(1))
        if target and target not in targets:
            targets.append(target)
    return targets


def _format_frontmatter_value(value: str) -> str:
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return value
    if re.fullmatch(r"[\w][\w./ -]*", value):
        return value
    return json.dumps(value, ensure_ascii=False)


def _parse_frontmatter(values: Iterable[str]) -> dict[str, str]:
    metadata: dict[str, str] = {}
    for item in values:
        if "=" not in item:
            raise VaultError("frontmatter 必须是 k=v")
        key, value = item.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key or "\n" in key or "\n" in value:
            raise VaultError("frontmatter 键值不能为空或包含换行")
        if key in metadata:
            raise VaultError(f"frontmatter 键重复：{key}")
        metadata[key] = value
    return metadata


def _frontmatter(note_path: Path, metadata: dict[str, str]) -> str:
    fields = {
        "title": str(note_path.stem),
        "date": date.today().isoformat(),
        "source": "xh-note",
        **metadata,
    }
    lines = ["---"]
    lines.extend(f"{key}: {_format_frontmatter_value(value)}" for key, value in fields.items())
    lines.extend(["---", ""])
    return "\n".join(lines)


def _note_path(vault_root: Path, file_name: str, folder: str | None) -> Path:
    if not file_name:
        raise VaultError("文件名不能为空")
    if Path(file_name).is_absolute():
        raise VaultError("拒绝绝对路径")
    parts = [part for part in Path(file_name).parts if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise VaultError("拒绝路径穿越")
    folder_parts: tuple[str, ...] = ()
    if folder:
        if Path(folder).is_absolute():
            raise VaultError("拒绝绝对路径")
        folder_parts = tuple(part for part in Path(folder).parts if part not in ("", "."))
        if not folder_parts or any(part == ".." for part in folder_parts):
            raise VaultError("拒绝路径穿越")
    relative = Path(*folder_parts, *parts) if folder_parts else Path(*parts)
    return _markdown_path(vault_root, relative)


def _write_text(path: Path, text: str, *, append: bool) -> None:
    try:
        if append:
            with path.open("a", encoding="utf-8", newline="") as handle:
                handle.write(text)
        else:
            path.write_text(text, encoding="utf-8", newline="")
    except OSError as exc:
        raise VaultError(f"写入文件失败：{path}") from exc


def _write_note(
    vault_root: Path,
    *,
    file_name: str,
    folder: str | None,
    daily: bool,
    append: bool,
    force: bool,
    frontmatter_values: list[str],
    content: str,
) -> tuple[Path, bool]:
    if daily:
        if file_name or folder:
            raise VaultError("--daily 不能与 --file/--folder 同时使用")
        if force:
            raise VaultError("--daily 是追加模式，不能使用 --force")
        path = _markdown_path(vault_root, Path("daily") / f"{date.today().isoformat()}.md")
        append = True
    else:
        path = _note_path(vault_root, file_name, folder)

    path.parent.mkdir(parents=True, exist_ok=True)
    path = _markdown_path(vault_root, path.relative_to(vault_root))
    exists = path.exists()
    if exists and not append and not force:
        raise VaultError("笔记已存在；追加用 --append，覆盖用 --force")
    if force and append:
        raise VaultError("--force 和 --append 不能同时使用")
    if "\0" in content:
        raise VaultError("拒绝写入二进制内容")

    if not exists or force:
        metadata = _parse_frontmatter(frontmatter_values)
        text = _frontmatter(path, metadata) + content
    else:
        current = _read_text(path)
        prefix = "\n" if current and not current.endswith("\n") else ""
        text = prefix + content

    _write_text(path, text, append=exists and append and not force)
    return path, exists and append and not force


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="xh-vault",
        description="星环 Chat 个人 Obsidian vault 纯文本工具",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    search = commands.add_parser("search", help="搜索 markdown 笔记")
    search.add_argument("query", help="搜索关键词")
    search.add_argument("--limit", type=int, default=5, help="返回结果数量")

    read = commands.add_parser("read", help="读取一篇 markdown 笔记")
    read.add_argument("path", help="vault 相对路径")
    read.add_argument("--heading", help="只输出该标题开始的段落")

    links = commands.add_parser("links", help="解析一篇笔记的出链和反链")
    links.add_argument("path", help="vault 相对路径")

    write = commands.add_parser("write", help="新建、追加或覆盖一篇 markdown 笔记")
    write.add_argument("--file", help="vault 内文件名（可含相对子目录）")
    write.add_argument("--folder", help="可选的 vault 内子目录")
    write.add_argument("--daily", action="store_true", help="追加到 daily/YYYY-MM-DD.md")
    write.add_argument("--append", action="store_true", help="追加到已存在笔记")
    write.add_argument("--force", action="store_true", help="覆盖已存在笔记")
    write.add_argument(
        "--frontmatter",
        action="append",
        default=[],
        metavar="K=V",
        help="frontmatter 字段，可重复",
    )
    write.add_argument("--content", help="笔记文本；- 表示从 stdin 读取")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        vault_root = _resolve_vault_root()
        print(f"vault root: {vault_root}", file=sys.stderr)

        if args.command == "search":
            query = args.query.strip()
            if not query:
                parser.error("query 不能为空")
            if args.limit <= 0:
                parser.error("--limit 必须大于 0")
            matches = _search_text(vault_root, query, limit=args.limit)
            if not matches:
                print("没有搜索结果。")
            else:
                print("\n".join(matches))
            return 0

        if args.command == "read":
            path = _existing_markdown(vault_root, args.path)
            content = _read_text(path)
            if args.heading:
                content = _extract_heading(content, args.heading.strip())
            print(content)
            return 0

        if args.command == "links":
            path = _existing_markdown(vault_root, args.path)
            content = _read_text(path)
            outlinks = _outlinks(content)
            print("出链:")
            if outlinks:
                print("\n".join(f"- {target}" for target in outlinks))
            else:
                print("- （无）")
            candidates = {path.with_suffix("").as_posix(), path.stem}
            backlinks = _search_link_backlinks(vault_root, candidates, exclude=path)
            print("反链:")
            if backlinks:
                print("\n".join(f"- {match}" for match in backlinks))
            else:
                print("- （无）")
            return 0

        if args.command == "write":
            content = args.content
            if content is None:
                parser.error("--content 不能为空")
            if content == "-":
                content = sys.stdin.read()
            if not args.file and not args.daily:
                parser.error("write 需要 --file 或 --daily")
            path, appended = _write_note(
                vault_root,
                file_name=args.file or "",
                folder=args.folder,
                daily=args.daily,
                append=args.append,
                force=args.force,
                frontmatter_values=args.frontmatter,
                content=content,
            )
            action = "已追加" if appended else "已写入"
            print(f"{action}: {_relative_path(vault_root, path)}")
            return 0

        parser.error("未知命令")
    except VaultError as exc:
        print(f"错误：{exc}")
        return 1
    except BrokenPipeError:
        return 0
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
