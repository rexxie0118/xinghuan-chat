"""Cost guard tests: token caps, provider 402/429 stops, and balance preflight."""

from __future__ import annotations

import unittest
from pathlib import Path

from webchat.cost_guard import (
    BudgetedChat,
    ProviderCallBlocked,
    TokenBudget,
    TokenBudgetExceeded,
    balance_from_config,
    fetch_deepseek_balance,
)
from webchat.mini_agent import MiniAgentConfig, MiniAgentRunner
from webchat.tests_slow.test_mini_agent import FakeSandbox


class FakeProviderChat:
    """A bound chat double that reports OpenAI-compatible usage."""

    model = "fake-chat"

    def __init__(self, replies, usage=None, error=None):
        self.replies = iter(replies)
        self.usage = usage
        self.error = error
        self.calls = 0

    def complete(self, _system, _user, *, max_tokens: int = 1200):
        self.calls += 1
        if self.error is not None:
            raise self.error
        self._last = next(self.replies)
        self._last_usage = self.usage
        return self._last

    def take_last_chat_usage(self):
        usage = getattr(self, "_last_usage", None)
        self._last_usage = None
        return usage


class FakeContextResponse:
    def __init__(self, payload):
        self.payload = payload

    def read(self):
        return self.payload.encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class TokenBudgetTest(unittest.TestCase):
    def test_provider_usage_counts_against_cap(self):
        budget = TokenBudget(120)
        chat = FakeProviderChat(["FINAL: done"], usage={"prompt_tokens": 80, "completion_tokens": 15})
        reply = BudgetedChat(chat.complete, budget)(
            "system", "user", max_tokens=100
        )
        self.assertEqual(reply, "FINAL: done")
        self.assertEqual(budget.usage.total_tokens, 95)
        self.assertEqual(budget.usage.provider_calls, 1)
        self.assertEqual(budget.usage.estimated_calls, 0)

    def test_preflight_reserves_prompt_and_completion(self):
        budget = TokenBudget(20)
        chat = FakeProviderChat([])
        with self.assertRaises(TokenBudgetExceeded):
            BudgetedChat(chat.complete, budget)(
                "a" * 300, "b" * 300, max_tokens=50
            )
        self.assertEqual(chat.calls, 0)
        self.assertEqual(budget.usage.total_tokens, 0)
        self.assertTrue(any("配额不足" in item for item in budget.warnings.public()))

    def test_402_is_converted_to_balance_stop(self):
        from kb.providers.base import ProviderError

        budget = TokenBudget(1000)
        chat = FakeProviderChat([], error=ProviderError("HTTP 402 denied", status_code=402))
        with self.assertRaises(ProviderCallBlocked) as ctx:
            BudgetedChat(chat.complete, budget)("system", "user", max_tokens=10)
        self.assertEqual(ctx.exception.status_code, 402)
        self.assertEqual(ctx.exception.kind, "out_of_balance")
        self.assertTrue(any("余额不足" in item for item in budget.warnings.public()))

    def test_429_is_converted_to_rate_limit_stop(self):
        from kb.providers.base import ProviderError

        budget = TokenBudget(1000)
        chat = FakeProviderChat([], error=ProviderError("HTTP 429 slow down", status_code=429))
        with self.assertRaises(ProviderCallBlocked) as ctx:
            BudgetedChat(chat.complete, budget)("system", "user", max_tokens=10)
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertEqual(ctx.exception.kind, "rate_limited")


class CostGuardMiniAgentTest(unittest.TestCase):
    def settings(self, tmp):
        from webchat.config import ROOT, Settings

        return Settings(
            root=ROOT,
            data_dir=tmp,
            db_path=tmp / "w.sqlite3",
            kb_path=tmp / "kb.sqlite3",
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

    def test_runner_stops_before_call_when_budget_too_small(self):
        import tempfile

        chat = FakeProviderChat([])
        runner = MiniAgentRunner(
            self.settings(Path(tempfile.mkdtemp(prefix="cost-guard-"))),
            FakeSandbox(),
            chat.complete,
            config=MiniAgentConfig(max_steps=2, max_total_tokens=1),
            run_id="cost-test",
        )
        result = runner.run("任务")
        self.assertEqual(result.exit_status, "TokenBudgetExceeded")
        self.assertEqual(result.api_calls, 0)
        self.assertEqual(result.total_tokens, 0)
        self.assertTrue(any("配额不足" in item for item in result.warnings))

    def test_runner_reports_provider_402(self):
        import tempfile

        from kb.providers.base import ProviderError

        chat = FakeProviderChat(
            [],
            error=ProviderError("HTTP 402 denied", status_code=402),
        )
        runner = MiniAgentRunner(
            self.settings(Path(tempfile.mkdtemp(prefix="cost-guard-"))),
            FakeSandbox(),
            chat.complete,
            config=MiniAgentConfig(max_steps=2, max_total_tokens=100000),
            run_id="cost-test",
        )
        result = runner.run("任务")
        self.assertEqual(result.exit_status, "ProviderOutOfBalance")
        self.assertTrue(any("余额不足" in item for item in result.warnings))
        traj = runner.save_trajectory()
        self.assertIn("ProviderOutOfBalance", Path(traj).read_text(encoding="utf-8"))


class DeepSeekBalanceTest(unittest.TestCase):
    def test_balance_is_parsed_without_key_in_result(self):
        def opener(_request):
            return FakeContextResponse(
                '{"is_available": true, "balance_infos": [{"currency": "CNY", "total_balance": "1.50"}]}'
            )

        status = fetch_deepseek_balance(
            base_url="https://api.deepseek.com/v1",
            api_key="not-checked-into-git",
            threshold=2.0,
            opener=opener,
        )
        self.assertTrue(status.blocked)
        self.assertEqual(status.total_balance, 1.5)
        self.assertEqual(status.currency, "CNY")
        self.assertIn("1.50 CNY", status.warning)
        self.assertNotIn("not-checked-into-git", status.warning)

    def test_balance_from_config_uses_key_reader_and_blocks(self):
        config = {
            "provider": {
                "base_url": "https://api.deepseek.com/v1",
                "api_key_env": "DEEPSEEK_API_KEY",
            }
        }

        def opener(_request):
            return FakeContextResponse(
                '{"is_available": true, "balance_infos": [{"currency": "CNY", "total_balance": "0.20"}]}'
            )

        status = balance_from_config(
            config,
            threshold=2.0,
            key_reader=lambda _cfg: "redacted",
            opener=opener,
        )
        self.assertTrue(status.blocked)
        self.assertTrue(status.low)


if __name__ == "__main__":
    unittest.main()
