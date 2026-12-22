"""Tests for the minimal pi RPC JSONL client."""

from __future__ import annotations

import json
import queue
import subprocess
import unittest
from unittest import mock

from webchat.pi_agent import (
    LocalPiProcess,
    PiAgentConfig,
    PiProcessError,
    PiProtocolError,
    PiQuotaExceeded,
    PiRunResult,
    PiRpcClient,
    PiTimeoutError,
    PiUsage,
    PiAgentManager,
    container_exec_argv,
)


class FakePiProcess:
    def __init__(self, script):
        self.script = list(script)
        self.commands: list[dict] = []
        self.pending_records: list[str] = []
        self.closed = False
        self.killed = False

    def write_line(self, line: str) -> None:
        if self.closed:
            raise PiProcessError("stdin closed")
        command = json.loads(line)
        self.commands.append(command)
        matched = []
        for record in self.script:
            # A record may be linked to command type for scripted responses.
            if record.get("_on") in (None, command.get("type")):
                matched.append(record)
        for record in matched:
            self.script.remove(record)
            if record.get("_bad"):
                self.pending_records.append("not-json\n")
            else:
                output = {key: value for key, value in record.items() if not key.startswith("_")}
                if output.get("id") == "@id":
                    output["id"] = command.get("id")
                self.pending_records.append(json.dumps(output, ensure_ascii=False) + "\n")

    def read_line(self, timeout: float):
        return self.pending_records.pop(0) if self.pending_records else None

    def is_running(self) -> bool:
        return not self.closed

    def stderr_tail(self) -> str:
        return "fake stderr"

    def close(self, *, force: bool = False) -> int:
        self.closed = True
        self.killed = force
        return 0


def client(script):
    proc = FakePiProcess(script)
    config = PiAgentConfig(
        command="/fake/pi",
        cwd="/tmp",
        session_dir="/tmp/pi-sessions",
        session_id="pi-session-1",
    )
    return PiRpcClient(config, process_factory=lambda *_: proc), proc


