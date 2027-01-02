"""landlock 沙箱后端（Linux 回退档：bwrap 缺失时的内核级备选）。

语义对齐借用清单（docs/research/2027-01-02-agent-ecosystem-comparison.md §三-1，
来源 ``@yandy0725/pi-sandbox`` 2.2.0 的声明式语义，只借设计不引代码），与
seatbelt/bwrap 档同构：可写面 in/out 根（+ pi 档临时/数据目录）、其余只读、
宿主凭据路径（8 项）拒读、脚本档断网、fail-closed。零 pip/npm 依赖（P1/P8）：
全部通过 ctypes 直接调内核 syscall。

选择逻辑（fail-closed）：Linux 上 bwrap 为首选（``hardened._select_backend``），
仅当 bwrap 二进制缺失且内核 landlock ABI ≥ 4 时才选 landlock；任一环节不满足
→ 拒绝执行，绝不静默回退到无沙箱 ``local``。

**未实测（P2 如实标注）**：本开发机是 macOS，无 Linux 宿主——landlock syscall
在 macOS 上探测一律 ENOSYS。已交付的是纯逻辑单测（规则构造/位协商/选择逻辑）
+ syscall 序列桩测试（假 libc）；真实 Linux 语义实测属 Phase B-1 部署门禁，
不得声称已验证。语义差异（有意，profiles/README.md 已声明）：

- **断网是 TCP 语义**：ABI v4 起可托管 BIND/CONNECT_TCP（不授规则 = 全拒），
  UDP 与 Unix socket 不在 landlock 网络控制面——弱于 bwrap ``--unshare-net``
  与 seatbelt ``deny network*``，选 landlock 即接受此降级；
- **目录列举面更窄**：landlock 是白名单模型（无 deny 规则），「含凭据/可写面
  的目录」本身不可列举（如 ``/`` 与 ``$HOME``），但深层文件读取不受影响；
- **无挂载隔离**：全盘「只读」是访问位语义，文件系统仍然可见（与 seatbelt
  同档，弱于 bwrap 的 bind mount 不可见性）。

内核 ABI 门槛 ``LANDLOCK_MIN_ABI = 4``（内核 ≥ 6.7）：v2 起 REFER（挡跨层级
rename/link 把只读文件搬进可写面再读）、v3 起 TRUNCATE（挡越界截断）、v4 起
TCP 控制——任一缺失都会在旧内核上留下「未托管位 = 不受限」的洞，统一按
fail-closed 拒绝。UAPI 常量与 syscall 号来自 linux/landlock.h 与 landlock(2)
man pages（444/445/446 自内核 5.x 起在主流架构统一编号）。
"""

from __future__ import annotations

import ctypes
import os
import stat
from dataclasses import dataclass
from typing import Callable, Sequence

# --- Linux UAPI（linux/landlock.h；仅 Linux 宿主真正调用，macOS 仅 import） ---

SYS_LANDLOCK_CREATE_RULESET = 444
SYS_LANDLOCK_ADD_RULE = 445
SYS_LANDLOCK_RESTRICT_SELF = 446

LANDLOCK_CREATE_RULESET_VERSION = 1 << 0  # flag：查询内核 ABI 版本
LANDLOCK_RULE_PATH_BENEATH = 1

LANDLOCK_ACCESS_FS_EXECUTE = 1 << 0
LANDLOCK_ACCESS_FS_WRITE_FILE = 1 << 1
LANDLOCK_ACCESS_FS_READ_FILE = 1 << 2
LANDLOCK_ACCESS_FS_READ_DIR = 1 << 3
LANDLOCK_ACCESS_FS_REMOVE_DIR = 1 << 4
LANDLOCK_ACCESS_FS_REMOVE_FILE = 1 << 5
LANDLOCK_ACCESS_FS_MAKE_CHAR = 1 << 6
LANDLOCK_ACCESS_FS_MAKE_DIR = 1 << 7
LANDLOCK_ACCESS_FS_MAKE_REG = 1 << 8
LANDLOCK_ACCESS_FS_MAKE_SOCK = 1 << 9
LANDLOCK_ACCESS_FS_MAKE_FIFO = 1 << 10
LANDLOCK_ACCESS_FS_MAKE_TRANS = 1 << 11
LANDLOCK_ACCESS_FS_MAKE_SYM = 1 << 12
LANDLOCK_ACCESS_FS_REFER = 1 << 13  # ABI v2（内核 ≥ 5.19）
LANDLOCK_ACCESS_FS_TRUNCATE = 1 << 14  # ABI v3（内核 ≥ 6.2）

