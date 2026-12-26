"""File-backed queue for chat-triggered selfiter (L2) jobs.

Flow::

    chat message "/selfiter <spec>"  (or POST /api/selfiter/jobs)
        -> queued/<job_id>.json + specs/<job_id>.md
    host worker (webchat.selfiter_worker --loop)
        -> claim queued job (rename to running/)
        -> subprocess: python -m webchat.selfiter run --task-id <job_id> ...
        -> finish (running/ -> done/) + post result message to the conversation

The queue lives under ``<data_dir>/selfiter_queue`` so the service process and
the host-side worker process share the same directory without an extra table.
"""

from __future__ import annotations

import json
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Chat command prefixes that trigger a selfiter job.
# Requires the prefix at the very start so normal questions ("怎么自我迭代") don't match.
SELFITER_CMD_RE = re.compile(
    r"^\s*(?:/selfiter\b|自我迭代\s*[:：]|(?:你)?自己迭代一下\s*[:：]?)\s*(.*)$",
    re.DOTALL | re.IGNORECASE,
)


def parse_selfiter_command(text: str) -> str | None:
    """Return the instructions after a selfiter command prefix, or None."""
    match = SELFITER_CMD_RE.match(str(text or ""))
    if not match:
        return None
    return match.group(1).strip()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def queue_root(settings: Any | None = None) -> Path:
    data_dir = getattr(settings, "data_dir", None) if settings is not None else None
    if data_dir:
        return Path(data_dir).expanduser() / "selfiter_queue"
    db_path = getattr(settings, "db_path", None) if settings is not None else None
    if db_path:
        return Path(db_path).expanduser().parent / "selfiter_queue"
    return Path(__file__).resolve().parent.parent / "webchat" / "data" / "selfiter_queue"


def _dirs(root: Path) -> dict[str, Path]:
    out = {name: Path(root) / name for name in ("queued", "running", "done", "specs")}
    for path in out.values():
        path.mkdir(parents=True, exist_ok=True)
    return out


def _write_json(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _safe_id(job_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "", str(job_id or ""))


def _title_from(instructions: str, title: str = "") -> str:
    if str(title or "").strip():
        return " ".join(str(title).split())[:80]
    lines = [line.strip() for line in str(instructions or "").splitlines() if line.strip()]
    first = lines[0] if lines else "自迭代任务"
    first = re.sub(r"^(任务|Task)\s*[:：]\s*", "", first, flags=re.IGNORECASE)
    return " ".join(first.split())[:80] or "自迭代任务"


def enqueue(
    root: Path,
    *,
    title: str = "",
    instructions: str,
    created_by: str = "",
    conversation_id: str = "",
    backend: str = "",
) -> dict[str, Any]:
    dirs = _dirs(Path(root))
    job_id = "job_" + secrets.token_hex(4)
    spec_path = dirs["specs"] / f"{job_id}.md"
    spec_path.write_text(str(instructions or ""), encoding="utf-8")
    job: dict[str, Any] = {
        "id": job_id,
        "status": "queued",
        "title": _title_from(instructions, title),
        "instructions": str(instructions or ""),
        "spec_path": str(spec_path),
        "backend": str(backend or ""),
        "created_by": str(created_by or ""),
        "conversation_id": str(conversation_id or ""),
        "created_at": _now(),
        "started_at": "",
        "finished_at": "",
    }
    _write_json(dirs["queued"] / f"{job_id}.json", job)
    return job


def list_jobs(root: Path, limit: int = 30) -> list[dict[str, Any]]:
    dirs = _dirs(Path(root))
    jobs: list[dict[str, Any]] = []
    for name in ("queued", "running", "done"):
        for path in dirs[name].glob("*.json"):
            data = _read_json(path)
            if data is None:
                continue
            data.setdefault("status", name)
            jobs.append(data)
    jobs.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
    return jobs[: max(1, int(limit))]


def get_job(root: Path, job_id: str) -> dict[str, Any] | None:
    safe = _safe_id(job_id)
    if not safe:
        return None
    dirs = _dirs(Path(root))
    for name in ("queued", "running", "done"):
        data = _read_json(dirs[name] / f"{safe}.json")
        if data is not None:
            data.setdefault("status", name)
            return data
    return None


def claim_next(root: Path) -> dict[str, Any] | None:
    """Atomically claim the oldest queued job (rename queued -> running)."""
    dirs = _dirs(Path(root))
    for path in sorted(dirs["queued"].glob("*.json")):
        job = _read_json(path)
        if job is None:
            try:
                path.unlink()
            except OSError:
                pass
            continue
        job["status"] = "running"
        job["started_at"] = _now()
        target = dirs["running"] / path.name
        try:
            os.replace(path, target)
        except OSError:
            continue
        _write_json(target, job)
        return job
    return None


def finish(root: Path, job_id: str, **result: Any) -> dict[str, Any] | None:
    """Move a running job to done/ and merge in the selfiter result fields."""
    safe = _safe_id(job_id)
    if not safe:
        return None
    dirs = _dirs(Path(root))
    running = dirs["running"] / f"{safe}.json"
    job = _read_json(running) or get_job(Path(root), safe) or {"id": safe}
    ok = bool(result.pop("ok", job.get("ok", False)))
    job.update(result)
    job["ok"] = ok
    job["status"] = "done" if ok else "failed"
    job["finished_at"] = _now()
    _write_json(dirs["done"] / f"{safe}.json", job)
    try:
        running.unlink()
    except OSError:
        pass
    return job