class PiRpcClientTest(unittest.TestCase):
    def test_argv_is_minimal_and_resume_capable(self):
        config = PiAgentConfig(
            command="pi",
            cwd="/tmp/work",
            session_dir="/tmp/sessions",
            session_id="abc123",
        )
        argv = PiRpcClient.build_argv(config)
        joined = " ".join(argv)
        self.assertTrue(argv[0].endswith("pi"))
        self.assertIn("--mode rpc", joined)
        self.assertIn("--session-dir /tmp/sessions", joined)
        self.assertIn("--session-id abc123", joined)
        self.assertIn("--tools read,edit,write,bash", joined)
        self.assertIn("--no-extensions", joined)
        self.assertIn("--no-context-files", joined)

    def test_container_argv_keeps_absolute_pi_path_without_host_lookup(self):
        config = PiAgentConfig(
            command="/usr/local/bin/pi",
            cwd="/workspace/sessions/c1",
            session_dir="/workspace/pi-sessions",
            session_id="pi-container-1",
        )
        argv = PiRpcClient.build_argv(config, resolve_host_binary=False)
        self.assertEqual(argv[0], "/usr/local/bin/pi")
        self.assertIn("--mode", argv)
        self.assertIn("rpc", argv)
        self.assertIn("--session-dir", argv)

    def test_workspace_session_dir_does_not_mkdir_on_host(self):
        script = [
            {"_on": "get_state", "type": "response", "id": "@id", "success": True,
             "data": {"sessionId": "pi-container-1", "sessionFile": "/workspace/pi-sessions/x.jsonl"}},
        ]
        proc = FakePiProcess(script)
        config = PiAgentConfig(
            command="/usr/local/bin/pi",
            cwd="/workspace/sessions/c1",
            session_dir="/workspace/pi-sessions",
            session_id="pi-container-1",
        )
        client = PiRpcClient(config, process_factory=lambda *_: proc)
        with mock.patch("webchat.pi_agent.Path.mkdir") as host_mkdir:
            state = client.start()
        self.assertEqual(state["sessionId"], "pi-container-1")
        host_mkdir.assert_not_called()
        self.assertTrue(proc.commands[0]["type"] == "get_state")
        client.close()

    def test_prompt_collects_delta_settled_usage_and_text(self):
        script = [
            {"_on": "get_state", "type": "response", "id": "@id", "success": True,
             "data": {"sessionId": "pi-session-1", "sessionFile": "/tmp/session.jsonl"}},
            {"_on": "prompt", "type": "response", "id": "@id", "success": True,
             "data": {"disposition": "started"}},
            {
                "type": "message_update",
                "usage": {"input": 10, "output": 2, "cacheRead": 3, "cacheWrite": 4,
                          "totalTokens": 12, "cost": {"total": 0.012}},
                "assistantMessageEvent": {"type": "text_delta", "delta": "hello "},
            },
            {
                "type": "message_end",
                "usage": {"input": 10, "output": 4, "cacheRead": 3, "cacheWrite": 4,
                          "totalTokens": 14, "cost": {"total": 0.02}},
                "message": {
                    "role": "assistant", "provider": "deepseek", "model": "deepseek-chat",
                    "content": [{"type": "text", "text": "hello world"}],
                },
            },
            {"type": "agent_settled", "aborted": False},
        ]
        rpc, proc = client(script)
        rpc.process = proc
        rpc.state = {"sessionId": "pi-session-1", "sessionFile": "/tmp/session.jsonl"}
        result = rpc.prompt("Say only: hello world", timeout=1)
        self.assertEqual(result.text, "hello world")
        self.assertFalse(result.aborted)
        self.assertEqual(result.session_id, "pi-session-1")
        assert result.usage is not None
        self.assertEqual(result.usage.input_tokens, 10)
        self.assertEqual(result.usage.output_tokens, 4)
        self.assertEqual(result.usage.total_tokens, 14)
        self.assertEqual(result.usage.cost_total, 0.02)
        event_types = [event["type"] for event in result.events]
        self.assertEqual(event_types, ["message_update", "message_end", "agent_settled"])
        prompt_commands = [command for command in proc.commands if command["type"] == "prompt"]
        self.assertEqual(len(prompt_commands), 1)
        self.assertEqual(prompt_commands[0]["message"], "Say only: hello world")

    def test_handled_prompt_does_not_wait_for_settled(self):
        script = [
            {"_on": "prompt", "type": "response", "id": "@id", "success": True,
             "data": {"disposition": "handled"}},
        ]
        rpc, _proc = client(script)
        rpc.process = _proc
        result = rpc.prompt("/no-model-work", timeout=1)
        self.assertEqual(result.text, "")
        self.assertIsNone(result.usage)

    def test_malformed_jsonl_is_protocol_error(self):
        proc = FakePiProcess([])
        proc.pending_records.append("not-json\n")
        rpc = PiRpcClient(PiAgentConfig(), process_factory=lambda *_: proc)
        rpc.process = proc
        with self.assertRaises(PiProtocolError):
            rpc.prompt("hello", timeout=1)

    def test_empty_stdout_when_running_is_timeout(self):
        proc = FakePiProcess([])
        rpc = PiRpcClient(PiAgentConfig(), process_factory=lambda *_: proc)
        rpc.process = proc
        with self.assertRaises(PiTimeoutError):
            rpc.prompt("hello", timeout=0.01)

    def test_extension_dialog_is_cancelled(self):
        script = [
            {"_on": "prompt", "type": "response", "id": "@id", "success": True,
             "data": {"disposition": "started"}},
            {"type": "extension_ui_request", "id": "dialog-1", "method": "confirm",
             "title": "Danger?", "message": "Run it?"},
            {"type": "agent_settled", "aborted": False},
        ]
        rpc, proc = client(script)
        rpc.process = proc
        result = rpc.prompt("hello", timeout=1)
        responses = [command for command in proc.commands if command["type"] == "extension_ui_response"]
        self.assertEqual(responses, [{"type": "extension_ui_response", "id": "dialog-1", "cancelled": True}])
        self.assertFalse(result.aborted)

    def test_usage_ignores_invalid_values(self):
        usage = PiUsage.from_event(
            {"input": -1, "output": "x", "cacheRead": 1, "cacheWrite": 2,
             "totalTokens": 3, "cost": {"total": "bad"}},
            {"message": {"provider": "deepseek", "model": "deepseek-chat"}},
        )
        self.assertEqual(usage.input_tokens, 0)
        self.assertEqual(usage.output_tokens, 0)
        self.assertEqual(usage.cache_read_tokens, 1)
        self.assertEqual(usage.total_tokens, 3)
        self.assertEqual(usage.cost_total, 0.0)
        self.assertEqual(usage.provider, "deepseek")




