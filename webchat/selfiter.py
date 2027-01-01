"""自我迭代的安全轨道（L2 隔离实现）。

设计目标：让 agent（或人）在**完全隔离**的 git worktree 分支上实现改动，
全量测试通过才在分支上 commit；主仓库和线上服务永不接触实现过程。

闸门：
1. 主仓库必须干净（未提交改动 = 拒绝运行）；
2. 分支/worktree 路径唯一（不覆盖任何已有产物）；
3. 实现者脚本失败 → 销毁；
4. 全量测试失败/超时 → 销毁；
5. 只有 commit 成功才保留分支，等待人工 review 合并。

环境变量 XINGHUAN_SELFITER_GATE=1 由测试门禁自动设置，
标记"正在门禁里跑测试"，selfiter 自己的测试用例据此跳过，
防止 测试套件 → 开新轨道 → 再跑测试套件 的无限递归。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import getpass
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

REPO_ROOT = Path(__file__).resolve().parent.parent
BRANCH_PREFIX = "selfiter/"
GATE_ENV = "XINGHUAN_SELFITER_GATE"
REFLECT_TIMEOUT_SECONDS = 60.0
LOG = logging.getLogger("webchat.selfiter")


# ------------------------------------------------------------------ model


@dataclass
class TaskSpec:
    task_id: str
    title: str
    instructions: str = ""


@dataclass
class TrackResult:
    ok: bool
    phase: str
    branch: str = ""
    worktree: str = ""
    test_summary: str = ""
    commit: str = ""
    error: str = ""
    duration_seconds: int = 0
    warning: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "phase": self.phase,
            "branch": self.branch,
            "worktree": self.worktree,
            "test_summary": self.test_summary,
            "commit": self.commit,
            "error": self.error,
            "duration_seconds": self.duration_seconds,
            "warning": self.warning,
        }


class Implementer(Protocol):
    name: str

    def implement(self, worktree: Path, task: TaskSpec) -> None: ...


class ImplementerBackend(Protocol):
    """Common autonomous implementation engine contract.

    ScriptImplementer, MiniAgentImplementer, and PiImplementerBackend are
    siblings behind run_track; none is privileged by this protocol.
    """

    name: str

    def implement(self, worktree: Path, task: TaskSpec) -> None: ...

class ScriptImplementer:
    """在 worktree 里执行 bash 实现脚本（未来可由 mini agent 驱动生成）。"""

    name = "script"

    def __init__(self, script: str, timeout: float = 300.0) -> None:
        self.script = script
        self.timeout = timeout
        self.warnings: list[str] = []

    def implement(self, worktree: Path, task: TaskSpec) -> None:
        proc = subprocess.run(
            ["bash", "-c", self.script],
            cwd=worktree,
            capture_output=True,
            text=True,
            timeout=self.timeout,
            env={**os.environ, "XINGHUAN_TASK_ID": task.task_id},
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"实现脚本失败（exit={proc.returncode}）：{proc.stderr.strip()[:500]}"
            )


class NoopImplementer:
    """什么都不做——用于验证"零改动"守卫。"""

    name = "noop"

    def implement(self, worktree: Path, task: TaskSpec) -> None:
        _ = worktree, task


# ------------------------------------------------------------------ track


class SelfiterCostGuardError(RuntimeError):
    """Raised when a backend's task-level cost/quota guard blocks implementation."""


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def _reflect_after_commit(
    task: TaskSpec,
    repo_root: Path,
    worktree: Path,
    commit: str,
    reflect_llm: Any = None,
) -> None:
    """Committed 阶段钩子：异步提炼技能草稿（draft，不注册生效）。"""
    try:
        from .procedural_memory import reflect_and_store
    except Exception as exc:  # noqa: BLE001
        LOG.warning("procedural memory 钩子不可用：%s", exc)
        return

    trajectory = _locate_trajectory(task, worktree)
    if trajectory is None:
        LOG.info("selfiter %s：未找到轨迹，跳过技能提炼", task.task_id)
        return

    llm = reflect_llm
    if llm is None:
        llm = _default_reflect_llm()
    if llm is None:
        LOG.info("selfiter %s：无可用 LLM，跳过技能提炼", task.task_id)
        return

    target_dir = repo_root / "webchat" / "skills" / "generated"
    audit = _local_audit(repo_root)

    def run() -> None:
        try:
            draft = reflect_and_store(
                trajectory,
                llm,
                target_dir=target_dir,
                audit=audit,
                fallback_name=task.task_id,
                run_id=commit,
            )
            if draft is not None:
                LOG.info("selfiter %s：技能草稿已落盘 %s", task.task_id, draft.path)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("procedural memory 提炼失败（soft）：%s", exc)

    try:
        thread = threading.Thread(
            target=run, name=f"selfiter-reflect-{task.task_id}", daemon=True
        )
        thread.start()
        thread.join(timeout=REFLECT_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001
        LOG.warning("procedural memory 线程启动失败（soft）：%s", exc)


def _locate_trajectory(task: TaskSpec, worktree: Path) -> Path | None:
    """Find the trajectory produced by the implementer (json or jsonl)."""
    from .procedural_memory import locate_trajectory

    return locate_trajectory(task.task_id, worktree)


def _default_reflect_llm():
    """Best-effort LLM callable from the configured KB provider (None if mock)."""
    try:
        chat = build_chat(None)
    except BaseException as exc:  # noqa: BLE001 - SystemExit included
        LOG.info("selfiter 反思：未配置可用 LLM（%s）", exc)
        return None

    def _call(system: str, user: str, max_tokens: int = 2000) -> str:
        return str(chat(system, user, max_tokens=max_tokens) or "")

    return _call


def _local_audit(repo_root: Path):
    """Audit log on the local sqlite db, or None when unavailable."""
    try:
        from .observability import AuditLog

        data_dir = Path(
            os.getenv("WEBCHAT_DATA_DIR") or (REPO_ROOT / "webchat" / "data")
        )
        db_path = Path(
            os.getenv("WEBCHAT_DB") or (data_dir / "webchat.sqlite3")
        )
        if not db_path.exists():
            return None
        return AuditLog(db_path)
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------------------------ eval gate

# 工具类产物：注册表 / xh-* CLI / 技能定义——这类改动必须自带验收场景（P7）
TOOL_FILE_RE = re.compile(
    r"^(webchat/tools[^/]*\.py|scripts/xh-[^/]+|.*SKILL\.md$)"
)
# 可执行验收场景：unittest 或 evals 家族（含 webchat/tests_slow/ 慢目录，
# 目录即规则：慢测试不进闸门 4 快套件，但同样算验收场景）
ACCEPTANCE_FILE_RE = re.compile(
    r"^(webchat/tests/test_.*\.py|webchat/tests_slow/test_.*\.py"
    r"|webchat/evals[^/]*\.py|webchat/memory_evals[^/]*\.py)"
)


def _porcelain_paths(porcelain: str) -> list[str]:
    """``git status --porcelain`` 输出 → 涉及的路径清单（含 rename 两侧）。"""
    paths: list[str] = []
    for line in porcelain.splitlines():
        if len(line) < 4:
            continue
        entry = line[3:].strip().strip('"')
        for part in entry.split(" -> "):
            part = part.strip().strip('"')
            if part:
                paths.append(part)
    return paths


def eval_gate_check(changed_paths: list[str]) -> tuple[bool, str]:
    """闸门 4.5（纯函数）：工具类改动必须自带可执行验收场景。

    返回 (通过?, 失败原因)。非工具类改动直接通过，不阻塞普通任务。
    """
    tool_paths = [p for p in changed_paths if TOOL_FILE_RE.match(p)]
    if not tool_paths:
        return True, ""
    acceptance = [p for p in changed_paths if ACCEPTANCE_FILE_RE.match(p)]
    if not acceptance:
        sample = ", ".join(tool_paths[:5])
        return False, (
            "新工具改动缺验收场景（selfiter eval gate）：触及 "
            f"{sample}，但 diff 中没有 webchat/tests/test_* 或 "
            "webchat/evals* / webchat/memory_evals* 的新增/修改——"
            "每个新工具必须自带至少一个可执行验收场景（P7 先度量后合并）。"
        )
    return True, ""


def run_track(
    task: TaskSpec,
    *,
    implementer: Implementer,
    repo_root: Path = REPO_ROOT,
    workroot: Path | None = None,
    keep: bool = False,
    test_timeout: float = 2400.0,
    base: str = "HEAD",
    reflect_llm: Any = None,
) -> TrackResult:
    started = time.monotonic()
    branch = BRANCH_PREFIX + task.task_id
    workroot = workroot or (repo_root / "webchat" / "data" / "selfiter")
    workroot.mkdir(parents=True, exist_ok=True)
    worktree = workroot / task.task_id

    def finish(ok: bool, phase: str, **kw: Any) -> TrackResult:
        result = TrackResult(
            ok=ok,
            phase=phase,
            branch=branch,
            worktree=str(worktree),
            duration_seconds=int(time.monotonic() - started),
            **kw,
        )
        summary_path = workroot / f"{task.task_id}.result.json"
        try:
            summary_path.write_text(
                json.dumps(result.to_dict(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass
        return result

    def destroy(keep_worktree: bool, keep_branch: bool) -> None:
        if not keep_worktree:
            _git(repo_root, "worktree", "remove", "--force", str(worktree), check=False)
            _git(repo_root, "worktree", "prune", check=False)
        if not keep_branch:
            _git(repo_root, "branch", "-D", branch, check=False)

    # ---- 闸门 1：主仓库干净
    status = _git(repo_root, "status", "--porcelain", check=False)
    if status.returncode != 0 or status.stdout.strip():
        return finish(False, "aborted", error="主仓库有未提交改动，拒绝运行（先 commit/stash）")

    # ---- 闸门 2：分支与工作区唯一
    if _git(repo_root, "rev-parse", "--verify", branch, check=False).returncode == 0:
        return finish(False, "aborted", error=f"分支已存在：{branch}")
    if worktree.exists():
        return finish(False, "aborted", error=f"工作区已存在：{worktree}")

    # ---- 创建隔离 worktree
    created = _git(repo_root, "worktree", "add", str(worktree), "-b", branch, base, check=False)
    if created.returncode != 0:
        return finish(False, "aborted", error=f"worktree 创建失败：{created.stderr.strip()[:300]}")

    try:
        # ---- 实现
        try:
            implementer.implement(worktree, task)
        except SelfiterCostGuardError as exc:
            destroy(keep, False)
            return finish(False, "cost_guard", error=str(exc), warning=str(exc))
        except Exception as exc:  # noqa: BLE001
            destroy(keep, False)
            return finish(False, "failed_impl", error=f"{type(exc).__name__}: {exc}")
        implementation_warning = "; ".join(getattr(implementer, "warnings", []) or [])

        # ---- 闸门 3：必须有改动
        changed = _git(worktree, "status", "--porcelain")
        if not changed.stdout.strip():
            destroy(keep, False)
            return finish(False, "failed_impl", error="实现者没有产生任何改动")

        # ---- 闸门 4：全量测试（在 worktree 里跑）
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "unittest", "discover", "-s", "webchat/tests"],
                cwd=worktree,
                capture_output=True,
                text=True,
                timeout=test_timeout,
                env={**os.environ, GATE_ENV: "1"},
            )
        except subprocess.TimeoutExpired:
            destroy(keep, False)
            return finish(
                False, "failed_test", error=f"测试超时（>{test_timeout:.0f}s）",
                warning=implementation_warning,
            )
        tail = "\n".join((proc.stdout + proc.stderr).strip().splitlines()[-40:])
        if proc.returncode != 0 or "FAILED" in tail or "OK" not in tail:
            destroy(keep, False)
            return finish(
                False, "failed_test", test_summary=tail, error="测试未通过",
                warning=implementation_warning,
            )

        # ---- 闸门 4.5：工具类改动必须自带验收场景（P7）
        ok_eval, eval_reason = eval_gate_check(_porcelain_paths(changed.stdout))
        if not ok_eval:
            destroy(keep, False)
            return finish(
                False, "failed_eval_gate", error=eval_reason,
                warning=implementation_warning,
            )

        # ---- 闸门 5：测试绿才 commit（只 commit 在分支上）
        _git(worktree, "add", "-A")
        committed = _git(worktree, "commit", "-m", f"selfiter: {task.title}", check=False)
        if committed.returncode != 0:
            destroy(keep, False)
            return finish(False, "failed_commit", test_summary=tail, error=committed.stderr.strip()[:300])
        sha = _git(worktree, "rev-parse", "HEAD").stdout.strip()
        destroy(keep, True)  # 分支保留等人工 review；worktree 目录默认清掉
        # committed 阶段：异步提炼技能草稿（失败不影响结果）
        _reflect_after_commit(task, repo_root, worktree, sha, reflect_llm=reflect_llm)
        return finish(True, "committed", test_summary=tail, commit=sha, warning=implementation_warning)
    except KeyboardInterrupt:
        destroy(keep, False)
        raise


# ------------------------------------------------------------------ smoke


def check_meta_payload(status_code: int, headers: dict[str, str], body: str, *, public: bool) -> list[str]:
    """纯函数：给定响应三要素，返回问题列表（空 = 通过）。"""
    issues: list[str] = []
    if status_code != 200:
        return [f"/api/meta HTTP {status_code}"]
    try:
        data = json.loads(body)
    except ValueError:
        return ["/api/meta 响应不是 JSON"]
    if not data.get("name"):
        issues.append("meta 缺少 name")
    if not headers.get("strict-transport-security"):
        issues.append("缺少 HSTS 头")
    if not headers.get("x-frame-options"):
        issues.append("缺少 X-Frame-Options")
    if public and "mini_agent" not in data:
        issues.append("meta 缺少 mini_agent")
    if public and not (data.get("mini_agent") or {}).get("enabled"):
        issues.append("公网 mini_agent 未启用")
    return issues


def run_smoke(local_url: str, public_url: str | None = None, timeout: float = 15.0) -> tuple[bool, list[str]]:
    """部署冒烟：本地必查，公网可选。返回 (all_ok, issues)。"""
    import httpx

    issues: list[str] = []
    targets: list[tuple[str, bool]] = [(local_url.rstrip("/"), False)]
    if public_url:
        targets.append((public_url.rstrip("/"), True))

    for base, public in targets:
        label = "公网" if public else "本地"
        try:
            meta = httpx.get(f"{base}/api/meta", timeout=timeout, follow_redirects=False)
        except Exception as exc:  # noqa: BLE001
            issues.append(f"[{label}] 请求失败：{type(exc).__name__}: {exc}")
            continue
        headers = {k.lower(): v for k, v in meta.headers.items()}
        issues.extend(f"[{label}] {p}" for p in check_meta_payload(meta.status_code, headers, meta.text, public=public))
        try:
            login = httpx.post(
                f"{base}/api/auth/login",
                json={"username": "smoke-probe", "password": "wrong-password"},
                timeout=timeout,
            )
        except Exception as exc:  # noqa: BLE001
            issues.append(f"[{label}] 登录探针失败：{exc}")
            continue
        if login.status_code not in (401, 429):
            issues.append(f"[{label}] 错误密码登录返回 {login.status_code}（期望 401/429）")
    return (not issues), issues


# ------------------------------------------------------------------- cli


def main() -> None:
    parser = argparse.ArgumentParser(description="星环自我迭代轨道（L2 隔离实现 + 冒烟）")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="在隔离 worktree 里实现一个任务")
    run_p.add_argument("--task-id", required=True)
    run_p.add_argument("--title", required=True)
    run_p.add_argument("--instructions", default="")
    run_p.add_argument("--script", default="", help="bash 实现脚本；为空则用 noop 实现者")
    run_p.add_argument("--implementer", choices=["script", "noop", "mini"], default=None,
                       help="兼容旧口径：script/noop/mini；省略时由 --backend 选择")
    run_p.add_argument(
        "--backend",
        choices=["mini", "pi"],
        default=(os.getenv("WEBCHAT_SELFITER_BACKEND") or "mini").strip().lower(),
        help="自主实现引擎；默认 mini，pi 需显式选择",
    )
    run_p.add_argument("--instructions-file", default="", help="任务说明文件（mini 实现者用）")
    run_p.add_argument("--kb-config", default="webchat/kb.config.local.json",
                       help="mini 实现者的 KB 配置（取 chat 模型）")
    run_p.add_argument("--max-steps", type=int, default=14)
    run_p.add_argument(
        "--max-total-tokens",
        type=int,
        default=max(0, int(os.getenv("WEBCHAT_SELFITER_MAX_TOTAL_TOKENS", "120000"))),
        help="单次自主任务的 prompt+completion token 上限（0 = 不限制）",
    )
    run_p.add_argument(
        "--min-balance-cny",
        type=float,
        default=float(os.getenv("WEBCHAT_DEEPSEEK_MIN_BALANCE_CNY", "2.0")),
        help="DeepSeek 自主任务最低余额；低于该值直接拒绝启动",
    )
    run_p.add_argument("--total-timeout", type=float, default=2400.0)
    run_p.add_argument("--keep", action="store_true", help="失败/成功后都保留 worktree 目录供检查")
    run_p.add_argument("--base", default="HEAD", help="分支基点（默认当前 HEAD）")
    run_p.add_argument("--dir", default="", help="workroot 覆盖")

    smoke_p = sub.add_parser("smoke", help="部署冒烟检查")
    smoke_p.add_argument("--local", default="http://127.0.0.1:8787")
    smoke_p.add_argument("--public", default=os.getenv("XINGHUAN_PUBLIC_URL", "https://chat.rexob.dpdns.org"))
    smoke_p.add_argument("--no-public", action="store_true")

    args = parser.parse_args()

    if args.command == "run":
        instructions = args.instructions
        if args.instructions_file:
            instructions = Path(args.instructions_file).read_text(encoding="utf-8")
        task = TaskSpec(task_id=args.task_id, title=args.title, instructions=instructions)
        if args.implementer is None and args.backend == "pi":
            from .config import Settings
            from .db import init_db
            from .observability import AuditLog
            from .pi_usage import PiUsageStore

            settings = Settings.from_env()
            init_db(settings.db_path)
            balance = None
            startup_warning = ""
            try:
                from .cost_guard import balance_from_config
                from kb.config import load_config

                balance = balance_from_config(
                    load_config(args.kb_config if Path(args.kb_config).exists() else None),
                    threshold=args.min_balance_cny,
                )
                if balance.blocked:
                    blocked = TrackResult(ok=False, phase="cost_guard", error=balance.warning)
                    print(json.dumps(blocked.to_dict(), ensure_ascii=False, indent=2))
                    sys.exit(1)
                if balance.total_balance is not None and balance.warning:
                    startup_warning = balance.warning
            except SystemExit:
                if not Path(args.kb_config).exists():
                    raise
                # Local KB config is optional for pi startup; balance preflight
                # is best effort and cannot expose its key.
                balance = None
            if startup_warning:
                print("  [pi] 低余额提示", startup_warning, flush=True)

            def mini_fallback():
                chat = build_chat(args.kb_config if Path(args.kb_config).exists() else None)
                from .mini_agent import MiniAgentConfig

                mini_config = MiniAgentConfig(
                    max_steps=args.max_steps,
                    step_timeout=60.0,
                    total_timeout=args.total_timeout,
                    max_consecutive_errors=3,
                    max_total_tokens=args.max_total_tokens,
                    # selfiter 没有后续 agent 可升级；关闭 mini 的升级阈值，
                    # 否则 20k tokens 时会被 TokenThresholdReached 提前终止。
                    escalate_total_tokens=0,
                )
                return MiniAgentImplementer(
                    chat,
                    config=mini_config,
                    balance_gate=(lambda: balance) if balance is not None else None,
                    startup_warning=startup_warning,
                )

            implementer: Implementer = PiImplementerBackend(
                settings,
                usage_store=PiUsageStore(settings.db_path),
                audit=AuditLog(settings.db_path),
                fallback_factory=mini_fallback,
                user_id=os.getenv("WEBCHAT_SELFITER_USER_ID") or getpass.getuser(),
                max_total_tokens=args.max_total_tokens,
                total_timeout=args.total_timeout,
                output_reserve_tokens=int(settings.pi_agent_output_reserve_tokens),
                restart_attempts=int(settings.pi_agent_restart_attempts),
                restart_backoff_seconds=float(settings.pi_agent_restart_backoff_seconds),
            )
        elif args.implementer == "mini" or (args.backend == "mini" and args.implementer is None):
            from .mini_agent import MiniAgentConfig

            chat = build_chat(args.kb_config if Path(args.kb_config).exists() else None)
            mini_config = MiniAgentConfig(
                max_steps=args.max_steps,
                step_timeout=60.0,
                total_timeout=args.total_timeout,
                max_consecutive_errors=3,
                max_total_tokens=args.max_total_tokens,
                escalate_total_tokens=0,
            )
            balance_gate = None
            startup_warning = ""
            from .cost_guard import balance_from_config
            from kb.config import load_config

            balance = balance_from_config(
                load_config(args.kb_config if Path(args.kb_config).exists() else None),
                threshold=args.min_balance_cny,
            )
            if balance.blocked:
                blocked = TrackResult(ok=False, phase="cost_guard", error=balance.warning)
                print(json.dumps(blocked.to_dict(), ensure_ascii=False, indent=2))
                sys.exit(1)
            if balance.total_balance is not None and balance.warning:
                startup_warning = balance.warning
            balance_gate = lambda: balance  # noqa: E731 - already fetched once for the CLI
            implementer: Implementer = MiniAgentImplementer(
                chat,
                config=mini_config,
                balance_gate=balance_gate,
                startup_warning=startup_warning,
            )
        elif args.script:
            implementer = ScriptImplementer(args.script)
        else:
            implementer = NoopImplementer()
        result = run_track(
            task,
            implementer=implementer,
            keep=args.keep,
            base=args.base,
            workroot=Path(args.dir) if args.dir else None,
        )
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
        sys.exit(0 if result.ok else 1)

    if args.command == "smoke":
        ok, issues = run_smoke(args.local, None if args.no_public else args.public)
        for issue in issues:
            print("✗", issue)
        print("冒烟通过" if ok else "冒烟未通过")
        sys.exit(0 if ok else 1)




class MiniAgentImplementer:
    """用 MiniAgentRunner（真实 LLM，如 GLM）在 worktree 里实现任务。

    这就是 L2 的"自动实现者"：模型通过 bash 每步一条命令，在工作区内
    读写文件、跑测试、自我修正；全程轨迹落盘（trajectory.json）。
    """

    name = "mini-agent"

    def __init__(
        self,
        chat,
        *,
        config=None,
        venv_python: str = "",
        balance_gate=None,
        startup_warning: str = "",
    ) -> None:
        self.chat = chat
        self.config = config
        self.venv_python = venv_python or str(REPO_ROOT / ".venv" / "bin" / "python")
        self.balance_gate = balance_gate
        self.startup_warning = startup_warning
        self.warnings: list[str] = []

    def implement(self, worktree: Path, task: TaskSpec) -> None:
        from .config import Settings
        from .mini_agent import MiniAgentRunner
        from .sandbox import build_sandbox_runner

        settings = Settings.from_env()
        sandbox = build_sandbox_runner(settings)
        warnings: list[str] = []
        if self.balance_gate is not None:
            balance = self.balance_gate()
            if getattr(balance, "blocked", False):
                raise RuntimeError(f"成本护栏阻止任务：{balance.warning}")
            if balance.warning and balance.low:
                warnings.append(balance.warning)
        if self.startup_warning:
            warnings.append(self.startup_warning)
        runner = MiniAgentRunner(
            settings, sandbox, self.chat, config=self.config,
            run_id=f"selfiter-{task.task_id}",
        )
        runner.warnings.extend(warnings)
        wt = str(worktree)
        prompt = (
            f"开发任务：{task.title}\n\n{task.instructions}\n\n"
            f"工作区（git worktree）绝对路径：{wt}\n\n"
            "硬性要求：\n"
            f"1. 所有文件读写都必须在工作区内：命令以 cd {wt} && 开头；\n"
            f"2. 运行测试用：cd {wt} && {self.venv_python} -m unittest <目标测试> -v；\n"
            "3. 写文件用 heredoc 时结束符必须加引号（<<'EOF'）防止变量展开；\n"
            "4. 只做任务要求的改动，不要修改任务范围外的文件；\n"
            "5. 测试全部通过后，用 FINAL: 简短总结改动。\n"
        )
        result = runner.run(
            prompt,
            on_status=lambda t, d: print(f"  [mini] {t} · {d}", flush=True),
        )
        self.warnings.extend(warnings)
        self.warnings.extend(getattr(result, "warnings", []) or [])
        if result.exit_status != "Submitted":
            raise RuntimeError(
                f"mini agent 异常结束（{result.exit_status}）：{result.answer[:300]}"
            )


def build_chat(kb_config: str | None):
    """从 KB 配置构建 chat 补全函数（要求非 mock provider）。"""
    sys.path.insert(0, str(REPO_ROOT))
    from kb.config import load_config
    from kb.providers import build_provider

    cfg = load_config(path=kb_config)
    provider = build_provider(cfg)
    if provider.is_mock:
        raise SystemExit("当前 provider 是 mock：mini 实现者需要真实 LLM（配好 key 再跑）")
    chat = getattr(provider.chat, "complete", None)
    if chat is None:
        raise SystemExit("provider.chat 没有 complete 接口")
    return chat


class PiImplementerBackend:
    """Autonomous implementation backend backed by a dedicated local pi RPC process.

    One task owns one process, one session directory, and one token budget.
    This is intentionally local-only: isolation remains the selfiter git
    worktree plus its five gates, not a container boundary.
    """

    name = "pi"

    def __init__(
        self,
        settings=None,
        *,
        usage_store=None,
        audit=None,
        client_factory=None,
        fallback_implementer: ImplementerBackend | None = None,
        fallback_factory=None,
        sleep=time.sleep,
        user_id: str = "selfiter",
        max_total_tokens: int = 120000,
        total_timeout: float = 2400.0,
        output_reserve_tokens: int = 4000,
        restart_attempts: int = 3,
        restart_backoff_seconds: float = 0.5,
    ) -> None:
        self.settings = settings
        self.usage_store = usage_store
        self.audit = audit
        self._external_client_factory = client_factory
        self.fallback_implementer = fallback_implementer
        self.fallback_factory = fallback_factory
        self._sleep = sleep
        self.user_id = user_id
        self.max_total_tokens = max(0, int(max_total_tokens))
        self.total_timeout = max(1.0, float(total_timeout))
        self.output_reserve_tokens = max(1, int(output_reserve_tokens))
        self.restart_attempts = max(1, int(restart_attempts))
        self.restart_backoff_seconds = max(0.0, float(restart_backoff_seconds))
        self.warnings: list[str] = []

    def implement(self, worktree: Path, task: TaskSpec) -> None:
        try:
            self._implement_with_pi(worktree, task)
        except SelfiterCostGuardError:
            raise
        except Exception as exc:  # noqa: BLE001
            # A missing binary or a process/protocol failure should not kill an
            # autonomous delivery when the proven mini engine is available. Cost
            # guard failures deliberately do not fall back: switching engines
            # would spend more money after the guard already stopped pi.
            if not self._is_pi_availability_failure(exc):
                raise
            fallback = self.fallback_implementer
            if fallback is None and self.fallback_factory is not None:
                fallback = self.fallback_factory()
            if fallback is None:
                raise RuntimeError(f"pi 后端不可用且没有 mini fallback：{exc}") from exc
            warning = f"pi 后端不可用，已回退 mini：{type(exc).__name__}: {exc}"
            self.warnings.append(warning)
            fallback.implement(worktree, task)
            self.warnings.extend(getattr(fallback, "warnings", []) or [])

    @staticmethod
    def _is_pi_availability_failure(exc: BaseException) -> bool:
        from .pi_agent import PiAgentError

        if not isinstance(exc, PiAgentError):
            return False
        # Budget/quota and a settled-but-aborted model run are policy/task
        # outcomes, while these subclasses mean the engine itself failed.
        from .pi_agent import PiProcessError, PiProtocolError, PiTimeoutError

        return isinstance(exc, (PiProcessError, PiProtocolError, PiTimeoutError))

    @staticmethod
    def _safe_segment(value: str) -> str:
        cleaned = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in value).strip("-")
        return cleaned or "task"

    @staticmethod
    def _redact_bash_command(command: str) -> str:
        value = str(command or "")
        replacements = [
            (r"(sk|pk)-[A-Za-z0-9_-]{8,}", r"\1-***"),
            (r"(?i)(DEEPSEEK_API_KEY|API_KEY|TOKEN|PASSWORD)\s*=\s*[^\s&;]+", r"\1=***"),
            (r"(?i)(Authorization\s*:\s*Bearer\s+)[^\s&;]+", r"\1***"),
        ]
        for pattern, replacement in replacements:
            value = re.sub(pattern, replacement, value)
        return " ".join(value.split())[:1000]

    def _settings(self):
        if self.settings is not None:
            return self.settings
        from .config import Settings

        self.settings = Settings.from_env()
        return self.settings

    def _build_config(self, settings, worktree: Path, task: TaskSpec):
        from .pi_agent import PiAgentConfig

        run_id = self._safe_segment(task.task_id)
        session_dir = Path(settings.data_dir).expanduser() / "runs" / "selfiter" / run_id
        session_dir.mkdir(parents=True, exist_ok=True)
        return PiAgentConfig(
            command=str(settings.pi_command),
            cwd=str(worktree.resolve()),
            session_dir=str(session_dir),
            session_id=f"selfiter-{run_id}",
            provider=str(settings.pi_provider),
            model=str(settings.pi_model),
            tools=str(getattr(settings, "pi_agent_tools", "read,edit,write,bash")),
            agent_dir=str(Path(settings.data_dir).expanduser() / "runs" / "pi" / "agent-dir"),
            start_timeout=float(settings.pi_start_timeout),
            run_timeout=self.total_timeout,
        )

    def _client(self, config):
        if self._external_client_factory is not None:
            return self._external_client_factory(config)
        from .pi_agent import PiRpcClient

        # P1 默认开：pi 子进程包 OS 原语沙箱（net 档：worktree + 临时目录 +
        # data_dir/runs 可写，出站放行，其余只读 + 凭据拒读）。后端不可用时
        # 工厂 fail-closed 抛 PiProcessError，走既有 pi→mini 可用性回退。
        # 一键回退：WEBCHAT_PI_SANDBOX_HARDENED=0。
        from .sandbox.hardened_pi import hardened_pi_enabled

        if hardened_pi_enabled(self._settings()):
            from .sandbox.hardened_pi import HardenedPiProcessFactory

            factory = HardenedPiProcessFactory(
                workspace=config.cwd,
                data_dir=Path(getattr(self._settings(), "data_dir", "")).expanduser() / "runs",
            )
            return PiRpcClient(config, process_factory=factory)
        return PiRpcClient(config)

    def _skills_section(self, settings, worktree: Path | None = None) -> str:
        """``## 可用技能`` prompt section from SQLite-enabled generated skills.

        Progressive disclosure: only names + five-elements digests are
        injected; draft/disabled/unauthorized skills never appear.  Any
        failure here must not block a pi run, so it degrades to "".
        """
        try:
            from .skills_registry import available_skills_section, load_available_skills

            skills = load_available_skills(
                getattr(settings, "db_path", None), cwd=worktree
            )
            return available_skills_section(skills)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("可用技能注入不可用（soft）：%s", exc)
            return ""

    def _build_prompt(self, worktree: Path, task: TaskSpec, settings=None) -> str:
        wt = str(worktree.resolve())
        base = (
            f"开发任务：{task.title}\n\n{task.instructions}\n\n"
            f"工作区（git worktree）绝对路径：{wt}\n\n"
            "硬性要求：\n"
            f"1. 所有文件操作必须在当前 cwd（{wt}）内完成；\n"
            f"2. 运行测试只针对本次新增/修改的测试文件，优先用："
            f"{REPO_ROOT / '.venv' / 'bin' / 'python'} -m unittest <目标测试> -v；\n"
            "3. 禁止跑全量测试套件；全量门禁由 selfiter 在实现完成后统一执行；\n"
            "4. 禁止任何 git 写操作（add、commit、stash、checkout、restore、push 等）；\n"
            "5. 只做任务要求的改动，不修改范围外文件；\n"
            "6. 完成后简短总结改动与已运行的目标测试；\n"
            "7. 若本次改动新增或修改了工具（webchat/tools*.py、scripts/xh-*、"
            "技能 SKILL.md），必须同步交付至少一个可执行的验收场景："
            "webchat/tests/test_* 或 webchat/evals* 场景文件，并在总结中写明场景名；"
            "否则全量门禁不通过。\n"
        )
        if settings is None:
            try:
                settings = self._settings()
            except Exception:  # noqa: BLE001 - 未配置时等价于无可用技能
                settings = None
        section = self._skills_section(settings, worktree) if settings is not None else ""
        if section:
            base += "\n" + section + "\n"
        return base

    def _audit(self, *, event_type: str, action: str, status: str = "ok", metadata=None, conversation_id: str = "") -> None:
        if self.audit is None:
            return
        self.audit.record(
            event_type=event_type,
            component="selfiter_pi",
            action=action,
            status=status,
            metadata=metadata or {},
            user_id=self.user_id,
            conversation_id=conversation_id,
        )

    def _quota_check(self, *, conversation_id: str, projected_tokens: int) -> None:
        if self.usage_store is None:
            return
        settings = self._settings()
        decision = self.usage_store.check_quota(
            self.user_id,
            window_seconds=int(getattr(settings, "pi_agent_quota_window_seconds", 86400)),
            max_total_tokens=int(getattr(settings, "pi_agent_max_total_tokens_per_window", 0)),
            max_cost_total=float(getattr(settings, "pi_agent_max_cost_per_window_cny", 0)),
            projected_tokens=projected_tokens,
        )
        if not decision.get("allowed"):
            self._audit(
                event_type="pi_quota",
                action="selfiter",
                status="blocked",
                metadata={"decision": decision},
                conversation_id=conversation_id,
            )
            raise SelfiterCostGuardError(str(decision.get("reason") or "pi 24h 配额已超限"))

    def _observe(self, *, events: list[dict[str, Any]], conversation_id: str):
        def observe(record: dict[str, Any]) -> None:
            events.append(record)
            if record.get("type") == "tool_execution_start" and record.get("toolName") == "bash":
                args = record.get("args")
                command = args.get("command") if isinstance(args, dict) else ""
                command_text = self._redact_bash_command(command)
                self._audit(
                    event_type="pi_bash_command",
                    action="bash",
                    metadata={
                        "command": command_text,
                        "command_sha256": hashlib.sha256(
                            command_text.encode("utf-8")
                        ).hexdigest(),
                        "tool_call_id": str(record.get("toolCallId") or ""),
                    },
                    conversation_id=conversation_id,
                )

        return observe

    @classmethod
    def _safe_events(cls, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        from .pi_handoff import redact_handoff_text

        def clean(value: Any) -> Any:
            if isinstance(value, str):
                return redact_handoff_text(value)
            if isinstance(value, dict):
                return {key: clean(item) for key, item in value.items()}
            if isinstance(value, list):
                return [clean(item) for item in value]
            return value

        safe: list[dict[str, Any]] = []
        for event in events:
            item = dict(event)
            if item.get("type") == "tool_execution_start" and item.get("toolName") == "bash":
                args = item.get("args")
                if isinstance(args, dict):
                    item["args"] = {
                        **args,
                        "command": cls._redact_bash_command(args.get("command")),
                    }
            safe.append(clean(item))
        return safe

    def _append_trajectory(self, session_dir: Path, record: dict[str, Any]) -> None:
        with (session_dir / "trajectory.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")

    def _record_result_usage(self, *, prompt: str, result, budget, attempt: int, conversation_id: str) -> None:
        usage = result.usage
        if usage is not None and usage.total_tokens > 0:
            prompt_tokens = usage.input_tokens + usage.cache_read_tokens + usage.cache_write_tokens
            completion_tokens = usage.output_tokens
            estimated = False
        else:
            from kb.context_budget import estimate_tokens

            prompt_tokens = estimate_tokens(prompt) + 8
            completion_tokens = estimate_tokens(result.text)
            estimated = True

        if self.usage_store is not None:
            self.usage_store.record(
                user_id=self.user_id,
                conversation_id=conversation_id,
                session_id=result.session_id,
                session_file=result.session_file,
                provider=usage.provider if usage else "",
                model=usage.model if usage else "",
                input_tokens=usage.input_tokens if usage else 0,
                output_tokens=usage.output_tokens if usage else 0,
                cache_read_tokens=usage.cache_read_tokens if usage else 0,
                cache_write_tokens=usage.cache_write_tokens if usage else 0,
                total_tokens=usage.total_tokens if usage else prompt_tokens + completion_tokens,
                cost_total=usage.cost_total if usage else 0.0,
                status="aborted" if result.aborted else "ok",
                request_id=f"selfiter-{conversation_id}-{attempt}",
            )
        try:
            budget.record(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                estimated=estimated,
            )
        except Exception as exc:  # TokenBudgetExceeded
            raise SelfiterCostGuardError(str(exc)) from exc

    def _implement_with_pi(self, worktree: Path, task: TaskSpec) -> None:
        from .cost_guard import TokenBudget, TokenBudgetExceeded
        from .pi_agent import PiProcessError, PiTimeoutError
        from .pi_handoff import redact_handoff_text

        settings = self._settings()
        conversation_id = self._safe_segment(task.task_id)
        prompt = self._build_prompt(worktree, task, settings)
        config = self._build_config(settings, worktree, task)
        session_dir = Path(config.session_dir)
        budget = TokenBudget(self.max_total_tokens)
        from kb.context_budget import estimate_tokens

        estimated_prompt = estimate_tokens(prompt) + 8
        self._quota_check(
            conversation_id=conversation_id,
            projected_tokens=estimated_prompt + self.output_reserve_tokens,
        )
        try:
            budget.check_headroom(estimated_prompt, self.output_reserve_tokens)
        except TokenBudgetExceeded as exc:
            raise SelfiterCostGuardError(str(exc)) from exc

        deadline = time.monotonic() + self.total_timeout
        last_error: Exception | None = None
        for attempt in range(1, self.restart_attempts + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PiTimeoutError(f"pi selfiter 总超时（>{self.total_timeout:.0f}s）")
            client = self._client(config)
            events: list[dict[str, Any]] = []
            try:
                client.start()
                result = client.prompt(
                    prompt,
                    timeout=remaining,
                    on_event=self._observe(events=events, conversation_id=conversation_id),
                )
            except PiProcessError as exc:
                try:
                    client.close(force=True)
                except Exception:  # noqa: BLE001 - broken process cleanup is best effort
                    pass
                self._append_trajectory(session_dir, {
                    "type": "selfiter_pi_error",
                    "attempt": attempt,
                    "error": str(exc),
                    "events": self._safe_events(events),
                })
                last_error = exc
                # A missing executable cannot recover by retrying the same argv.
                if str(exc).startswith("找不到 pi") or attempt >= self.restart_attempts:
                    raise
                self._sleep(self.restart_backoff_seconds * (2 ** (attempt - 1)))
                continue
            finally:
                try:
                    client.close()
                except Exception:  # noqa: BLE001 - broken process cleanup is best effort
                    pass

            self._append_trajectory(session_dir, {
                "type": "selfiter_pi_run",
                "attempt": attempt,
                "session_id": result.session_id,
                "session_file": result.session_file,
                "aborted": result.aborted,
                "text": redact_handoff_text(result.text),
                "usage": result.usage.public() if result.usage else budget.snapshot(),
                "events": self._safe_events(events),
            })
            self._audit(
                event_type="pi_usage",
                action="selfiter",
                metadata={
                    "attempt": attempt,
                    "session_id": result.session_id,
                    "session_file": result.session_file,
                    "token_usage": result.usage.public() if result.usage else budget.snapshot(),
                },
                conversation_id=conversation_id,
            )
            try:
                self._record_result_usage(
                    prompt=prompt,
                    result=result,
                    budget=budget,
                    attempt=attempt,
                    conversation_id=conversation_id,
                )
            except SelfiterCostGuardError:
                raise
            if result.aborted:
                raise RuntimeError("pi 任务被中止（agent_settled aborted=true）")
            return
        raise last_error or PiProcessError("pi selfiter 未能完成")


if __name__ == "__main__":
    main()
