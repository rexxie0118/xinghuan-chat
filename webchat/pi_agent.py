"""Minimal JSONL RPC client for a resident pi coding-agent subprocess.

This module intentionally owns its process lifecycle instead of reusing the
one-shot ``SandboxRunner.run``/``RunRequest`` contract. That keeps the RPC
process, event stream, and persistent session behavior independent from tool
sandbox execution and makes it straightforward to add a container-specific
process adapter in M1.
"""

from __future__ import annotations

import json
import os
import base64
import hashlib
import logging
import queue
import re
import secrets
import shutil
import subprocess
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from kb.context_budget import estimate_tokens
from .cost_guard import TokenBudget, TokenBudgetExceeded
from .observability import AuditLog
from .pi_usage import PiUsageStore


PI_VERSION = "1.9.1"
PI_SESSION_FORMAT = "pi-rpc-jsonl-1"


def check_pi_runtime_cli(settings: Any) -> list[str]:
    """Return actionable startup warnings for missing pi runtime CLIs.

    Pure function: it only inspects ``settings`` and the current PATH via
    ``shutil.which`` and never mutates global state.
    """
    if getattr(settings, "pi_agent_enabled", False) is not True:
        return []
    runtime = str(getattr(settings, "pi_container_runtime", "local") or "local").strip().lower()
    if runtime == "docker":
        binary = str(getattr(settings, "pi_container_cli", "docker") or "docker").strip()
        hint = "hint: install Docker CLI on the host, or set WEBCHAT_PI_CONTAINER_RUNTIME=local (with WEBCHAT_PI_COMMAND=pi)"
    elif runtime == "apple":
        binary = str(getattr(settings, "apple_container_bin", "container") or "container").strip()
        hint = "hint: install Apple Container (container), or set APPLE_CONTAINER_BIN / switch WEBCHAT_PI_CONTAINER_RUNTIME"
    else:
        binary = str(getattr(settings, "pi_command", "pi") or "pi").strip()
        hint = "hint: install the pi CLI, or point WEBCHAT_PI_COMMAND at its absolute path"
    if not binary:
        return []
    if shutil.which(binary) is not None:
        return []
    return [
        f"pi runtime CLI '{binary}' for runtime '{runtime}' not found on PATH; "
        f"pi agent sessions will fail to start and requests will silently fall back to mini agent. {hint}"
    ]


class PiAgentError(RuntimeError):
    """Base error for pi RPC integration."""


class PiQuotaExceeded(PiAgentError):
    """The persisted user/window quota refused this run before model work."""

    def __init__(self, decision: dict[str, Any]) -> None:
        self.decision = decision
        super().__init__(decision.get("reason") or "pi 配额已用尽")


class PiConcurrencyBusy(PiQuotaExceeded):
    """The global pi execution gate timed out while waiting for a slot."""


class PiProcessError(PiAgentError):
    """The pi subprocess exited or could not be started."""


class PiTimeoutError(PiAgentError):
    """A pi command or run did not finish in the configured time."""


class PiProtocolError(PiAgentError):
    """pi emitted malformed JSONL or an unexpected protocol response."""


class PiProcess(Protocol):
    """Minimum process contract used by :class:`PiRpcClient`."""

    def write_line(self, line: str) -> None: ...

    def read_line(self, timeout: float) -> str | None:
        """Return one LF-delimited UTF-8 record, or ``None`` at EOF."""
        ...

    def is_running(self) -> bool: ...

    def stderr_tail(self) -> str: ...

    def close(self, *, force: bool = False) -> int: ...