class FakeManagedClient:
    def __init__(self, session_id: str, failures=None):
        self.session_id = session_id
        self.starts = 0
        self.prompts = 0
        self.closes = 0
        self.failures = list(failures or [])
        self.events_seen = []

    def start(self):
        self.starts += 1
        self.state = {"sessionId": self.session_id, "sessionFile": "/tmp/session.jsonl"}
        return self.state

    def prompt(self, message, *, timeout=None, on_event=None):
        self.prompts += 1
        if self.failures:
            raise self.failures.pop(0)
        events = [
            {
                "type": "message_update",
                "assistantMessageEvent": {"type": "text_delta", "delta": "hello"},
            },
            {"type": "agent_settled", "aborted": False},
        ]
        if on_event is not None:
            for event in events:
                on_event(event)
                self.events_seen.append(event)
        return PiRunResult(
            text="hello",
            events=events,
            usage=PiUsage(total_tokens=7),
            session_id=self.session_id,
            session_file="/tmp/session.jsonl",
        )

    def close(self, *, force=False):
        self.closes += 1
        return 0


class PiAgentManagerTest(unittest.TestCase):
    def manager(self, clients, failures=None, attempts=3, backoff=0.0, failures_per_client=False):
        from types import SimpleNamespace

        made: list[FakeManagedClient] = []
        counters = {"next": 0}

        def factory(user_id, conversation_id):
            session_id = PiAgentManager.session_id(user_id, conversation_id)
            failures_for_client = [] if (not failures_per_client and counters["next"]) else list(failures or [])
            client = FakeManagedClient(session_id, failures_for_client)
            counters["next"] += 1
            made.append(client)
            clients.append(client)
            return client

        settings = SimpleNamespace(
            sandbox="local",
            pi_agent_restart_attempts=attempts,
            pi_agent_restart_backoff_seconds=backoff,
            pi_agent_idle_close_seconds=60,
            pi_agent_enabled=True,
        )
        sleeps: list[float] = []
        manager = PiAgentManager(
            settings,
            client_factory=factory,
            sleep=lambda seconds: sleeps.append(seconds),
        )
        return manager, made, sleeps

    def test_reuses_resident_process_and_forwards_events(self):
        clients: list[FakeManagedClient] = []
        manager, made, _sleeps = self.manager(clients)
        seen = []
        first = manager.run_prompt(
            user_id="u1", conversation_id="c1", prompt="one", on_event=seen.append
        )
        second = manager.run_prompt(user_id="u1", conversation_id="c1", prompt="two")
        self.assertEqual(first.text, "hello")
        self.assertEqual([event["type"] for event in seen], ["message_update", "agent_settled"])
        self.assertEqual(len(made), 1)
        self.assertEqual(made[0].starts, 1)
        self.assertEqual([client.prompts for client in made], [2])
        self.assertEqual(first.session_id, second.session_id)

    def test_crash_restarts_and_resumes_same_session(self):
        clients: list[FakeManagedClient] = []
        failure = PiProcessError("process exited")
        manager, made, sleeps = self.manager(clients, failures=[failure], backoff=0.25)
        result = manager.run_prompt(user_id="u1", conversation_id="c1", prompt="retry")
        self.assertEqual(len(made), 2)
        self.assertEqual(made[0].closes, 1)
        self.assertEqual(made[1].prompts, 1)
        self.assertEqual(made[0].session_id, made[1].session_id)
        self.assertEqual(sleeps, [0.25])
        self.assertEqual(result.text, "hello")

    def test_exhausted_restart_raises_after_backoff(self):
        clients: list[FakeManagedClient] = []
        failure = PiProcessError("process exited")
        manager, made, sleeps = self.manager(
            clients, failures=[failure, failure, failure], attempts=3, backoff=0.5, failures_per_client=True
        )
        with self.assertRaises(PiProcessError):
            manager.run_prompt(user_id="u1", conversation_id="c1", prompt="retry")
        self.assertEqual(len(made), 3)
        self.assertEqual(sleeps, [0.5, 1.0])

    def test_idle_reaper_closes_only_stale_sessions(self):
        clients: list[FakeManagedClient] = []
        manager, made, _sleeps = self.manager(clients)
        manager.run_prompt(user_id="u1", conversation_id="c1", prompt="warm")
        summary = manager.reap_idle(max_idle_seconds=100, now=2_000_000_000)
        self.assertEqual(summary, {"closed": 1})
        self.assertEqual(made[0].closes, 1)
        self.assertEqual(manager.status()["sessions"], 0)

    def test_container_exec_argv_contains_env_and_workdir(self):
        command = container_exec_argv(
            binary="container",
            container_id="xh-rt-test",
            argv=["/usr/local/bin/pi", "--mode", "rpc"],
            env={"DEEPSEEK_API_KEY": "runtime-only"},
            workdir="/workspace/sessions/c1",
        )
        self.assertEqual(
            command,
            [
                "container", "exec", "-i", "-e", "DEEPSEEK_API_KEY=runtime-only",
                "-w", "/workspace/sessions/c1", "xh-rt-test",
                "/usr/local/bin/pi", "--mode", "rpc",
            ],
        )


