"""Plain-text CLI for safe GitHub markdown fetching and directory listing."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from .github_importer import GitHubImportError, parse_github_url


RAW_HOST = "raw.githubusercontent.com"
FETCH_DOMAINS = {"github.com", RAW_HOST}
API_HOST = "api.github.com"
MAX_BYTES = 200 * 1024
USER_AGENT = "xinghuan-chat-xh-gh/0.1"


class CliError(RuntimeError):
    pass


@dataclass(frozen=True)
class FetchedDocument:
    text: str
    truncated: bool
    byte_count: int
    url: str


class _SafeRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp,
        code: int,
        msg: str,
        headers,
        newurl: str,
    ):
        parsed = urllib.parse.urlparse(newurl)
        if parsed.scheme != "https" or (parsed.hostname or "").lower() not in FETCH_DOMAINS:
            raise CliError(f"重定向目标不在允许域内：{parsed.hostname or '未知'}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _validate_https(url: str, *, allowed_hosts: set[str]) -> urllib.parse.ParseResult:
    parsed = urllib.parse.urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https":
        raise CliError("仅支持 https 地址")
    if host not in allowed_hosts:
        raise CliError("仅支持 github.com / raw.githubusercontent.com 地址")
    return parsed


def _raw_url(url: str) -> str:
    _validate_https(url, allowed_hosts=FETCH_DOMAINS)
    try:
        ref = parse_github_url(url)
    except GitHubImportError as exc:
        raise CliError(str(exc)) from exc
    file_path = ref.manifest
    if not file_path:
        if ref.path.lower().endswith((".md", ".markdown")):
            file_path = ref.path
        elif not ref.path:
            file_path = "README.md"
        else:
            raise CliError("fetch 需要指向 markdown 文件（blob/raw URL 或目录路径加 .md）")
    elif ref.path:
        file_path = f"{ref.path}/{file_path}"
    if not file_path.lower().endswith((".md", ".markdown")):
        raise CliError("fetch 仅支持 markdown 文件（.md / .markdown）")
    if not ref.ref:
        raise CliError("GitHub 地址缺少分支或 tag；请使用 /tree/<ref>/ 或 raw URL")
    return "https://" + RAW_HOST + urllib.parse.quote(
        urllib.parse.unquote(f"/{ref.owner}/{ref.repo}/{ref.ref}/{file_path}"), safe="/"
    )


def _http_get(url: str, *, headers: dict[str, str] | None = None) -> tuple[int, bytes, str]:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            **(headers or {}),
        },
    )
    opener = urllib.request.build_opener(_SafeRedirects)
    try:
        with opener.open(request, timeout=20) as response:
            return int(response.status), response.read(MAX_BYTES + 1), response.geturl()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(500).decode("utf-8", errors="replace").strip()
        except Exception:  # noqa: BLE001 - network errors should remain simple
            pass
        message = f"HTTP {exc.code} {exc.reason}"
        if detail:
            message += f"：{detail}"
        raise CliError(message) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise CliError(f"网络请求失败：{exc}") from exc


def fetch_markdown(url: str) -> FetchedDocument:
    raw_url = _raw_url(url)
    _, payload, final_url = _http_get(
        raw_url,
        headers={"Accept": "text/plain; charset=utf-8"},
    )
    truncated = len(payload) > MAX_BYTES
    if truncated:
        payload = payload[:MAX_BYTES]
    text = payload.decode("utf-8", errors="replace")
    return FetchedDocument(
        text=text,
        truncated=truncated,
        byte_count=len(payload),
        url=final_url,
    )


def _github_headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = (os.getenv("GITHUB_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _contents_url(url: str) -> tuple[str, str]:
    _validate_https(url, allowed_hosts=FETCH_DOMAINS)
    try:
        ref = parse_github_url(url)
    except GitHubImportError as exc:
        raise CliError(str(exc)) from exc
    query = {"ref": ref.ref} if ref.ref else {}
    suffix = (
        urllib.parse.quote(urllib.parse.unquote(f"/{ref.path}"), safe="/")
        if ref.path
        else ""
    )
    target = (
        f"https://{API_HOST}/repos/{ref.owner}/{ref.repo}/contents{suffix}"
    )
    if query:
        target += "?" + urllib.parse.urlencode(query)
    return target, ref.path


def list_tree(url: str) -> str:
    api_url, path = _contents_url(url)
    _, payload, _ = _http_get(api_url, headers=_github_headers())
    try:
        data = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CliError("GitHub API 返回的不是 JSON") from exc
    if isinstance(data, dict):
        if data.get("type") == "file":
            entries = [data]
        elif data.get("message"):
            raise CliError(str(data.get("message")))
        else:
            entries = []
    elif isinstance(data, list):
        entries = data
    else:
        entries = []
    if not entries:
        return f"路径为空或没有条目：{path or '/'}"
    lines: list[str] = []
    for entry in entries:
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        kind = str(entry.get("type") or "file")
        marker = "/" if kind == "dir" else ""
        lines.append(name + marker)
    return "\n".join(lines) if lines else "路径为空或没有条目。"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="xh-gh", description="星环 Chat GitHub 只读工具"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    fetch = commands.add_parser("fetch", help="读取一个 GitHub markdown 文件")
    fetch.add_argument("url", help="github.com 或 raw.githubusercontent.com URL")
    tree = commands.add_parser("tree", help="列出 GitHub API 目录条目")
    tree.add_argument("url", help="github.com 仓库、目录或文件 URL")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        url = args.url.strip()
        if not url:
            parser.error("url 不能为空")
        if args.command == "fetch":
            document = fetch_markdown(url)
            print(document.text, end="" if document.text.endswith("\n") else "\n")
            if document.truncated:
                print(f"\n[已截断：输出上限 {MAX_BYTES} bytes，原始内容超过上限]")
            return 0
        print(list_tree(url))
        return 0
    except CliError as exc:
        if "HTTP 403" in str(exc) or "HTTP 429" in str(exc):
            print(
                f"错误：{exc}\n提示：GitHub 匿名请求可能已限速；配置 GITHUB_TOKEN 后重试。",
                file=sys.stderr,
            )
        else:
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
