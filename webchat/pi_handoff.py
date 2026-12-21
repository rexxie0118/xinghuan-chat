"""Build a compact mini-agent handoff brief for a pi continuation.

The brief is derived from the already-persisted mini trajectory so restart or
upgrade can continue without re-running the original mini loop. Content is
bounded and common token-like strings are redacted before it enters a file.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


HANDOFF_FILENAME = "HANDOFF.md"
BASH_BLOCK_RE = re.compile(r"```(?:bash|sh|shell)\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)
RETURN_CODE_RE = re.compile(r"<returncode>(-?\d+)</returncode>")
ABSOLUTE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])/(?:[A-Za-z0-9._~-]+/)+[A-Za-z0-9._~-]+")
OUTPUT_PATH_RE = re.compile(r"(?:^|[;&|]\s*|\s)(?:>{1,2}|tee\s+)\s*([^\s;&|]+)", re.IGNORECASE)


def redact_handoff_text(value: str) -> str:
    value = str(value or "")
    replacements = [
        (r"(sk|pk)-[A-Za-z0-9_-]{8,}", r"\1-***"),
        (r"(?i)(DEEPSEEK_API_KEY|API_KEY|TOKEN|PASSWORD)\s*[=:]\s*[^\s&;]+", r"\1=***"),
        (r"(?i)(Authorization\s*:\s*Bearer\s+)[^\s&;]+", r"\1***"),
    ]
    for pattern, replacement in replacements:
        value = re.sub(pattern, replacement, value)
    return value


def _clean(value: str, limit: int = 500) -> str:
    text = " ".join(redact_handoff_text(value).split())
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _paths_from_command(command: str) -> list[str]:
    paths = list(dict.fromkeys(ABSOLUTE_PATH_RE.findall(command)))
    paths.extend(OUTPUT_PATH_RE.findall(command))
    return list(dict.fromkeys(path.rstrip("\"')].,") for path in paths if path.strip()))


def _trajectory_messages(result: Any) -> list[dict[str, Any]]:
    path_value = getattr(result, "trajectory_path", "")
    if not path_value:
        return list(getattr(result, "messages", []) or [])
    try:
        payload = json.loads(Path(path_value).read_text(encoding="utf-8"))
        messages = payload.get("messages")
        if isinstance(messages, list):
            return messages
    except (OSError, ValueError):
        pass
    return list(getattr(result, "messages", []) or [])


def build_handoff_brief(
    *,
    question: str,
    result: Any,
    escalation_reason: str,
    remaining_tokens: int = 0,
    max_brief_chars: int = 8000,
) -> str:
    """Render trajectory-derived HANDOFF.md content for the next engine."""
    messages = _trajectory_messages(result)
    task = question
    commands: list[dict[str, str]] = []
    current = ""
    last_observation = ""
    for index, message in enumerate(messages):
        role = message.get("role")
        content = str(message.get("content") or "")
        extra = message.get("extra") if isinstance(message.get("extra"), dict) else {}
        if role == "user" and extra.get("task"):
            task = " ".join(content.split())
            if task.startswith("任务："):
                task = task[len("任务："):]
        elif role == "assistant":
            command_match = BASH_BLOCK_RE.search(content)
            if command_match:
                next_message = messages[index + 1] if index + 1 < len(messages) else {}
                next_content = str((next_message or {}).get("content") or "")
                code = RETURN_CODE_RE.search(next_content)
                returncode = int(code.group(1)) if code else None
                commands.append({
                    "command": _clean(command_match.group(1).strip(), 400),
                    "returncode": str(returncode) if returncode is not None else "not-run",
                    "observation": _clean(next_content, 500),
                    "paths": ", ".join(_paths_from_command(command_match.group(1))[:8]),
                })
            elif content and not current:
                current = _clean(content, 400)
        elif role == "user" and not extra.get("task"):
            last_observation = _clean(content, 600)

    failed = [command for command in commands if command["returncode"] not in {"0", "not-run"}]
    succeeded = [command for command in commands if command["returncode"] == "0"]
    blocker = _clean(escalation_reason or current or last_observation or "轨迹结束但任务未完成", 500)
    lines = [
        "# Mini → Pi Handoff",
        "",
        "## 原任务",
        _clean(task, 1000),
        "",
        "## 升级原因",
        _clean(escalation_reason or "mini loop reached an escalation gate", 500),
        "",
        "## 已执行 / 产出",
    ]
    if succeeded:
        lines.append("成功命令：")
        for command in succeeded[-8:]:
            line = f"- `{command['command']}` · exit={command['returncode']}"
            if command["paths"]:
                line += f" · paths={command['paths']}"
            lines.append(line)
    else:
        lines.append("- mini 阶段没有成功完成的 bash 命令。")
    if failed:
        lines.extend(["", "失败 / 防重蹈："])
        for command in failed[-8:]:
            lines.append(f"- `{command['command']}` · exit={command['returncode']}")
            if command["observation"]:
                lines.append(f"  - {command['observation']}")
    lines.extend([
        "",
        "## 当前卡点",
        blocker,
        "",
        "## 剩余预算",
        f"本次 pi escalation 可用约 {max(0, int(remaining_tokens))} tokens；这是新增预算，不含 mini 已耗部分。",
        "",
        "## 来源",
        f"trajectory_path={getattr(result, 'trajectory_path', '')}",
        f"mini_exit={getattr(result, 'exit_status', '')}",
        f"mini_api_calls={getattr(result, 'api_calls', 0)}",
        f"mini_total_tokens={getattr(result, 'total_tokens', 0)}",
    ])
    brief = "\n".join(lines)
    if len(brief) > max_brief_chars:
        brief = brief[: max_brief_chars - 20] + "\n…[交接包已截断]"
    return redact_handoff_text(brief)


def safe_heredoc(content: str, delimiter: str = "PI_HANDOFF_EOF") -> bool:
    """Reject content that could terminate a heredoc or inject shell control."""
    if not content or delimiter not in content:
        return True
    return False
