"""LocalHardenedRunner（OS 原语沙箱档）测试。

覆盖三档证据：
- 协议注册（P6）：registry 可见、工厂可建、协议面不变；
- fail-closed（P1）：后端缺失/未实现/profile 缺失时拒绝执行，绝不静默回退 local；
- backend 语义在后续提交补（seatbelt 本机实测 / bwrap 桩测试）。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from webchat.sandbox import RunRequest, RunResult, available_runners, build_sandbox_runner
from webchat.sandbox import hardened as hardened_mod
from webchat.sandbox.hardened import (
    LocalHardenedRunner,
    _Backend,
    _select_backend,
    credential_deny_params,
    unavailable_reason,
)
from webchat.sandbox.local import LocalSubprocessRunner


def _settings(tmp: str) -> SimpleNamespace:
    return SimpleNamespace(data_dir=tmp, object_store="local")


def _request(tmp: str, code: str, *, runtime: str = "python") -> RunRequest:
    name = "main.py" if runtime == "python" else "main.sh"
    return RunRequest(
        run_id="hard_test_1",
        files=[{"name": name, "content": code}],
        entrypoint=name,
        runtime=runtime,
        timeout=20,
        question="hi",
        context={"hits": [], "graph": {}, "query": "hi"},
        agent_name="t",
        agent_description="",
        agent_markdown="",
    )


class RegistryTest(unittest.TestCase):
    def test_registered_and_buildable(self):
        """P6：local-hardened 注册进协议，工厂可建，name 协议面不变。"""
        self.assertIn("local-hardened", available_runners())
        with tempfile.TemporaryDirectory() as tmp:
            runner = build_sandbox_runner(
                SimpleNamespace(sandbox="local-hardened", **_settings(tmp).__dict__)
            )
            self.assertIsInstance(runner, LocalHardenedRunner)
            self.assertEqual(runner.name, "local-hardened")
            self.assertTrue(hasattr(runner, "run"))

    def test_legacy_local_still_registered(self):
        """dev-only 降级不是删除：local 仍可显式选择（一键回退）。"""
        self.assertIn("local", available_runners())
        with tempfile.TemporaryDirectory() as tmp:
            runner = build_sandbox_runner(
                SimpleNamespace(sandbox="local", **_settings(tmp).__dict__)
            )
            self.assertEqual(runner.name, "local")


class FailClosedTest(unittest.TestCase):
    """P1：后端缺失/未实现/profile 缺失 → 拒绝执行，绝不静默回退无沙箱 local。"""

    def _run_with_backend(self, tmp: str, backend) -> object:
        runner = LocalHardenedRunner(_settings(tmp))
        runner._backend = backend  # 直接钉住后端状态（None = 不可用）
        out_dir = Path(tmp) / "out"
        result = runner.run(_request(tmp, "print('should not run')"))
        self.assertFalse(any(out_dir.glob("*")))  # 子进程从未启动（无任何产物）
        return result

    def test_no_backend_rejects_without_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self._run_with_backend(tmp, None)
            self.assertFalse(result.ran)
            self.assertIn("fail-closed", result.reason)
            self.assertIn("WEBCHAT_SANDBOX=local", result.reason)  # 指明显式回退开关

    def test_missing_profile_rejects_without_running(self):
        """profile 文件缺失也是 fail-closed（不允许裸跑兜底）。"""
        with tempfile.TemporaryDirectory() as tmp:
            backend = _Backend(key="seatbelt", binary="/usr/bin/sandbox-exec")
            saved_dir = hardened_mod._profiles_dir
            hardened_mod._profiles_dir = lambda: Path(tmp) / "no-profiles"
            try:
                result = self._run_with_backend(tmp, backend)
            finally:
                hardened_mod._profiles_dir = saved_dir
            self.assertFalse(result.ran)

    def test_unknown_backend_key_rejects(self):
        with tempfile.TemporaryDirectory() as tmp:
            backend = _Backend(key="nonexistent", binary="/bin/true")
            result = self._run_with_backend(tmp, backend)
            self.assertFalse(result.ran)
            self.assertIn("未实现", result.reason)


class SelectBackendTest(unittest.TestCase):
    def _swap_backends(self):
        saved = dict(hardened_mod._BACKENDS)
        self.addCleanup(hardened_mod._BACKENDS.clear)
        self.addCleanup(hardened_mod._BACKENDS.update, saved)
        return saved

    def test_platform_without_implementation_is_none(self):
        self._swap_backends()
        hardened_mod._BACKENDS.clear()
        self.assertIsNone(
            _select_backend(platform="darwin", which=lambda _: "/usr/bin/sandbox-exec")
        )
        self.assertIsNone(_select_backend(platform="linux", which=lambda _: "/usr/bin/bwrap"))
        self.assertIsNone(_select_backend(platform="win32", which=lambda _: "/x"))

    def test_missing_binary_is_none(self):
        self._swap_backends()
        hardened_mod._BACKENDS.clear()
        hardened_mod._BACKENDS["seatbelt"] = lambda **_: []
        self.assertIsNone(_select_backend(platform="darwin", which=lambda _: None))

    def test_unsupported_platform_reason(self):
        self.assertIn("不支持的平台", unavailable_reason("win32"))
        self.assertIn("bwrap", unavailable_reason("linux"))


class CredentialParamsTest(unittest.TestCase):
    def test_credential_paths_are_canonical_and_covered(self):
        params = credential_deny_params("/Users/someone")
        self.assertEqual(
            sorted(params),
            sorted(["P_SSH", "P_GNUPG", "P_AWS", "P_GCLOUD", "P_KUBE", "P_NETRC"]),
        )
        self.assertEqual(params["P_SSH"], "/Users/someone/.ssh")
        self.assertEqual(params["P_GCLOUD"], "/Users/someone/.config/gcloud")

    def test_canonical_resolves_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            link = Path(tmp) / "link"
            real = Path(tmp) / "real"
            real.mkdir()
            link.symlink_to(real)
            self.assertEqual(hardened_mod._canonical(link), hardened_mod._canonical(real))


class LocalHookRegressionTest(unittest.TestCase):
    """local.py 抽出 _runtime_command 挂钩后的行为回归。"""

    def test_python_command_unchanged(self):
        req = _request("/tmp", "print(1)")
        runner = LocalSubprocessRunner(SimpleNamespace(data_dir="/tmp", object_store="local"))
        argv = runner._runtime_command(req, Path("/tmp/in"))
        self.assertIn("python", argv[0])
        self.assertEqual(argv[-2], "main.py")
        self.assertEqual(argv[-1], "hi")

    def test_node_missing_returns_runresult(self):
        from unittest import mock

        req = _request("/tmp", "x", runtime="node")
        runner = LocalSubprocessRunner(SimpleNamespace(data_dir="/tmp", object_store="local"))
        with mock.patch("shutil.which", return_value=None):
            result = runner._runtime_command(req, Path("/tmp/in"))
        self.assertIsInstance(result, RunResult)
        self.assertFalse(result.ran)
        self.assertIn("node", result.reason)


if __name__ == "__main__":
    unittest.main()
