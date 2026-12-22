"""Tests for container-level idle recycling in the pi agent manager."""

from __future__ import annotations

import threading
import time
import unittest
from types import SimpleNamespace

from webchat.pi_agent import PiAgentManager, PiRunResult, PiUsage


class FakeRuntime:
    """Minimal stand-in for the container runtime (ensure/start/stop)."""

    def __init__(self) -> None:
        self.state = "running"
        self.ensures: list[str] = []
        self.stops: list[str] = []
        self.execs: list[tuple[str, list[str]]] = []

    def ensure(self, key: str):
        self.ensures.append(key)
        self.state = "running"
        return SimpleNamespace(
            key=key,
            name=f"xh-pi-{key}",
            container_id=f"id-{key}",
            volume=f"vol-{key}",
            image="xinghuan/pi-agent:test",
            state="running",
        )

    def start(self, key: str):
        self.ensures.append(key)
        self.state = "running"
        return SimpleNamespace(key=key, name=f"xh-pi-{key}", state="running")

    def stop(self, key: str):
        self.stops.append(key)
        self.state = "exited"
        return SimpleNamespace(key=key, name=f"xh-pi-{key}", state="exited")

    def exec(self, key: str, command, **_kwargs):
        self.execs.append((key, list(command)))
        self.state = "running"
        return SimpleNamespace(returncode=0, stdout="", stderr="")


class FakeContainerClient:
    """Fake resident pi RPC client that dies with its container."""

    def __init__(self, runtime: FakeRuntime, key: str, session_id: str) -> None:
        self.runtime = runtime
        self.key = key
        self.session_id = session_id
        self.starts = 0
        self.prompts = 0
        self.closes = 0
        self.entered = threading.Event()
        self.release = threading.Event()
        self.block = False

    def start(self):
        self.starts += 1
        self.runtime.ensure(self.key)
        return {"sessionId": self.session_id, "sessionFile": "/workspace/pi-sessions/s.jsonl"}

    def prompt(self, message, *, timeout=None, on_event=None):
        if self.runtime.state != "running":
            raise AssertionError("prompt issued while the container is stopped")
        self.prompts += 1
        if self.block:
            self.entered.set()
            self.release.wait(timeout=5)
        return PiRunResult(
            text=message,
            events=[],
            usage=PiUsage(total_tokens=3),
            session_id=self.session_id,
            session_file="/workspace/pi-sessions/s.jsonl",
        )

    def close(self, *, force=False):
        self.closes += 1
        return 0


class PiContainerIdleTest(unittest.TestCase):
    def build(self, **settings_overrides):
        runtime = FakeRuntime()
        clients: list[FakeContainerClient] = []

        def factory(user_id: str, conversation_id: str):
            client = FakeContainerClient(
                runtime,
                f"user:{user_id}",
                PiAgentManager.session_id(user_id, conversation_id),
            )
            clients.append(client)
            return client

        values = {
            "sandbox": "docker",
            "pi_agent_enabled": True,
            "pi_agent_restart_attempts": 1,
            "pi_agent_restart_backoff_seconds": 0.0,
            "pi_agent_idle_close_seconds": 1800,
            "pi_agent_max_concurrent": 4,
            "pi_agent_queue_timeout": 1.0,
            "pi_container_idle_stop": True,
        }
        values.update(settings_overrides)
        manager = PiAgentManager(
            SimpleNamespace(**values),
            runtime=runtime,
            client_factory=factory,
            sleep=lambda _s: None,
        )
        return manager, runtime, clients

    def test_idle_reap_stops_container_after_closing_rpc_process(self):
        manager, runtime, clients = self.build()
        manager.run_prompt(user_id="u1", conversation_id="c1", prompt="hello")
        self.assertEqual(runtime.ensures, ["user:u1"])
        self.assertEqual(runtime.stops, [])

        summary = manager.reap_idle(max_idle_seconds=100, now=2_000_000_000)

        self.assertEqual(summary, {"closed": 1, "container_stopped": 1})
        self.assertEqual(clients[0].closes, 1)
        self.assertEqual(runtime.stops, ["user:u1"])
        self.assertEqual(runtime.state, "exited")
        self.assertEqual(manager.status()["sessions"], 0)

    def test_active_session_for_same_user_prevents_container_stop(self):
        manager, runtime, clients = self.build()
        manager.run_prompt(user_id="u1", conversation_id="c1", prompt="idle one")

        # Second conversation of the same user keeps running while c1 goes stale:
        # its key lock is held for the whole run, so c1's reap must not stop the
        # user's container.
        original_factory = manager._external_client_factory

        def block_factory(user_id: str, conversation_id: str):
            client = original_factory(user_id, conversation_id)
            client.block = True
            return client

        manager._external_client_factory = block_factory
        thread = threading.Thread(
            target=lambda: manager.run_prompt(
                user_id="u1", conversation_id="c2", prompt="busy"
            )
        )
        thread.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not any(c.entered.is_set() for c in clients):
            time.sleep(0.001)
        self.assertTrue(clients[-1].entered.is_set(), "active run did not start")

        summary = manager.reap_idle(max_idle_seconds=0.0, now=time.time() + 3600)
        self.assertEqual(summary, {"closed": 1})
        self.assertEqual(runtime.stops, [], "container stopped under an active session")
        self.assertEqual(runtime.state, "running")

        clients[-1].release.set()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())

    def test_request_after_stop_recreates_container_and_resumes_session(self):
        manager, runtime, clients = self.build()
        first = manager.run_prompt(user_id="u1", conversation_id="c1", prompt="one")
        manager.reap_idle(max_idle_seconds=100, now=2_000_000_000)
        self.assertEqual(runtime.stops, ["user:u1"])
        self.assertEqual(runtime.state, "exited")

        second = manager.run_prompt(user_id="u1", conversation_id="c1", prompt="two")

        self.assertEqual(second.session_id, first.session_id)
        self.assertEqual(runtime.ensures, ["user:u1", "user:u1"])
        self.assertEqual(runtime.state, "running")
        self.assertEqual(len(clients), 2)
        self.assertEqual(clients[1].starts, 1)
        self.assertEqual(clients[1].prompts, 1)

    def test_container_idle_stop_can_be_disabled(self):
        manager, runtime, clients = self.build(pi_container_idle_stop=False)
        manager.run_prompt(user_id="u1", conversation_id="c1", prompt="hello")
        summary = manager.reap_idle(max_idle_seconds=100, now=2_000_000_000)
        self.assertEqual(summary, {"closed": 1})
        self.assertEqual(runtime.stops, [])
        self.assertEqual(clients[0].closes, 1)

    def test_container_idle_stop_skipped_without_runtime(self):
        manager, _runtime, _clients = self.build()
        local = PiAgentManager(
            SimpleNamespace(sandbox="local", pi_agent_enabled=True),
            client_factory=manager._external_client_factory,
            sleep=lambda _s: None,
        )
        local.run_prompt(user_id="u1", conversation_id="c1", prompt="hello")
        summary = local.reap_idle(max_idle_seconds=100, now=2_000_000_000)
        self.assertEqual(summary, {"closed": 1})

    def test_container_stop_failure_does_not_break_reaper(self):
        manager, runtime, _clients = self.build()
        manager.run_prompt(user_id="u1", conversation_id="c1", prompt="hello")

        def boom(_key: str):
            raise RuntimeError("docker stop failed")

        runtime.stop = boom  # type: ignore[assignment]
        summary = manager.reap_idle(max_idle_seconds=100, now=2_000_000_000)
        self.assertEqual(summary, {"closed": 1})


if __name__ == "__main__":
    unittest.main()
