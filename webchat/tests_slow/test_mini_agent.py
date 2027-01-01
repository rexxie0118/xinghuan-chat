"""Mini bash-loop agent 测试：借鉴 mini-swe-agent 的极简回路。"""

from __future__ import annotations

import json
import shutil
import time
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from webchat.config import ROOT, Settings
from webchat.main import create_app
from webchat.mini_agent import MiniAgentConfig, MiniAgentRunner
from webchat.runtime.cancel import CancellationToken
from webchat.sandbox import RunResult


class FakeSandbox:
    """记录 RunRequest 并按脚本回放 stdout / exit_code。"""

    def __init__(self, outputs: list[tuple[int, str]] | None = None):
        self.requests: list = []
        self.outputs = list(outputs or [])
        self.name = "fake"

    def run(self, request):
        self.requests.append(request)
        index = min(len(self.requests) - 1, len(self.outputs) - 1)
        exit_code, stdout = self.outputs[index] if self.outputs else (0, "ok")
        return RunResult(
            ran=True,
            exit_code=exit_code,
            stdout=stdout,
            stderr="",
            duration_ms=5,
        )


def bash_reply(command: str) -> str:
    return f"```bash\n{command}\n```"


class MiniAgentRunnerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="webchat-mini-test-"))
        self.settings = Settings(
            root=ROOT,
            data_dir=self.tmp,
            db_path=self.tmp / "w.sqlite3",
            kb_path=self.tmp / "kb.sqlite3",
            kb_config_path=ROOT / "kb.config.json",
            knowledge_dir=ROOT / "knowledge",
            static_dir=ROOT / "static",
            agent_url=None,
            agent_token=None,
            agent_timeout=10,
            session_days=7,
            secure_cookie=False,
            kb_provider="mock",
            seed_demo_users=False,
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def runner(self, chat, sandbox, **config) -> MiniAgentRunner:
        settings = self.settings
        cfg = MiniAgentConfig(**config) if config else None
        return MiniAgentRunner(settings, sandbox, chat, config=cfg, run_id="mini-test-1")

    def test_happy_path_bash_then_final(self):
        replies = iter([
            bash_reply("echo 查知识库"),
            "FINAL: 年假制度是 [1] 5 天起。",
        ])
        sandbox = FakeSandbox(outputs=[(0, "假命令输出")])
        result = self.runner(lambda *_a, **_k: next(replies), sandbox).run("查年假")
        self.assertEqual(result.exit_status, "Submitted")
        self.assertIn("5 天", result.answer)
        self.assertEqual(len(sandbox.requests), 1)
        self.assertEqual(sandbox.requests[0].entrypoint, "_step.sh")
        self.assertEqual(sandbox.requests[0].runtime, "bash")
        # 线性历史：task + assistant + observation + assistant(FINAL)
        roles = [m["role"] for m in result.messages]
        self.assertEqual(roles, ["user", "assistant", "user", "assistant"])
        # 轨迹文件已全量落盘
        traj = json.loads(Path(result.trajectory_path).read_text(encoding="utf-8"))
        self.assertEqual(traj["trajectory_format"], "xinghuan-mini-1.0")
        self.assertEqual(traj["info"]["exit_status"], "Submitted")
        self.assertEqual(len(traj["messages"]), len(result.messages))
        # trace 步骤已生成（供 UI 展示）
        self.assertEqual(len(result.steps), 1)
        self.assertEqual(result.steps[0]["data"]["command"], "echo 查知识库")

    def test_task_message_carries_evidence(self):
        seen_messages: list[str] = []

        def chat(_system, user, **_kw):
            seen_messages.append(user)
            return "FINAL: 直接回答"

        self.runner(chat, FakeSandbox()).run(
            "查年假",
            context_hits=[{"doc_title": "员工手册", "text": "年假 5 天起"}],
        )
        self.assertIn("任务：查年假", seen_messages[0])
        self.assertIn("《员工手册》", seen_messages[0])
        self.assertIn("年假 5 天起", seen_messages[0])

    def test_format_error_then_recover(self):
        replies = iter([
            "（模型输出无格式）",
            bash_reply("echo ok"),
            "FINAL: 完成",
        ])
        sandbox = FakeSandbox()
        result = self.runner(
            lambda *_a, **_k: next(replies), sandbox, max_consecutive_errors=2
        ).run("任务")
        self.assertEqual(result.exit_status, "Submitted")
        self.assertTrue(any("格式错误" in m["content"] for m in result.messages if m["role"] == "user"))

    def test_repeated_format_error_exits(self):
        sandbox = FakeSandbox()
        result = self.runner(
            lambda *_a, **_k: "乱输出", sandbox, max_consecutive_errors=2
        ).run("任务")
        self.assertEqual(result.exit_status, "RepeatedFormatError")
        self.assertIn("提前结束", result.answer)
        self.assertEqual(result.api_calls, 2)

    def test_step_limit(self):
        sandbox = FakeSandbox()
        result = self.runner(
            lambda *_a, **_k: bash_reply("echo loop"), sandbox, max_steps=2
        ).run("任务")
        self.assertEqual(result.exit_status, "LimitsExceeded")
        self.assertEqual(result.api_calls, 2)
        self.assertEqual(len(sandbox.requests), 2)

    def test_total_timeout(self):
        def slow_chat(*_a, **_k):
            time.sleep(0.25)
            return bash_reply("echo slow")

        result = self.runner(
            slow_chat, FakeSandbox(), max_steps=10, total_timeout=0.5
        ).run("任务")
        self.assertEqual(result.exit_status, "TimeExceeded")

    def test_output_truncation(self):
        huge = "x" * 20000
        sandbox = FakeSandbox(outputs=[(0, huge)])
        seen: list[str] = []

        def chat(_system, user, **_kw):
            seen.append(user)
            if len(seen) == 1:
                return bash_reply("echo huge")
            return "FINAL: 完成"

        self.runner(chat, sandbox, max_output_chars=400).run("任务")
        observation = seen[-1]
        self.assertIn("已截断", observation)
        self.assertLess(len(observation), 800)

    def test_exec_failure_feeds_back_and_recovers(self):
        replies = iter([
            bash_reply("exit 3"),
            "FINAL: 从错误中恢复",
        ])
        sandbox = FakeSandbox(outputs=[(3, "")])
        result = self.runner(lambda *_a, **_k: next(replies), sandbox).run("任务")
        self.assertEqual(result.exit_status, "Submitted")
        self.assertIn("returncode>3<", result.messages[2]["content"])

    def test_cancel_token(self):
        token = CancellationToken()
        token.cancel("测试取消")
        sandbox = FakeSandbox()
        with self.assertRaises(Exception):
            self.runner(lambda *_a, **_k: bash_reply("echo x"), sandbox).run(
                "任务", cancel_token=token
            )


class MiniAgentWiringTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="webchat-mini-wiring-"))
        cls.settings = Settings(
            root=ROOT,
            data_dir=cls.tmp,
            db_path=cls.tmp / "w.sqlite3",
            kb_path=cls.tmp / "kb.sqlite3",
            kb_config_path=ROOT / "kb.config.json",
            knowledge_dir=ROOT / "knowledge",
            static_dir=ROOT / "static",
            agent_url=None,
            agent_token=None,
            agent_timeout=10,
            session_days=7,
            secure_cookie=False,
            kb_provider="mock",
            seed_demo_users=True,
            mini_agent_enabled=True,
        )
        cls.app = create_app(cls.settings)
        cls.web = TestClient(cls.app)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.web.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_meta_exposes_mini_agent(self):
        data = self.web.get("/api/meta").json()
        self.assertTrue(data["mini_agent"]["enabled"])
        self.assertEqual(data["mini_agent"]["max_steps"], self.settings.mini_agent_max_steps)

    def test_settings_default_off(self):
        self.assertFalse(
            Settings(
                root=ROOT,
                data_dir=self.tmp,
                db_path=self.tmp / "d.sqlite3",
                kb_path=self.tmp / "dkb.sqlite3",
                kb_config_path=ROOT / "kb.config.json",
                knowledge_dir=ROOT / "knowledge",
                static_dir=ROOT / "static",
                agent_url=None,
                agent_token=None,
                agent_timeout=10,
                session_days=7,
                secure_cookie=False,
                kb_provider="mock",
                seed_demo_users=False,
            ).mini_agent_enabled
        )