LANDLOCK_ACCESS_NET_BIND_TCP = 1 << 0  # ABI v4（内核 ≥ 6.7）
LANDLOCK_ACCESS_NET_CONNECT_TCP = 1 << 1

PR_SET_NO_NEW_PRIVS = 38

#: landlock 后端最低内核 ABI（统一门槛：内核 ≥ 6.7；不足 → fail-closed 拒绝）
LANDLOCK_MIN_ABI = 4

#: 只读放行位（对齐 seatbelt ``(allow file-read*)`` + ``process-exec*``：读文件/读目录/执行）
_READ_BITS_DIR = (
    LANDLOCK_ACCESS_FS_READ_FILE | LANDLOCK_ACCESS_FS_READ_DIR | LANDLOCK_ACCESS_FS_EXECUTE
)
_READ_BITS_FILE = LANDLOCK_ACCESS_FS_READ_FILE | LANDLOCK_ACCESS_FS_EXECUTE

#: 可写面位（对齐 seatbelt ``(allow file-write*)`` + truncate/refer + 只读位）
_WRITE_BITS_DIR = (
    _READ_BITS_DIR
    | LANDLOCK_ACCESS_FS_WRITE_FILE
    | LANDLOCK_ACCESS_FS_REMOVE_DIR
    | LANDLOCK_ACCESS_FS_REMOVE_FILE
    | LANDLOCK_ACCESS_FS_MAKE_CHAR
    | LANDLOCK_ACCESS_FS_MAKE_DIR
    | LANDLOCK_ACCESS_FS_MAKE_REG
    | LANDLOCK_ACCESS_FS_MAKE_SOCK
    | LANDLOCK_ACCESS_FS_MAKE_FIFO
    | LANDLOCK_ACCESS_FS_MAKE_TRANS
    | LANDLOCK_ACCESS_FS_MAKE_SYM
    | LANDLOCK_ACCESS_FS_REFER
    | LANDLOCK_ACCESS_FS_TRUNCATE
)


class LandlockError(RuntimeError):
    """landlock 沙箱无法建立（fail-closed：调用方拒绝执行，绝不裸跑）。"""


# --- ctypes 结构体（内存布局对齐 linux/landlock.h） ---


class _RulesetAttr(ctypes.Structure):
    """struct landlock_ruleset_attr { __u64 handled_access_fs; __u64 handled_access_net; }"""

    _fields_ = [
        ("handled_access_fs", ctypes.c_uint64),
        ("handled_access_net", ctypes.c_uint64),
    ]


class _PathBeneathAttr(ctypes.Structure):
    """struct landlock_path_beneath_attr { __u64 allowed_access; __s32 parent_fd; }"""

    _fields_ = [
        ("allowed_access", ctypes.c_uint64),
        ("parent_fd", ctypes.c_int32),
    ]


def _load_libc() -> ctypes.CDLL:
    return ctypes.CDLL(None, use_errno=True)


def probe_abi(libc: ctypes.CDLL | None = None) -> int:
    """探测内核 landlock ABI 版本（landlock_create_ruleset(NULL,0,VERSION)）。

    不可用（ENOSYS / 未启用 LSM / 负数返回）一律返回 0——调用方按
    ``abi >= LANDLOCK_MIN_ABI`` 判定，fail-closed。
    """
    libc = libc or _load_libc()
    syscall = libc.syscall
    syscall.restype = ctypes.c_long
    rc = syscall(SYS_LANDLOCK_CREATE_RULESET, None, 0, LANDLOCK_CREATE_RULESET_VERSION)
    return int(rc) if rc > 0 else 0


def abi_supported(abi: int) -> bool:
    return abi >= LANDLOCK_MIN_ABI


def handled_masks(*, abi: int, network: bool) -> "tuple[int, int] | None":
    """返回 (handled_fs, handled_net)；不满足门槛返回 None（调用方 fail-closed）。

    - handled_fs：托管全部 v1–v3 文件位（不托管 = 内核对该位不限 = 洞）；
    - handled_net：脚本档（network=False）托管 BIND/CONNECT_TCP 且不授任何
      端口规则 = TCP 全断；net 档（network=True，pi 进程工厂）只托管
      BIND_TCP（不授规则 = 不放行 inbound/bind，与 seatbelt net 档一致），
      CONNECT 不托管 = 出站放行（pi 调 LLM API）。
    """
    if not abi_supported(abi):
        return None
    handled_fs = _WRITE_BITS_DIR
    if network:
        handled_net = LANDLOCK_ACCESS_NET_BIND_TCP
    else:
        handled_net = LANDLOCK_ACCESS_NET_BIND_TCP | LANDLOCK_ACCESS_NET_CONNECT_TCP
    return handled_fs, handled_net


