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
from unittest import mock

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

    def test_registered_in_fresh_interpreter(self):
        """注册在 sandbox/__init__._register_builtin（防 import 图回归）。"""
        import subprocess
        import sys

        out = subprocess.run(
            [sys.executable, "-c", "from webchat.sandbox import available_runners; print(available_runners())"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("local-hardened", out.stdout)


class FailClosedTest(unittest.TestCase):
    """P1：后端缺失/未实现/profile 缺失 → 拒绝执行，绝不静默回退无沙箱 local。"""

    def _run_without_backend(self, tmp: str) -> object:
        from unittest import mock

        runner = LocalHardenedRunner(_settings(tmp))
        out_dir = Path(tmp) / "out"
        with mock.patch.object(hardened_mod, "_select_backend", return_value=None):
            result = runner.run(_request(tmp, "print('should not run')"))
        self.assertFalse(any(out_dir.glob("*")))  # 子进程从未启动（无任何产物）
        return result

    def _run_with_backend(self, tmp: str, backend) -> object:
        runner = LocalHardenedRunner(_settings(tmp))
        runner._backend = backend  # 钉住非 None 后端状态
        out_dir = Path(tmp) / "out"
        result = runner.run(_request(tmp, "print('should not run')"))
        self.assertFalse(any(out_dir.glob("*")))  # 子进程从未启动（无任何产物）
        return result

    def test_no_backend_rejects_without_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self._run_without_backend(tmp)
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
        # addCleanup 是 LIFO：先注册 update（后跑），后注册 clear（先跑）→ 终态 = saved
        self.addCleanup(hardened_mod._BACKENDS.update, saved)
        self.addCleanup(hardened_mod._BACKENDS.clear)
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
            sorted([
                "P_SSH", "P_GNUPG", "P_AWS", "P_GCLOUD", "P_KUBE", "P_NETRC",
                "P_GITCREDENTIALS", "P_GHCONFIG",
            ]),
        )
        self.assertEqual(params["P_SSH"], "/Users/someone/.ssh")
        self.assertEqual(params["P_GCLOUD"], "/Users/someone/.config/gcloud")
        self.assertEqual(params["P_GITCREDENTIALS"], "/Users/someone/.git-credentials")
        self.assertEqual(params["P_GHCONFIG"], "/Users/someone/.config/gh")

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


_PY_SEMANTICS = """
import os, socket
out = os.environ["AGENT_OUTPUT_DIR"]
open(os.path.join(out, "artifact.txt"), "w").write("data")
print("ARTIFACT_OK")
try:
    open(os.path.join(os.path.dirname(os.path.dirname(out)), "wc_hardened_outside_probe"), "w").write("x")
    print("WRITE_OUTSIDE_ALLOWED_BAD")
except PermissionError:
    print("WRITE_OUTSIDE_DENIED")
try:
    socket.create_connection(("1.1.1.1", 80), timeout=3)
    print("NETWORK_ALLOWED_BAD")
except OSError:
    print("NETWORK_DENIED")
with open("/etc/passwd") as f:
    print("READ_SYSTEM_OK", len(f.readlines()) > 0)
print("DONE")
"""


_CALLBACK_PY = (
    "import sys, json\n"
    'sys.stdout.write("@@XH_TOOL_CALL@@" + json.dumps({"seq": 1, "tool": "xh-echo", "arguments": {}}) + "\\n")\n'
    "sys.stdout.flush()\n"
    "resp = json.loads(sys.stdin.readline())\n"
    "print('## RESULT')\n"
    "print('callback_ok=%s' % resp['result']['ok'])\n"
)


def _darwin_seatbelt_available() -> bool:
    import shutil
    import sys

    return sys.platform == "darwin" and bool(shutil.which("sandbox-exec"))


@unittest.skipUnless(_darwin_seatbelt_available(), "需要 macOS + sandbox-exec（本机实测档）")
class SeatbeltLiveTest(unittest.TestCase):
    """seatbelt 本机实测：profile 语义逐条验证（P2 如实，不跳过断言）。"""

    def setUp(self) -> None:
        import shutil as _shutil

        self.tmp = tempfile.mkdtemp(prefix="wc_hardened_sb_")
        self.addCleanup(_shutil.rmtree, self.tmp, ignore_errors=True)
        self.runner = LocalHardenedRunner(_settings(self.tmp))

    def _script(self, name: str, code: str) -> None:
        Path(self.tmp, "in").mkdir(parents=True, exist_ok=True)
        Path(self.tmp, "out").mkdir(parents=True, exist_ok=True)
        Path(self.tmp, "in", name).write_text(code, encoding="utf-8")

    def test_python_script_full_semantics(self):
        """可写面在运行根内 / 越界写拒绝 / 网络断 / 系统文件只读可读。"""
        self._script("main.py", _PY_SEMANTICS)
        result = self.runner.run(_request(self.tmp, _PY_SEMANTICS, runtime="python"))
        self.assertTrue(result.ran, result.reason)
        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertEqual(result.runner, "local-hardened")
        stdout = result.stdout
        self.assertIn("ARTIFACT_OK", stdout)
        self.assertIn("WRITE_OUTSIDE_DENIED", stdout)
        self.assertNotIn("WRITE_OUTSIDE_ALLOWED_BAD", stdout)
        self.assertIn("NETWORK_DENIED", stdout)
        self.assertNotIn("NETWORK_ALLOWED_BAD", stdout)
        self.assertIn("READ_SYSTEM_OK True", stdout)
        self.assertIn("DONE", stdout)
        names = [a["name"] for a in result.artifacts]
        self.assertIn("artifact.txt", names)
        self.assertFalse(any(Path(self.tmp).parent.glob("wc_hardened_outside_probe")))

    def test_bash_runtime_writes_artifact(self):
        self._script(
            "main.sh",
            'echo bash-in-sandbox\necho "$AGENT_OUTPUT_DIR" > "$AGENT_OUTPUT_DIR/artifact.txt"\n',
        )
        result = self.runner.run(
            _request(
                self.tmp,
                'echo bash-in-sandbox\necho "$AGENT_OUTPUT_DIR" > "$AGENT_OUTPUT_DIR/artifact.txt"\n',
                runtime="bash",
            )
        )
        self.assertTrue(result.ran, result.reason)
        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertIn("bash-in-sandbox", result.stdout)
        self.assertIn("artifact.txt", [a["name"] for a in result.artifacts])

    def test_node_runtime_writes_artifact(self):
        import shutil as _shutil

        node = _shutil.which("node")
        if not node:
            self.skipTest("本机没有 node")
        self._script(
            "main.js",
            'const fs = require("fs");\n'
            'fs.writeFileSync(process.env.AGENT_OUTPUT_DIR + "/artifact.txt", "nd");\n'
            'console.log("node-in-sandbox");\n',
        )
        result = self.runner.run(
            _request(
                self.tmp,
                'const fs = require("fs");\n'
                'fs.writeFileSync(process.env.AGENT_OUTPUT_DIR + "/artifact.txt", "nd");\n'
                'console.log("node-in-sandbox");\n',
                runtime="node",
            )
        )
        self.assertTrue(result.ran, result.reason)
        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertIn("node-in-sandbox", result.stdout)
        self.assertIn("artifact.txt", [a["name"] for a in result.artifacts])

    def test_code_mode_callback_under_sandbox(self):
        """seatbelt 不阻断父子 pipe：code_mode 回调协议原样工作。"""
        from webchat.sandbox import CodeModeSpec

        spec = CodeModeSpec(
            dispatch=lambda tool, args: {"ok": True, "content": "pong"},
            allow_tools=("xh-echo",),
            max_callbacks=4,
        )
        request = _request(self.tmp, _CALLBACK_PY, runtime="python")
        object.__setattr__(request, "code_mode", spec)  # frozen dataclass：测试内补回调通道
        result = self.runner.run(request)
        self.assertTrue(result.ran, result.reason)
        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertIn("callback_ok=True", result.stdout)
        self.assertEqual(len(result.callbacks), 1)
        self.assertTrue(result.callbacks[0]["ok"])

    def test_credential_dir_denied(self):
        """P1：宿主凭据路径（~/.ssh）在沙箱内不可读。"""
        ssh_dir = Path.home() / ".ssh"
        if not ssh_dir.exists():
            self.skipTest("宿主没有 ~/.ssh，无法实测 deny 规则")
        cred_py = (
            "import os\n"
            f"target = {str(ssh_dir)!r}\n"
            "try:\n"
            "    os.listdir(target)\n"
            "    print('CRED_READ_ALLOWED_BAD')\n"
            "except PermissionError:\n"
            "    print('CRED_READ_DENIED')\n"
        )
        result = self.runner.run(_request(self.tmp, cred_py, runtime="python"))
        self.assertTrue(result.ran, result.reason)
        self.assertIn("CRED_READ_DENIED", result.stdout)
        self.assertNotIn("CRED_READ_ALLOWED_BAD", result.stdout)

    def test_git_and_gh_credentials_denied(self):
        """P1：~/.git-credentials 与 ~/.config/gh 在两份 profile 下都不可读（确定性临时 HOME）。"""
        import subprocess
        from unittest import mock

        with tempfile.TemporaryDirectory(prefix="wc_hardened_cred_") as cred_home:
            cred_file = Path(cred_home) / ".git-credentials"
            gh_config = Path(cred_home) / ".config" / "gh" / "hosts.yml"
            gh_config.parent.mkdir(parents=True)
            cred_file.write_text("https://user:token@example.com\n", encoding="utf-8")
            gh_config.write_text("github.com:\n  oauth_token: ghp_test\n", encoding="utf-8")
            probe = (
                "for target in (" + repr(str(cred_file)) + ", " + repr(str(gh_config)) + "):\n"
                "    try:\n"
                "        open(target).read()\n"
                "        print('CRED_READ_ALLOWED_BAD')\n"
                "    except PermissionError:\n"
                "        print('CRED_READ_DENIED')\n"
            )
            self._script("main.py", probe)
            backend = self.runner._ensure_backend()
            assert backend is not None
            orig_deny = hardened_mod.credential_deny_params
            for profile_name in ("seatbelt-hardened.sb", "seatbelt-hardened-net.sb"):
                self.assertTrue((hardened_mod._profiles_dir() / profile_name).is_file())
                with mock.patch.object(hardened_mod, "credential_deny_params", lambda: orig_deny(cred_home)):
                    argv = hardened_mod.backend_command(
                        backend=backend,
                        command=[sys_executable(), "-I", "-B", "main.py"],
                        workspace=_canon(self.tmp),
                        tmp=_canon(self.tmp),
                        data=_canon(self.tmp),
                        network=False,
                        chdir=_canon(Path(self.tmp, "in")),
                    )
                env = {
                    "PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin",
                    "HOME": cred_home,
                    "TMPDIR": self.tmp,
                    "LANG": "C.UTF-8",
                }
                proc = subprocess.run(
                    argv, cwd=str(Path(self.tmp, "in")), env=env,
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.count("CRED_READ_DENIED"), 2, proc.stdout)
                self.assertNotIn("CRED_READ_ALLOWED_BAD", proc.stdout)

    def test_net_variant_outbound_allowed_loopback(self):
        """net 变体（pi 档）：出站放行；脚本档对照（同请求在 net 档下可连）。"""
        import shutil as _shutil
        import socket
        import subprocess

        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        srv.settimeout(10)
        self.addCleanup(srv.close)
        port = srv.getsockname()[1]
        self._script(
            "main.py",
            "import socket\n"
            f"c = socket.create_connection(('127.0.0.1', {port}), timeout=5)\n"
            "c.sendall(b'hi')\n"
            "print('OUTBOUND_OK')\n"
            "c.close()\n",
        )
        backend = self.runner._ensure_backend()
        assert backend is not None
        argv = hardened_mod.backend_command(
            backend=backend,
            command=[sys_executable(), "-I", "-B", "main.py"],
            workspace=_canon(self.tmp),
            tmp=_canon(self.tmp),
            data=_canon(self.tmp),
            network=True,
            chdir=_canon(Path(self.tmp, "in")),
        )
        env = {
            "PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin",
            "HOME": self.tmp,
            "TMPDIR": self.tmp,
            "AGENT_INPUT_DIR": str(Path(self.tmp, "in")),
            "AGENT_OUTPUT_DIR": str(Path(self.tmp, "out")),
            "LANG": "C.UTF-8",
        }
        proc = subprocess.run(
            argv, cwd=str(Path(self.tmp, "in")), env=env,
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("OUTBOUND_OK", proc.stdout)
        conn, _ = srv.accept()
        with conn:
            self.assertEqual(conn.recv(2), b"hi")


def sys_executable() -> str:
    import sys

    return sys.executable


def _canon(path) -> str:
    return str(Path(path).expanduser().resolve())

class BwrapArgvContractTest(unittest.TestCase):
    """bwrap argv 纯结构契约（本机无 Linux 宿主，未实测执行；见 profiles/README.md）。"""

    def _fake_backend(self) -> _Backend:
        return _Backend(key="bwrap", binary="/usr/bin/bwrap")

    def test_script_profile_binds_workspace_and_shuts_network(self):
        argv = hardened_mod.backend_command(
            backend=self._fake_backend(),
            command=["/usr/bin/python3", "-I", "main.py", "q"],
            workspace="/tmp/run_root",
            tmp="/tmp/run_root",
            data="/tmp/run_root",
            network=False,
            chdir="/tmp/run_root/in",
        )
        self.assertEqual(argv[0], "/usr/bin/bwrap")
        self.assertIn("--unshare-net", argv)
        self.assertIn("--die-with-parent", argv)
        # 先只读全盘，再叠可写 bind（mount 顺序语义）
        self.assertLess(argv.index("--ro-bind"), argv.index("--bind"))
        self.assertEqual(argv[argv.index("--ro-bind") + 1 : argv.index("--ro-bind") + 3], ["/", "/"])
        self.assertIn("--chdir", argv)
        self.assertEqual(argv[-1], "q")

    def test_pi_profile_keeps_network(self):
        argv = hardened_mod.backend_command(
            backend=self._fake_backend(),
            command=["pi", "--mode", "rpc"],
            workspace="/tmp/wt",
            tmp="/tmp/tmpdir",
            data="/tmp/data/runs",
            network=True,
            chdir="/tmp/wt",
        )
        self.assertNotIn("--unshare-net", argv)
        # 可写面三参数逐个叠加 bind
        for path in ("/tmp/wt", "/tmp/tmpdir", "/tmp/data/runs"):
            self.assertIn(path, argv)
        self.assertEqual(argv[-4:], ["--", "pi", "--mode", "rpc"])

    def test_linux_without_bwrap_fails_closed(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            runner = LocalHardenedRunner(_settings(tmp))
            with mock.patch.object(hardened_mod, "_select_backend", return_value=None):
                result = runner.run(_request(tmp, "print(1)"))
            self.assertFalse(result.ran)
            self.assertIn("fail-closed", result.reason)

    def test_linux_backend_selection(self):
        saved = dict(hardened_mod._BACKENDS)
        try:
            backend = _select_backend(platform="linux", which=lambda name: "/usr/bin/bwrap" if name == "bwrap" else None)
            self.assertIsNotNone(backend)
            self.assertEqual(backend.key, "bwrap")
            # Item 35：无 bwrap 时回退 landlock（内核 ABI ≥4 才可选），否则仍 fail-closed
            self.assertIsNone(
                _select_backend(platform="linux", which=lambda _: None, abi_probe=lambda: 2)
            )
            fallback = _select_backend(platform="linux", which=lambda _: None, abi_probe=lambda: 4)
            self.assertIsNotNone(fallback)
            self.assertEqual(fallback.key, "landlock")
        finally:
            hardened_mod._BACKENDS.clear()
            hardened_mod._BACKENDS.update(saved)

class SettingsDefaultTest(unittest.TestCase):
    """dev-only 降级：默认沙箱档 = local-hardened；local 需显式回退。"""

    def test_default_sandbox_is_hardened(self):
        import os

        from webchat.config import Settings

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WEBCHAT_SANDBOX", None)
            self.assertEqual(Settings.from_env().sandbox, "local-hardened")

    def test_kill_switch_explicit_local(self):
        """一键回退开关：WEBCHAT_SANDBOX=local 显式选回无沙箱 dev 档。"""
        import os

        from webchat.config import Settings

        with mock.patch.dict(os.environ, {"WEBCHAT_SANDBOX": "local"}):
            self.assertEqual(Settings.from_env().sandbox, "local")


class CodeModeHardenedTest(unittest.TestCase):
    """消费面 1：code_mode 在 hardened 档下照常工作（回调协议同构）。"""

    def _cm_settings(self, tmp: str, sandbox: str) -> SimpleNamespace:
        return SimpleNamespace(
            code_mode_enabled=True,
            code_mode_allow_tools="xh-time.now",
            code_mode_max_callbacks=4,
            code_mode_max_timeout=20.0,
            allow_script_exec=True,
            data_dir=tmp,
            object_store="local",
            sandbox=sandbox,
        )

    def test_gate_allows_local_hardened(self):
        from webchat.code_mode import register_code_mode_tool
        from webchat.tools import ToolRegistry

        with tempfile.TemporaryDirectory() as tmp:
            registry = ToolRegistry({}, audit=None)
            register_code_mode_tool(registry, self._cm_settings(tmp, "local-hardened"))
            names = [spec.name for spec in registry.list_tools()]
            self.assertIn("code_mode.run", names)

    def test_gate_still_blocks_container(self):
        from webchat.code_mode import register_code_mode_tool
        from webchat.tools import ToolRegistry

        with tempfile.TemporaryDirectory() as tmp:
            registry = ToolRegistry({}, audit=None)
            register_code_mode_tool(registry, self._cm_settings(tmp, "apple-container"))
            names = [spec.name for spec in registry.list_tools()]
            self.assertNotIn("code_mode.run", names)

    @unittest.skipUnless(_darwin_seatbelt_available(), "需要 macOS seatbelt 实测")
    def test_run_code_mode_under_hardened(self):
        """run_code_mode 按配置构建 runner：seatbelt 下真实执行 + 断网环境可用。"""
        from webchat.code_mode import run_code_mode
        from webchat.tools import ToolRegistry

        with tempfile.TemporaryDirectory() as tmp:
            registry = ToolRegistry({}, audit=None)
            result = run_code_mode(
                registry=registry,
                settings=self._cm_settings(tmp, "local-hardened"),
                code="print('## RESULT')\nprint('hardened-ok')\n",
                timeout=15.0,
                allow_tools=("xh-time.now",),
                max_callbacks=4,
            )
            self.assertTrue(result.ok, result.content)
            self.assertIn("hardened-ok", result.content)
            self.assertEqual(result.structured.get("exit_code"), 0)


class HardenedPiFactoryTest(unittest.TestCase):
    """消费面 2：selfiter pi 后端的 hardened 进程工厂。"""

    def _factory(self, tmp: str, **kw) -> "object":
        from webchat.sandbox.hardened_pi import HardenedPiProcessFactory

        return HardenedPiProcessFactory(
            workspace=Path(tmp) / "wt",
            data_dir=Path(tmp) / "data" / "runs",
            which=lambda name: "/usr/bin/sandbox-exec" if name == "sandbox-exec" else f"/resolved/{name}",
            **kw,
        )

    def test_wrap_argv_seatbelt_net_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            factory = self._factory(tmp)
            argv = factory.wrap_argv(
                ["pi", "--mode", "rpc", "--session-dir", "/x"],
                str(Path(tmp) / "wt"),
            )
            self.assertEqual(argv[0], "/usr/bin/sandbox-exec")
            self.assertIn("/resolved/pi", argv)
            self.assertTrue(any("seatbelt-hardened-net.sb" in a for a in argv))  # net 档
            self.assertTrue(any("WORKSPACE=" in a for a in argv))
            self.assertTrue(any("DATASPACE=" in a for a in argv))
            self.assertTrue(any("TMPSPACE=" in a for a in argv))

    def test_wrap_argv_bwrap_keeps_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            from webchat.sandbox.hardened import _Backend

            from webchat.sandbox import hardened_pi

            factory = self._factory(tmp)
            factory._which = lambda name: "/usr/bin/bwrap" if name == "bwrap" else f"/resolved/{name}"
            with mock.patch.object(hardened_pi, "_select_backend", return_value=_Backend(key="bwrap", binary="/usr/bin/bwrap")):
                argv = factory.wrap_argv(["pi", "--mode", "rpc"], str(Path(tmp) / "wt"))
            self.assertEqual(argv[0], "/usr/bin/bwrap")
            self.assertNotIn("--unshare-net", argv)  # pi 档出站放行
            self.assertEqual(argv[-1], "rpc")

    def test_no_backend_raises_piprocess_error(self):
        """P1 fail-closed：无后端时拒绝启动 pi（上层回退 mini），不裸跑。"""
        from webchat.pi_agent import PiProcessError
        from webchat.sandbox.hardened_pi import HardenedPiProcessFactory

        with tempfile.TemporaryDirectory() as tmp:
            factory = HardenedPiProcessFactory(
                workspace=Path(tmp) / "wt",
                data_dir=Path(tmp) / "data" / "runs",
                which=lambda _: None,
            )
            # darwin 上 _select_backend 还会看平台；这里连二进制都没有 → None
            with self.assertRaises(PiProcessError) as ctx:
                factory.wrap_argv(["pi"], str(Path(tmp) / "wt"))
            self.assertIn("WEBCHAT_PI_SANDBOX_HARDENED", str(ctx.exception))

    def test_call_wraps_argv_into_popen(self):
        with tempfile.TemporaryDirectory() as tmp:
            import io

            captured: dict = {}

            def fake_popen(argv, **kwargs):
                captured["argv"] = argv
                captured["kwargs"] = kwargs
                return SimpleNamespace(
                    stdin=io.BytesIO(), stdout=io.BytesIO(), stderr=io.BytesIO(),
                    poll=lambda: None, kill=lambda: None, terminate=lambda: None,
                    wait=lambda timeout=None: 0,
                )

            factory = self._factory(tmp, popen_factory=fake_popen)
            proc = factory(["pi", "--mode", "rpc"], str(Path(tmp) / "wt"), {"PATH": "/usr/bin"})
            self.assertEqual(captured["argv"][0], "/usr/bin/sandbox-exec")
            self.assertEqual(captured["kwargs"]["cwd"], str(Path(tmp) / "wt"))
            self.assertTrue(hasattr(proc, "write_line"))  # PopenPiProcess 协议面
            proc.close(force=True)


class SelfiterWiringTest(unittest.TestCase):
    """PiImplementerBackend._client 按开关接线 hardened 工厂。"""

    def _backend(self, tmp: str, *, hardened: bool):
        from webchat.selfiter import PiImplementerBackend

        settings = SimpleNamespace(
            pi_sandbox_hardened=hardened,
            data_dir=Path(tmp),
        )
        return PiImplementerBackend(settings)

    def _config(self, tmp: str):
        from webchat.pi_agent import PiAgentConfig

        return PiAgentConfig(cwd=str(Path(tmp) / "wt"))

    def test_hardened_default_on(self):
        from webchat.sandbox.hardened_pi import HardenedPiProcessFactory

        with tempfile.TemporaryDirectory() as tmp:
            backend = self._backend(tmp, hardened=True)
            client = backend._client(self._config(tmp))
            self.assertIsNotNone(client._factory)
            self.assertIsInstance(client._factory, HardenedPiProcessFactory)
            self.assertEqual(client._factory._workspace, str((Path(tmp) / "wt").resolve()))

    def test_kill_switch_off_uses_default_factory(self):
        from webchat.pi_agent import PiRpcClient

        with tempfile.TemporaryDirectory() as tmp:
            backend = self._backend(tmp, hardened=False)
            client = backend._client(self._config(tmp))
            self.assertIs(client._factory, PiRpcClient._default_factory)

    def test_external_client_factory_priority_unchanged(self):
        """外部注入的 client_factory 优先级不变（既有测试基建不破）。"""
        sentinel = object()
        with tempfile.TemporaryDirectory() as tmp:
            from webchat.selfiter import PiImplementerBackend

            backend = PiImplementerBackend(
                SimpleNamespace(pi_sandbox_hardened=True, data_dir=Path(tmp)),
                client_factory=lambda config: sentinel,
            )
            self.assertIs(backend._client(self._config(tmp)), sentinel)

    def test_env_flag_default_true(self):
        import os

        from webchat.config import Settings

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WEBCHAT_PI_SANDBOX_HARDENED", None)
            self.assertTrue(Settings.from_env().pi_sandbox_hardened)
        with mock.patch.dict(os.environ, {"WEBCHAT_PI_SANDBOX_HARDENED": "0"}):
            self.assertFalse(Settings.from_env().pi_sandbox_hardened)


if __name__ == "__main__":
    unittest.main()
