"""Host-side worker that executes chat-triggered selfiter jobs.

Run on the host (not inside the pi container)::

    .venv/bin/python -m webchat.selfiter_worker --loop
    .venv/bin/python -m webchat.selfiter_worker --once

For every queued job it runs ``webchat.selfiter run`` as a subprocess in the
repo root, records the result into the queue (done/ or failed/) and posts the
outcome back into the originating conversation.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .selfiter_queue import claim_next, finish, queue_root

LOG = logging.getLogger("webchat.selfiter_worker")
ROOT = Path(__file__).resolve().parent.parent
POLL_SECONDS = 15.0
TOTAL_TIMEOUT = 3600.0


def load_runtime_env() -> None:
    """Load service env (plist) + PG DSN file when missing in this process."""
    try:
        import plistlib

        plist = Path.home() / "Library" / "LaunchAgents" / "com.xinghuan.chat.plist"
        if plist.exists():
            data = plistlib.loads(plist.read_bytes())
            for key, value in (data.get("EnvironmentVariables") or {}).items():
                os.environ.setdefault(key, str(value))
    except Exception:  # noqa: BLE001 - env loading is best effort
        pass
    try:
        dsn = Path.home() / ".config" / "xinghuan" / "pg-a1.dsn"
        if dsn.exists():
            for line in dsn.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith("export "):
                    line = line[len("export ") :]
                if "=" in line and not line.startswith("#"):
                    key, value = line.split("=", 1)
                    os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
    except Exception:  # noqa: BLE001
        pass


def _repo_clean() -> bool:
    try:
        result = subprocess.run(
            ["git", "-C", str(ROOT), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception:  # noqa: BLE001
        return False
    return result.returncode == 0 and not result.stdout.strip()


def _venv_python() -> str:
    candidate = ROOT / ".venv" / "bin" / "python"
    return str(candidate) if candidate.exists() else sys.executable


def _post_conversation_message(
    settings: Any, job: dict[str, Any], result: dict[str, Any], ok: bool
) -> None:
    conversation_id = str(job.get("conversation_id") or "")
    user_id = str(job.get("created_by") or "")
    if not conversation_id or not user_id:
        return
    try:
        from . import repository as repo
        from .db import connect

        conn = connect(settings.db_path)
        try:
            if repo.get_conversation(conn, conversation_id=conversation_id, user_id=user_id) is None:
                return
            if ok:
                content = (
                    f"✅ 自我迭代任务 `{job.get('id')}` 已完成：**{job.get('title', '')}**\n\n"
                    f"- 门禁：{str(result.get('test_summary') or '')[:300]}\n"
                    f"- 分支：`{result.get('branch', '')}`（commit {str(result.get('commit') or '')[:12]}）\n"
                    "- 已保留分支等待审查合并（未自动合并 main）。"
                )
            else:
                content = (
                    f"❌ 自我迭代任务 `{job.get('id')}` 未通过：**{job.get('title', '')}**\n\n"
                    f"- 阶段：{result.get('phase', '')}\n"
                    f"- 错误：{str(result.get('error') or '')[:500]}"
                )
            repo.add_message(
                conn,
                conversation_id=conversation_id,
                user_id=user_id,
                role="assistant",
                content=content,
                meta={
                    "answer_mode": "selfiter_result",
                    "engine": "selfiter",
                    "selfiter_job": result,
                },
            )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - result message is best effort
        LOG.warning("selfiter result message failed: %s", exc)


def _result_path(settings: Any, job_id: str) -> Path:
    data_dir = Path(getattr(settings, "data_dir", ROOT / "webchat" / "data")).expanduser()
    return data_dir / "selfiter" / f"{job_id}.result.json"


def run_job(settings: Any, job: dict[str, Any]) -> dict[str, Any] | None:
    job_id = str(job.get("id") or "").strip()
    if not job_id:
        return None
    root = queue_root(settings)
    spec_path = str(job.get("spec_path") or "")
    if not spec_path or not Path(spec_path).exists():
        return finish(root, job_id, ok=False, phase="invalid", error="缺少任务说明书文件")
    if not _repo_clean():
        return finish(
            root,
            job_id,
            ok=False,
            phase="blocked",
            error="主仓库有未提交改动，worker 拒绝运行（先 commit/stash）",
        )
    backend = str(job.get("backend") or "") or "mini"
    cmd = [
        _venv_python(),
        "-m",
        "webchat.selfiter",
        "run",
        "--task-id",
        job_id,
        "--title",
        str(job.get("title") or job_id),
        "--backend",
        backend,
        "--instructions-file",
        spec_path,
        "--total-timeout",
        str(int(TOTAL_TIMEOUT)),
    ]
    started = time.time()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=TOTAL_TIMEOUT + 600,
        )
    except subprocess.TimeoutExpired:
        return finish(root, job_id, ok=False, phase="timeout", error="selfiter 子进程超时")
    except Exception as exc:  # noqa: BLE001
        return finish(root, job_id, ok=False, phase="worker_error", error=f"{type(exc).__name__}: {exc}")
    result: dict[str, Any] = {}
    result_file = _result_path(settings, job_id)
    try:
        result = json.loads(result_file.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        result = {
            "ok": False,
            "phase": "error",
            "error": (proc.stderr or proc.stdout or "")[-800:],
        }
    payload = {
        "ok": bool(result.get("ok")),
        "phase": str(result.get("phase") or ""),
        "branch": str(result.get("branch") or ""),
        "commit": str(result.get("commit") or ""),
        "test_summary": str(result.get("test_summary") or ""),
        "error": str(result.get("error") or ""),
        "duration_seconds": int(time.time() - started),
    }
    done = finish(root, job_id, **payload)
    _post_conversation_message(settings, job, payload, payload["ok"])
    return done


def process_one(settings: Any) -> bool:
    job = claim_next(queue_root(settings))
    if job is None:
        return False
    LOG.info("selfiter job claimed: %s (%s)", job.get("id"), job.get("title"))
    try:
        run_job(settings, job)
    except Exception as exc:  # noqa: BLE001 - worker must survive a bad job
        LOG.exception("selfiter job crashed")
        finish(
            queue_root(settings),
            str(job.get("id") or ""),
            ok=False,
            phase="worker_error",
            error=f"{type(exc).__name__}: {exc}",
        )
    return True


def main(argv: list[str] | None = None) -> int:
    load_runtime_env()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="星环自我迭代队列 worker（宿主机）")
    parser.add_argument("--once", action="store_true", help="处理一个 job 后退出")
    parser.add_argument("--loop", action="store_true", help="常驻轮询")
    parser.add_argument("--poll", type=float, default=POLL_SECONDS)
    args = parser.parse_args(argv)
    from .config import Settings

    settings = Settings.from_env()
    if args.loop:
        LOG.info("selfiter worker loop started (root=%s)", queue_root(settings))
        while True:
            try:
                worked = process_one(settings)
            except Exception:  # noqa: BLE001
                LOG.exception("worker loop error")
                worked = False
            if not worked:
                time.sleep(max(1.0, float(args.poll)))
        return 0
    process_one(settings)
    return 0


if __name__ == "__main__":
    sys.exit(main())
