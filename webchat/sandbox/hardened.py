"""LocalHardenedRunner：OS 原语沙箱档（macOS seatbelt / Linux bwrap 首选 + landlock 回退）。

协议零改动（P6）：继承 LocalSubprocessRunner 的 in/out 目录契约、artifacts 与
code_mode 回调，只在子进程命令外面包一层 OS 沙箱原语。语义对齐借用清单
（docs/research/2027-01-02-agent-ecosystem-comparison.md §三-1，来源
``@yandy0725/pi-sandbox`` 2.2.0 的声明式语义，只借设计不引代码）：

- 可写面：运行根（``in/`` + ``out/``；``HOME``/``TMPDIR`` 已由 local 契约钉在运行根内）
- 只读面：其余全盘可读；宿主凭据路径（``~/.ssh`` ``~/.gnupg`` ``~/.aws``
  ``~/.config/gcloud`` ``~/.kube`` ``~/.netrc`` ``~/.git-credentials``
  ``~/.config/gh``）显式不可读（P1）
- 网络：脚本档默认断；net 变体仅供 pi 进程工厂（出站放行，见 ``hardened_pi.py``）
- fail-closed：后端二进制 / profile 缺失或平台不支持 → 拒绝执行并在 ``reason``
  说明，绝不静默回退到无沙箱的 ``local``（回退是显式开关 ``WEBCHAT_SANDBOX=local``，
  仅限本机开发）。

依赖约束（P1）：sandbox-exec、bwrap、landlock 都是 OS 自带能力，本模块不引入
任何 pip/npm 依赖。Linux 选择链（fail-closed）：bwrap 二进制存在 → 首选；
缺失且内核 landlock ABI ≥ 4 → 回退 landlock（``landlock.py``，preexec 钩子
在子进程内施内核限制，无包装二进制）；两者皆不可 → 拒绝执行（``reason``
指明显式回退开关），绝不静默裸跑。landlock 未在真实 Linux 宿主实测（P2 如实）。
"""

from __future__ import annotations

import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import RunRequest, RunResult, register_runner
from . import landlock as landlock_mod
from .local import LocalSubprocessRunner


class HardenedSandboxError(RuntimeError):
    """OS 沙箱无法建立（fail-closed：调用方收到 ran=False，绝不裸跑）。"""


@dataclass(frozen=True)
class _Backend:
    """一个已选定的沙箱后端（key + 二进制绝对路径；landlock 无二进制，binary 为空串）。"""

    key: str  # "seatbelt" | "bwrap" | "landlock"
    binary: str


def _canonical(path: Path | str) -> str:
    """seatbelt/bwrap 都按真实路径匹配（macOS /tmp 是 /private/tmp 的软链）。"""
    return str(Path(path).expanduser().resolve())


_CREDENTIAL_PARAM_KEYS = (
    "P_SSH",
    "P_GNUPG",
    "P_AWS",
    "P_GCLOUD",
    "P_KUBE",
    "P_NETRC",
    "P_GITCREDENTIALS",
    "P_GHCONFIG",
)


def credential_deny_params(home: Path | str | None = None) -> dict[str, str]:
    """宿主凭据路径参数（每个路径一个 -D 参数；SBPL 不做字符串拼接）。

    这些路径在 hardened 档对子进程一律不可读：agent 脚本/pi 子进程没有读取
    宿主 SSH/GPG/云凭据的正当场景（P1 最小权限）。
    """
    base = Path(home).expanduser().resolve() if home else Path("~").expanduser().resolve()
    return {
        "P_SSH": str(base / ".ssh"),
        "P_GNUPG": str(base / ".gnupg"),
        "P_AWS": str(base / ".aws"),
        "P_GCLOUD": str(base / ".config" / "gcloud"),
        "P_KUBE": str(base / ".kube"),
        "P_NETRC": str(base / ".netrc"),
        "P_GITCREDENTIALS": str(base / ".git-credentials"),
        "P_GHCONFIG": str(base / ".config" / "gh"),
    }


def _profiles_dir() -> Path:
    return Path(__file__).resolve().parent / "profiles"