class ContainerPiProcessFactoryTest(unittest.TestCase):
    def test_factory_builds_container_exec_and_keeps_secret_out_of_host_env(self):
        import os
        from types import SimpleNamespace

        from webchat.pi_agent import ContainerPiProcessFactory, PopenPiProcess

        out_r, out_w = os.pipe()
        err_r, err_w = os.pipe()
        stdin_r, stdin_w = os.pipe()
        captured = {}

        class FakeRawProcess:
            def __init__(self):
                self.stdin = os.fdopen(stdin_w, "wb")
                self.stdout = os.fdopen(out_r, "rb")
                self.stderr = os.fdopen(err_r, "rb")
                self.terminated = False
                self.returncode = 0

            def poll(self):
                return self.returncode

            def terminate(self):
                self.terminated = True

            def kill(self):
                self.terminated = True

            def wait(self, timeout=None):
                try:
                    self.stdout.close()
                    self.stderr.close()
                except OSError:
                    pass
                return 0

        def fake_popen(command, *, cwd=None, env=None, **kwargs):
            os.close(out_w)
            os.close(err_w)
            os.close(stdin_r)
            captured.update(command=command, cwd=cwd, env=env, popen_kwargs=kwargs)
            return FakeRawProcess()

        runtime = SimpleNamespace(
            ensure=lambda _key: SimpleNamespace(
                state="running", container_id="xh-rt-test", name="xh-rt-test"
            )
        )
        factory = ContainerPiProcessFactory(runtime, "user:1", binary="docker", user="10001:10001", popen_factory=fake_popen)
        process = factory(
            ["/usr/local/bin/pi", "--mode", "rpc"],
            "/workspace/sessions/c1",
            {"DEEPSEEK_API_KEY": "runtime-only"},
        )
        self.assertIsInstance(process, PopenPiProcess)
        self.assertEqual(captured["command"][0], "docker")
        self.assertEqual(captured["command"][1], "exec")
        self.assertEqual(captured["command"][2], "-i")  # stdin stays attached for RPC
        self.assertEqual(captured["command"][3], "--user")
        self.assertEqual(captured["command"][4], "10001:10001")
        self.assertIn("-e", captured["command"])
        self.assertIn("DEEPSEEK_API_KEY=runtime-only", captured["command"])
        self.assertEqual(captured["cwd"], None)
        # The docker CLI runs with host identity (context/socket resolution);
        # container-side env is carried by -e flags, never the host popen env.
        self.assertEqual(captured["env"], {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/root"),
            **{k: os.environ[k] for k in ("DOCKER_HOST", "DOCKER_CONTEXT") if os.environ.get(k)},
        })
        self.assertNotIn("DEEPSEEK_API_KEY", captured["env"])
        self.assertEqual(captured["popen_kwargs"]["stdin"], subprocess.PIPE)
        self.assertEqual(captured["popen_kwargs"]["stdout"], subprocess.PIPE)
        self.assertEqual(captured["popen_kwargs"]["stderr"], subprocess.PIPE)
        self.assertEqual(captured["popen_kwargs"]["bufsize"], 0)
        process.close(force=True)


