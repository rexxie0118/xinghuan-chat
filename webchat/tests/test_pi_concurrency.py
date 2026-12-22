"""Tests for the system-wide resident pi concurrency gate."""

from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from webchat.agent import AgentRunner
from webchat.config import Settings
from webchat.pi_agent import (
    PiConcurrencyBusy,
    PiAgentManager,
    PiProcessError,
    PiRunResult,
    PiUsage,
)


class BusyPiManager:
    def __init__(self) -> None:
        self.kwargs: dict[str, object] = {}

    def run_prompt(self, **kwargs):
        self.kwargs = kwargs
        queue_status = kwargs.get("queue_status")
        if callable(queue_status):
            queue_status("pi 排队中（2/2）", "等待全局 pi 执行槽位")
        raise PiConcurrencyBusy(
            {
                "allowed": False,
                "busy": True,
                "reason": "pi 并发排队超时",
                "active_runs": 2,
                "max_concurrent": 2,
                "queue_timeout_seconds": 0.01,
            }
        )


class FakeBlockingClient:
    def __init__(self, session_id: str, *, failures: list[Exception] | None = None):
        self.session_id = session_id
        self.failures = list(failures or [])
        self.starts = 0
        self.prompts = 0
        self.closes = 0
        self.entered = threading.Event()
        self.release = threading.Event()

    def start(self) -> dict[str, str]:
        self.starts += 1
        return {"sessionId": self.session_id, "sessionFile": "/tmp/session.jsonl"}

    def prompt(self, _prompt: str, *, timeout=None, on_event=None) -> PiRunResult:
        self.prompts += 1
        self.entered.set()
        self.release.wait(timeout=2)
        if self.failures:
            raise self.failures.pop(0)
        return PiRunResult(
            text="hello",
            usage=PiUsage(total_tokens=1),
            session_id=self.session_id,
            session_file="/tmp/session.jsonl",
        )

    def close(self, *, force: bool = False) -> int:
        self.closes += 1
        return 0