def _seatbelt_command(
    *,
    backend: _Backend,
    command: list[str],
    workspace: str,
    tmp: str,
    data: str,
    network: bool,
    chdir: str,
) -> list[str]:
    """macOS seatbelt：``sandbox-exec -f <profile> -D ... -- <command>``。

    profile 随仓库版本化（profiles/seatbelt-hardened[-net].sb）；缺失即 fail-closed。
    子进程 cwd 由 Popen（local 契约）负责，此处不需要 chdir。
    """
    del chdir  # seatbelt 不需要在 argv 里切目录
    profile = _profiles_dir() / ("seatbelt-hardened-net.sb" if network else "seatbelt-hardened.sb")
    if not profile.is_file():
        raise HardenedSandboxError(f"seatbelt profile 缺失：{profile}（fail-closed）")
    deny_params = credential_deny_params()
    argv = [
        backend.binary,
        "-f", str(profile),
        "-D", f"WORKSPACE={workspace}",
        "-D", f"TMPSPACE={tmp}",
        "-D", f"DATASPACE={data}",
    ]
    for key in _CREDENTIAL_PARAM_KEYS:
        argv += ["-D", f"{key}={deny_params[key]}"]
    argv += list(command)
    return argv


def _bwrap_command(
    *,
    backend: _Backend,
    command: list[str],
    workspace: str,
    tmp: str,
    data: str,
    network: bool,
    chdir: str,
) -> list[str]:
    """Linux bubblewrap：全盘只读 bind + 可写面叠 bind + 可选 net namespace。

    语义与 seatbelt 档一致：先 ``--ro-bind / /`` 把全盘变只读，再把可写面
    （workspace/tmp/data）以 ``--bind`` 叠加为可写；``--unshare-net`` 断网。
    注意：本实现只在 Linux 用例中桩测试（本开发机是 macOS，无 bwrap 宿主），
    语义说明见 profiles/README.md（P2 如实标注「未实测」）。
    """
    argv = [
        backend.binary,
        "--die-with-parent",   # 父进程死则子进程死，不留孤儿
        "--new-session",       # 脱离控制终端
        "--ro-bind", "/", "/",  # 1) 全盘只读
        "--dev", "/dev",       # 最小设备面
        "--proc", "/proc",     # procfs（python/node 运行时需要）
        "--bind", workspace, workspace,  # 2) 可写面叠加（后 mount 覆盖前面的 ro-bind）
        "--bind", tmp, tmp,
        "--bind", data, data,
        "--chdir", chdir,
    ]
    if not network:
        argv.append("--unshare-net")  # 独立 net namespace，仅 loopback 且 down
    argv += ["--", *command]
    return argv


def _landlock_command(**_: object) -> list[str]:
    """防御位：landlock 没有 argv 包装二进制，调用方必须走 preexec 钩子路径。"""
    raise HardenedSandboxError(
        "landlock 不使用 argv 包装；OS 约束由 preexec 钩子在子进程内施加"
        "（见 landlock.py::runner_preexec），不应调用 backend_command"
    )


#: 后端注册表：key -> argv 包装器。包装器签名见 ``backend_command``。
#: landlock 也在册但无 argv 包装（防御性抛错）；真正的约束经 ``_preexec_hook`` 挂载。
_BACKENDS: dict[str, Callable[..., list[str]]] = {
    "seatbelt": _seatbelt_command,
    "bwrap": _bwrap_command,
    "landlock": _landlock_command,
}


def backend_command(
    *,
    backend: _Backend,
    command: list[str],
    workspace: str,
    tmp: str,
    data: str,
    network: bool,
    chdir: str,
) -> list[str]:
    """把 ``command`` 包进后端沙箱 argv。

    - ``workspace``：可写面（运行根或 pi worktree）
    - ``tmp``：临时目录可写面（脚本档 = workspace；pi 档 = 系统临时目录）
    - ``data``：数据目录可写面（脚本档 = workspace；pi 档 = data_dir/runs）
    - ``network``：False = 断网（脚本档）；True = 放行出站（pi 档）
    - ``chdir``：子进程初始 cwd（seatbelt 由 Popen cwd 兜底；bwrap 用 --chdir）
    """
    builder = _BACKENDS.get(backend.key)
    if builder is None:
        raise HardenedSandboxError(f"沙箱后端未实现：{backend.key}")
    return builder(
        backend=backend,
        command=command,
        workspace=workspace,
        tmp=tmp,
        data=data,
        network=network,
        chdir=chdir,
    )


def _select_backend(
    *,
    platform: str | None = None,
    which: Callable[[str], str | None] | None = None,
    abi_probe: Callable[[], int] | None = None,
) -> _Backend | None:
    """按平台选后端；任何一环不满足都返回 None（fail-closed，不回退）。

    Linux 选择链：bwrap 二进制存在 → 首选；缺失 → 尝试 landlock（内核 ABI ≥ 4
    才可用，``abi_probe`` 注入便于桩测试）；仍不行 → None（拒绝执行）。
    """
    platform = platform if platform is not None else sys.platform
    which = which or shutil.which
    abi_probe = abi_probe or landlock_mod.probe_abi
    # binary_name 为 None 的候选无二进制依赖（landlock），按内核能力探测
    candidates: tuple[tuple[str, "str | None", str], ...] = (
        ("darwin", "sandbox-exec", "seatbelt"),
        ("linux", "bwrap", "bwrap"),
        ("linux", None, "landlock"),
    )
    for plat, binary_name, key in candidates:
        if platform != plat:
            continue
        if key not in _BACKENDS:
            return None  # 检测得到但未实现 → 拒绝
        if binary_name is not None:
            binary = which(binary_name)
            if not binary:
                continue  # 该后端缺二进制 → 试同平台下一候选（bwrap → landlock）
            return _Backend(key=key, binary=binary)
        abi = abi_probe()
        if not landlock_mod.abi_supported(abi):
            return None  # 内核不支持/ABI 过旧 → 拒绝执行（不静默回退 local）
        return _Backend(key=key, binary="")
    return None