class PopenPiProcess:
    """Generic Popen adapter shared by local and container exec processes."""

    def __init__(
        self,
        argv: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str],
        popen_env: dict[str, str] | None = None,
    ) -> None:
        try:
            self._proc = subprocess.Popen(
                argv,
                cwd=cwd,
                env=popen_env if popen_env is not None else env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except OSError as exc:
            raise PiProcessError(f"无法启动 pi 进程：{exc}") from exc
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._stderr: deque[str] = deque(maxlen=40)
        self._closed = False
        self._start_reader()
        self._start_stderr_reader()

    @classmethod
    def attach(cls, proc: subprocess.Popen[bytes]) -> "PopenPiProcess":
        """Wrap an already-spawned process; useful for container exec fakes."""
        instance = cls.__new__(cls)
        instance._proc = proc
        instance._lines = queue.Queue()
        instance._stderr = deque(maxlen=40)
        instance._closed = False
        instance._start_reader()
        instance._start_stderr_reader()
        return instance

    def _start_reader(self) -> None:
        assert self._proc.stdout is not None

        def reader() -> None:
            stream = self._proc.stdout
            while True:
                # BufferedReader.readline splits only on LF; Unicode line/paragraph
                # separators therefore remain inside a JSON string, as required.
                raw = stream.readline()
                if not raw:
                    self._lines.put(None)
                    return
                if raw.endswith(b"\n"):
                    raw = raw[:-1]
                if raw.endswith(b"\r"):
                    raw = raw[:-1]
                self._lines.put(raw.decode("utf-8", errors="replace"))

        threading.Thread(target=reader, name="pi-rpc-stdout", daemon=True).start()

    def _start_stderr_reader(self) -> None:
        assert self._proc.stderr is not None

        def reader() -> None:
            stream = self._proc.stderr
            for raw in iter(stream.readline, b""):
                text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if text:
                    self._stderr.append(text)

        threading.Thread(target=reader, name="pi-rpc-stderr", daemon=True).start()

    def write_line(self, line: str) -> None:
        if self._closed or self._proc.stdin is None:
            raise PiProcessError("pi 进程 stdin 已关闭")
        try:
            self._proc.stdin.write((line + "\n").encode("utf-8"))
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise PiProcessError(f"pi 进程 stdin 写入失败：{exc}") from exc

    def read_line(self, timeout: float) -> str | None:
        try:
            return self._lines.get(timeout=max(0.0, timeout))
        except queue.Empty:
            return None

    def is_running(self) -> bool:
        return not self._closed and self._proc.poll() is None

    def stderr_tail(self) -> str:
        return "\n".join(self._stderr)

    def close(self, *, force: bool = False) -> int:
        if self._closed:
            return self._proc.poll() if self._proc.poll() is not None else 0
        self._closed = True
        if self._proc.stdin is not None:
            try:
                self._proc.stdin.close()
            except OSError:
                pass
        if force:
            self._proc.kill()
        else:
            self._proc.terminate()
        try:
            return self._proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            return self._proc.wait(timeout=2)


class LocalPiProcess(PopenPiProcess):
    """Local subprocess adapter used by the M0 PoC."""

    def __init__(self, argv: list[str], *, cwd: str, env: dict[str, str]) -> None:
        super().__init__(argv, cwd=cwd, env=env)


def container_exec_argv(
    *,
    binary: str = "container",
    user: str | None = None,
    container_id: str,
    argv: list[str],
    env: dict[str, str],
    workdir: str | None = None,
) -> list[str]:
    """Build Apple Container exec args without exposing secret values in logs."""
    # -i keeps stdin attached: the RPC session lives on stdin/stdout and pi
    # exits cleanly as soon as it sees EOF without it.
    command = [binary, "exec", "-i"]
    if user:
        command += ["--user", user]
    for name, value in env.items():
        command += ["-e", f"{name}={value}"]
    if workdir:
        command += ["-w", workdir]
    command += [container_id, *argv]
    return command


class ContainerPiProcessFactory:
    """Create a pi process inside an already user-scoped Apple Container.

    This is deliberately a new persistent-process adapter rather than another
    ``SandboxRunner`` implementation. The container is expected to own the
    mounted user volume; this factory only starts one JSONL RPC process in it.
    """

    def __init__(
        self,
        runtime: Any,
        key: str,
        *,
        binary: str = "container",
        user: str | None = None,
        popen_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.runtime = runtime
        self.key = key
        self.binary = binary
        self.user = user
        self._popen = popen_factory or subprocess.Popen

    def __call__(self, argv: list[str], cwd: str, env: dict[str, str]) -> PiProcess:
        info = self.runtime.ensure(self.key)
        if info.state != "running":
            raise PiProcessError(f"pi 容器未运行（state={info.state}）")
        command = container_exec_argv(
            binary=self.binary,
            user=self.user,
            container_id=str(info.container_id or info.name),
            argv=argv,
            env=env,
            workdir=cwd,
        )
        # The docker CLI itself runs on the host and needs the host identity
        # (HOME/DOCKER_HOST) to resolve the daemon context; the container-side
        # environment is already carried by the -e flags in `command`.
        popen_env = {
            "PATH": os.getenv("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": os.getenv("HOME", "/root"),
        }
        for _k in ("DOCKER_HOST", "DOCKER_CONTEXT"):
            _v = os.getenv(_k)
            if _v:
                popen_env[_k] = _v
        proc = self._popen(
            command,
            cwd=None,
            env=popen_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        return PopenPiProcess.attach(proc)


@dataclass(frozen=True)
class PiAgentConfig:
    """Configuration for one resident pi RPC process."""

    command: str = "pi"
    cwd: str = "."
    session_dir: str = "webchat/data/runs/pi"
    session_id: str = ""
    provider: str = "deepseek"
    model: str = "deepseek-chat"
    tools: str = "read,edit,write,bash"
    agent_dir: str = ""
    inherit_env: bool = True
    env_keys: tuple[str, ...] = ()
    start_timeout: float = 15.0
    run_timeout: float = 45.0
    extensions: tuple[str, ...] = ()
    extra_env: tuple[tuple[str, str], ...] = ()


@dataclass
class PiUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    total_tokens: int = 0
    cost_total: float = 0.0
    provider: str = ""
    model: str = ""

    @classmethod
    def from_event(cls, usage: dict[str, Any], event: dict[str, Any]) -> "PiUsage":
        cost = usage.get("cost") if isinstance(usage.get("cost"), dict) else {}
        message = event.get("message") if isinstance(event.get("message"), dict) else {}

        def integer(name: str) -> int:
            value = usage.get(name)
            return value if isinstance(value, int) and value >= 0 else 0

        cost_total = cost.get("total")
        return cls(
            input_tokens=integer("input"),
            output_tokens=integer("output"),
            cache_read_tokens=integer("cacheRead"),
            cache_write_tokens=integer("cacheWrite"),
            total_tokens=integer("totalTokens"),
            cost_total=float(cost_total) if isinstance(cost_total, (int, float)) else 0.0,
            provider=str(message.get("provider") or ""),
            model=str(message.get("model") or message.get("responseModel") or ""),
        )

    def public(self) -> dict[str, Any]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "total_tokens": self.total_tokens,
            "cost_total": self.cost_total,
            "provider": self.provider,
            "model": self.model,
        }


@dataclass
class PiRunResult:
    text: str
    events: list[dict[str, Any]] = field(default_factory=list)
    usage: PiUsage | None = None
    session_id: str = ""
    session_file: str = ""
    handoff_path: str = ""
    aborted: bool = False
    quota: dict[str, Any] = field(default_factory=dict)


class PiRpcClient:
    """Prompt one resident pi process and collect its JSONL protocol records."""

    def __init__(
        self,
        config: PiAgentConfig,
        *,
        process_factory: Callable[[list[str], str, dict[str, str]], PiProcess] | None = None,
        id_factory: Callable[[], str] | None = None,
        event_log_reader: Callable[[], str] | None = None,
    ) -> None:
        self.config = config
        self._factory = process_factory or self._default_factory
        self._new_id = id_factory or (lambda: "pi-" + secrets.token_hex(8))
        self.process: PiProcess | None = None
        self.state: dict[str, Any] = {}
        self.session_id: str = config.session_id
        self.event_log_reader = event_log_reader

    @staticmethod
    def _default_factory(argv: list[str], cwd: str, env: dict[str, str]) -> PiProcess:
        return LocalPiProcess(argv, cwd=cwd, env=env)

    @classmethod
    def build_argv(cls, config: PiAgentConfig, *, resolve_host_binary: bool = True) -> list[str]:
        # Container modes exec inside the image where pi is already installed;
        # the host-side shutil.which check only applies to local spawning.
        executable = config.command
        if resolve_host_binary:
            executable = shutil.which(config.command)
            if not executable:
                raise PiProcessError(f"找不到 pi 可执行文件：{config.command}")
        argv = [
            executable,
            "--mode", "rpc",
            "--provider", config.provider,
            "--model", config.model,
            "--session-dir", str(Path(config.session_dir).expanduser()),
            "--no-approve",
            "--no-extensions",
            "--no-mcp",
            "--no-skills",
            "--no-prompt-templates",
            "--no-themes",
            "--no-context-files",
            "--thinking", "off",
        ]
        for extension_path in config.extensions:
            argv.extend(["-e", str(extension_path)])
        tools = config.tools.strip()
        if tools:
            argv.extend(["--tools", tools])
        else:
            argv.append("--no-tools")
        if config.agent_dir:
            argv.extend(["--agent-dir", str(Path(config.agent_dir).expanduser())])
        if config.session_id:
            argv.extend(["--session-id", config.session_id])
        return argv

    def start(self) -> dict[str, Any]:
        if self.process is not None:
            return self.state
        # Local runtime keeps its session dir on the host; container modes own
        # the in-container path (the image pre-creates /workspace/pi-sessions).
        if getattr(self, "workspace_service", None) is None and not str(
            self.config.session_dir
        ).startswith("/workspace"):
            Path(self.config.session_dir).expanduser().mkdir(parents=True, exist_ok=True)
        argv = self.build_argv(self.config, resolve_host_binary=self._factory is self._default_factory)
        if self.config.inherit_env:
            env = os.environ.copy()
        else:
            env = {
                "PATH": os.getenv("PI_CONTAINER_PATH", "/usr/local/bin:/usr/bin:/bin"),
                "HOME": "/root",
            }
        for name in self.config.env_keys:
            value = os.getenv(name)
            if value:
                env[name] = value
        if self.config.agent_dir:
            env["PI_CODING_AGENT_DIR"] = str(Path(self.config.agent_dir).expanduser())
        for name, value in self.config.extra_env:
            env[str(name)] = str(value)
        self.process = self._factory(argv, str(Path(self.config.cwd).expanduser()), env)
        self.state = self._request({"type": "get_state"})
        self.session_id = str(self.state.get("sessionId") or self.config.session_id)
        return self.state

    def close(self, *, force: bool = False) -> int:
        if self.process is None:
            return 0
        proc, self.process = self.process, None
        return proc.close(force=force)

    def __enter__(self) -> "PiRpcClient":
        self.start()
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.close()

    def prompt(
        self,
        message: str,
        *,
        timeout: float | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> PiRunResult:
        """Send one minimal prompt and wait until pi is settled."""
        if self.process is None:
            raise PiAgentError("pi RPC 进程尚未启动")
        limit = self.config.run_timeout if timeout is None else timeout
        deadline = time.monotonic() + limit
        events: list[dict[str, Any]] = []
        command_id = self._new_id()
        settled = False
        response: dict[str, Any] | None = None

        def accept(record: dict[str, Any]) -> None:
            nonlocal settled
            if record.get("type") == "agent_settled":
                settled = True
                events.append(record)
                return
            events.append(record)

        self.process.write_line(json.dumps(
            {"id": command_id, "type": "prompt", "message": message},
            ensure_ascii=False,
            separators=(",", ":"),
        ))
        while True:
            self._check_deadline(deadline, "prompt")
            record = self._read_record(limit)
            kind = record.get("type")
            if kind == "response" and record.get("id") == command_id:
                response = record
                if record.get("success") is not True:
                    raise PiProtocolError(str(record.get("error") or "prompt 被拒绝"))
                data = record.get("data") if isinstance(record.get("data"), dict) else {}
                disposition = data.get("disposition")
                if disposition == "handled":
                    break
                if disposition not in {"started", "queued"}:
                    raise PiProtocolError(f"prompt disposition 不支持：{disposition!r}")
                continue
            if kind == "extension_ui_request":
                self._cancel_extension_ui(record)
                continue
            if kind == "response":
                # Another command has no outstanding prompt here; M0 treats this
                # as a protocol violation instead of silently dropping it.
                raise PiProtocolError("收到未关联的 RPC response")
            if kind == "agent_settled":
                accept(record)
            elif kind is not None:
                accept(record)
                if on_event is not None:
                    on_event(record)
            if response is not None and settled:
                break

        usage, text, aborted = self._summarize_events(events)
        return PiRunResult(
            text=text,
            events=events,
            usage=usage,
            session_id=str(self.state.get("sessionId") or self.session_id),
            session_file=str(self.state.get("sessionFile") or ""),
            aborted=aborted,
        )

    def read_event_log(self) -> str:
        """Return the raw extension event log text (empty when unavailable)."""
        if self.event_log_reader is None:
            return ""
        try:
            return self.event_log_reader() or ""
        except Exception:  # noqa: BLE001 - event log is best effort
            return ""

    def _request(self, command: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        if self.process is None:
            raise PiAgentError("pi RPC 进程尚未启动")
        limit = self.config.start_timeout if timeout is None else timeout
        command_id = self._new_id()
        payload = {"id": command_id, **command}
        self.process.write_line(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        deadline = time.monotonic() + limit
        while True:
            self._check_deadline(deadline, str(command.get("type")))
            record = self._read_record(limit)
            if record.get("type") == "extension_ui_request":
                self._cancel_extension_ui(record)
                continue
            if record.get("type") == "response" and record.get("id") == command_id:
                if record.get("success") is not True:
                    raise PiProtocolError(str(record.get("error") or "RPC command failed"))
                return record.get("data") if isinstance(record.get("data"), dict) else {}
            if record.get("type") == "response":
                raise PiProtocolError("收到未关联的 RPC response")
            # Startup-state requests are expected before a run; unrelated events
            # here are rare. Keep them out of the prompt result, but do not hide them.
        return {}

    def _read_record(self, timeout: float) -> dict[str, Any]:
        if self.process is None:
            raise PiAgentError("pi RPC 进程已关闭")
        line = self.process.read_line(timeout)
        if line is None:
            if self.process.is_running():
                raise PiTimeoutError(f"等待 pi JSONL 记录超时（>{timeout:.1f}s）")
            raise PiProcessError(
                f"pi 进程提前退出（stderr: {self.process.stderr_tail()[:500] or 'empty'}）"
            )
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise PiProtocolError(f"pi JSONL 不是合法 JSON：{exc.msg}") from exc
        if not isinstance(record, dict):
            raise PiProtocolError("pi JSONL 记录不是 JSON object")
        return record

    def _cancel_extension_ui(self, record: dict[str, Any]) -> None:
        request_id = record.get("id")
        method = record.get("method")
        if not request_id or method not in {"select", "confirm", "input", "editor"}:
            return
        response: dict[str, Any] = {
            "type": "extension_ui_response",
            "id": request_id,
            "cancelled": True,
        }
        if self.process is not None:
            self.process.write_line(json.dumps(response, ensure_ascii=False, separators=(",", ":")))

    def _check_deadline(self, deadline: float, operation: str) -> None:
        if self.process is not None and not self.process.is_running():
            raise PiProcessError(
                f"pi 进程在 {operation} 期间退出（stderr: {self.process.stderr_tail()[:500] or 'empty'}）"
            )
        if time.monotonic() >= deadline:
            raise PiTimeoutError(f"pi {operation} 超时（>{self.config.run_timeout:.1f}s）")

    @staticmethod
    def _summarize_events(events: list[dict[str, Any]]) -> tuple[PiUsage | None, str, bool]:
        text = ""
        usage: PiUsage | None = None
        aborted = False
        latest_delta: list[str] = []
        for event in events:
            kind = event.get("type")
            if kind == "message_update":
                raw_usage = event.get("usage")
                if isinstance(raw_usage, dict):
                    usage = PiUsage.from_event(raw_usage, event)
                assistant_event = event.get("assistantMessageEvent")
                if isinstance(assistant_event, dict) and assistant_event.get("type") == "text_delta":
                    delta = assistant_event.get("delta")
                    if isinstance(delta, str):
                        latest_delta.append(delta)
            elif kind == "message_end":
                message = event.get("message")
                if isinstance(message, dict) and message.get("role") == "assistant":
                    chunks = []
                    content = message.get("content")
                    if isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict) and block.get("type") == "text":
                                value = block.get("text")
                                if isinstance(value, str):
                                    chunks.append(value)
                    if chunks:
                        text = "".join(chunks)
                raw_usage = event.get("usage") or (
                    message.get("usage") if isinstance(message, dict) else None
                )
                if isinstance(raw_usage, dict):
                    usage = PiUsage.from_event(raw_usage, event)
            elif kind == "agent_settled":
                aborted = bool(event.get("aborted"))
        if not text and latest_delta:
            text = "".join(latest_delta)
        return usage, text.strip(), aborted


@dataclass
class ManagedPiSession:
    client: PiRpcClient
    last_active: float
    escalations: int = 0


@dataclass
class HandoffResult:
    path: str
    persisted: bool = False


class PiAgentManager:
    """Resident per-user/session pi process registry with crash recovery.

    A manager entry stays open between requests so the next prompt can reuse the
    process. If the process dies, the deterministic session id lets the next
    attempt resume from the same persisted session after a bounded restart.
    """

    def __init__(
        self,
        settings: Any,
        *,
        workspace_service: Any | None = None,
        runtime: Any | None = None,
        client_factory: Callable[[str, str], PiRpcClient] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        usage_store: PiUsageStore | None = None,
        audit: AuditLog | None = None,
    ) -> None:
        self.settings = settings
        self.workspace_service = workspace_service
        self.runtime = runtime
        self._external_client_factory = client_factory
        self._sleep = sleep
        self.usage_store = usage_store
        self.audit = audit
        self._sessions: dict[tuple[str, str], ManagedPiSession] = {}
        self._locks: dict[tuple[str, str], threading.RLock] = {}
        self._guard = threading.RLock()
        self._event_offsets: dict[tuple[str, str], int] = {}
        self._escalations: dict[tuple[str, str], int] = {}
        self._gate = threading.Condition(threading.RLock())
        self._active_runs = 0
        self._waiting_runs = 0
        self._active_run_keys: set[tuple[str, str]] = set()

    @staticmethod
    def session_id(user_id: str, conversation_id: str) -> str:
        digest = hashlib.sha256(
            f"pi-agent\0{user_id}\0{conversation_id}".encode("utf-8")
        ).hexdigest()
        return f"pi-{digest[:24]}"

    @staticmethod
    def _safe_segment(value: str) -> str:
        cleaned = "".join(
            ch if ch.isalnum() or ch in "-_" else "-" for ch in value
        ).strip("-")
        return cleaned or "default"

    def _default_client_factory(self, user_id: str, conversation_id: str) -> PiRpcClient:
        runtime_kind = str(
            getattr(
                self.settings,
                "pi_container_runtime",
                "apple" if str(self.settings.sandbox or "local").startswith("apple") else "",
            )
        ).lower()
        if runtime_kind in {"docker", "apple"}:
            if self.workspace_service is None or self.runtime is None:
                raise PiAgentError("pi 容器模式缺少 workspace/runtime 适配器")
            mapping = self.workspace_service.ensure_workspace(user_id, conversation_id)
            key = str(mapping.get("runtime_key") or f"user:{user_id}")
            from .pi_extensions import (
                container_event_log,
                extensions_enabled,
                sync_container_extensions,
            )

            extensions: tuple[str, ...] = ()
            if extensions_enabled(self.settings):
                extensions = tuple(sync_container_extensions(self.runtime, key))
            workspace_path = str(mapping.get("workspace_path") or "/workspace/sessions/default")
            event_log = container_event_log(workspace_path)
            config = PiAgentConfig(
                command=str(self.settings.pi_container_command),
                cwd=workspace_path,
                session_dir="/workspace/pi-sessions",
                session_id=self.session_id(user_id, conversation_id),
                provider=str(self.settings.pi_provider),
                model=str(self.settings.pi_model),
                tools=str(getattr(self.settings, "pi_agent_tools", "")),
                agent_dir="/workspace/pi-agent",
                start_timeout=float(self.settings.pi_start_timeout),
                run_timeout=float(self.settings.pi_run_timeout),
                inherit_env=False,
                env_keys=("DEEPSEEK_API_KEY",),
                extensions=extensions,
                extra_env=(
                    ("XH_PI_EVENT_LOG", event_log),
                    ("XH_PI_PERMISSION_GATE", "on"),
                ),
            )
            binary = (
                str(self.settings.pi_container_cli)
                if runtime_kind == "docker"
                else str(getattr(self.settings, "apple_container_bin", "container"))
            )
            user = "10001:10001" if runtime_kind == "docker" else None
            factory = ContainerPiProcessFactory(
                self.runtime, key, binary=binary, user=user
            )

            def read_container_event_log(runtime=self.runtime, key=key, path=event_log) -> str:
                try:
                    result = runtime.exec(key, ["cat", path], timeout=10)
                    return result.stdout or ""
                except Exception:  # noqa: BLE001 - best effort
                    return ""

            return PiRpcClient(
                config,
                process_factory=factory,
                event_log_reader=read_container_event_log,
            )

        root = Path(self.settings.data_dir).expanduser() / "runs" / "pi"
        user_segment = self._safe_segment(user_id)
        conversation_segment = self._safe_segment(conversation_id)
        session_dir = root / user_segment / conversation_segment
        session_dir.mkdir(parents=True, exist_ok=True)

        from .pi_extensions import (
            EVENT_LOG_FILENAME,
            REPO_ROOT,
            TOOL_BRIDGE_TOOLS,
            local_extension_paths,
        )

        extensions = tuple(local_extension_paths(self.settings))
        tools = str(getattr(self.settings, "pi_agent_tools", "") or "")
        if extensions and tools:
            parts = [part.strip() for part in tools.split(",") if part.strip()]
            for name in TOOL_BRIDGE_TOOLS:
                if name not in parts:
                    parts.append(name)
            tools = ",".join(parts)
        event_log = session_dir / EVENT_LOG_FILENAME
        config = PiAgentConfig(
            command=str(self.settings.pi_command),
            cwd=str(session_dir),
            session_dir=str(session_dir),
            session_id=self.session_id(user_id, conversation_id),
            provider=str(self.settings.pi_provider),
            model=str(self.settings.pi_model),
            tools=tools,
            agent_dir=str(root / "agent-dir"),
            start_timeout=float(self.settings.pi_start_timeout),
            run_timeout=float(self.settings.pi_run_timeout),
            extensions=extensions,
            extra_env=(
                ("XH_REPO_ROOT", str(REPO_ROOT)),
                ("XH_PI_EVENT_LOG", str(event_log)),
                ("XH_PI_PERMISSION_GATE", "on"),
            ),
        )

        def read_local_event_log(path=event_log) -> str:
            try:
                target = Path(path)
                return target.read_text(encoding="utf-8") if target.exists() else ""
            except Exception:  # noqa: BLE001 - best effort
                return ""

        return PiRpcClient(config, event_log_reader=read_local_event_log)

    def _lock_for(self, key: tuple[str, str]) -> threading.RLock:
        with self._guard:
            return self._locks.setdefault(key, threading.RLock())

    def _get_or_start(self, key: tuple[str, str], user_id: str, conversation_id: str) -> ManagedPiSession:
        with self._lock_for(key):
            entry = self._sessions.get(key)
            if entry is not None:
                return entry
            factory = self._external_client_factory or self._default_client_factory
            client = factory(user_id, conversation_id)
            try:
                client.start()
            except Exception:
                client.close(force=True)
                raise
            entry = ManagedPiSession(client=client, last_active=time.time())
            self._sessions[key] = entry
            return entry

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

    def _audit(
        self,
        *,
        event_type: str,
        action: str,
        status: str = "ok",
        metadata: dict[str, Any] | None = None,
        user_id: str = "",
        conversation_id: str = "",
    ) -> None:
        if self.audit is None:
            return
        self.audit.record(
            event_type=event_type,
            component="pi_agent",
            action=action,
            status=status,
            metadata=metadata or {},
            user_id=user_id,
            conversation_id=conversation_id,
        )

    def _ingest_extension_events(
        self, key: tuple[str, str], user_id: str, conversation_id: str, client: Any
    ) -> None:
        """Read pi extension events incrementally and record them in audit_events."""
        try:
            from .pi_extensions import parse_event_lines, record_events

            text = client.read_event_log() if hasattr(client, "read_event_log") else ""
            if not text:
                return
            start = self._event_offsets.get(key, 0)
            events, next_line = parse_event_lines(text, start)
            self._event_offsets[key] = next_line
            if events:
                record_events(
                    self.audit,
                    events,
                    user_id=user_id,
                    conversation_id=conversation_id,
                )
        except Exception as exc:  # noqa: BLE001 - audit is best effort
            # F821 fix: this module has no module-level logger; match the
            # existing inline logging.getLogger("webchat.pi_agent") callsites.
            logging.getLogger("webchat.pi_agent").warning(
                "pi extension event ingestion failed: %s", exc
            )

    def _observe_events(
        self,
        *,
        on_event: Callable[[dict[str, Any]], None] | None,
        user_id: str,
        conversation_id: str,
    ) -> Callable[[dict[str, Any]], None] | None:
        if self.audit is None:
            return on_event

        def observe(record: dict[str, Any]) -> None:
            if (
                record.get("type") == "tool_execution_start"
                and record.get("toolName") == "bash"
            ):
                args = record.get("args")
                command = args.get("command") if isinstance(args, dict) else ""
                command_text = self._redact_bash_command(command)
                self._audit(
                    event_type="pi_bash_command",
                    action="bash",
                    metadata={
                        "command": command_text,
                        "command_sha256": hashlib.sha256(command_text.encode("utf-8")).hexdigest(),
                        "tool_call_id": str(record.get("toolCallId") or ""),
                    },
                    user_id=user_id,
                    conversation_id=conversation_id,
                )
            if on_event is not None:
                on_event(record)

        return observe

    def _concurrency_limits(self) -> tuple[int, float]:
        return (
            max(1, int(getattr(self.settings, "pi_agent_max_concurrent", 2))),
            max(0.0, float(getattr(self.settings, "pi_agent_queue_timeout", 30.0))),
        )

    def _concurrency_metrics(self) -> dict[str, Any]:
        limit, timeout = self._concurrency_limits()
        with self._gate:
            return {
                "active_runs": self._active_runs,
                "waiting_runs": self._waiting_runs,
                "max_concurrent": limit,
                "queue_timeout": timeout,
            }

    def _concurrency_acquire(
        self,
        key: tuple[str, str],
        *,
        queue_status: Callable[[str, str], None] | None,
    ) -> None:
        limit, timeout = self._concurrency_limits()
        with self._gate:
            if self._active_runs < limit:
                self._active_runs += 1
                self._active_run_keys.add(key)
                return
            self._waiting_runs += 1
            active = self._active_runs

        if queue_status is not None:
            queue_status(f"pi 排队中（{active}/{limit}）", "等待全局 pi 执行槽位")

        deadline = time.monotonic() + timeout
        try:
            with self._gate:
                while self._active_runs >= limit:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        decision = {
                            "allowed": False,
                            "busy": True,
                            "reason": "pi 并发排队超时",
                            "active_runs": self._active_runs,
                            "max_concurrent": limit,
                            "queue_timeout_seconds": timeout,
                        }
                        self._audit(
                            event_type="pi_concurrency",
                            action="run_prompt",
                            status="blocked",
                            metadata=decision,
                            user_id=key[0],
                            conversation_id=key[1],
                        )
                        raise PiConcurrencyBusy(decision)
                    self._gate.wait(remaining)
                self._waiting_runs = max(0, self._waiting_runs - 1)
                self._active_runs += 1
                self._active_run_keys.add(key)
        except Exception:
            # A timeout (or an unexpected waiting-phase error) must not leave a
            # phantom waiter in metrics.
            with self._gate:
                self._waiting_runs = max(0, self._waiting_runs - 1)
            raise

    def _concurrency_release(self, key: tuple[str, str]) -> None:
        with self._gate:
            self._active_runs = max(0, self._active_runs - 1)
            self._active_run_keys.discard(key)
            self._gate.notify_all()

    @contextmanager
    def _concurrency_slot(
        self,
        key: tuple[str, str],
        *,
        queue_status: Callable[[str, str], None] | None,
    ):
        self._concurrency_acquire(key, queue_status=queue_status)
        try:
            yield
        finally:
            self._concurrency_release(key)

    def _quota_decision(
        self,
        *,
        user_id: str,
        conversation_id: str,
        projected_tokens: int,
        extra_tokens: int = 0,
    ) -> dict[str, Any]:
        if self.usage_store is None:
            return {
                "allowed": True,
                "reason": "",
                "summary": {},
                "max_total_tokens": 0,
                "token_limit_with_bonus": 0,
                "projected_total_tokens": projected_tokens,
                "max_cost_total": 0.0,
                "extra_tokens": extra_tokens,
            }
        return self.usage_store.check_quota(
            user_id,
            window_seconds=int(getattr(self.settings, "pi_agent_quota_window_seconds", 86400)),
            max_total_tokens=int(
                getattr(self.settings, "pi_agent_max_total_tokens_per_window", 0)
            ),
            max_cost_total=float(getattr(self.settings, "pi_agent_max_cost_per_window_cny", 0)),
            projected_tokens=max(0, int(projected_tokens)),
            extra_tokens=max(0, int(extra_tokens)),
        )

    def request_escalation_budget(
        self,
        *,
        user_id: str,
        conversation_id: str,
        reason: str = "",
        mini_exit_status: str = "",
        mini_tokens: int = 0,
        session_id: str = "",
    ) -> dict[str, Any]:
        """Reserve the one-shot escalation bonus without clearing used quota."""
        key = (user_id, conversation_id)
        max_escalations = int(getattr(self.settings, "pi_agent_max_escalations", 1))
        bonus = int(getattr(self.settings, "pi_agent_escalation_bonus_tokens", 0))
        with self._lock_for(key):
            current = self._escalation_count(user_id, conversation_id)
            if current >= max_escalations or bonus <= 0:
                decision = {
                    "allowed": False,
                    "escalations": current,
                    "max_escalations": max_escalations,
                    "extra_tokens": 0,
                    "reason": "升级预算次数已用尽" if current >= max_escalations else "未配置升级预算",
                }
            else:
                current += 1
                if self.usage_store is not None:
                    self.usage_store.record_escalation(
                        conversation_id=conversation_id,
                        user_id=user_id,
                        reason=str(reason or ""),
                        mini_exit_status=str(mini_exit_status or ""),
                        mini_tokens=int(mini_tokens or 0),
                        session_id=str(session_id or self.session_id(user_id, conversation_id)),
                    )
                else:
                    self._escalations[key] = current
                decision = {
                    "allowed": True,
                    "escalations": current,
                    "max_escalations": max_escalations,
                    "extra_tokens": bonus,
                    "reason": "",
                    "persisted": self.usage_store is not None,
                }
            decision["persisted"] = self.usage_store is not None
        self._audit(
            event_type="pi_budget_escalation",
            action="escalation_budget",
            status="ok" if decision["allowed"] else "blocked",
            metadata=decision,
            user_id=user_id,
            conversation_id=conversation_id,
        )
        return decision

    def _escalation_count(self, user_id: str, conversation_id: str) -> int:
        if self.usage_store is not None:
            existing = self.usage_store.get_escalation(conversation_id)
            if existing is not None and str(existing.get("user_id") or "") == str(user_id):
                return 1
            if existing is not None:
                return 1
            return 0
        return self._escalations.get((user_id, conversation_id), 0)

    def write_handoff(
        self,
        *,
        user_id: str,
        conversation_id: str,
        content: str,
    ) -> HandoffResult:
        """Persist HANDOFF.md on the same volume/workspace used by pi."""
        from .pi_handoff import HANDOFF_FILENAME

        encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
        runtime_kind = str(
            getattr(
                self.settings,
                "pi_container_runtime",
                "apple" if str(self.settings.sandbox or "local").startswith("apple") else "",
            )
        ).lower()
        if runtime_kind in {"docker", "apple"}:
            if self.workspace_service is None or self.runtime is None:
                raise PiAgentError("pi 容器模式缺少 workspace/runtime 适配器")
            mapping = self.workspace_service.ensure_workspace(user_id, conversation_id)
            key = str(mapping.get("runtime_key") or f"user:{user_id}")
            workspace_path = str(mapping.get("workspace_path") or "/workspace/sessions/default")
            handoff_path = f"{workspace_path.rstrip('/')}/{HANDOFF_FILENAME}"
            # /workspace is owned by pi; write as pi — root cannot chown or
            # write into pi-owned paths with the container's minimal caps.
            command = f"printf %s '{encoded}' | base64 -d > '{handoff_path}'"
            self.runtime.exec(key, ["sh", "-c", command], timeout=20, user="10001:10001")
            self._audit(
                event_type="pi_handoff",
                action="container_write",
                metadata={"path": handoff_path, "bytes": len(content.encode("utf-8"))},
                user_id=user_id,
                conversation_id=conversation_id,
            )
            return HandoffResult(path=handoff_path, persisted=True)

        root = Path(self.settings.data_dir).expanduser() / "runs" / "pi"
        path = (
            root / self._safe_segment(user_id) / self._safe_segment(conversation_id)
            / HANDOFF_FILENAME
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        self._audit(
            event_type="pi_handoff",
            action="local_write",
            metadata={"path": str(path), "bytes": len(content.encode("utf-8"))},
            user_id=user_id,
            conversation_id=conversation_id,
        )
        return HandoffResult(path=str(path), persisted=True)

    def run_prompt(
        self,
        *,
        user_id: str,
        conversation_id: str,
        prompt: str,
        timeout: float | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        queue_status: Callable[[str, str], None] | None = None,
        estimated_prompt_tokens: int = 0,
        handoff_brief: str = "",
    ) -> PiRunResult:
        key = (user_id, conversation_id)
        with self._lock_for(key), self._concurrency_slot(
            key, queue_status=queue_status
        ):
            last_error: PiAgentError | None = None
            attempts = max(1, int(getattr(self.settings, "pi_agent_restart_attempts", 3)))
            estimated = max(0, int(estimated_prompt_tokens)) or estimate_tokens(prompt) + 8
            handoff_path = ""
            if handoff_brief:
                handoff = self.write_handoff(
                    user_id=user_id,
                    conversation_id=conversation_id,
                    content=handoff_brief,
                )
                handoff_path = handoff.path
            extra_tokens = (
                self._escalations.get(key, 0)
                * int(getattr(self.settings, "pi_agent_escalation_bonus_tokens", 0))
            )
            decision = self._quota_decision(
                user_id=user_id,
                conversation_id=conversation_id,
                projected_tokens=estimated,
                extra_tokens=extra_tokens,
            )
            if not decision.get("allowed"):
                self._audit(
                    event_type="pi_quota",
                    action="run_prompt",
                    status="blocked",
                    metadata={"decision": decision},
                    user_id=user_id,
                    conversation_id=conversation_id,
                )
                raise PiQuotaExceeded(decision)
            budget = TokenBudget(int(getattr(self.settings, "pi_agent_max_run_tokens", 0)))
            budget.check_headroom(
                estimated,
                int(getattr(self.settings, "pi_agent_output_reserve_tokens", 4000)),
            )
            observed = self._observe_events(
                on_event=on_event,
                user_id=user_id,
                conversation_id=conversation_id,
            )
            for attempt in range(1, attempts + 1):
                entry = self._get_or_start(key, user_id, conversation_id)
                try:
                    result = entry.client.prompt(
                        prompt,
                        timeout=timeout,
                        on_event=observed,
                    )
                    entry.last_active = time.time()
                    usage = result.usage
                    if usage is not None and usage.total_tokens > 0:
                        budget.record(
                            prompt_tokens=usage.input_tokens + usage.cache_read_tokens + usage.cache_write_tokens,
                            completion_tokens=usage.output_tokens,
                            estimated=False,
                        )
                    else:
                        budget.record(
                            prompt_tokens=estimated,
                            completion_tokens=estimate_tokens(result.text),
                            estimated=True,
                        )
                    if self.usage_store is not None:
                        self.usage_store.record(
                            user_id=user_id,
                            conversation_id=conversation_id,
                            session_id=result.session_id,
                            session_file=result.session_file,
                            provider=usage.provider if usage else "",
                            model=usage.model if usage else "",
                            input_tokens=usage.input_tokens if usage else 0,
                            output_tokens=usage.output_tokens if usage else 0,
                            cache_read_tokens=usage.cache_read_tokens if usage else 0,
                            cache_write_tokens=usage.cache_write_tokens if usage else 0,
                            total_tokens=usage.total_tokens if usage else budget.usage.total_tokens,
                            cost_total=usage.cost_total if usage else 0.0,
                            status="aborted" if result.aborted else "ok",
                        )
                    actual_decision = self._quota_decision(
                        user_id=user_id,
                        conversation_id=conversation_id,
                        projected_tokens=0,
                        extra_tokens=extra_tokens,
                    )
                    if not actual_decision.get("allowed"):
                        self._audit(
                            event_type="pi_quota",
                            action="run_prompt",
                            status="exceeded",
                            metadata={"decision": actual_decision},
                            user_id=user_id,
                            conversation_id=conversation_id,
                        )
                        raise PiQuotaExceeded(actual_decision)
                    result.quota = actual_decision
                    result.handoff_path = handoff_path
                    self._audit(
                        event_type="pi_usage",
                        action="run_prompt",
                        metadata={
                            "session_id": result.session_id,
                            "token_usage": result.usage.public() if result.usage else budget.snapshot(),
                            "quota": result.quota,
                        },
                        user_id=user_id,
                        conversation_id=conversation_id,
                    )
                    self._ingest_extension_events(key, user_id, conversation_id, entry.client)
                    return result
                except PiProcessError as exc:
                    last_error = exc
                    try:
                        entry.client.close(force=True)
                    except Exception:  # noqa: BLE001 - broken process cleanup is best effort
                        pass
                    self._sessions.pop(key, None)
                    if attempt < attempts:
                        self._sleep(
                            float(getattr(self.settings, "pi_agent_restart_backoff_seconds", 0.5))
                            * (2 ** (attempt - 1))
                        )
                        continue
                    raise
                except (TokenBudgetExceeded, PiQuotaExceeded):
                    raise
            raise last_error or PiAgentError("pi run 未能完成")

    def _container_idle_stop_enabled(self) -> bool:
        """Whether an idle can also stop the user's container.

        Off by default only when no runtime is wired up; a configured runtime
        opts in unless ``pi_container_idle_stop`` is explicitly false.
        """
        if self.runtime is None:
            return False
        return bool(getattr(self.settings, "pi_container_idle_stop", True))

    def _user_has_active_session(self, user_id: str) -> bool:
        # A session is active while its key lock is held (a prompt is running).
        with self._guard:
            keys = [key for key in self._sessions if key[0] == user_id]
            locks = [self._locks.get(key) for key in keys]
        for lock in locks:
            if lock is not None and not lock.acquire(blocking=False):
                return True
            if lock is not None:
                lock.release()
        return False

    def reap_idle(self, *, max_idle_seconds: float, now: float | None = None) -> dict[str, int]:
        current = time.time() if now is None else now
        # Sessions with a held key lock are running a prompt right now: they
        # are never idle, even when the caller passes a far-future ``now``.
        stale: list[tuple[tuple[str, str], ManagedPiSession]] = []
        busy: set[tuple[str, str]] = set()
        with self._guard:
            candidates = [
                (key, entry)
                for key, entry in self._sessions.items()
                if current - entry.last_active >= max_idle_seconds
            ]
            locks = {key: self._locks.get(key) for key, _entry in candidates}
        for key, entry in candidates:
            lock = locks.get(key)
            if lock is None:
                stale.append((key, entry))
                continue
            if not lock.acquire(blocking=False):
                busy.add(key)
                continue
            try:
                # Re-read after taking the lock: a prompt that just finished may
                # have refreshed ``last_active`` so the entry is no longer idle.
                with self._guard:
                    current_entry = self._sessions.get(key)
                if current_entry is not entry:
                    continue
                if current - entry.last_active < max_idle_seconds:
                    continue
                stale.append((key, entry))
            finally:
                lock.release()
        with self._guard:
            for key, entry in stale:
                if self._sessions.get(key) is entry:
                    self._sessions.pop(key, None)
        for _key, entry in stale:
            try:
                entry.client.close()
            except Exception:  # noqa: BLE001 - idle cleanup must not break reaper
                pass
        stopped = self._stop_idle_containers(
            [key[0] for key, _entry in stale],
            busy_users={key[0] for key in busy | set(self._sessions.keys())},
        )
        summary: dict[str, int] = {"closed": len(stale)}
        if stopped:
            summary["container_stopped"] = stopped
        return summary

    def _stop_idle_containers(self, user_ids: list[str], *, busy_users: set[str]) -> int:
        """Stop the per-user container once its last session went idle.

        The workspace data lives in the mounted volume and the pi session file
        is persisted, so the next request recreates the container via
        ``ensure()`` and resumes the same session.
        """
        if not self._container_idle_stop_enabled():
            return 0
        stopped = 0
        seen: set[str] = set()
        for user_id in user_ids:
            if user_id in seen:
                continue
            seen.add(user_id)
            try:
                if user_id in busy_users or self._user_has_active_session(user_id):
                    continue
                with self._guard:
                    if any(key[0] == user_id for key in self._sessions):
                        continue
                self.runtime.stop(self._runtime_key_for(user_id))
                stopped += 1
            except Exception as exc:  # noqa: BLE001 - idle cleanup must not break reaper
                logging.getLogger("webchat.pi_agent").warning(
                    "pi container idle stop failed for %s: %s", user_id, exc
                )
        return stopped

    @staticmethod
    def _runtime_key_for(user_id: str) -> str:
        try:
            from .container_workspaces import runtime_key

            return runtime_key(user_id)
        except Exception:  # noqa: BLE001 - keep key shape stable without the module
            return f"user:{user_id}"

    def status(self) -> dict[str, Any]:
        with self._guard:
            return {
                "enabled": bool(getattr(self.settings, "pi_agent_enabled", False)),
                "sessions": len(self._sessions),
                **self._concurrency_metrics(),
                "idle_close_seconds": int(
                    getattr(self.settings, "pi_agent_idle_close_seconds", 1800)
                ),
                "restart_attempts": int(
                    getattr(self.settings, "pi_agent_restart_attempts", 3)
                ),
                "tools": str(getattr(self.settings, "pi_agent_tools", "")),
                "quota_window_seconds": int(
                    getattr(self.settings, "pi_agent_quota_window_seconds", 86400)
                ),
                "max_total_tokens_per_window": int(
                    getattr(self.settings, "pi_agent_max_total_tokens_per_window", 0)
                ),
                "max_cost_per_window_cny": float(
                    getattr(self.settings, "pi_agent_max_cost_per_window_cny", 0)
                ),
                "max_escalations": int(getattr(self.settings, "pi_agent_max_escalations", 1)),
                "container_runtime": str(
                    getattr(
                        self.settings,
                        "pi_container_runtime",
                        "apple" if str(self.settings.sandbox or "local").startswith("apple") else "local",
                    )
                ),
            }

    def close(self) -> None:
        with self._guard:
            entries = list(self._sessions.values())
            self._sessions.clear()
        for entry in entries:
            try:
                entry.client.close()
            except Exception:  # noqa: BLE001 - shutdown cleanup is best effort
                pass


class PiAgentIdleReaper:
    """Background loop that closes idle pi processes before container reap."""

    def __init__(self, manager: PiAgentManager, *, interval_seconds: int) -> None:
        self.manager = manager
        self.interval_seconds = max(10, int(interval_seconds))

    async def run(self, stop_event: Any) -> None:
        import asyncio

        while not stop_event.is_set():
            try:
                summary = self.manager.reap_idle(
                    max_idle_seconds=float(self.manager.settings.pi_agent_idle_close_seconds)
                )
                if summary.get("closed") or summary.get("container_stopped"):
                    logging.getLogger("webchat.pi_agent").info("pi idle reap: %s", summary)
            except Exception as exc:  # noqa: BLE001
                logging.getLogger("webchat.pi_agent").warning("pi idle reap failed: %s", exc)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self.interval_seconds)
            except asyncio.TimeoutError:
                pass