class PiUsageQuotaTest(unittest.TestCase):
    def settings(self, **overrides):
        from types import SimpleNamespace

        values = {
            "sandbox": "local",
            "pi_agent_restart_attempts": 3,
            "pi_agent_restart_backoff_seconds": 0.0,
            "pi_agent_idle_close_seconds": 1800,
            "pi_agent_enabled": True,
            "pi_agent_tools": "read,edit,write,bash",
            "pi_agent_quota_window_seconds": 86400,
            "pi_agent_max_total_tokens_per_window": 100,
            "pi_agent_max_cost_per_window_cny": 0.0,
            "pi_agent_max_run_tokens": 0,
            "pi_agent_output_reserve_tokens": 4000,
            "pi_agent_max_escalations": 1,
            "pi_agent_escalation_bonus_tokens": 100,
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def manager(self, settings, usage_store=None, audit=None, failures=None):
        clients: list[FakeManagedClient] = []

        def factory(user_id, conversation_id):
            client = FakeManagedClient(
                PiAgentManager.session_id(user_id, conversation_id),
                list(failures or []),
            )
            clients.append(client)
            return client

        manager = PiAgentManager(
            settings,
            client_factory=factory,
            sleep=lambda _seconds: None,
            usage_store=usage_store,
            audit=audit,
        )
        return manager, clients

    def test_persisted_quota_blocks_before_process_prompt(self):
        import tempfile
        from pathlib import Path

        from webchat.db import init_db
        from webchat.pi_usage import PiUsageStore

        path = Path(tempfile.mkdtemp(prefix="pi-usage-")) / "app.sqlite3"
        init_db(path)
        store = PiUsageStore(path)
        store.record(
            user_id="u1", conversation_id="c1", total_tokens=90,
            input_tokens=80, output_tokens=10,
        )
        manager, clients = self.manager(
            self.settings(pi_agent_max_total_tokens_per_window=100),
            usage_store=store,
        )
        with self.assertRaises(PiQuotaExceeded) as ctx:
            # The prompt estimate alone crosses the remaining 10-token quota.
            manager.run_prompt(
                user_id="u1", conversation_id="c1", prompt="x" * 500,
                estimated_prompt_tokens=20,
            )
        self.assertFalse(ctx.exception.decision["allowed"])
        self.assertEqual(len(clients), 0)
        self.assertEqual(store.summary("u1", window_seconds=86400)["runs"], 1)

    def test_completed_usage_is_persisted_then_blocks_next_run(self):
        import tempfile
        from pathlib import Path

        from webchat.db import init_db
        from webchat.pi_usage import PiUsageStore

        path = Path(tempfile.mkdtemp(prefix="pi-usage-")) / "app.sqlite3"
        init_db(path)
        store = PiUsageStore(path)
        clients = []

        def factory(user_id, conversation_id):
            client = FakeManagedClient(PiAgentManager.session_id(user_id, conversation_id))
            client.failures = []
            def prompt(message, *, timeout=None, on_event=None):
                client.prompts += 1
                if on_event is not None:
                    on_event({"type": "agent_settled", "aborted": False})
                client._last = "hello"
                client._last_usage = {"input": 80, "output": 20}
                return PiRunResult(
                    text="hello",
                    usage=PiUsage(input_tokens=100, output_tokens=20, total_tokens=120),
                    session_id=client.session_id,
                )
            client.prompt = prompt
            clients.append(client)
            return client

        manager = PiAgentManager(
            self.settings(pi_agent_max_total_tokens_per_window=100),
            client_factory=factory,
            sleep=lambda _seconds: None,
            usage_store=store,
        )
        with self.assertRaises(PiQuotaExceeded):
            manager.run_prompt(user_id="u1", conversation_id="c1", prompt="short")
        self.assertEqual(clients[0].prompts, 1)
        self.assertEqual(store.summary("u1", window_seconds=86400)["total_tokens"], 120)
        with self.assertRaises(PiQuotaExceeded):
            manager.run_prompt(user_id="u1", conversation_id="c1", prompt="short")

    def test_bash_commands_are_audited_and_redacted(self):
        import tempfile
        from pathlib import Path

        from webchat.db import init_db
        from webchat.observability import AuditLog

        path = Path(tempfile.mkdtemp(prefix="pi-audit-")) / "app.sqlite3"
        init_db(path)
        audit = AuditLog(path)
        manager, clients = self.manager(self.settings(), audit=audit)
        seen = []
        manager.run_prompt(
            user_id="u1",
            conversation_id="c1",
            prompt="run a command",
            on_event=seen.append,
        )
        events = audit.query(user_id="u1", event_type="pi_bash_command")
        # FakeManagedClient itself emits no tool events, so directly exercise the observer.
        observer = manager._observe_events(on_event=seen.append, user_id="u1", conversation_id="c1")
        observer({
            "type": "tool_execution_start", "toolName": "bash", "toolCallId": "call-1",
            "args": {"command": "export DEEPSEEK_API_KEY=supersecret && echo hello"},
        })
        events = audit.query(user_id="u1", event_type="pi_bash_command")
        self.assertEqual(len(events), 1)
        command = events[0]["metadata"]["command"]
        self.assertIn("DEEPSEEK_API_KEY=***", command)
        self.assertNotIn("supersecret", command)
        self.assertEqual(events[0]["metadata"]["tool_call_id"], "call-1")

    def test_escalation_budget_is_one_shot_and_accumulates(self):
        manager, _clients = self.manager(self.settings())
        first = manager.request_escalation_budget(user_id="u1", conversation_id="c1")
        second = manager.request_escalation_budget(user_id="u1", conversation_id="c1")
        self.assertTrue(first["allowed"])
        self.assertEqual(first["extra_tokens"], 100)
        self.assertFalse(second["allowed"])


class LocalPiProcessSpawnTest(unittest.TestCase):
    def test_real_local_process_round_trips_jsonl(self):
        """Regression: LocalPiProcess must construct a real subprocess, not only fakes."""
        import os
        import sys
        import tempfile

        child = (
            "import json,sys\n"
            "record=json.loads(sys.stdin.readline())\n"
            "record['type']='response'\n"
            "print(json.dumps(record,separators=(',',':')),flush=True)\n"
        )
        tmp = tempfile.mkdtemp(prefix="pi-local-spawn-")
        process = LocalPiProcess(
            [sys.executable, "-u", "-c", child],
            cwd=tmp,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp},
        )
        try:
            process.write_line('{"type":"get_state","id":"spawn-1"}')
            line = process.read_line(timeout=3)
            self.assertIsNotNone(line)
            record = json.loads(line or "{}")
            self.assertEqual(record["id"], "spawn-1")
            self.assertEqual(record["type"], "response")
        finally:
            process.close(force=True)
            process._proc.stdout.close()
            process._proc.stderr.close()


