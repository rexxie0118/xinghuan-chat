"""Tests for pi extensions wiring: argv, container sync, event-log ingestion."""

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from webchat.pi_agent import PiAgentConfig, PiRpcClient
from webchat.pi_extensions import (
    CONTAINER_EXTENSION_DIR,
    CONTAINER_FILES,
    LOCAL_FILES,
    SOURCE_DIR,
    local_extension_paths,
    parse_event_lines,
    record_events,
    sync_container_extensions,
)


class FakeAudit:
    def __init__(self):
        self.records: list[dict] = []

    def record(self, **kwargs):
        self.records.append(kwargs)


class FakeRuntime:
    def __init__(self):
        self.calls: list[dict] = []

    def exec(self, key, command, *, timeout=30, user=None, **kwargs):
        self.calls.append({"key": key, "command": command, "user": user})
        return SimpleNamespace(stdout="", stderr="", returncode=0)


class PiExtensionsTest(unittest.TestCase):
    def test_extension_sources_exist(self):
        for name in LOCAL_FILES:
            path = SOURCE_DIR / name
            self.assertTrue(path.exists(), name)
            text = path.read_text(encoding="utf-8")
            self.assertIn("export default function", text)
        gate = (SOURCE_DIR / "permission_gate.ts").read_text(encoding="utf-8")
        self.assertIn("tool_call", gate)
        self.assertIn("block: true", gate)
        tools = (SOURCE_DIR / "xinghuan_tools.ts").read_text(encoding="utf-8")
        for tool_name in ("xh_vault_search", "xh_kb_search", "xh_time"):
            self.assertIn(tool_name, tools)

    def test_local_extension_paths_respect_setting(self):
        paths = local_extension_paths(SimpleNamespace(pi_agent_extensions="1"))
        self.assertEqual(len(paths), len(LOCAL_FILES))
        self.assertTrue(all(Path(p).exists() for p in paths))
        off = local_extension_paths(SimpleNamespace(pi_agent_extensions="0"))
        self.assertEqual(off, [])

    def test_build_argv_adds_explicit_extension_flags(self):
        config = PiAgentConfig(command="pi", extensions=("/repo/a.ts", "/repo/b.ts"))
        argv = PiRpcClient.build_argv(config, resolve_host_binary=False)
        joined = " ".join(argv)
        self.assertIn("--no-extensions", joined)
        self.assertIn("-e /repo/a.ts", joined)
        self.assertIn("-e /repo/b.ts", joined)
        self.assertLess(argv.index("-e"), len(argv))

    def test_extra_env_passed_to_process(self):
        captured = {}

        def factory(argv, cwd, env):
            captured["env"] = env
            raise RuntimeError("stop after capture")

        config = PiAgentConfig(
            command="pi",
            extra_env=(("XH_PI_EVENT_LOG", "/tmp/pi_events.jsonl"), ("XH_REPO_ROOT", "/repo")),
        )
        client = PiRpcClient(config, process_factory=factory)
        with self.assertRaises(Exception):
            client.start()
        self.assertEqual(captured["env"].get("XH_PI_EVENT_LOG"), "/tmp/pi_events.jsonl")
        self.assertEqual(captured["env"].get("XH_REPO_ROOT"), "/repo")

    def test_sync_container_extensions_writes_files(self):
        runtime = FakeRuntime()
        paths = sync_container_extensions(runtime, "user:u1")
        self.assertEqual(len(paths), len(CONTAINER_FILES))
        self.assertEqual(len(runtime.calls), len(CONTAINER_FILES))
        joined = " ".join(" ".join(c["command"]) for c in runtime.calls)
        expected = base64.b64encode(
            (SOURCE_DIR / CONTAINER_FILES[0]).read_bytes()
        ).decode("ascii")
        self.assertIn(expected[:40], joined)
        for path in paths:
            self.assertTrue(path.startswith(CONTAINER_EXTENSION_DIR))

    def test_sync_container_extensions_degrades_on_error(self):
        class BrokenRuntime:
            def exec(self, *a, **kw):
                raise RuntimeError("docker down")

        self.assertEqual(sync_container_extensions(BrokenRuntime(), "k"), [])

    def test_parse_event_lines_incremental(self):
        lines = [
            json.dumps({"type": "tool_call", "tool": "bash", "input_summary": "ls"}),
            "not-json",
            json.dumps({"type": "tool_blocked", "tool": "bash", "reason": "危险"}),
        ]
        text = "\n".join(lines) + "\n"
        events, next_line = parse_event_lines(text, 0)
        self.assertEqual(len(events), 2)
        self.assertEqual(next_line, 3)
        # second read from offset: nothing new
        events2, next_line2 = parse_event_lines(text, next_line)
        self.assertEqual(events2, [])
        self.assertEqual(next_line2, 3)
        # append one line -> only the new one is returned
        text2 = text + json.dumps({"type": "agent_end", "messages": 2}) + "\n"
        events3, _ = parse_event_lines(text2, next_line)
        self.assertEqual([e["type"] for e in events3], ["agent_end"])

    def test_record_events_writes_audit_rows(self):
        audit = FakeAudit()
        events = [
            {"type": "tool_call", "tool": "bash", "input_summary": "ls -la"},
            {"type": "tool_blocked", "tool": "bash", "reason": "危险", "input_summary": "rm -rf /"},
            {"type": "tool_result", "tool": "bash", "is_error": True, "output_summary": "boom"},
            {"type": "agent_end", "messages": 3},
            {"type": "unknown"},
        ]
        count = record_events(audit, events, user_id="u1", conversation_id="c1")
        self.assertEqual(count, 4)
        self.assertEqual([r["event_type"] for r in audit.records], ["pi_tool"] * 4)
        self.assertEqual(audit.records[1]["status"], "blocked")
        self.assertEqual(audit.records[1]["metadata"]["reason"], "危险")
        self.assertEqual(audit.records[2]["status"], "error")

    def test_read_event_log_uses_reader(self):
        client = PiRpcClient(PiAgentConfig(), event_log_reader=lambda: "x\n")
        self.assertEqual(client.read_event_log(), "x\n")

        def boom():
            raise RuntimeError("io")

        client2 = PiRpcClient(PiAgentConfig(), event_log_reader=boom)
        self.assertEqual(client2.read_event_log(), "")


if __name__ == "__main__":
    unittest.main()