# --- 规则构造（纯路径逻辑，无 syscall；macOS 上可完整单测） ---


@dataclass(frozen=True)
class FsRule:
    """一条 path_beneath 白名单规则（``path`` 子树获得 ``access_fs`` 位）。"""

    path: str
    access_fs: int


def build_fs_rules(
    *,
    root: str,
    credential_paths: Sequence[str],
    write_paths: Sequence[str],
) -> list[FsRule]:
    """构造「其余只读 + 可写面 + 凭据拒读」的路径白名单。

    landlock 是白名单模型（没有 deny 规则），「全盘可读、凭据拒读」靠
    「自 root 向下枚举、跳过含特殊路径的子树、逐项放行」实现：

    - 子树不含任何凭据/可写面路径 → 整树一条只读规则；
    - 子树含特殊路径 → 不给该目录本身放规则，继续下钻到特殊路径为止
      （凭据子树与其父目录本身都不产生规则 → 连列举都不可，deny 方向）；
    - 可写面路径 → 一条读写规则（WRITE+READ 位，含 REFER/TRUNCATE）。

    规则互不重叠——landlock 多层级规则取交集，重叠会造成意外收紧
    （如 ``/`` 只读规则会压掉 ``/tmp`` 的写规则）。
    """
    root = os.path.realpath(root)
    specials = {os.path.realpath(p) for p in (*credential_paths, *write_paths)}
    for p in write_paths:
        real = os.path.realpath(p)
        if not os.path.isdir(real):
            raise LandlockError(f"可写面不是目录：{p}（fail-closed）")
    rules: list[FsRule] = []

    def _under(child: str, pending: set[str]) -> bool:
        return any(s == child or s.startswith(child + os.sep) for s in pending)

    def _walk(dir_path: str, pending: set[str]) -> None:
        if dir_path in pending:
            return  # 特殊路径本身：不放规则、不下钻（凭据拒读；可写面另有读写规则）
        try:
            entries = sorted(os.listdir(dir_path))
        except OSError:
            return  # 枚举失败 = 该子树无规则 = 拒绝（fail-closed 方向）
        for name in entries:
            child = os.path.join(dir_path, name)
            under = {s for s in pending if s == child or s.startswith(child + os.sep)}
            if not under:
                try:
                    mode = os.lstat(child).st_mode
                except OSError:
                    continue  # 消失/悬空软链：跳过 = 拒绝方向
                if stat.S_ISLNK(mode):
                    # 软链不建规则：规则只属链接对象本身（读穿软链由目标子树的
                    # 规则决定），跳过 = 收紧方向，不给别名侧任何放行
                    continue
                bits = _READ_BITS_DIR if stat.S_ISDIR(mode) else _READ_BITS_FILE
                rules.append(FsRule(path=child, access_fs=bits))
            else:
                _walk(child, under)

    _walk(root, specials)
    for p in write_paths:
        rules.append(FsRule(path=os.path.realpath(p), access_fs=_WRITE_BITS_DIR))
    return rules


@dataclass(frozen=True)
class LandlockPlan:
    """已协商好的规则集（父进程构造一次，子进程 preexec 执行）。"""

    rules: tuple[FsRule, ...]
    handled_fs: int
    handled_net: int

    @classmethod
    def build(
        cls,
        *,
        write_paths: Sequence[str],
        credential_paths: Sequence[str],
        network: bool,
        libc: ctypes.CDLL | None = None,
    ) -> "LandlockPlan":
        abi = probe_abi(libc)
        masks = handled_masks(abi=abi, network=network)
        if masks is None:
            raise LandlockError(
                f"内核 landlock ABI 不足（探测值 {abi}，需要 ≥{LANDLOCK_MIN_ABI}，"
                "内核 ≥6.7；Linux 备选请优先安装 bubblewrap），fail-closed 拒绝执行"
            )
        rules = build_fs_rules(
            root=os.sep, credential_paths=credential_paths, write_paths=write_paths
        )
        return cls(rules=tuple(rules), handled_fs=masks[0], handled_net=masks[1])

    def as_preexec(self) -> Callable[[], None]:
        """给 ``Popen(preexec_fn=…)`` 的钩子（fork 后、exec 前在子进程执行）。

        fork 后的线程安全约束（与 ``local._safe_limit`` 同一先例）：这里只做
        syscall 与 ctypes 调用；路径枚举/规则构造已在父进程 ``build`` 完成。
        子进程内逐条 open→add→close（O_CLOEXEC），不新增长持 FD。
        """
        rule_args = [(os.fsencode(r.path), r.access_fs) for r in self.rules]
        handled_fs = self.handled_fs
        handled_net = self.handled_net

        def _restrict() -> None:
            apply_rules(
                rules=rule_args, handled_fs=handled_fs, handled_net=handled_net
            )

        return _restrict


