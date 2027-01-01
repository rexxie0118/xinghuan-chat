"""selfiter eval gate：工具类改动必须自带可执行验收场景（闸门 4.5）。"""

from __future__ import annotations

import unittest
from pathlib import Path

from webchat.selfiter import (
    TaskSpec,
    _porcelain_paths,
    eval_gate_check,
)


class EvalGateCheckTest(unittest.TestCase):
    def test_non_tool_changes_pass(self):
        ok, reason = eval_gate_check(["webchat/main.py", "README.md"])
        self.assertTrue(ok)
        self.assertEqual(reason, "")

    def test_tool_change_without_acceptance_fails(self):
        ok, reason = eval_gate_check(
            ["webchat/tools.py", "scripts/xh-newcli", "webchat/main.py"]
        )
        self.assertFalse(ok)
        self.assertIn("缺验收场景", reason)
        self.assertIn("webchat/tools.py", reason)
        self.assertIn("scripts/xh-newcli", reason)

    def test_tool_change_with_test_passes(self):
        ok, reason = eval_gate_check(
            ["webchat/tools.py", "webchat/tests/test_code_mode.py"]
        )
        self.assertTrue(ok, reason)
        self.assertEqual(reason, "")

    def test_tool_change_with_evals_passes(self):
        ok, reason = eval_gate_check(
            ["scripts/xh-newcli", "webchat/evals_v2.py"]
        )
        self.assertTrue(ok, reason)

    def test_skill_md_counts_as_tool_change(self):
        ok, reason = eval_gate_check(
            ["webchat/skills/generated/demo/SKILL.md"]
        )
        self.assertFalse(ok)

    def test_slow_dir_counts_as_acceptance(self):
        # 目录即规则：webchat/tests_slow/ 慢测试同样算验收场景
        ok, reason = eval_gate_check(
            ["webchat/tools.py", "webchat/tests_slow/test_api.py"]
        )
        self.assertTrue(ok, reason)

    def test_memory_evals_count_as_acceptance(self):
        ok, reason = eval_gate_check(
            ["webchat/skills/generated/demo/SKILL.md", "webchat/memory_evals.py"]
        )
        self.assertTrue(ok, reason)

    def test_porcelain_paths_parses_status_and_rename(self):
        porcelain = (
            "M  webchat/tools.py\n"
            "?? webchat/tests/test_new.py\n"
            'R  scripts/xh-old -> scripts/xh-new\n'
            "A  webchat/skills/generated/x/SKILL.md\n"
        )
        paths = _porcelain_paths(porcelain)
        self.assertIn("webchat/tools.py", paths)
        self.assertIn("webchat/tests/test_new.py", paths)
        self.assertIn("scripts/xh-old", paths)
        self.assertIn("scripts/xh-new", paths)
        self.assertIn("webchat/skills/generated/x/SKILL.md", paths)


class PromptRequirementTest(unittest.TestCase):
    def test_build_prompt_contains_eval_requirement(self):
        from webchat.selfiter import PiImplementerBackend

        backend = PiImplementerBackend(settings=None)
        prompt = backend._build_prompt(
            Path("/tmp/wt"), TaskSpec(task_id="t1", title="标题"), settings=None
        )
        self.assertIn("验收场景", prompt)
        self.assertIn("webchat/tests/test_*", prompt)


if __name__ == "__main__":
    unittest.main()