class PiConcurrencyTest(unittest.TestCase):
    def settings(self, **overrides) -> SimpleNamespace:
        values = {
            "sandbox": "local",
            "pi_agent_enabled": True,
            "pi_agent_restart_attempts": 1,
            "pi_agent_restart_backoff_seconds": 0.0,
            "pi_agent_idle_close_seconds": 1800,
            "pi_agent_max_concurrent": 1,
            "pi_agent_queue_timeout": 0.08,
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def manager(
        self,
        settings,
        *,
        failures: list[Exception] | None = None,
    ) -> tuple[PiAgentManager, dict[str, FakeBlockingClient]]:
        clients: dict[str, FakeBlockingClient] = {}
        remaining_failures = list(failures or [])

        def factory(_user_id: str, conversation_id: str):
            client_failures = list(remaining_failures)
            remaining_failures.clear()
            client = FakeBlockingClient(
                PiAgentManager.session_id(_user_id, conversation_id),
                failures=client_failures,
            )
            clients[conversation_id] = client
            return client

        manager = PiAgentManager(settings, client_factory=factory, sleep=lambda _s: None)
        return manager, clients

    @staticmethod
    def start_run(
        manager: PiAgentManager,
        *,
        user_id: str,
        conversation_id: str,
        statuses: list[tuple[str, str]] | None = None,
        finished: threading.Event | None = None,
    ) -> tuple[threading.Thread, dict[str, object]]:
        captured: dict[str, object] = {}

        def target() -> None:
            try:
                captured["result"] = manager.run_prompt(
                    user_id=user_id,
                    conversation_id=conversation_id,
                    prompt="hello",
                    queue_status=(
                        (lambda title, detail: statuses.append((title, detail)))
                        if statuses is not None
                        else None
                    ),
                )
            except BaseException as exc:  # propagated explicitly below
                captured["error"] = exc
            finally:
                if finished is not None:
                    finished.set()

        thread = threading.Thread(target=target)
        thread.start()
        return thread, captured

    def wait_for(self, predicate, *, description: str, timeout: float = 2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.001)
        raise AssertionError(f"timed out waiting for {description}")

    def test_cap_queues_new_run_and_reports_sse_status(self):
        manager, clients = self.manager(
            self.settings(pi_agent_max_concurrent=1, pi_agent_queue_timeout=1.0)
        )
        first_done = threading.Event()
        first_thread, first = self.start_run(
            manager,
            user_id="u1",
            conversation_id="c1",
            finished=first_done,
        )
        self.wait_for(lambda: clients["c1"].entered.is_set(), description="first run")
        self.assertEqual(manager.status()["active_runs"], 1)

        statuses: list[tuple[str, str]] = []
        second_done = threading.Event()
        second_thread, second = self.start_run(
            manager,
            user_id="u2",
            conversation_id="c2",
            statuses=statuses,
            finished=second_done,
        )
        self.wait_for(
            lambda: manager.status()["waiting_runs"] == 1,
            description="queued run",
        )
        self.assertEqual(statuses, [("pi 排队中（1/1）", "等待全局 pi 执行槽位")])
        self.assertNotIn("c2", clients)

        clients["c1"].release.set()
        first_thread.join(timeout=2)
        self.wait_for(
            lambda: "c2" in clients and clients["c2"].entered.is_set(),
            description="second run admission",
        )
        clients["c2"].release.set()
        second_thread.join(timeout=2)
        self.assertFalse(first_thread.is_alive())
        self.assertFalse(second_thread.is_alive())
        self.assertNotIn("error", first)
        self.assertNotIn("error", second)
        self.assertEqual(manager.status()["active_runs"], 0)

    def test_completed_run_releases_gate_for_next_request(self):
        manager, clients = self.manager(self.settings(pi_agent_max_concurrent=1))
        first = manager.run_prompt(user_id="u1", conversation_id="c1", prompt="one")
        self.assertEqual(first.text, "hello")
        self.assertEqual(manager.status()["active_runs"], 0)

        second = manager.run_prompt(user_id="u2", conversation_id="c2", prompt="two")
        self.assertEqual(second.text, "hello")
        self.assertEqual(clients["c1"].prompts, 1)
        self.assertEqual(clients["c2"].prompts, 1)
        self.assertEqual(manager.status()["active_runs"], 0)

    def test_queue_timeout_returns_graceful_busy_without_fallback(self):
        manager, clients = self.manager(
            self.settings(pi_agent_max_concurrent=1, pi_agent_queue_timeout=0.05)
        )
        first_done = threading.Event()
        first_thread, _first = self.start_run(
            manager,
            user_id="u1",
            conversation_id="c1",
            finished=first_done,
        )
        self.wait_for(lambda: clients["c1"].entered.is_set(), description="first run")

        statuses: list[tuple[str, str]] = []
        busy_done = threading.Event()
        busy_thread, busy = self.start_run(
            manager,
            user_id="u2",
            conversation_id="c2",
            statuses=statuses,
            finished=busy_done,
        )
        self.assertTrue(busy_done.wait(timeout=2))
        busy_thread.join(timeout=2)
        error = busy.get("error")
        self.assertIsInstance(error, PiConcurrencyBusy)
        assert isinstance(error, PiConcurrencyBusy)
        self.assertFalse(error.decision["allowed"])
        self.assertTrue(error.decision["busy"])
        self.assertEqual(error.decision["active_runs"], 1)
        self.assertEqual(error.decision["max_concurrent"], 1)
        self.assertIn("pi 并发排队超时", str(error))
        self.assertEqual(statuses, [("pi 排队中（1/1）", "等待全局 pi 执行槽位")])
        self.assertNotIn("c2", clients)
        self.assertEqual(manager.status()["active_runs"], 1)
        self.assertEqual(manager.status()["waiting_runs"], 0)

        clients["c1"].release.set()
        first_thread.join(timeout=2)
        self.assertFalse(first_thread.is_alive())

    def test_crash_path_releases_slot_and_allows_restart(self):
        manager, clients = self.manager(
            self.settings(pi_agent_max_concurrent=1, pi_agent_restart_attempts=1),
            failures=[PiProcessError("process exited")],
        )
        with self.assertRaises(PiProcessError):
            manager.run_prompt(user_id="u1", conversation_id="c1", prompt="failed")
        self.assertEqual(clients["c1"].closes, 1)
        self.assertEqual(manager.status()["active_runs"], 0)
        self.assertEqual(manager.status()["sessions"], 0)

        recovered = manager.run_prompt(
            user_id="u1", conversation_id="c1", prompt="retry"
        )
        self.assertEqual(recovered.text, "hello")
        self.assertEqual(manager.status()["active_runs"], 0)

    def test_concurrency_count_is_accurate_at_limit(self):
        manager, clients = self.manager(
            self.settings(pi_agent_max_concurrent=2, pi_agent_queue_timeout=0.05)
        )
        threads: list[threading.Thread] = []
        for index in ("c1", "c2"):
            done = threading.Event()
            thread, _captured = self.start_run(
                manager, user_id=f"u{index}", conversation_id=index, finished=done
            )
            threads.append(thread)
            self.wait_for(
                lambda key=index: clients[key].entered.is_set(),
                description=f"{index} run",
            )

        metrics = manager.status()
        self.assertEqual(metrics["active_runs"], 2)
        self.assertEqual(metrics["waiting_runs"], 0)

        statuses: list[tuple[str, str]] = []
        busy_done = threading.Event()
        busy_thread, busy = self.start_run(
            manager,
            user_id="u3",
            conversation_id="c3",
            statuses=statuses,
            finished=busy_done,
        )
        self.assertTrue(busy_done.wait(timeout=2))
        busy_thread.join(timeout=2)
        self.assertIsInstance(busy.get("error"), PiConcurrencyBusy)
        self.assertEqual(statuses, [("pi 排队中（2/2）", "等待全局 pi 执行槽位")])
        self.assertNotIn("c3", clients)
        metrics = manager.status()
        self.assertEqual(metrics["active_runs"], 2)
        self.assertEqual(metrics["waiting_runs"], 0)

        for client in clients.values():
            client.release.set()
        for thread in threads:
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
        self.assertEqual(manager.status()["active_runs"], 0)

    def test_settings_read_concurrency_environment(self):
        with patch.dict(
            os.environ,
            {
                "WEBCHAT_DATA_DIR": str(
                    tempfile.mkdtemp(prefix="pi-config-data-")
                ),
                "WEBCHAT_PI_AGENT_MAX_CONCURRENT": "3",
                "WEBCHAT_PI_AGENT_QUEUE_TIMEOUT": "7.5",
            },
        ):
            settings = Settings.from_env()
            self.assertEqual(settings.pi_agent_max_concurrent, 3)
            self.assertEqual(settings.pi_agent_queue_timeout, 7.5)

    def test_agent_maps_busy_to_graceful_stop_and_sse_status(self):
        manager = BusyPiManager()
        runner = AgentRunner(
            self.settings(
                pi_agent_max_concurrent=2,
                pi_agent_queue_timeout=0.01,
                pi_agent_route_mode="direct",
            ),
            sandbox=None,
            pi_agent_manager=manager,
        )
        statuses: list[tuple[str, str]] = []
        answer = runner._run_pi_agent(
            question="hello",
            result={"hits": [{"doc_title": "docs", "text": "evidence"}]},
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
        self.assertEqual(answer.answer, "pi 并发排队超时")
        self.assertEqual(answer.meta["answer_mode"], "pi_busy")
        self.assertTrue(answer.meta["concurrency"]["busy"])
        self.assertIn(
            ("pi 排队中（2/2）", "等待全局 pi 执行槽位"),
            statuses,
        )
        self.assertIn(
            ("pi 并发排队超时", "等待全局 pi 执行槽位超时"),
            statuses,
        )
        self.assertEqual(len(statuses), 3)


if __name__ == "__main__":
    unittest.main()
