"""OS 原语沙箱包 pi RPC 进程（selfiter pi 后端执行路径的 hardened 档）。

与 ``pi_agent.ContainerPiProcessFactory`` 同形——这是一个 pi 进程工厂适配器，
**不是** SandboxRunner：pi 进程需要长连 RPC + 出站网络（调 LLM API）+
worktree 读写，走 hardened 的 net 档（seatbelt-hardened-net.sb / bwrap net 变体）。

可写面（偏差已在 profiles/README.md 声明）：
- ``WORKSPACE`` = selfiter worktree（任务工作区）
- ``TMPSPACE`` = 系统临时目录（unittest/pytest 在 worktree 外写临时文件的硬需求）
- ``DATASPACE`` = data_dir/runs（pi session 目录与 agent 目录）

fail-closed（P1）：后端二进制缺失/平台不支持 → 抛 PiProcessError 拒绝启动 pi，
绝不静默裸跑；上层 ``PiImplementerBackend`` 会按既有 pi 可用性失败语义回退 mini。
显式回退开关：``WEBCHAT_PI_SANDBOX_HARDENED=0``（仅限确信环境受控时使用）。
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

from .hardened import _canonical, _select_backend, backend_command


def hardened_pi_enabled(settings: Any) -> bool:
    """selfiter pi 后端是否默认包 OS 沙箱（默认开；一键回退 = 环境变量关）。"""
    return bool(getattr(settings, "pi_sandbox_hardened", True))


class HardenedPiProcessFactory:
    """把 pi RPC 进程包进 OS 原语沙箱（seatbelt/bwrap net 档）的进程工厂。"""

    name = "hardened"

    def __init__(
        self,
        *,
        workspace: Path | str,
        data_dir: Path | str,
        popen_factory: Callable[..., Any] | None = None,
        which: Callable[[str], str | None] | None = None,
    ) -> None:
        self._workspace = _canonical(workspace)
        self._data = _canonical(data_dir)
        self._tmp = _canonical(tempfile.gettempdir())
        self._popen = popen_factory or subprocess.Popen
        self._which = which or shutil.which

    def _ensure_backend(self):
        return _select_backend(which=self._which)

    def wrap_argv(self, argv: list[str], cwd: str) -> list[str]:
        """把 pi argv 包进沙箱 argv（net 档：出站放行，其余只读 + 凭据拒读）。"""
        backend = self._ensure_backend()
        if backend is None:
            from ..pi_agent import PiProcessError

            raise PiProcessError(
                "OS 沙箱后端不可用（macOS 需 sandbox-exec，Linux 需 bwrap），"
                "fail-closed 拒绝在无沙箱下启动 pi；"
                "回退请设 WEBCHAT_PI_SANDBOX_HARDENED=0 或走 mini fallback"
            )
        resolved = self._which(argv[0]) or argv[0]
        return backend_command(
            backend=backend,
            command=[resolved, *argv[1:]],
            workspace=self._workspace,
            tmp=self._tmp,
            data=self._data,
            network=True,
            chdir=_canonical(cwd),
        )

    def __call__(self, argv: list[str], cwd: str, env: dict[str, str]):
        from ..pi_agent import PopenPiProcess  # lazy：防 sandbox 包 import pi_agent 环

        wrapped = self.wrap_argv(argv, cwd)
        proc = self._popen(
            wrapped,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        return PopenPiProcess.attach(proc)