class PiEscalationPersistenceTest(unittest.TestCase):
    def settings(self, **overrides):
        from types import SimpleNamespace

        values = {
            "sandbox": "local",
            "pi_agent_restart_attempts": 3,
            "pi_agent_restart_backoff_seconds": 0.0,
            "pi_agent_idle_close_seconds": 1800,
            "pi_agent_enabled": True,
            "pi_agent_max_escalations": 1,
            "pi_agent_escalation_bonus_tokens": 100,
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def fake_manager(self, settings, usage_store=None, temp=None):
        clients: list[FakeManagedClient] = []

        def factory(user_id, conversation_id):
            client = FakeManagedClient(PiAgentManager.session_id(user_id, conversation_id))
            clients.append(client)
            return client

        manager = PiAgentManager(
            settings,
            client_factory=factory,
            sleep=lambda _seconds: None,
            usage_store=usage_store,
        )
        return manager, clients

    def test_once_per_conversation_cap_persists(self):
        import tempfile
        from pathlib import Path

        from webchat.db import init_db
        from webchat.pi_usage import PiUsageStore

        path = Path(tempfile.mkdtemp(prefix="pi-escalation-")) / "app.sqlite3"
        init_db(path)
        store = PiUsageStore(path)
        manager, _clients = self.fake_manager(self.settings(), usage_store=store)
        first = manager.request_escalation_budget(
            user_id="u1", conversation_id="c1", reason="step limit",
            mini_exit_status="LimitsExceeded", mini_tokens=220,
        )
        second = manager.request_escalation_budget(user_id="u1", conversation_id="c1")
        self.assertTrue(first["allowed"])
        self.assertTrue(first["persisted"])
        self.assertEqual(first["extra_tokens"], 100)
        self.assertFalse(second["allowed"])
        self.assertEqual(second["escalations"], 1)
        persisted = store.get_escalation("c1")
        self.assertEqual(persisted["reason"], "step limit")
        self.assertEqual(persisted["mini_tokens"], 220)
        # The cap applies to the same conversation even if manager memory resets.
        manager._escalations.clear()
        third = manager.request_escalation_budget(user_id="u1", conversation_id="c1")
        self.assertFalse(third["allowed"])

    def test_run_prompt_writes_local_handoff(self):
        import tempfile
        from pathlib import Path

        settings = self.settings(data_dir=Path(tempfile.mkdtemp(prefix="pi-handoff-manager-")))
        manager, clients = self.fake_manager(settings)
        result = manager.run_prompt(
            user_id="u1",
            conversation_id="c1",
            prompt="continue",
            handoff_brief="# Mini → Pi Handoff\n## 当前卡点\nstep limit",
        )
        self.assertEqual(result.text, "hello")
        path = Path(result.handoff_path)
        self.assertEqual(path.name, "HANDOFF.md")
        self.assertIn("step limit", path.read_text(encoding="utf-8"))
        self.assertEqual(clients[0].prompts, 1)

    def test_container_handoff_uses_workspace_exec(self):
        import tempfile
        from types import SimpleNamespace

        from webchat.sandbox.apple_runtime import RuntimeInfo

        calls = []

        class FakeRuntime:
            def ensure(self, key):
                return RuntimeInfo(key, "xh-rt", "xh-vol", "image", "running", "xh-rt")

            def exec(self, key, command, **kwargs):
                calls.append((key, command, kwargs))

        workspace_service = SimpleNamespace(
            ensure_workspace=lambda user_id, conversation_id: {
                "runtime_key": "user:1",
                "workspace_path": "/workspace/sessions/c1",
            }
        )
        settings = self.settings(sandbox="apple-container")
        manager = PiAgentManager(
            settings,
            workspace_service=workspace_service,
            runtime=FakeRuntime(),
            client_factory=lambda *_args: FakeManagedClient("pi-session"),
        )
        result = manager.write_handoff(
            user_id="1", conversation_id="c1", content="handoff brief"
        )
        self.assertEqual(result.path, "/workspace/sessions/c1/HANDOFF.md")
        key, command, kwargs = calls[0]
        self.assertEqual(key, "user:1")
        self.assertEqual(command[0], "sh")
        self.assertEqual(command[2][:6], "printf")
        self.assertIn("base64 -d > '/workspace/sessions/c1/HANDOFF.md'", command[2])
        self.assertEqual(kwargs["timeout"], 20)
        # The handoff file lives under a pi-owned workspace; root cannot chown
        # or write there once ALL capabilities are dropped except the init set.
        self.assertEqual(kwargs["user"], "10001:10001")
        self.assertNotIn("chown", command[2])


if __name__ == "__main__":
    unittest.main()
