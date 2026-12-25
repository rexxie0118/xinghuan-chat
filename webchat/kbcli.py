"""Plain-text CLI around the existing knowledge-base retrieval services.

``scripts/xh-kb`` is intentionally thin.  stdout stays free of logs and JSON so
an agent can quote the output directly; configuration and runtime errors are
reported on stderr with non-zero exit codes.
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any

from .config import ROOT, Settings
from .knowledge import KnowledgeRegistry, MultiKnowledgeService


SNIPPET_CHARS = 120


class CliError(RuntimeError):
    """An expected error whose message is safe to show to the caller."""


def _settings() -> Settings:
    os.environ.setdefault("WEBCHAT_KB_CONFIG", str(ROOT / "kb.config.local.json"))
    try:
        settings = Settings.from_env()
    except (OSError, ValueError) as exc:
        raise CliError(f"知识库配置不可用：{exc}") from exc
    if not (os.getenv("WEBCHAT_KB_DB_URL") or "").strip():
        raise CliError(
            "未配置 WEBCHAT_KB_DB_URL；请设置知识库 PostgreSQL 连接后重试"
        )
    if not settings.kb_config_path.exists():
        raise CliError(
            f"知识库配置文件不存在：{settings.kb_config_path}"
        )
    return settings


def _registry(settings: Settings) -> KnowledgeRegistry:
    try:
        return KnowledgeRegistry(settings)
    except (OSError, ValueError, KeyError) as exc:
        raise CliError(f"知识库注册失败：{exc}") from exc


def _selected_services(
    registry: KnowledgeRegistry, kb_id: str | None, select_all: bool
) -> list[Any]:
    if select_all:
        return registry.all()
    if not kb_id:
        raise CliError("必须选择 --kb <id> 或 --all")
    service = registry.get(kb_id)
    if service is None:
        known = ", ".join(info.id for info in registry.infos)
        raise CliError(f"未知知识库：{kb_id}（可用：{known}）")
    return [service]


def _clean_text(value: Any) -> str:
    return " ".join(str(value or "").split())


def _search_text(settings: Settings, query: str, kb_id: str | None, select_all: bool, k: int) -> str:
    registry = _registry(settings)
    services = _selected_services(registry, kb_id, select_all)
    if select_all:
        result = MultiKnowledgeService(settings, services).retrieve(query, k=k)
    else:
        result = services[0].retrieve(query, k=k)
    hits = result.get("hits") or []
    if not hits:
        return "没有检索结果。"
    lines: list[str] = []
    for index, hit in enumerate(hits, 1):
        hit_kb_id = str(hit.get("kb_id") or services[0].info.id)
        title = _clean_text(hit.get("doc_title") or "未命名文档")
        heading = _clean_text(hit.get("heading_path"))
        snippet = _clean_text(hit.get("text"))[:SNIPPET_CHARS]
        lines.append(
            f"{index}. [kb:{hit_kb_id}] {hit_kb_id} | {title} | {heading} | {snippet}"
        )
    return "\n".join(lines)


def _document_body(service: Any, doc_id: str) -> str:
    """Read a document already exposed by the KB's own service catalog.

    The connection is created by the existing ``KnowledgeService`` wrapper, so
    PostgreSQL continues to receive the same ``app.kb_id`` RLS binding used by
    retrieval.  This is document lookup, not a replacement retrieval path.
    """
    conn = service._connection()
    try:
        row = conn.execute(
            "SELECT content FROM documents WHERE id = ?",
            (doc_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise CliError("文档在读取正文时已不可见")
    return str(row["content"] if "content" in row.keys() else "")


def _doc_text(settings: Settings, title: str) -> str:
    registry = _registry(settings)
    wanted = title.strip().casefold()
    for service in registry.all():
        for document in service.documents():
            if str(document.get("title") or "").strip().casefold() == wanted:
                body = _document_body(service, str(document.get("id") or "")).strip()
                if not body:
                    return "文档正文为空。"
                return f"[kb:{service.info.id}] {document.get('title')}\n\n{body}"
    return "没有找到该标题的文档。"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="xh-kb", description="星环 Chat 知识库纯文本检索工具"
    )
    commands = parser.add_subparsers(dest="command", required=True)

    search = commands.add_parser("search", help="检索单库或全部可见知识库")
    target = search.add_mutually_exclusive_group(required=True)
    target.add_argument("--kb", help="知识库 ID")
    target.add_argument("--all", action="store_true", help="检索全部已配置知识库")
    search.add_argument("query", help="检索词")
    search.add_argument("--k", type=int, default=6, help="返回条数（默认 6）")

    doc = commands.add_parser("doc", help="按标题读取整篇文档正文")
    doc.add_argument("title", help="文档标题")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "search":
            query = args.query.strip()
            if not query:
                parser.error("query 不能为空")
            if args.k < 1 or args.k > 12:
                parser.error("--k 必须在 1-12 之间")
            print(_search_text(_settings(), query, args.kb, args.all, args.k))
            return 0

        title = args.title.strip()
        if not title:
            parser.error("文档标题不能为空")
        print(_doc_text(_settings(), title))
        return 0
    except CliError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except BrokenPipeError:
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # noqa: BLE001 - CLI boundary reports plain errors
        print(f"错误：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