def apply_rules(
    *,
    rules: Sequence["tuple[bytes, int]"],
    handled_fs: int,
    handled_net: int,
    libc: ctypes.CDLL | None = None,
) -> None:
    """在当前（子）进程施加 landlock 限制；任何一步失败抛 LandlockError。

    顺序（内核要求）：create_ruleset → add_rule×N → PR_SET_NO_NEW_PRIVS
    → restrict_self → close。单条规则的 open 失败按「跳过 = 收紧」处理
    （deny 方向安全），规则集/加规则/提交失败一律 fail-closed 中止。
    """
    libc = libc or _load_libc()
    syscall = libc.syscall
    syscall.restype = ctypes.c_long

    attr = _RulesetAttr(handled_access_fs=handled_fs, handled_access_net=handled_net)
    # net 未托管时不传第二个字段（ABI<4 内核也接受 size=8 的旧布局）
    size = ctypes.sizeof(_RulesetAttr) if handled_net else 8
    ruleset_fd = syscall(
        SYS_LANDLOCK_CREATE_RULESET, ctypes.byref(attr), size, 0
    )
    if ruleset_fd < 0:
        raise LandlockError(
            f"landlock_create_ruleset 失败 errno={ctypes.get_errno()}（fail-closed）"
        )
    try:
        for path_bytes, access_fs in rules:
            try:
                # O_PATH 在 Linux 上存在；macOS 桩测试经 mock，getattr 兜底 0 不影响真档
                open_flags = getattr(os, "O_PATH", 0) | os.O_CLOEXEC | os.O_NOFOLLOW
                parent_fd = os.open(path_bytes, open_flags)
            except OSError:
                continue  # 收紧方向：少一条放行规则，不放宽
            rule_attr = _PathBeneathAttr(allowed_access=access_fs, parent_fd=parent_fd)
            try:
                rc = syscall(
                    SYS_LANDLOCK_ADD_RULE,
                    ruleset_fd,
                    LANDLOCK_RULE_PATH_BENEATH,
                    ctypes.byref(rule_attr),
                    0,
                )
                if rc != 0:
                    raise LandlockError(
                        f"landlock_add_rule 失败 errno={ctypes.get_errno()}（fail-closed）"
                    )
            finally:
                os.close(parent_fd)
        if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            raise LandlockError(
                f"prctl(PR_SET_NO_NEW_PRIVS) 失败 errno={ctypes.get_errno()}（fail-closed）"
            )
        if syscall(SYS_LANDLOCK_RESTRICT_SELF, ruleset_fd, 0) != 0:
            raise LandlockError(
                f"landlock_restrict_self 失败 errno={ctypes.get_errno()}（fail-closed）"
            )
    finally:
        try:
            os.close(ruleset_fd)
        except OSError:
            pass  # fd 无效时保住原始异常（fail-closed 语义不被掩盖）


def runner_preexec(
    *,
    write_paths: Sequence[str],
    credential_paths: Sequence[str],
    network: bool,
    libc: ctypes.CDLL | None = None,
) -> Callable[[], None]:
    """一站式入口：探测 + 构造规则 + 返回 preexec 钩子。

    供 LocalHardenedRunner（脚本档，network=False）与 HardenedPiProcessFactory
    （net 档，network=True）调用；探测/构造失败抛 LandlockError，由调用方转成
    各自的 fail-closed 语义（RunResult ran=False / PiProcessError）。
    """
    plan = LandlockPlan.build(
        write_paths=write_paths,
        credential_paths=credential_paths,
        network=network,
        libc=libc,
    )
    return plan.as_preexec()
