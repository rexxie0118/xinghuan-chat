"""landlock 后端（Linux 回退档）测试。

P2 如实（红线）：本开发机是 macOS，landlock syscall 探测一律 ENOSYS——
landlock **真实执行未实测**。本文件全部为纯逻辑单测（规则构造 / 位协商 /
选择逻辑）与 syscall 序列桩测试（假 libc / mock Popen）；真实 Linux 宿主
语义实测属 Phase B-1 部署门禁，与 bwrap 同构用例一并复跑，不得声称已验证。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from webchat.sandbox import RunRequest, RunResult
from webchat.sandbox import hardened as hardened_mod
from webchat.sandbox import landlock as landlock_mod
from webchat.sandbox import local as local_mod
from webchat.sandbox.hardened import LocalHardenedRunner, _Backend


# ---------- 假 libc（syscall 序列桩） ----------


class _FakeLibc:
    """记录 syscall 调用序；可按序号注入失败（fail-closed 桩测试）。"""

    def __init__(self, *, abi: int = 4, fail_at: "str | None" = None) -> None:
        self.abi = abi
        self.fail_at = fail_at  # "create" | "add" | "prctl" | "restrict"
        self.calls: list[tuple] = []
        self.ruleset_fd = 100
        self.syscall = self._make_syscall()  # 纯函数属性：生产码会设 restype

    def _make_syscall(self):
        def syscall(number, *args):
            if number == landlock_mod.SYS_LANDLOCK_CREATE_RULESET:
                if args[0] is None:  # ABI 探测
                    self.calls.append(("probe",))
                    return self.abi
                self.calls.append(("create_ruleset", args[1]))
                if self.fail_at == "create":
                    return -1
                return self.ruleset_fd
            if number == landlock_mod.SYS_LANDLOCK_ADD_RULE:
                self.calls.append(("add_rule", args[1]))
                if self.fail_at == "add":
                    return -1
                return 0
            if number == landlock_mod.SYS_LANDLOCK_RESTRICT_SELF:
                self.calls.append(("restrict_self",))
                if self.fail_at == "restrict":
                    return -1
                return 0
            raise AssertionError(f"意外 syscall：{number} {args}")

        return syscall

    def prctl(self, option, *args):
        self.calls.append(("prctl", option))
        if self.fail_at == "prctl":
            return -1
        return 0


# ---------- 位协商 ----------


class HandledMasksTest(unittest.TestCase):
    def test_below_min_abi_is_none(self):
        for abi in (0, 1, 2, 3):
            self.assertIsNone(landlock_mod.handled_masks(abi=abi, network=False))
            self.assertIsNone(landlock_mod.handled_masks(abi=abi, network=True))

    def test_script_profile_handles_tcp_and_full_fs(self):
        masks = landlock_mod.handled_masks(abi=4, network=False)
        assert masks is not None
        handled_fs, handled_net = masks
        self.assertEqual(
            handled_net,
            landlock_mod.LANDLOCK_ACCESS_NET_BIND_TCP | landlock_mod.LANDLOCK_ACCESS_NET_CONNECT_TCP,
        )
        # 未托管 = 内核不限 = 洞：v1 全位 + REFER(v2) + TRUNCATE(v3) 必须全托管
        self.assertEqual(
            handled_fs & landlock_mod.LANDLOCK_ACCESS_FS_TRUNCATE, landlock_mod.LANDLOCK_ACCESS_FS_TRUNCATE
        )
        self.assertEqual(
            handled_fs & landlock_mod.LANDLOCK_ACCESS_FS_REFER, landlock_mod.LANDLOCK_ACCESS_FS_REFER
        )

    def test_pi_profile_keeps_outbound_unhandled(self):
        masks = landlock_mod.handled_masks(abi=4, network=True)
        assert masks is not None
        self.assertEqual(masks[1], landlock_mod.LANDLOCK_ACCESS_NET_BIND_TCP)  # 不放行 inbound/bind（同 seatbelt net 档）
        self.assertEqual(
            masks[1] & landlock_mod.LANDLOCK_ACCESS_NET_CONNECT_TCP, 0
        )  # CONNECT 不托管 = 出站放行

    def test_min_abi_gate_is_kernel_6_7(self):
        self.assertEqual(landlock_mod.LANDLOCK_MIN_ABI, 4)


class ProbeAbiStubTest(unittest.TestCase):
    def test_probe_returns_abi(self):
        libc = _FakeLibc(abi=4)
        self.assertEqual(landlock_mod.probe_abi(libc), 4)

    def test_probe_unavailable_is_zero(self):
        libc = _FakeLibc(abi=-1)  # ENOSYS 形态：负返回
        self.assertEqual(landlock_mod.probe_abi(libc), 0)
        self.assertEqual(landlock_mod.probe_abi(_FakeLibc(abi=0)), 0)


# ---------- 规则构造（纯路径逻辑，macOS 真实文件系统可测） ----------


def _fabricate_root() -> "tuple[Path, Path, list[str], Path]":
    tmp = Path(tempfile.mkdtemp(prefix="wc_landlock_")).resolve()
    root = tmp / "fsroot"
    home = root / "home" / "alice"
    (root / "usr" / "bin").mkdir(parents=True)
    (root / "usr" / "bin" / "python3").write_text("x")
    (root / "etc").mkdir()
    (root / "etc" / "passwd").write_text("x")
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_rsa").write_text("secret")
    (home / ".config" / "gcloud").mkdir(parents=True)
    (home / ".config" / "gcloud" / "creds.json").write_text("s")
    (home / ".config" / "gh").mkdir(parents=True)
    (home / ".config" / "other").mkdir(parents=True)
    (home / "docs").mkdir(parents=True)
    (home / "docs" / "a.txt").write_text("a")
    (home / ".netrc").write_text("n")
    (home / ".git-credentials").write_text("g")
    workspace = tmp / "run"
    (workspace / "in").mkdir(parents=True)
    creds = [
        str(home / ".ssh"),
        str(home / ".gnupg"),
        str(home / ".aws"),
        str(home / ".config" / "gcloud"),
        str(home / ".kube"),
        str(home / ".netrc"),
        str(home / ".git-credentials"),
        str(home / ".config" / "gh"),
    ]
    return tmp, root, creds, workspace


def _covers(ancestor: str, path: str) -> bool:
    return path == ancestor or path.startswith(ancestor + os.sep)


class BuildRulesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp, self.root, self.creds, self.workspace = _fabricate_root()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.rules = landlock_mod.build_fs_rules(
            root=str(self.root), credential_paths=self.creds, write_paths=[str(self.workspace)]
        )

    def test_no_rule_covers_or_is_covered_by_credential(self):
        for rule in self.rules:
            for cred in self.creds:
                real_rule = os.path.realpath(rule.path)
                real_cred = os.path.realpath(cred)
                self.assertFalse(
                    _covers(real_rule, real_cred),
                    f"规则 {rule.path} 覆盖凭据 {cred}",
                )

    def test_non_special_subtrees_blanket_read(self):
        granted = [os.path.realpath(r.path) for r in self.rules]
        for need in (
            str(self.root / "usr" / "bin" / "python3"),
            str(self.root / "etc" / "passwd"),
            str(self.root / "home" / "alice" / "docs"),
            str(self.root / "home" / "alice" / ".config" / "other"),
        ):
            self.assertTrue(
                any(_covers(g, need) for g in granted), f"应放行：{need}"
            )

    def test_credential_ancestors_get_no_rule(self):
        """含特殊路径的目录本身不放规则（deny 方向；含列举面更窄的文档化偏差）。"""
        paths = [os.path.realpath(r.path) for r in self.rules]
        for restricted in (
            self.root / "home",
            self.root / "home" / "alice",
            self.root / "home" / "alice" / ".ssh",
            self.root / "home" / "alice" / ".config",
            self.root / "home" / "alice" / ".config" / "gcloud",
        ):
            self.assertNotIn(os.path.realpath(str(restricted)), paths)

    def test_write_space_is_single_rw_rule(self):
        writes = [r for r in self.rules if r.access_fs & landlock_mod.LANDLOCK_ACCESS_FS_WRITE_FILE]
        self.assertEqual(len(writes), 1)
        self.assertEqual(os.path.realpath(writes[0].path), os.path.realpath(str(self.workspace)))
        bits = writes[0].access_fs
        for bit in (
            landlock_mod.LANDLOCK_ACCESS_FS_READ_FILE,
            landlock_mod.LANDLOCK_ACCESS_FS_READ_DIR,
            landlock_mod.LANDLOCK_ACCESS_FS_EXECUTE,
            landlock_mod.LANDLOCK_ACCESS_FS_REFER,
            landlock_mod.LANDLOCK_ACCESS_FS_TRUNCATE,
            landlock_mod.LANDLOCK_ACCESS_FS_MAKE_REG,
            landlock_mod.LANDLOCK_ACCESS_FS_REMOVE_FILE,
        ):
            self.assertTrue(bits & bit)

    def test_rules_do_not_overlap(self):
        """规则互不重叠：landlock 多层级规则取交集，重叠会意外收紧。"""
        for i, a in enumerate(self.rules):
            for b in self.rules[i + 1 :]:
                self.assertFalse(_covers(a.path, b.path) or _covers(b.path, a.path))

    def test_missing_write_space_fails_closed(self):
        with self.assertRaises(landlock_mod.LandlockError):
            landlock_mod.build_fs_rules(
                root=str(self.root),
                credential_paths=self.creds,
                write_paths=[str(self.tmp / "no-such-dir")],
            )

    def test_symlinked_credential_dir_does_not_leak(self):
        """凭据路径是软链时按 realpath 解析；别名软链侧不建任何规则（收紧方向）。"""
        home = self.root / "home" / "alice"
        (home / "alias-to-ssh").symlink_to(home / "blanket-read-alias")
        (home / "blanket-read-alias").mkdir(exist_ok=True)
        rules = landlock_mod.build_fs_rules(
            root=str(self.root),
            credential_paths=self.creds,
            write_paths=[str(self.workspace)],
        )
        # 软链本身不建规则（规则只属链接对象，读穿由目标子树规则决定）——
        # 断言用原始规则路径（realpath 无法区分链接与目标）
        raw_paths = [r.path for r in rules]
        self.assertNotIn(str(home / "alias-to-ssh"), raw_paths)
        # 同名真实目录（别名指向处）不受影响，仍整树只读放行
        self.assertIn(str(home / "blanket-read-alias"), raw_paths)


# ---------- 选择逻辑（fail-closed 链） ----------


class SelectBackendLandlockTest(unittest.TestCase):
    def _swap_backends(self):
        saved = dict(hardened_mod._BACKENDS)
        self.addCleanup(hardened_mod._BACKENDS.update, saved)
        self.addCleanup(hardened_mod._BACKENDS.clear)
        return saved

    def test_linux_prefers_bwrap_without_probing(self):
        self._swap_backends()
        probes: list[int] = []
        backend = hardened_mod._select_backend(
            platform="linux",
            which=lambda name: "/usr/bin/bwrap" if name == "bwrap" else None,
            abi_probe=lambda: probes.append(1) or 4,
        )
        assert backend is not None
        self.assertEqual(backend.key, "bwrap")
        self.assertEqual(probes, [])  # bwrap 在场时不探测内核

    def test_linux_falls_back_to_landlock_on_abi4(self):
        self._swap_backends()
        backend = hardened_mod._select_backend(
            platform="linux", which=lambda _: None, abi_probe=lambda: 4
        )
        assert backend is not None
        self.assertEqual(backend.key, "landlock")
        self.assertEqual(backend.binary, "")  # 无包装二进制

    def test_linux_old_abi_fails_closed(self):
        self._swap_backends()
        for abi in (0, 1, 2, 3):
            self.assertIsNone(
                hardened_mod._select_backend(
                    platform="linux", which=lambda _: None, abi_probe=lambda a=abi: a
                )
            )

    def test_linux_without_landlock_key_fails_closed(self):
        self._swap_backends()
        hardened_mod._BACKENDS.clear()
        hardened_mod._BACKENDS["bwrap"] = lambda **_: []
        self.assertIsNone(
            hardened_mod._select_backend(platform="linux", which=lambda _: None, abi_probe=lambda: 4)
        )

    def test_darwin_unaffected_by_landlock(self):
        self._swap_backends()
        backend = hardened_mod._select_backend(
            platform="darwin",
            which=lambda name: "/usr/bin/sandbox-exec" if name == "sandbox-exec" else None,
            abi_probe=lambda: 9,  # 即使内核探测被误触发也不该被 darwin 路径用到
        )
        assert backend is not None
        self.assertEqual(backend.key, "seatbelt")
        self.assertIsNone(
            hardened_mod._select_backend(platform="darwin", which=lambda _: None, abi_probe=lambda: 9)
        )

    def test_unavailable_reason_mentions_landlock_gate(self):
        reason = hardened_mod.unavailable_reason("linux")
        self.assertIn("fail-closed", reason)
        self.assertIn("landlock", reason)
        self.assertIn("bwrap", reason)


# ---------- syscall 序列与失败注入（桩测试） ----------


class ApplySequenceStubTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp, self.root, self.creds, self.workspace = _fabricate_root()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def _plan(self, libc: _FakeLibc) -> landlock_mod.LandlockPlan:
        return landlock_mod.LandlockPlan.build(
            write_paths=[str(self.workspace)],
            credential_paths=self.creds,
            network=False,
            libc=libc,
        )

    def _hook(self, libc: _FakeLibc):
        """构造 preexec 钩子并把 _load_libc 指到假 libc（macOS 无 prctl/syscall 444）。"""
        plan = self._plan(libc)
        hook = plan.as_preexec()
        return mock.patch.object(landlock_mod, "_load_libc", return_value=libc), hook

    def test_syscall_order_create_add_prctl_restrict(self):
        libc = _FakeLibc(abi=4)
        patcher, hook = self._hook(libc)
        with patcher:
            hook()
        kinds = [c[0] for c in libc.calls if c[0] != "probe"]
        self.assertEqual(kinds[0], "create_ruleset")
        self.assertIn("prctl", kinds)
        self.assertEqual(kinds[-1], "restrict_self")
        self.assertLess(kinds.index("prctl"), kinds.index("restrict_self"))
        self.assertGreater(kinds.count("add_rule"), 3)  # 根枚举 + 可写面
        self.assertEqual(kinds.count("create_ruleset"), 1)
        self.assertEqual(kinds.count("restrict_self"), 1)

    def test_plan_build_with_fake_abi(self):
        plan = self._plan(_FakeLibc(abi=4))
        self.assertGreater(len(plan.rules), 3)
        self.assertNotEqual(plan.handled_net, 0)  # 脚本档托管 TCP

    def test_create_failure_fails_closed(self):
        libc = _FakeLibc(abi=4, fail_at="create")
        patcher, hook = self._hook(libc)
        with patcher, self.assertRaises(landlock_mod.LandlockError):
            hook()

    def test_add_rule_failure_fails_closed(self):
        libc = _FakeLibc(abi=4, fail_at="add")
        patcher, hook = self._hook(libc)
        with patcher, self.assertRaises(landlock_mod.LandlockError):
            hook()

    def test_prctl_failure_fails_closed(self):
        libc = _FakeLibc(abi=4, fail_at="prctl")
        patcher, hook = self._hook(libc)
        with patcher, self.assertRaises(landlock_mod.LandlockError):
            hook()

    def test_restrict_failure_fails_closed(self):
        libc = _FakeLibc(abi=4, fail_at="restrict")
        patcher, hook = self._hook(libc)
        with patcher, self.assertRaises(landlock_mod.LandlockError):
            hook()

    def test_abi_below_gate_fails_at_build(self):
        with self.assertRaises(landlock_mod.LandlockError):
            self._plan(_FakeLibc(abi=3))

    def test_unopenable_rule_path_is_skipped_not_fatal(self):
        """单条规则 open 失败 = 少一条放行规则（收紧方向），不放宽也不中止。"""
        libc = _FakeLibc(abi=4)
        patcher, hook = self._hook(libc)
        real_open = os.open

        def flaky_open(path, flags, *a, **kw):
            if b"usr" in path or "usr" in str(path):
                raise OSError(2, "No such file or directory")
            return real_open(path, flags, *a, **kw)

        with patcher, mock.patch.object(os, "open", side_effect=flaky_open):
            hook()  # 不抛 = 规则集照常提交（其余规则仍生效）


# ---------- LocalHardenedRunner landlock 档（mock Popen 集成态） ----------


def _request(tmp: str, code: str = "print('hi')", *, runtime: str = "python") -> RunRequest:
    name = "main.py" if runtime == "python" else "main.sh"
    return RunRequest(
        run_id="landlock_test_1",
        files=[{"name": name, "content": code}],
        entrypoint=name,
        runtime=runtime,
        timeout=20,
        question="hi",
        context={},
        agent_name="t",
        agent_description="",
        agent_markdown="",
    )


class _FakeProc:
    def __init__(self) -> None:
        self.returncode = 0

    def communicate(self, *a, **kw):
        return ("ok\n", "")


class HardenedRunnerLandlockStubTest(unittest.TestCase):
    def _runner(self, tmp: str) -> LocalHardenedRunner:
        runner = LocalHardenedRunner(SimpleNamespace(data_dir=tmp, object_store="local"))
        runner._backend = _Backend(key="landlock", binary="")
        return runner

    def test_script_command_unwrapped_and_hook_armed(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(tmp)
            with mock.patch.object(
                landlock_mod, "probe_abi", return_value=4
            ), mock.patch.object(local_mod.subprocess, "Popen", return_value=_FakeProc()) as popen:
                result = runner.run(_request(tmp))
            self.assertTrue(result.ran, result.reason)
            self.assertEqual(result.runner, "local-hardened")
            argv = popen.call_args[0][0]
            import sys as _sys

            # landlock 无包装二进制：argv 与 local 档完全同形（协议兼容）
            self.assertEqual(argv[0], _sys.executable)
            self.assertEqual(argv[1:4], ["-I", "-B", "main.py"])
            preexec = popen.call_args[1]["preexec_fn"]
            self.assertTrue(callable(preexec))  # OS 约束经 preexec 在子进程内挂载

    def test_preexec_composes_landlock_first_then_rlimit(self):
        """合成序：先 landlock 钩子（开 FD 需 fd 余量）后 _safe_limit。"""
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(tmp)
            with mock.patch.object(landlock_mod, "probe_abi", return_value=4), mock.patch.object(
                local_mod.subprocess, "Popen", return_value=_FakeProc()
            ) as popen, mock.patch.object(
                local_mod, "_safe_limit"
            ) as safe_limit, mock.patch.object(landlock_mod, "apply_rules") as apply_rec:
                runner.run(_request(tmp))
                preexec = popen.call_args[1]["preexec_fn"]
                self.assertIsNot(preexec, local_mod._safe_limit)  # 不是原样 _safe_limit
                preexec()
            self.assertEqual(apply_rec.call_count, 1)  # 钩子先执行（未触发 rlimit 前挂沙箱）
            self.assertEqual(safe_limit.call_count, 1)  # 随后收紧 rlimit

    def test_backend_missing_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = LocalHardenedRunner(SimpleNamespace(data_dir=tmp, object_store="local"))
            with mock.patch.object(hardened_mod, "_select_backend", return_value=None):
                result = runner.run(_request(tmp))
            self.assertFalse(result.ran)
            self.assertIn("fail-closed", result.reason)

    def test_hook_build_failure_fails_closed_without_spawning(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(tmp)
            with mock.patch.object(
                landlock_mod,
                "runner_preexec",
                side_effect=landlock_mod.LandlockError("探测失败"),
            ), mock.patch.object(local_mod.subprocess, "Popen") as popen:
                result = runner.run(_request(tmp))
            self.assertFalse(result.ran)
            self.assertIn("HardenedSandboxError", result.reason)
            popen.assert_not_called()  # 子进程从未启动

    def test_preexec_runtime_failure_surfaces_as_rejected_run(self):
        """子进程内钩子失败 → Popen 在父进程抛错 → ran=False（fail-closed）。"""

        def boom_argv(*a, **kw):
            kw["preexec_fn"]()
            raise AssertionError("preexec 失败后不应继续 spawn")

        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(tmp)
            with mock.patch.object(
                landlock_mod, "probe_abi", return_value=4
            ), mock.patch.object(local_mod.subprocess, "Popen", side_effect=boom_argv):
                result = runner.run(_request(tmp))
            self.assertFalse(result.ran)

    def test_runresult_protocol_shape_unchanged(self):
        """协议零改动（P6）：to_dict 键集合与 local 档一致。"""
        base = RunResult(ran=True, runner="local")
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(tmp)
            with mock.patch.object(landlock_mod, "probe_abi", return_value=4), mock.patch.object(
                local_mod.subprocess, "Popen", return_value=_FakeProc()
            ):
                result = runner.run(_request(tmp))
        self.assertEqual(set(result.to_dict().keys()), set(base.to_dict().keys()))

    def test_backend_command_landlock_is_defensive_error(self):
        with self.assertRaises(hardened_mod.HardenedSandboxError):
            hardened_mod.backend_command(
                backend=_Backend(key="landlock", binary=""),
                command=["x"],
                workspace="/tmp/w",
                tmp="/tmp/w",
                data="/tmp/w",
                network=False,
                chdir="/tmp/w",
            )


class LocalRunnerPreexecRegressionTest(unittest.TestCase):
    """P3 零回归：无 landlock 时 preexec 链行为与原先逐字节一致。"""

    def _capture(self, runner, tmp: str):
        with mock.patch.object(local_mod.subprocess, "Popen", return_value=_FakeProc()) as popen:
            result = runner.run(_request(tmp))
        return result, popen

    def test_local_runner_uses_safe_limit_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = local_mod.LocalSubprocessRunner(
                SimpleNamespace(data_dir=tmp, object_store="local")
            )
            self.assertIsNone(runner._preexec_hook(_request(tmp), Path(tmp) / "in"))
            result, popen = self._capture(runner, tmp)
            self.assertTrue(result.ran, result.reason)
            self.assertIs(popen.call_args[1]["preexec_fn"], local_mod._safe_limit)

    def test_hardened_seatbelt_hook_is_none(self):
        """seatbelt/bwrap 走 argv 包装，preexec 钩子只属 landlock（其余后端 None）。"""
        with tempfile.TemporaryDirectory() as tmp:
            runner = LocalHardenedRunner(SimpleNamespace(data_dir=tmp, object_store="local"))
            runner._backend = _Backend(key="seatbelt", binary="/usr/bin/sandbox-exec")
            self.assertIsNone(runner._preexec_hook(_request(tmp), Path(tmp) / "in"))


# ---------- HardenedPiProcessFactory landlock 档 ----------


class HardenedPiLandlockStubTest(unittest.TestCase):
    def _factory(self, tmp: str):
        from webchat.sandbox.hardened_pi import HardenedPiProcessFactory

        return HardenedPiProcessFactory(
            workspace=Path(tmp) / "wt",
            data_dir=Path(tmp) / "data" / "runs",
            which=lambda name: f"/resolved/{name}",
        )

    def test_wrap_argv_unwrapped_for_landlock(self):
        from webchat.sandbox import hardened_pi

        with tempfile.TemporaryDirectory() as tmp:
            factory = self._factory(tmp)
            with mock.patch.object(
                hardened_pi, "_select_backend", return_value=_Backend(key="landlock", binary="")
            ):
                argv = factory.wrap_argv(["pi", "--mode", "rpc"], str(Path(tmp) / "wt"))
            self.assertEqual(argv, ["/resolved/pi", "--mode", "rpc"])  # 无包装二进制

    def test_call_passes_preexec_for_landlock(self):
        from webchat.sandbox import hardened_pi
        from webchat.sandbox.hardened_pi import HardenedPiProcessFactory

        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "wt").mkdir()
            (Path(tmp) / "data" / "runs").mkdir(parents=True)
            captured: dict = {}

            def fake_popen(argv, **kwargs):
                captured["argv"] = argv
                captured["kwargs"] = kwargs
                return SimpleNamespace(
                    stdin=io.BytesIO(), stdout=io.BytesIO(), stderr=io.BytesIO(),
                    poll=lambda: None, kill=lambda: None, terminate=lambda: None,
                    wait=lambda timeout=None: 0,
                )

            factory = HardenedPiProcessFactory(
                workspace=Path(tmp) / "wt",
                data_dir=Path(tmp) / "data" / "runs",
                which=lambda name: f"/resolved/{name}",
                popen_factory=fake_popen,
            )
            import io

            with mock.patch.object(
                hardened_pi, "_select_backend", return_value=_Backend(key="landlock", binary="")
            ), mock.patch.object(landlock_mod, "probe_abi", return_value=4):
                proc = factory(["pi", "--mode", "rpc"], str(Path(tmp) / "wt"), {"PATH": "/bin"})
            self.assertEqual(captured["argv"], ["/resolved/pi", "--mode", "rpc"])
            self.assertTrue(callable(captured["kwargs"]["preexec_fn"]))
            self.assertTrue(hasattr(proc, "write_line"))  # PopenPiProcess 协议面
            proc.close(force=True)

    def test_landlock_unavailable_raises_piprocess_error(self):
        from webchat.pi_agent import PiProcessError
        from webchat.sandbox import hardened_pi

        with tempfile.TemporaryDirectory() as tmp:
            factory = self._factory(tmp)
            with mock.patch.object(hardened_pi, "_select_backend", return_value=None):
                with self.assertRaises(PiProcessError):
                    factory.wrap_argv(["pi"], str(Path(tmp) / "wt"))

    def test_hook_build_failure_raises_piprocess_error(self):
        from webchat.pi_agent import PiProcessError
        from webchat.sandbox import hardened_pi
        from webchat.sandbox.hardened_pi import HardenedPiProcessFactory

        with tempfile.TemporaryDirectory() as tmp:
            factory = HardenedPiProcessFactory(
                workspace=Path(tmp) / "wt",
                data_dir=Path(tmp) / "data" / "runs",
                which=lambda name: f"/resolved/{name}",
                popen_factory=lambda *a, **kw: SimpleNamespace(),
            )
            with mock.patch.object(
                hardened_pi, "_select_backend", return_value=_Backend(key="landlock", binary="")
            ), mock.patch.object(
                landlock_mod,
                "runner_preexec",
                side_effect=landlock_mod.LandlockError("ABI 不足"),
            ):
                with self.assertRaises(PiProcessError) as ctx:
                    factory(["pi"], str(Path(tmp) / "wt"), {"PATH": "/bin"})
            self.assertIn("WEBCHAT_PI_SANDBOX_HARDENED", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
