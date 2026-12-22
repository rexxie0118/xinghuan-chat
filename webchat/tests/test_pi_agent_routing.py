"""Routing and SSE event mapping tests for the resident pi agent."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from webchat.agent import AgentRunner
from webchat.pi_agent import PiRunResult, PiUsage
from webchat.tests.test_mini_agent import FakeSandbox


class FakePiManager:
    def __init__(self, result=None, error=None):
        self.result = result or PiRunResult(
            text="pi 最终回答",
            usage=PiUsage(input_tokens=10, output_tokens=2, total_tokens=12),
            session_id="pi-session",
            session_file="/workspace/pi-sessions/session.jsonl",
        )
        self.error = error
        self.calls = []

    def run_prompt(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        on_event = kwargs.get("on_event")
        if on_event is not None:
            on_event({
                "type": "message_update",
                "assistantMessageEvent": {"type": "text_delta", "delta": "pi "},
            })
            on_event({
                "type": "message_update",
                "assistantMessageEvent": {"type": "text_delta", "delta": "answer"},
            })
            on_event({"type": "tool_execution_start", "toolName": "read"})
            on_event({"type": "agent_settled", "aborted": False})
        return self.result


class PiRoutingTest(unittest.TestCase):
    def settings(self, **overrides):
        values = {
            "pi_agent_enabled": True,
            "pi_agent_admin_only": True,
            "pi_agent_route_mode": "direct",
            "mini_agent_enabled": False,
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def result(self):
        return {
            "hits": [{
                "doc_title": "员工手册",
                "text": "年假 ten days",
            }],
            "graph": {"nodes": [], "edges": []},
            "stats": {"timings": {}},
        }

    def test_admin_prompt_maps_pi_events_to_sse_names(self):
        manager = FakePiManager()
        runner = AgentRunner(self.settings(), sandbox=None, pi_agent_manager=manager)
        events = []
        statuses = []
        answer = runner._run_pi_agent(
            question="解释年假",
            result=self.result(),
            history=[{"role": "user", "content": "上一句"}],
            memories=[{"kind": "fact", "content": "用户在 HR 团队"}],
            user={"id": "u1", "role": "admin"},
            conversation={"id": "c1"},
            status=lambda title, detail: statuses.append((title, detail)),
            on_event=lambda event, data: events.append((event, data)),
            cancel_token=None,
        )
        self.assertIsNotNone(answer)
        assert answer is not None
        self.assertEqual(answer.answer, "pi 最终回答")
        self.assertEqual(answer.engine, "pi-rpc")
        self.assertEqual(answer.meta["answer_mode"], "pi_agent")
        self.assertEqual(answer.meta["session_id"], "pi-session")
        self.assertEqual(answer.meta["token_usage"]["total_tokens"], 12)
        self.assertEqual(
            [(event, data["text"]) for event, data in events if event == "delta"],
            [("delta", "pi "), ("delta", "answer")],
        )
        self.assertIn(
            ("status", {"title": "pi 正在执行工具", "detail": "read"}),
            events,
        )
        self.assertIn(
            ("status", {"title": "pi 完成", "detail": "已等待到 settled"}),
            events,
        )
        call = manager.calls[0]
        self.assertTrue(call["prompt"].startswith("用户核心记忆快照"))
        self.assertIn("对话历史", call["prompt"])
        self.assertEqual(call["user_id"], "u1")
        self.assertEqual(call["conversation_id"], "c1")
        self.assertIn("用户问题：解释年假", call["prompt"])
        self.assertIn("《员工手册》", call["prompt"])
        self.assertIn("用户在 HR 团队", call["prompt"])
        self.assertGreater(answer.meta["context_assembler"]["budget"]["used_tokens"], 0)
        self.assertIn("kb_evidence", answer.meta["context_assembler"]["sources_hit"])
        self.assertIn("user_memory", answer.meta["context_assembler"]["sources_hit"])

    def test_non_admin_is_not_routed(self):
        manager = FakePiManager()
        runner = AgentRunner(self.settings(), sandbox=None, pi_agent_manager=manager)
        answer = runner._run_pi_agent(
            question="hi",
            result=self.result(),
            history=[],
            memories=[],
            user={"id": "u2", "role": "member"},
            conversation={"id": "c1"},
            status=lambda *_args: None,
            on_event=None,
            cancel_token=None,
        )
        self.assertIsNone(answer)
        self.assertEqual(manager.calls, [])

    def test_disabled_or_missing_manager_is_not_routed(self):
        for runner in (
            AgentRunner(self.settings(pi_agent_enabled=False), sandbox=None, pi_agent_manager=FakePiManager()),
            AgentRunner(self.settings(), sandbox=None, pi_agent_manager=None),
        ):
            answer = runner._run_pi_agent(
                question="hi",
                result=self.result(),
                history=[],
                memories=[],
                user={"id": "u1", "role": "admin"},
                conversation={"id": "c1"},
                status=lambda *_args: None,
                on_event=None,
                cancel_token=None,
            )
            self.assertIsNone(answer)

    def test_pi_failure_returns_none_for_existing_fallback(self):
        manager = FakePiManager(error=RuntimeError("pi unavailable"))
        runner = AgentRunner(self.settings(), sandbox=None, pi_agent_manager=manager)
        statuses = []
        answer = runner._run_pi_agent(
            question="hi",
            result=self.result(),
            history=[],
            memories=[],
            user={"id": "u1", "role": "admin"},
            conversation={"id": "c1"},
            status=lambda title, detail: statuses.append((title, detail)),
            on_event=None,
            cancel_token=None,
        )
        self.assertIsNone(answer)
        self.assertIn(("pi 不可用", "回退到现有 agent 引擎"), statuses)


if __name__ == "__main__":
    unittest.main()


class PiQuotaRoutingTest(unittest.TestCase):
    def settings(self, **overrides):
        values = {
            "pi_agent_enabled": True,
            "pi_agent_admin_only": True,
            "pi_agent_route_mode": "direct",
            "mini_agent_enabled": False,
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_quota_exceeded_returns_graceful_block_without_fallback(self):
        from webchat.pi_agent import PiQuotaExceeded

        manager = FakePiManager(
            error=PiQuotaExceeded({
                "allowed": False,
                "reason": "pi token 配额不足",
                "projected_total_tokens": 200,
                "token_limit_with_bonus": 100,
            })
        )
        runner = AgentRunner(self.settings(), sandbox=None, pi_agent_manager=manager)
        statuses = []
        answer = runner._run_pi_agent(
            question="hello",
            result={"hits": [{"text": "evidence"}]},
            history=[],
            memories=[],
            user={"id": "u1", "role": "admin"},
            conversation={"id": "c1"},
            status=lambda title, detail: statuses.append((title, detail)),
            on_event=None,
            cancel_token=None,
        )
        self.assertIsNotNone(answer)
        assert answer is not None
        self.assertIn("pi token 配额不足", answer.answer)
        self.assertEqual(answer.meta["answer_mode"], "pi_quota_blocked")
        self.assertFalse(answer.meta["quota"]["allowed"])
        self.assertIn(("pi 配额拦截", "本次请求未发送到模型"), statuses)

    def test_run_budget_exceeded_returns_graceful_block(self):
        from webchat.cost_guard import TokenBudgetExceeded, TokenUsage

        manager = FakePiManager(
            error=TokenBudgetExceeded(TokenUsage(max_total_tokens=100, prompt_tokens=100, completion_tokens=20))
        )
        runner = AgentRunner(self.settings(), sandbox=None, pi_agent_manager=manager)
        answer = runner._run_pi_agent(
            question="hello",
            result={"hits": [{"text": "evidence"}]},
            history=[],
            memories=[],
            user={"id": "u1", "role": "admin"},
            conversation={"id": "c1"},
            status=lambda *_args: None,
            on_event=None,
            cancel_token=None,
        )
        self.assertIsNotNone(answer)
        assert answer is not None
        self.assertEqual(answer.meta["answer_mode"], "pi_budget_blocked")
        self.assertEqual(answer.meta["token_usage"]["total_tokens"], 120)


class SequenceChat:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = 0

    def complete(self, *_args, **_kwargs):
        self.calls += 1
        return next(self.replies)


class FakeProvider:
    is_mock = False

    def __init__(self, chat):
        self.chat = chat


class FakeMiniKB:
    def __init__(self, chat):
        self.provider = FakeProvider(chat)
        self.info = SimpleNamespace(id="product", name="产品知识库")


class FakeEscalationPiManager:
    def __init__(self, *, allowed=True, result=None, error=None):
        self.allowed = allowed
        self.error = error
        self.result = result or PiRunResult(text="pi continued", session_id="pi-session")
        self.requests = []
        self.prompts = []

    def request_escalation_budget(self, **kwargs):
        self.requests.append(kwargs)
        return {
            "allowed": self.allowed,
            "extra_tokens": 100000 if self.allowed else 0,
            "reason": "" if self.allowed else "升级预算次数已用尽",
            "escalations": 1,
            "max_escalations": 1,
            "persisted": True,
        }

    def run_prompt(self, **kwargs):
        self.prompts.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.result


class DynamicEscalationRoutingTest(unittest.TestCase):
    def settings(self):
        from dataclasses import replace

        from webchat.config import ROOT, Settings

        return replace(
            Settings(
                root=ROOT,
                data_dir=Path(tempfile.mkdtemp(prefix="mini-to-pi-")),
                db_path=Path(tempfile.mkdtemp(prefix="mini-to-pi-db-")) / "w.sqlite3",
                kb_path=Path(tempfile.mkdtemp(prefix="mini-to-pi-kb-")) / "kb.sqlite3",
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
                mini_agent_enabled=True,
                pi_agent_enabled=True,
                pi_agent_admin_only=True,
                pi_agent_route_mode="escalation",
            ),
            pi_agent_route_mode="escalation",
        )

    def result(self):
        return {
            "hits": [{"doc_title": "手册", "text": "evidence"}],
            "graph": {"nodes": [], "edges": []},
            "stats": {"timings": {}},
        }

    def test_mini_escalation_routes_once_with_handoff_and_sse_notice(self):
        chat = SequenceChat(["ESCALATE: six steps are not enough"])
        manager = FakeEscalationPiManager()
        runner = AgentRunner(self.settings(), sandbox=FakeSandbox(), pi_agent_manager=manager)
        statuses = []
        answer = runner._run_mini_loop(
            question="重构模块",
            result=self.result(),
            kb=FakeMiniKB(chat),
            status=lambda title, detail: statuses.append((title, detail)),
            cancel_token=None,
            history=[{"role": "user", "content": "old"}],
            user={"id": "u1", "role": "admin"},
            conversation={"id": "c1"},
            memories=[],
            on_event=lambda *_args: None,
        )
        self.assertIsNotNone(answer)
        assert answer is not None
        self.assertEqual(answer.answer, "pi continued")
        self.assertEqual(answer.meta["answer_mode"], "pi_agent")
        self.assertEqual(answer.meta["escalation"]["extra_tokens"], 100000)
        self.assertIn(("任务较复杂，已切换强力 agent 继续", "six steps are not enough"), statuses)
        self.assertIn(("切换 pi Agent", "从 mini 升级继续"), statuses)
        self.assertEqual(len(manager.requests), 1)
        self.assertEqual(manager.requests[0]["mini_exit_status"], "EscalateRequested")
        self.assertIn("Mini → Pi Handoff", manager.prompts[0]["handoff_brief"])
        self.assertIn("重构模块", manager.prompts[0]["prompt"])
        self.assertIn("HANDOFF.md", manager.prompts[0]["prompt"])

    def test_denied_cap_returns_mini_without_pi(self):
        chat = SequenceChat(["ESCALATE: need help"])
        manager = FakeEscalationPiManager(allowed=False)
        runner = AgentRunner(self.settings(), sandbox=FakeSandbox(), pi_agent_manager=manager)
        statuses = []
        answer = runner._run_mini_loop(
            question="继续",
            result=self.result(),
            kb=FakeMiniKB(chat),
            status=lambda title, detail: statuses.append((title, detail)),
            cancel_token=None,
            history=[],
            user={"id": "u1", "role": "admin"},
            conversation={"id": "c1"},
            memories=[],
            on_event=None,
        )
        self.assertIsNotNone(answer)
        assert answer is not None
        self.assertEqual(answer.meta["answer_mode"], "mini_agent")
        self.assertEqual(answer.meta["exit_status"], "EscalateRequested")
        self.assertIn(("升级预算不可用", "升级预算次数已用尽"), statuses)
        self.assertEqual(manager.prompts, [])

    def test_pi_failure_after_escalation_does_not_downgrade(self):
        chat = SequenceChat(["ESCALATE: need help"])
        manager = FakeEscalationPiManager(error=RuntimeError("spawn failed"))
        runner = AgentRunner(self.settings(), sandbox=FakeSandbox(), pi_agent_manager=manager)
        answer = runner._run_mini_loop(
            question="继续",
            result=self.result(),
            kb=FakeMiniKB(chat),
            status=lambda *_args: None,
            cancel_token=None,
            history=[],
            user={"id": "u1", "role": "admin"},
            conversation={"id": "c1"},
            memories=[],
            on_event=None,
        )
        self.assertIsNotNone(answer)
        assert answer is not None
        self.assertEqual(answer.meta["answer_mode"], "pi_escalation_failed")
        self.assertIn("one-way routing", " ".join(answer.warnings))