def unavailable_reason(platform: str | None = None) -> str:
    """给 fail-closed RunResult 的 reason（可操作：指明显式回退开关）。"""
    platform = platform if platform is not None else sys.platform
    if platform == "darwin":
        detail = "sandbox-exec 不可用"
    elif platform == "linux":
        detail = (
            "bwrap 缺失且 landlock 不可用（需内核 landlock ABI ≥ 4 / 内核 ≥ 6.7；"
            "见 webchat/sandbox/profiles/README.md）"
        )
    else:
        detail = f"不支持的平台：{platform}"
    return (
        f"OS 沙箱后端不可用（{detail}），fail-closed 拒绝执行；"
        "如确认要无沙箱执行请显式设置 WEBCHAT_SANDBOX=local（仅限本机开发）"
    )


class LocalHardenedRunner(LocalSubprocessRunner):
    """OS 原语沙箱档 runner（macOS seatbelt / Linux bwrap 首选 + landlock 回退）。

    与 ``local`` 完全同构（in/out 目录、artifacts、code_mode 回调、超时/终止
    行为），仅把子进程命令包进 sandbox-exec/bwrap；landlock 无包装二进制，
    改由 ``_preexec_hook`` 在子进程内施内核限制（Popen preexec 路径，协议面
    不变）。调用方零改动（P6）。后端不可用时 fail-closed 拒绝执行，不静默降级
    （P1）。
    """

    name = "local-hardened"

    def __init__(self, settings: Any) -> None:
        super().__init__(settings)
        self._backend: _Backend | None = None

    def _ensure_backend(
        self,
        *,
        platform: str | None = None,
        which: Callable[[str], str | None] | None = None,
    ) -> _Backend | None:
        if self._backend is None:
            self._backend = _select_backend(platform=platform, which=which)
        return self._backend

    def _runtime_command(self, request: RunRequest, input_dir: Path) -> "list[str] | RunResult":
        base = super()._runtime_command(request, input_dir)
        if isinstance(base, RunResult):
            return base
        backend = self._ensure_backend()
        if backend is None:
            return RunResult(
                ran=False,
                reason=unavailable_reason(),
                runner=self.name,
                run_id=request.run_id,
            )
        if backend.key == "landlock":
            # landlock 无包装二进制：命令原样，OS 约束由 _preexec_hook 在子进程内施加
            return base
        root = input_dir.parent
        try:
            return backend_command(
                backend=backend,
                command=base,
                workspace=_canonical(root),
                tmp=_canonical(root),
                data=_canonical(root),
                network=False,
                chdir=_canonical(input_dir),
            )
        except HardenedSandboxError as exc:
            return RunResult(
                ran=False,
                reason=str(exc),
                runner=self.name,
                run_id=request.run_id,
            )

    def _preexec_hook(self, request: RunRequest, input_dir: Path) -> "Callable[[], None] | None":
        """landlock 后端：返回子进程 preexec 钩子（其余后端 None，行为不变）。

        可写面 = 运行根（脚本档 WORKSPACE/TMPSPACE/DATASPACE 三者同为运行根，
        与 backend_command 传参一致）；凭据拒读清单复用同一 ``credential_deny_params``
        （单一真相源）；脚本档断网（network=False）。

        构造（探测/枚举/规则协商）在此处（父进程，线程安全）完成；构造失败抛
        ``HardenedSandboxError``，由 ``LocalSubprocessRunner.run`` 转 ran=False
        （fail-closed）；钩子体在 fork 后子进程执行，失败同样导致拒绝执行。
        """
        backend = self._ensure_backend()
        if backend is None or backend.key != "landlock":
            return None
        root = _canonical(input_dir.parent)
        try:
            return landlock_mod.runner_preexec(
                write_paths=[root, root, root],
                credential_paths=sorted(set(credential_deny_params().values())),
                network=False,
            )
        except landlock_mod.LandlockError as exc:
            raise HardenedSandboxError(str(exc)) from exc
