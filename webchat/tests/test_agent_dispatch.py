"""Regression tests for the retired MCP tool-loop dispatch chain."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from webchat.agent import AgentRunner
from webchat.tests.test_pi_agent_routing import (
    FakeEscalationPiManager,
    FakeMiniKB,
    SequenceChat,
)
from webchat.tests_slow.test_mini_agent import FakeSandbox


class AgentDispatchTest(unittest.TestCase):
    def settings(self):
        from webchat.config import ROOT, Settings

        return replace(
            Settings(
                root=ROOT,
                data_dir=Path(tempfile.mkdtemp(prefix="agent-dispatch-")),
                db_path=Path(tempfile.mkdtemp(prefix="agent-dispatch-db-")) / "w.sqlite3",
                kb_path=Path(tempfile.mkdtemp(prefix="agent-dispatch-kb-")) / "kb.sqlite3",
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

    def test_mini_failure_does_not_call_tool_loop(self):
        chat = SequenceChat(["```python\nprint('bad format')\n```", "still bad"])
        manager = FakeEscalationPiManager()
        runner = AgentRunner(self.settings(), sandbox=FakeSandbox(), pi_agent_manager=manager)
        answer = runner._run_mini_loop(
            question="处理失败",
            result={"hits": [{"text": "evidence"}]},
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
        self.assertEqual(answer.meta["answer_mode"], "pi_agent")
        self.assertEqual(manager.requests[0]["mini_exit_status"], "RepeatedFormatError")
        self.assertNotIn("complete_with_tools", dir(chat))

    def test_mini_unavailable_without_pi_leaves_rag_fallback(self):
        chat = SequenceChat(["unused"])
        runner = AgentRunner(self.settings(), sandbox=FakeSandbox(), pi_agent_manager=None)
        kb = SimpleNamespace(
            provider=SimpleNamespace(is_mock=True, chat=chat),
            info=SimpleNamespace(id="product", name="产品"),
        )
        answer = runner._run_mini_loop(
            question="回答",
            result={"hits": []},
            kb=kb,
            status=lambda *_args: None,
            cancel_token=None,
            history=[],
            user={"id": "u1", "role": "admin"},
            conversation={"id": "c1"},
            memories=[],
            on_event=None,
        )
        self.assertIsNone(answer)
        self.assertFalse(hasattr(chat, "complete_with_tools"))


if __name__ == "__main__":
    unittest.main()
