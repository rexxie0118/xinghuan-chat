"""Fake-process coverage for the selfiter pi implementation backend."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from webchat.db import init_db
from webchat.observability import AuditLog
from webchat.pi_agent import (
    PiProcessError,
    PiRunResult,
    PiRpcClient,
    PiUsage,
)
from webchat.pi_usage import PiUsageStore
from webchat.selfiter import (
    PiImplementerBackend,
    SelfiterCostGuardError,
    TaskSpec,
    TrackResult,
    run_track,
)


class FakePiClient:
    def __init__(self, config, *, worktree=None, result=None, failures=None):
        self.config = config
        self.worktree = worktree
        self.result = result
        self.failures = failures or []
        self.prompts: list[str] = []
        self.started = False
        self.closed = False

    def start(self) -> dict[str, str]:
        self.started = True
        return {
            "sessionId": "selfiter-fake-1",
            "sessionFile": str(Path(self.config.session_dir) / "session.jsonl"),
        }

    def prompt(self, message: str, *, timeout=None, on_event=None):
        self.prompts.append(message)
        if self.failures:
            failure = self.failures.pop(0)
            if isinstance(failure, BaseException):
                raise failure
        if on_event is not None:
            on_event({
                "type": "tool_execution_start",
                "toolName": "bash",
                "toolCallId": "call-1",
                "args": {"command": "export DEEPSEEK_API_KEY=supersecret && echo hi"},
            })
        if self.worktree is not None:
            (self.worktree / "pi_changed.txt").write_text("changed\n", encoding="utf-8")
        assert self.result is not None
        return self.result

    def close(self, *, force: bool = False) -> int:
        self.closed = True
        return 0


class PiBackendTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="selfiter-pi-"))
        self.db = self.tmp / "app.sqlite3"
        init_db(self.db)
        self.usage = PiUsageStore(self.db)
        self.audit = AuditLog(self.db)
        self.settings = SimpleNamespace(
            data_dir=self.tmp / "data",
            pi_command="/fake/pi",
            pi_provider="deepseek",
            pi_model="deepseek-chat",
            pi_agent_tools="read,edit,write,bash",
            pi_start_timeout=2.0,
            pi_agent_quota_window_seconds=86400,
            pi_agent_max_total_tokens_per_window=1000,
            pi_agent_max_cost_per_window_cny=0.0,
            pi_agent_output_reserve_tokens=100,
            pi_agent_restart_attempts=3,
            pi_agent_restart_backoff_seconds=0.0,
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def backend(
        self,
        *,
        clients=None,
        fallback=None,
        result=None,
        failures=None,
        client_kwargs=None,
        **backend_kwargs,
    ):
        observed = clients if clients is not None else []
        fake_kwargs = {"result": result, "failures": failures}
        fake_kwargs.update(client_kwargs or {})

        def factory(config):
            client = FakePiClient(config, worktree=self.worktree, **fake_kwargs)
            observed.append(client)
            return client

        return PiImplementerBackend(
            self.settings,
            usage_store=self.usage,
            audit=self.audit,
            client_factory=factory,
            fallback_implementer=fallback,
            sleep=lambda _seconds: None,
            user_id="rex",
            max_total_tokens=1000,
            **backend_kwargs,
        ), observed

    def result(self) -> PiRunResult:
        return PiRunResult(
            text="done",
            usage=PiUsage(
                input_tokens=10,
                output_tokens=4,
                cache_read_tokens=3,
                cache_write_tokens=4,
                total_tokens=14,
                cost_total=0.02,
                provider="deepseek",
                model="deepseek-chat",
            ),
            session_id="selfiter-fake-1",
            session_file=str(self.settings.data_dir / "runs" / "selfiter" / "fake-1" / "session.jsonl"),
        )

    def test_dedicated_local_rpc_config_session_budget_usage_and_audit(self):
        self.worktree = self.tmp / "worktree"
        self.worktree.mkdir()
        backend, clients = self.backend(result=self.result(), output_reserve_tokens=100)
        task = TaskSpec(task_id="fake-1", title="实现", instructions="只写目标测试")
        backend.implement(self.worktree, task)
        client = clients[0]
        config = client.config
        self.assertEqual(config.cwd, str(self.worktree.resolve()))
        self.assertEqual(
            config.session_dir,
            str(self.settings.data_dir / "runs" / "selfiter" / "fake-1"),
        )
        self.assertEqual(config.session_id, "selfiter-fake-1")
        from dataclasses import replace

        argv = PiRpcClient.build_argv(replace(config, command=sys.executable))
        joined = " ".join(argv)
        for flag in ("--no-approve", "--no-extensions", "--no-mcp", "--no-context-files"):
            self.assertIn(flag, joined)
        self.assertIn("--tools read,edit,write,bash", joined)
        self.assertEqual(client.prompts, [backend._build_prompt(self.worktree, task)])
        self.assertIn("禁止任何 git 写操作", client.prompts[0])
        self.assertIn("禁止跑全量测试套件", client.prompts[0])

        rows = self.usage.recent(user_id="rex")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["conversation_id"], "fake-1")
        self.assertEqual(rows[0]["session_id"], "selfiter-fake-1")
        self.assertEqual(rows[0]["total_tokens"], 14)
        self.assertEqual(rows[0]["cost_total"], 0.02)

        trajectory_path = Path(config.session_dir) / "trajectory.jsonl"
        records = [json.loads(line) for line in trajectory_path.read_text().splitlines()]
        self.assertEqual(records[-1]["type"], "selfiter_pi_run")
        self.assertIn("session.jsonl", records[-1]["session_file"])
        command = records[-1]["events"][0]["args"]["command"]
        self.assertIn("DEEPSEEK_API_KEY=***", command)
        self.assertNotIn("supersecret", trajectory_path.read_text())
        audit_rows = self.audit.query(user_id="rex", event_type="pi_bash_command")
        self.assertEqual(len(audit_rows), 1)
        self.assertEqual(audit_rows[0]["metadata"]["command"], "export DEEPSEEK_API_KEY=*** && echo hi")
        self.assertEqual(audit_rows[0]["conversation_id"], "fake-1")

    def test_process_crash_restarts_with_same_task_config(self):
        self.worktree = self.tmp / "worktree"
        self.worktree.mkdir()
        backend, clients = self.backend(
            result=self.result(),
            failures=[PiProcessError("pi 进程提前退出")],
            restart_attempts=2,
            output_reserve_tokens=100,
        )
        backend.implement(self.worktree, TaskSpec(task_id="fake-1", title="实现"))
        self.assertEqual(len(clients), 2)
        self.assertEqual(clients[0].config.session_id, clients[1].config.session_id)
        self.assertTrue(clients[0].closed)
        self.assertTrue(clients[1].closed)
        trajectory_path = Path(clients[0].config.session_dir) / "trajectory.jsonl"
        types = [json.loads(line)["type"] for line in trajectory_path.read_text().splitlines()]
        self.assertEqual(types, ["selfiter_pi_error", "selfiter_pi_run"])

    def test_unavailable_pi_falls_back_to_mini_with_warning(self):
        self.worktree = self.tmp / "worktree"
        self.worktree.mkdir()
        fallback_calls: list[Path] = []

        class Fallback:
            name = "mini-agent"
            warnings: list[str] = []

            def implement(self, worktree: Path, _task: TaskSpec) -> None:
                fallback_calls.append(worktree)
                (worktree / "mini_changed.txt").write_text("fallback\n", encoding="utf-8")

        backend, clients = self.backend(
            failures=[PiProcessError("找不到 pi 可执行文件：/fake/pi")],
            fallback=Fallback(),
            restart_attempts=1,
            output_reserve_tokens=100,
        )
        backend.implement(self.worktree, TaskSpec(task_id="fake-1", title="实现"))
        self.assertEqual(len(clients), 1)
        self.assertEqual(len(fallback_calls), 1)
        self.assertIn("pi 后端不可用，已回退 mini", backend.warnings[0])

    def test_task_token_budget_is_hard_stop_and_usage_is_persisted(self):
        self.worktree = self.tmp / "worktree"
        self.worktree.mkdir()
        result = self.result()
        result.usage.input_tokens = 450
        result.usage.cache_read_tokens = 40
        result.usage.cache_write_tokens = 10
        result.usage.output_tokens = 10
        result.usage.total_tokens = 500
        backend, clients = self.backend(
            result=result,
            output_reserve_tokens=10,
        )
        backend.max_total_tokens = 300
        with self.assertRaises(SelfiterCostGuardError):
            backend.implement(self.worktree, TaskSpec(task_id="fake-1", title="实现"))
        self.assertEqual(len(clients), 1)
        rows = self.usage.recent(user_id="rex")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["total_tokens"], 500)

    def test_24h_window_quota_blocks_before_model_call(self):
        self.worktree = self.tmp / "worktree"
        self.worktree.mkdir()
        self.usage.record(user_id="rex", conversation_id="old", total_tokens=995)
        backend, clients = self.backend(result=self.result(), output_reserve_tokens=100)
        with self.assertRaises(SelfiterCostGuardError):
            backend.implement(self.worktree, TaskSpec(task_id="fake-1", title="实现"))
        self.assertEqual(clients, [])
        self.assertEqual(len(self.usage.recent(user_id="rex")), 1)


@unittest.skipIf(os.getenv("XINGHUAN_SELFITER_GATE") == "1", "门禁内跳过（防止递归）")
class PiBackendTrackGateTest(unittest.TestCase):
    """Full-gate e2e with a fake pi-style engine; no real LLM or binary required."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="selfiter-pi-e2e-"))
        self.task_id = f"pi-fake-{self.id().rsplit('.', 1)[-1]}-{__import__('os').getpid()}"
        self.created_branches: list[str] = []

    def tearDown(self) -> None:
        import subprocess

        for branch in self.created_branches:
            subprocess.run(["git", "branch", "-D", branch], check=False, capture_output=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_fake_pi_backend_passes_full_gate_and_reports_warning(self):
        from webchat.selfiter import REPO_ROOT

        class FakePiImplementer:
            name = "pi"
            warnings = ["pi fake engine warning"]

            def implement(self, worktree: Path, task: TaskSpec) -> None:
                (worktree / "pi_demo.txt").write_text(task.title + "\n", encoding="utf-8")

        result: TrackResult = run_track(
            TaskSpec(task_id=self.task_id, title="pi fake delivery"),
            implementer=FakePiImplementer(),
            keep=False,
            workroot=self.tmp,
        )
        branch = "selfiter/" + self.task_id
        self.created_branches.append(branch)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.phase, "committed")
        self.assertEqual(result.warning, "pi fake engine warning")
        self.assertTrue(result.commit)
        self.assertFalse(Path(result.worktree).exists())
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(REPO_ROOT), "rev-parse", "--verify", branch],
                capture_output=True,
            ).returncode,
            0,
        )


if __name__ == "__main__":
    unittest.main()
