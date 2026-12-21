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
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

REPO_ROOT = Path(__file__).resolve().parent.parent
BRANCH_PREFIX = "selfiter/"
GATE_ENV = "XINGHUAN_SELFITER_GATE"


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
        }


class Implementer(Protocol):
    name: str

    def implement(self, worktree: Path, task: TaskSpec) -> None: ...


ImplementerBackend = Implementer

class ScriptImplementer:
    """在 worktree 里执行 bash 实现脚本（未来可由 mini agent 驱动生成）。"""

    name = "script"

    def __init__(self, script: str, timeout: float = 300.0) -> None:
        self.script = script
        self.timeout = timeout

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


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def run_track(
    task: TaskSpec,
    *,
    implementer: Implementer,
    repo_root: Path = REPO_ROOT,
    workroot: Path | None = None,
    keep: bool = False,
    test_timeout: float = 900.0,
    base: str = "HEAD",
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
        except Exception as exc:  # noqa: BLE001
            destroy(keep, False)
            return finish(False, "failed_impl", error=f"{type(exc).__name__}: {exc}")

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
            return finish(False, "failed_test", error=f"测试超时（>{test_timeout:.0f}s）")
        tail = "\n".join((proc.stdout + proc.stderr).strip().splitlines()[-40:])
        if proc.returncode != 0 or "FAILED" in tail or "OK" not in tail:
            destroy(keep, False)
            return finish(False, "failed_test", test_summary=tail, error="测试未通过")

        # ---- 闸门 5：测试绿才 commit（只 commit 在分支上）
        _git(worktree, "add", "-A")
        committed = _git(worktree, "commit", "-m", f"selfiter: {task.title}", check=False)
        if committed.returncode != 0:
            destroy(keep, False)
            return finish(False, "failed_commit", test_summary=tail, error=committed.stderr.strip()[:300])
        sha = _git(worktree, "rev-parse", "HEAD").stdout.strip()
        destroy(keep, True)  # 分支保留等人工 review；worktree 目录默认清掉
        return finish(True, "committed", test_summary=tail, commit=sha)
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
                       help="mini = 用 MiniAgentRunner（真实 LLM）实现")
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
    run_p.add_argument("--total-timeout", type=float, default=900.0)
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
        if args.implementer == "mini":
            from .mini_agent import MiniAgentConfig

            chat = build_chat(args.kb_config if Path(args.kb_config).exists() else None)
            mini_config = MiniAgentConfig(
                max_steps=args.max_steps,
                step_timeout=60.0,
                total_timeout=args.total_timeout,
                max_consecutive_errors=3,
                max_total_tokens=args.max_total_tokens,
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
    """M3 interface stub; activation follows dynamic-routing validation."""

    name = "pi"

    def __init__(
        self,
        manager=None,
        *,
        run_timeout: float = 900.0,
        max_escalations: int = 1,
    ) -> None:
        self.manager = manager
        self.run_timeout = run_timeout
        self.max_escalations = max_escalations

    def implement(self, worktree: Path, task: TaskSpec) -> None:
        raise NotImplementedError(
            "pi selfiter backend 是 M3 预留接口；当前自主实现仍使用 mini backend"
        )


if __name__ == "__main__":
    main()
