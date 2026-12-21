"""自我迭代轨道测试：worktree 隔离 / 测试门禁 / 冒烟纯函数。

注意：run_track 的测试门禁会在 worktree 里重跑整个测试套件。
为避免 套件→开轨道→再跑套件 的无限递归，所有会真正开轨道的用例
都在 GATE_ENV（XINGHUAN_SELFITER_GATE=1）下自动跳过。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from webchat.selfiter import (
    REPO_ROOT,
    GATE_ENV,
    NoopImplementer,
    ScriptImplementer,
    TaskSpec,
    check_meta_payload,
    run_track,
)

IN_GATE = os.getenv(GATE_ENV) == "1"


def git(*args: str, cwd: Path = REPO_ROOT, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=check
    )


@unittest.skipIf(IN_GATE, "门禁内跳过（防止递归）")
class TrackTest(unittest.TestCase):
    def setUp(self) -> None:
        self.task_id = f"t-{self.id().rsplit('.', 1)[-1]}-{os.getpid()}"
        self.created_branches: list[str] = []

    def tearDown(self) -> None:
        for branch in self.created_branches:
            git("branch", "-D", branch, check=False)
        shutil.rmtree(REPO_ROOT / "webchat" / "data" / "selfiter", ignore_errors=True)

    def track(self, script: str = "", **kwargs):
        result = run_track(
            TaskSpec(task_id=self.task_id, title="轨道测试任务", instructions=""),
            implementer=ScriptImplementer(script) if script else NoopImplementer(),
            **kwargs,
        )
        branch = "selfiter/" + self.task_id
        self.created_branches.append(branch)
        return result, branch

    def test_happy_path_commits_on_branch_only(self):
        script = (
            "echo demo > demo_output.txt\n"
            "cat > webchat/tests/test_selfiter_demo.py <<'EOF2'\n"
            "from __future__ import annotations\n"
            "import unittest\n\n"
            "class DemoGateTest(unittest.TestCase):\n"
            "    def test_demo(self) -> None:\n"
            "        self.assertTrue(True)\n"
            "EOF2\n"
        )
        main_head_before = git("rev-parse", "HEAD").stdout.strip()
        result, branch = self.track(script, keep=False)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.phase, "committed")
        self.assertIn("OK", result.test_summary)
        # 分支存在且有 commit
        self.assertEqual(git("rev-parse", "--verify", branch, check=False).returncode, 0)
        self.assertNotEqual(result.commit, "")
        # worktree 目录已清理
        self.assertFalse(Path(result.worktree).exists())
        # 主仓库 HEAD 没动
        self.assertEqual(git("rev-parse", "HEAD").stdout.strip(), main_head_before)
        # 主工作区没有 demo 文件
        self.assertFalse((REPO_ROOT / "demo_output.txt").exists())

    def test_failing_test_destroys_track(self):
        script = (
            "cat > webchat/tests/test_selfiter_bad.py <<'EOF2'\n"
            "import unittest\n"
            "class BadTest(unittest.TestCase):\n"
            "    def test_bad(self) -> None:\n"
            "        self.fail('故意失败')\n"
            "EOF2\n"
        )
        result, branch = self.track(script, keep=False)
        self.assertFalse(result.ok)
        self.assertEqual(result.phase, "failed_test")
        self.assertIn("FAILED", result.test_summary)
        # 分支与 worktree 都已销毁
        self.assertNotEqual(git("rev-parse", "--verify", branch, check=False).returncode, 0)
        self.assertFalse(Path(result.worktree).exists())

    def test_noop_implementer_rejected(self):
        result, branch = self.track(script="")
        self.assertFalse(result.ok)
        self.assertEqual(result.phase, "failed_impl")
        self.assertIn("没有产生任何改动", result.error)

    def test_dirty_main_repo_aborts(self):
        sentinel = REPO_ROOT / "_selfiter_dirty_probe.tmp"
        sentinel.write_text("dirty", encoding="utf-8")
        try:
            result = run_track(
                TaskSpec(task_id=self.task_id, title="脏仓库"),
                implementer=NoopImplementer(),
            )
            self.created_branches.append("selfiter/" + self.task_id)
            self.assertFalse(result.ok)
            self.assertEqual(result.phase, "aborted")
            self.assertIn("未提交改动", result.error)
        finally:
            sentinel.unlink(missing_ok=True)

    def test_existing_branch_aborts(self):
        branch = "selfiter/" + self.task_id
        git("branch", branch)
        self.created_branches.append(branch)
        result = run_track(
            TaskSpec(task_id=self.task_id, title="重复分支"),
            implementer=NoopImplementer(),
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.phase, "aborted")
        self.assertIn("分支已存在", result.error)


class SmokePayloadTest(unittest.TestCase):
    """冒烟纯函数：不依赖网络。"""

    def base_headers(self) -> dict[str, str]:
        return {
            "strict-transport-security": "max-age=15552000; includeSubDomains",
            "x-frame-options": "DENY",
        }

    def test_ok_payload(self):
        body = '{"name": "星环 Chat", "mini_agent": {"enabled": true}}'
        issues = check_meta_payload(200, self.base_headers(), body, public=True)
        self.assertEqual(issues, [])

    def test_missing_headers_and_flag(self):
        body = '{"name": "星环 Chat", "mini_agent": {"enabled": false}}'
        issues = check_meta_payload(200, {"content-type": "application/json"}, body, public=True)
        self.assertTrue(any("HSTS" in i for i in issues))
        self.assertTrue(any("X-Frame-Options" in i for i in issues))
        self.assertTrue(any("mini_agent 未启用" in i for i in issues))

    def test_non_200_and_bad_json(self):
        self.assertEqual(check_meta_payload(502, {}, "", public=False), ["/api/meta HTTP 502"])
        issues = check_meta_payload(200, self.base_headers(), "not json", public=False)
        self.assertEqual(issues, ["/api/meta 响应不是 JSON"])

    def test_local_does_not_require_mini(self):
        body = '{"name": "星环 Chat"}'
        issues = check_meta_payload(200, self.base_headers(), body, public=False)
        self.assertEqual(issues, [])




class PiBackendStubTest(unittest.TestCase):
    def test_pi_backend_is_a_reserved_stub(self):
        from pathlib import Path

        from webchat.selfiter import PiImplementerBackend, TaskSpec

        backend = PiImplementerBackend(manager=object())
        self.assertEqual(backend.name, "pi")
        with self.assertRaises(NotImplementedError):
            backend.implement(Path("/tmp/not-created"), TaskSpec(task_id="x", title="x"))

if __name__ == "__main__":
    unittest.main()
