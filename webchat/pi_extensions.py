"""pi agent extensions (plugins): path resolution, container sync, event log ingestion.

pi loads extensions explicitly via ``-e <path>`` even under ``--no-extensions``
(see pi docs/extensions.md). We only ever load audited files from this repo's
``webchat/pi_extensions/`` directory — never auto-discover from user-writable
session directories.

Extension sources:
  * permission_gate.ts — blocks dangerous bash + protected-path writes
  * audit_bridge.ts — appends tool_call / tool_result / agent_end JSONL events
  * xinghuan_tools.ts — registers xh-vault / xh-kb / xh-time custom tools
    (local runtime only: the repo is not mounted inside the pi container)
"""

from __future__ import annotations

import base64
import json
import logging
from pathlib import Path
from typing import Any

LOG = logging.getLogger("webchat.pi_extensions")

PACKAGE_ROOT = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_ROOT.parent
SOURCE_DIR = PACKAGE_ROOT / "pi_extensions"

LOCAL_FILES = ("permission_gate.ts", "audit_bridge.ts", "xinghuan_tools.ts")
CONTAINER_FILES = ("permission_gate.ts", "audit_bridge.ts")
TOOL_BRIDGE_TOOLS = (
    "xh_vault_search",
    "xh_vault_read",
    "xh_kb_search",
    "xh_kb_doc",
    "xh_time",
)

CONTAINER_EXTENSION_DIR = "/workspace/pi-agent/extensions"
EVENT_LOG_FILENAME = "pi_events.jsonl"


def container_event_log(workspace_path: str) -> str:
    """Per-conversation event log path inside the pi container workspace."""
    return f"{workspace_path.rstrip('/')}/{EVENT_LOG_FILENAME}"


def extensions_enabled(settings: Any) -> bool:
    if settings is None:
        return True
    value = getattr(settings, "pi_agent_extensions", True)
    if isinstance(value, str):
        return value.strip().lower() not in {"0", "false", "off", "no", "none", ""}
    return bool(value)


def source_path(name: str) -> Path:
    return SOURCE_DIR / name


def local_extension_paths(settings: Any = None) -> list[str]:
    if not extensions_enabled(settings):
        return []
    return [
        str(source_path(name))
        for name in LOCAL_FILES
        if source_path(name).exists()
    ]


def container_extension_paths() -> list[str]:
    return [
        f"{CONTAINER_EXTENSION_DIR}/{name}"
        for name in CONTAINER_FILES
        if source_path(name).exists()
    ]


def sync_container_extensions(
    runtime: Any, key: str, *, user: str = "10001:10001"
) -> list[str]:
    """Write the container-safe extension files into the pi workspace.

    Idempotent (always overwrites with the repo copy). Returns the in-container
    paths to pass as ``-e``; returns ``[]`` on any failure (extensions are
    optional and must never block starting pi).
    """
    written: list[str] = []
    try:
        for name in CONTAINER_FILES:
            source = source_path(name)
            if not source.exists():
                continue
            encoded = base64.b64encode(source.read_bytes()).decode("ascii")
            target = f"{CONTAINER_EXTENSION_DIR}/{name}"
            command = (
                f"mkdir -p '{CONTAINER_EXTENSION_DIR}' && "
                f"printf %s '{encoded}' | base64 -d > '{target}'"
            )
            runtime.exec(key, ["sh", "-c", command], timeout=20, user=user)
            written.append(target)
    except Exception as exc:  # noqa: BLE001 - extensions are optional
        LOG.warning("pi extension sync failed: %s", exc)
        return []
    return written


def parse_event_lines(text: str, start_line: int = 0) -> tuple[list[dict[str, Any]], int]:
    """Parse JSONL extension events starting at ``start_line``.

    Returns ``(events, next_line)`` where ``next_line`` counts every line
    (including malformed ones) so callers can incrementally advance an offset.
    """
    lines = (text or "").splitlines()
    events: list[dict[str, Any]] = []
    for raw in lines[max(0, int(start_line)) :]:
        raw = raw.strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if isinstance(data, dict):
            events.append(data)
    return events, len(lines)


def record_events(
    audit: Any,
    events: list[dict[str, Any]],
    *,
    user_id: str = "",
    conversation_id: str = "",
) -> int:
    """Write parsed extension events into audit_events. Best effort."""
    if audit is None:
        return 0
    count = 0
    for event in events:
        try:
            kind = str(event.get("type") or "")
            tool = str(event.get("tool") or "")
            if kind == "tool_call":
                metadata = {
                    "event": "tool_call",
                    "tool": tool,
                    "input_summary": str(event.get("input_summary") or "")[:200],
                }
                status = "ok"
            elif kind == "tool_blocked":
                metadata = {
                    "event": "tool_blocked",
                    "tool": tool,
                    "reason": str(event.get("reason") or "")[:200],
                    "input_summary": str(event.get("input_summary") or "")[:200],
                }
                status = "blocked"
            elif kind == "tool_result":
                metadata = {
                    "event": "tool_result",
                    "tool": tool,
                    "is_error": bool(event.get("is_error")),
                    "output_summary": str(event.get("output_summary") or "")[:200],
                }
                status = "error" if event.get("is_error") else "ok"
            elif kind == "agent_end":
                metadata = {
                    "event": "agent_end",
                    "messages": int(event.get("messages") or 0),
                }
                status = "ok"
                tool = "agent_end"
            else:
                continue
            audit.record(
                event_type="pi_tool",
                component="pi_extension",
                action=tool or kind,
                status=status,
                metadata=metadata,
                user_id=user_id,
                conversation_id=conversation_id,
            )
            count += 1
        except Exception as exc:  # noqa: BLE001 - audit must never break the run
            LOG.warning("pi extension audit failed: %s", exc)
    return count
