"""Routing and SSE event mapping tests for the resident pi agent."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from webchat.agent import AgentRunner
from webchat.pi_agent import PiRunResult, PiUsage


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
        self.assertEqual(call["user_id"], "u1")
        self.assertEqual(call["conversation_id"], "c1")
        self.assertIn("用户问题：解释年假", call["prompt"])
        self.assertIn("《员工手册》", call["prompt"])
        self.assertIn("用户在 HR 团队", call["prompt"])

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
