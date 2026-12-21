"""Handoff brief generation from mini trajectory data."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from webchat.mini_agent import MiniAgentResult
from webchat.pi_handoff import build_handoff_brief, safe_heredoc


class PiHandoffTest(unittest.TestCase):
    def test_brief_extracts_task_success_failure_and_blocker(self):
        tmp = Path(tempfile.mkdtemp(prefix="pi-handoff-"))
        path = tmp / "trajectory.json"
        messages = [
            {"role": "user", "content": "任务：修复 tests/demo.py", "extra": {"task": True}},
            {"role": "assistant", "content": "```bash\ncat > /tmp/demo.py <<'EOF'\nprint('ok')\nEOF\n```"},
            {"role": "user", "content": "<returncode>0</returncode>\n<output>\nwritten</output>"},
            {"role": "assistant", "content": "```bash\npytest /tmp/demo.py\n```"},
            {"role": "user", "content": "<returncode>2</returncode>\n<output>\nassertion failed</output>"},
            {"role": "assistant", "content": "ESCALATE: needs a resident coding agent", "extra": {}},
        ]
        path.write_text(json.dumps({"messages": messages}), encoding="utf-8")
        result = MiniAgentResult(
            answer="", exit_status="EscalateRequested", trajectory_path=str(path),
            api_calls=2, total_tokens=230, escalation_reason="needs a resident coding agent",
        )
        brief = build_handoff_brief(
            question="修复 tests/demo.py", result=result,
            escalation_reason=result.escalation_reason, remaining_tokens=100000,
        )
        self.assertIn("修复 tests/demo.py", brief)
        self.assertIn("needs a resident coding agent", brief)
        self.assertIn("`pytest /tmp/demo.py` · exit=2", brief)
        self.assertIn("assertion failed", brief)
        self.assertIn("/tmp/demo.py", brief)
        self.assertIn("100000 tokens", brief)
        self.assertIn("mini_total_tokens=230", brief)

    def test_redacts_secrets_and_bounds_output(self):
        path = Path(tempfile.mkdtemp(prefix="pi-handoff-redact-")) / "trajectory.json"
        path.write_text(json.dumps({"messages": [
            {"role": "user", "content": "任务：echo secret", "extra": {"task": True}},
            {"role": "assistant", "content": "```bash\necho DEEPSEEK_API_KEY=supersecret123\n```"},
            {"role": "user", "content": "<returncode>0</returncode>\n<output>\nprinted</output>"},
        ]}), encoding="utf-8")
        result = MiniAgentResult(answer="", trajectory_path=str(path), total_tokens=5)
        brief = build_handoff_brief(
            question="echo secret", result=result, escalation_reason="threshold",
            remaining_tokens=1, max_brief_chars=200,
        )
        self.assertNotIn("supersecret123", brief)
        self.assertIn("DEEPSEEK_API_KEY=***", brief)
        self.assertLessEqual(len(brief), 200)

    def test_heredoc_safety(self):
        self.assertTrue(safe_heredoc("normal"))
        self.assertFalse(safe_heredoc("bad\nPI_HANDOFF_EOF\nrm -rf /"))

if __name__ == "__main__":
    unittest.main()
