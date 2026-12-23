"""Plain-text CLI around the existing web research services.

The mini agent calls this command through ``scripts/xh-web``.  stdout is kept
free of logs and JSON decorations so a model can quote the output directly.
"""

from __future__ import annotations

import argparse
import sys
from typing import Any

from .websearch import (
    MAX_RESULTS,
    OpenMeteoService,
    UnavailableSearch,
    WebResearchService,
    WebSearchError,
    build_search_provider,
)


def _weather_text(service: OpenMeteoService | None, city: str) -> str:
    weather_service = service or OpenMeteoService()
    data = weather_service.weather({"city": city})
    return str(data["summary"])


def _search_text(
    provider: Any,
    query: str,
    *,
    limit: int,
) -> str:
    service = WebResearchService(search=provider)
    data = service.search_tool({"query": query, "limit": limit})
    results = data.get("results") or []
    if not results:
        return "没有搜索结果。"
    lines: list[str] = []
    for result in results:
        title = str(result.get("title") or result.get("domain") or "未命名来源")
        url = str(result.get("url") or "")
        snippet = " ".join(str(result.get("snippet") or "").split())
        lines.append(f"{result.get('index')}. {title}\n{url}\n{snippet}")
    return "\n\n".join(lines)


def _fetch_text(service: WebResearchService | None, url: str) -> str:
    research_service = service or WebResearchService()
    page = research_service.fetch_tool({"url": url})
    title = str(page.get("title") or "").strip()
    text = str(page.get("text") or "").strip()
    return f"{title}\n\n{text}" if title else text


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="xh-web", description="星环 Chat 纯文本联网工具")
    commands = parser.add_subparsers(dest="command", required=True)

    weather = commands.add_parser("weather", help="查询城市当前天气和今明预报")
    weather.add_argument("city", help="城市名，例如：上海")

    search = commands.add_parser("search", help="搜索公开网页")
    search.add_argument("query", help="搜索关键词")
    search.add_argument("--limit", type=int, default=5, help=f"结果数量（1-{MAX_RESULTS}）")

    fetch = commands.add_parser("fetch", help="抓取一个 HTTPS 网页正文")
    fetch.add_argument("url", help="要抓取的 https URL")
    return parser


def _quota_error(exc: WebSearchError) -> bool:
    message = str(exc)
    return any(marker in message for marker in ("HTTP 401", "HTTP 402", "HTTP 403", "HTTP 429"))


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "weather":
            city = args.city.strip()
            if not city:
                parser.error("city 不能为空")
            print(_weather_text(None, city))
            return 0
        if args.command == "search":
            query = args.query.strip()
            if not query:
                parser.error("query 不能为空")
            provider = build_search_provider()
            if isinstance(provider, UnavailableSearch):
                print("未配置搜索源")
                return 2
            print(_search_text(provider, query, limit=args.limit))
            return 0
        url = args.url.strip()
        if not url:
            parser.error("url 不能为空")
        print(_fetch_text(None, url))
        return 0
    except WebSearchError as exc:
        print(f"错误：{exc}")
        return 2 if _quota_error(exc) else 1
    except BrokenPipeError:
        return 0
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