if __name__ == "__main__":
    import time

    unittest.main()


class MiniEscalationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mini-escalation-"))
        self.settings = Settings(
            root=ROOT,
            data_dir=self.tmp,
            db_path=self.tmp / "w.sqlite3",
            kb_path=self.tmp / "kb.sqlite3",
            kb_config_path=ROOT / "kb.config.json",
            knowledge_dir=ROOT / "knowledge",
            static_dir=ROOT / "static",
            agent_url=None,
            agent_token=None,
            agent_timeout=10,
            session_days=7,
            secure_cookie=False,
            kb_provider="mock",
            seed_demo_users=False,
        )

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_model_can_request_escalation(self):
        result = MiniAgentRunner(
            self.settings,
            FakeSandbox(),
            lambda *_a, **_k: "ESCALATE: needs persistent coding tools",
            config=MiniAgentConfig(max_steps=2),
            run_id="mini-escalate",
        ).run("重构模块")
        self.assertEqual(result.exit_status, "EscalateRequested")
        self.assertEqual(result.escalation_reason, "needs persistent coding tools")
        trajectory = json.loads(Path(result.trajectory_path).read_text(encoding="utf-8"))
        self.assertEqual(trajectory["info"]["exit_status"], "EscalateRequested")

    def test_token_threshold_triggers_before_more_tool_work(self):
        from webchat.tests.test_cost_guard import FakeProviderChat

        chat = FakeProviderChat([bash_reply("echo next")], usage={"prompt_tokens": 1, "completion_tokens": 1})
        sandbox = FakeSandbox(outputs=[(0, "should not run")])
        result = MiniAgentRunner(
            self.settings,
            sandbox,
            chat.complete,
            config=MiniAgentConfig(max_steps=2, max_total_tokens=10000, escalate_total_tokens=1),
            run_id="mini-threshold",
        ).run("继续任务")
        self.assertEqual(result.exit_status, "TokenThresholdReached")
        self.assertEqual(len(sandbox.requests), 0)
        self.assertIn("达到阈值", result.escalation_reason)
