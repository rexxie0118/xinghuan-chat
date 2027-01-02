"""Local development runner (DEV-ONLY).

This is the legacy dev implementation: a time-boxed subprocess in a temporary
directory. It is *not* a security boundary. Since ``LocalHardenedRunner``
(webchat/sandbox/hardened.py) landed, this runner is dev-only and must be
selected explicitly via ``WEBCHAT_SANDBOX=local``; the shipped default is
``local-hardened``. It exists behind ``SandboxRunner`` so production can swap
in Docker/Kubernetes without changing Agent orchestration.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ..object_store import build_artifact_store
from . import CALLBACK_MARKER, CodeModeSpec, RunRequest, RunResult

MAX_OUTPUT_CHARS = 20_000
MAX_ARTIFACT_BYTES = 2 * 1024 * 1024
MAX_ARTIFACTS_TOTAL = 10 * 1024 * 1024


class _CallbackState:
    """Mutable bookkeeping for one callback-enabled run."""

    def __init__(self, spec: CodeModeSpec) -> None:
        self.spec = spec
        self.allowed = set(spec.allow_tools)
        self.count = 0
        self.trace: list[dict[str, Any]] = []
        self.over_limit = False


def _safe_limit() -> None:
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CPU, (8, 8))
        resource.setrlimit(resource.RLIMIT_FSIZE, (2 * 1024 * 1024, 2 * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    except Exception:
        pass


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    return text if len(text) <= limit else text[:limit] + "\n… (输出已截断)"


class LocalSubprocessRunner:
    """DEV-ONLY runner（无沙箱）。

    自 LocalHardenedRunner（``webchat/sandbox/hardened.py``）落地起，本 runner
    降级为显式 dev-only：仅限本机开发用 ``WEBCHAT_SANDBOX=local`` 显式开启，
    非 dev 场景不再默认（默认已是 ``local-hardened``）。它对子进程没有
    文件系统/网络边界（只有 rlimit），不是安全边界。
    """

    name = "local"

    def __init__(self, settings: Any) -> None:
        self.settings = settings
        self.artifacts = build_artifact_store(settings)

    def _runtime_command(self, request: RunRequest, input_dir: Path) -> "list[str] | RunResult":
        """运行时命令行（沙箱 runner 在此挂钩把命令包进 OS 原语）。"""
        if request.runtime == "python":
            return [sys.executable, "-I", "-B", request.entrypoint, request.question[:4000]]
        if request.runtime == "bash":
            return ["/bin/bash", "--noprofile", "--norc", request.entrypoint, request.question[:4000]]
        node = shutil.which("node")
        if not node:
            return RunResult(
                ran=False,
                reason="当前环境没有 node",
                runner=self.name,
                run_id=request.run_id,
            )
        return [node, "--no-warnings", request.entrypoint, request.question[:4000]]

    def _preexec_hook(self, request: RunRequest, input_dir: Path) -> "Callable[[], None] | None":
        """Popen 前置钩子扩展点（fork 后子进程内执行；缺省 None，行为不变）。

        landlock 后端经此在子进程内施内核沙箱（无包装二进制的后端形态）；
        seatbelt/bwrap 不用此钩子（它们包装 argv）。钩子构造失败应抛异常，
        由 ``run`` 转 ran=False（fail-closed）。
        """
        return None

    def run(self, request: RunRequest) -> RunResult:
        if not request.entrypoint:
            return RunResult(
                ran=False,
                reason="该 Agent/Skill 没有配置入口脚本",
                runner=self.name,
                run_id=request.run_id,
            )
        if not request.allow_exec:
            return RunResult(
                ran=False,
                reason="服务端已禁用脚本执行（WEBCHAT_ALLOW_SCRIPT_EXEC=0）",
                runner=self.name,
                run_id=request.run_id,
            )
        if request.runtime not in {"python", "bash", "node"}:
            return RunResult(
                ran=False,
                reason=f"不支持的 runtime：{request.runtime}",
                runner=self.name,
                run_id=request.run_id,
            )

        root = Path(tempfile.mkdtemp(prefix=f"wc_run_{request.run_id}_"))
        input_dir = root / "in"
        output_dir = root / "out"
        input_dir.mkdir()
        output_dir.mkdir()
        started = time.perf_counter()
        proc = None
        try:
            for item in request.files:
                target = (input_dir / item["name"]).resolve()
                if not target.is_relative_to(input_dir.resolve()):
                    raise ValueError(f"非法输入路径：{item['name']}")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(item["content"], encoding="utf-8")
            initial_paths = {
                p.relative_to(input_dir).as_posix()
                for p in input_dir.rglob("*")
                if p.is_file()
            }
            entry = (input_dir / request.entrypoint).resolve()
            if not entry.is_relative_to(input_dir.resolve()):
                raise ValueError("入口脚本路径越界")
            if not entry.exists():
                return RunResult(
                    ran=False,
                    reason=f"入口脚本不存在：{request.entrypoint}",
                    runner=self.name,
                    run_id=request.run_id,
                )

            built = self._runtime_command(request, input_dir)
            if isinstance(built, RunResult):
                return built
            command = built
            try:
                preexec_extra = self._preexec_hook(request, input_dir)
            except Exception as exc:  # noqa: BLE001 - 钩子构造失败 = 拒绝执行（fail-closed）
                return RunResult(
                    ran=False,
                    reason=f"{type(exc).__name__}: {exc}",
                    runner=self.name,
                    run_id=request.run_id,
                )

            payload = json.dumps(
                {
                    "question": request.question,
                    "agent": {
                        "name": request.agent_name,
                        "description": request.agent_description,
                        "markdown": request.agent_markdown,
                        "entrypoint": request.entrypoint,
                    },
                    "context": request.context,
                },
                ensure_ascii=False,
            )
            env = {
                "PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                "HOME": str(root),
                "TMPDIR": str(root),
                "AGENT_INPUT_DIR": str(input_dir),
                "AGENT_OUTPUT_DIR": str(output_dir),
                "AGENT_RUN_ID": request.run_id,
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "PYTHONIOENCODING": "utf-8",
                "PYTHONUNBUFFERED": "1",
                "NODE_NO_WARNINGS": "1",
            }
            env.update({str(k): str(v) for k, v in request.env.items()})
            # preexec 顺序：landlock 钩子先行（子进程内要开 FD 加规则，需要完整
            # fd 余量），随后 _safe_limit 收紧 rlimit——与既有行为等价（landlock
            # 不用钩子时 preexec_fn 仍是 _safe_limit，P3 零回归）。
            preexec_fn = None
            if os.name == "posix":
                if preexec_extra is None:
                    preexec_fn = _safe_limit
                else:

                    def _preexec(_extra=preexec_extra):  # noqa: E306
                        _extra()
                        _safe_limit()

                    preexec_fn = _preexec
            proc = subprocess.Popen(
                command,
                cwd=str(input_dir),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                text=True,
                start_new_session=True,
                preexec_fn=preexec_fn,
            )
            if request.code_mode is not None and request.runtime != "python":
                return RunResult(
                    ran=False,
                    reason="code_mode 回调仅支持 python runtime",
                    runner=self.name,
                    run_id=request.run_id,
                )

            try:
                if request.code_mode is None:
                    stdout, stderr = proc.communicate(payload, timeout=request.timeout)
                    timed_out = False
                    state: _CallbackState | None = None
                else:
                    state = _CallbackState(request.code_mode)
                    stdout, stderr, timed_out = self._pump_with_callbacks(
                        proc, state, request, payload
                    )
            except subprocess.TimeoutExpired:
                timed_out = True
                self._kill_process_group(proc)
                stdout, stderr = proc.communicate()
            duration = int((time.perf_counter() - started) * 1000)
            return RunResult(
                ran=True,
                command=f"{request.runtime} {request.entrypoint}",
                exit_code=proc.returncode,
                stdout=_truncate(stdout or ""),
                stderr=_truncate(stderr or ""),
                timed_out=timed_out,
                duration_ms=duration,
                artifacts=self._persist_artifacts(
                    run_id=request.run_id,
                    input_dir=input_dir,
                    output_dir=output_dir,
                    initial_paths=initial_paths,
                ),
                runner=self.name,
                run_id=request.run_id,
                callbacks=list(state.trace) if state is not None else [],
                callback_over_limit=bool(state.over_limit) if state is not None else False,
            )
        except Exception as exc:  # noqa: BLE001 - execution failure is a trace, not a crash
            return RunResult(
                ran=False,
                reason=f"{type(exc).__name__}: {exc}",
                duration_ms=int((time.perf_counter() - started) * 1000),
                runner=self.name,
                run_id=request.run_id,
            )
        finally:
            shutil.rmtree(root, ignore_errors=True)

    @staticmethod
    def _kill_process_group(proc: subprocess.Popen[str]) -> None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:  # noqa: BLE001 - process group may already be gone
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass

    def _pump_with_callbacks(
        self,
        proc: subprocess.Popen[str],
        state: _CallbackState,
        request: RunRequest,
        payload: str,
    ) -> tuple[str, str, bool]:
        """Code Mode IO loop: keep stdin open, serve callback lines, enforce limits.

        Unlike ``communicate`` the payload JSON is passed via ``sys.argv`` (the
        question is already argument #1) so the child's stdin stays reserved
        for callback responses. Timeout, over-limit and child exit all end the
        loop; the child is always reaped before returning.
        """
        del payload  # 见 docstring：stdin 留给回调响应，载荷走 argv
        deadline = time.monotonic() + max(0.1, float(request.timeout))
        out_lines: list[str] = []
        stderr_chunks: list[str] = []
        timed_out = False

        def drain(stream, sink: list) -> None:
            try:
                for line in iter(stream.readline, ""):
                    sink.append(line)
            except Exception:  # noqa: BLE001 - stream closed mid-read
                pass

        stderr_thread = threading.Thread(
            target=drain, args=(proc.stderr, stderr_chunks), daemon=True
        )
        stderr_thread.start()

        lines: "queue.Queue[str | None]" = queue.Queue()

        def pump_stdout() -> None:
            try:
                for line in iter(proc.stdout.readline, ""):
                    lines.put(line)
            except Exception:  # noqa: BLE001
                pass
            finally:
                lines.put(None)

        stdout_thread = threading.Thread(target=pump_stdout, daemon=True)
        stdout_thread.start()

        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                try:
                    line = lines.get(timeout=remaining)
                except queue.Empty:  # noqa: BLE001 - bounded by deadline
                    timed_out = True
                    break
                if line is None:
                    break
                if line.startswith(CALLBACK_MARKER):
                    self._serve_callback(proc, state, line)
                    if state.over_limit:
                        # 超限即中断：回应错误后终止进程组，防止子进程无限重试
                        self._kill_process_group(proc)
                        # 给泵线程一点时间收尾，避免丢掉已产生的输出
                        stdout_thread.join(timeout=0.5)
                        break
                    continue
                out_lines.append(line)
        finally:
            if timed_out:
                self._kill_process_group(proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:  # noqa: BLE001
                self._kill_process_group(proc)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:  # noqa: BLE001
                    pass
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    stream.close()
                except Exception:  # noqa: BLE001
                    pass
            stdout_thread.join(timeout=2)
            stderr_thread.join(timeout=2)
        return "".join(out_lines), "".join(stderr_chunks), timed_out

    def _serve_callback(
        self, proc: subprocess.Popen[str], state: _CallbackState, line: str
    ) -> None:
        """Answer one ``@@XH_TOOL_CALL@@`` line from the child."""
        raw = line[len(CALLBACK_MARKER):].strip()
        seq: Any = None
        tool = ""
        try:
            req = json.loads(raw)
            if not isinstance(req, dict):
                raise ValueError("callback 请求必须是 JSON object")
            seq = req.get("seq")
            tool = str(req.get("tool") or "")
            arguments = req.get("arguments") or {}
            if not isinstance(arguments, dict):
                raise ValueError("callback arguments 必须是 JSON object")
            if tool not in state.allowed:
                raise PermissionError(f"工具不在 code_mode 白名单：{tool}")
            if state.count >= state.spec.max_callbacks:
                state.over_limit = True
                raise PermissionError(
                    f"callback 超过本次运行上限（{state.spec.max_callbacks}）"
                )
        except (ValueError, PermissionError) as exc:
            response: dict[str, Any] = {
                "seq": seq,
                "error": f"{type(exc).__name__}: {exc}",
            }
            record = {
                "seq": seq,
                "tool": tool,
                "ok": False,
                "duration_ms": 0,
                "error": str(exc)[:300],
                "over_limit": state.over_limit,
            }
        else:
            started = time.perf_counter()
            try:
                result = state.spec.dispatch(tool, arguments)
                response = {"seq": seq, "result": result}
                ok = bool(result.get("ok", True))
                error = "" if ok else str(result.get("content") or "")[:300]
            except Exception as exc:  # noqa: BLE001 - tool failure is a response, not a crash
                response = {"seq": seq, "error": f"{type(exc).__name__}: {exc}"}
                ok = False
                error = str(exc)[:300]
            record = {
                "seq": seq,
                "tool": tool,
                "ok": ok,
                "duration_ms": int((time.perf_counter() - started) * 1000),
                "error": error,
            }
        state.count += 1
        state.trace.append(record)
        try:
            proc.stdin.write(json.dumps(response, ensure_ascii=False) + "\n")
            proc.stdin.flush()
        except Exception:  # noqa: BLE001 - child died while waiting
            pass

    def _persist_artifacts(
        self,
        *,
        run_id: str,
        input_dir: Path,
        output_dir: Path,
        initial_paths: set[str],
    ) -> list[dict[str, Any]]:
        try:
            return self.artifacts.persist(
                run_id=run_id,
                input_dir=input_dir,
                output_dir=output_dir,
                initial_paths=initial_paths,
            )
        except Exception:
            return []

    @staticmethod
    def _collect_artifacts(output_dir: Path) -> list[dict[str, Any]]:
        artifacts: list[dict[str, Any]] = []
        total = 0
        if not output_dir.exists():
            return artifacts
        for root, dirs, names in os.walk(output_dir, followlinks=False):
            dirs[:] = [d for d in dirs if not (Path(root) / d).is_symlink()]
            for name in sorted(names):
                path = Path(root) / name
                if path.is_symlink() or not path.is_file():
                    continue
                size = path.stat().st_size
                if size > MAX_ARTIFACT_BYTES or total + size > MAX_ARTIFACTS_TOTAL:
                    return artifacts
                data = path.read_bytes()
                total += size
                artifacts.append(
                    {
                        "name": path.relative_to(output_dir).as_posix(),
                        "size": size,
                        "sha256": hashlib.sha256(data).hexdigest(),
                    }
                )
                if len(artifacts) >= 50:
                    return artifacts
        return artifacts
