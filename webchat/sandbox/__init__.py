"""Sandbox execution contract.

Agent scripts must never be wired directly into the web process. The orchestrator
talks to a ``SandboxRunner``; today ``local-hardened``（默认，OS 原语沙箱档）、
``local``（无沙箱，dev-only：WEBCHAT_SANDBOX=local 显式回退）and
``apple-container`` are implemented. A Docker / Kubernetes / gVisor runner can
be registered without touching the Agent or chat layers.

Adding a runner::

    from webchat.sandbox import register_runner

    register_runner("docker", lambda settings: DockerSandboxRunner(settings))
    # WEBCHAT_SANDBOX=docker

The contract also carries an input/output workspace and an ``artifacts`` list,
so a future runner can persist generated files without changing callers.

Code Mode callback protocol (P6, stdio JSON lines):
  A runner *may* support ``RunRequest.code_mode``. Today only
  ``LocalSubprocessRunner`` implements it (Apple Container / Docker are
  documented extension points, see ``sandbox/apple.py``). The child process
  requests a host tool by writing one line to stdout::

      @@XH_TOOL_CALL@@ {"seq": 1, "tool": "xh-kb.search", "arguments": {...}}

  The parent (which owns the ``ToolRegistry``) answers with one JSON line on
  the child's stdin::

      {"seq": 1, "result": {"ok": true, "content": "..."}}
      {"seq": 2, "error": "工具不在 code_mode 白名单"}

  Non-marker stdout lines are normal program output. The channel is closed by
  the parent when the run finishes, times out, or exceeds ``max_callbacks``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

#: Stdout line prefix that marks a host-tool callback request from the child.
CALLBACK_MARKER = "@@XH_TOOL_CALL@@"


@dataclass(frozen=True)
class CodeModeSpec:
    """Code Mode 回调通道契约（能力声明，执行权在父进程）。

    ``dispatch`` runs *inside the webchat process*: it receives a registry
    tool name and arguments, and returns a JSON-serializable payload dict
    (``ok`` / ``content`` / ``structured`` / ``is_error``) or raises. The
    allowlist and the call-count limit are enforced by the runner; the child
    only speaks the line protocol.
    """

    dispatch: Callable[[str, dict[str, Any]], dict[str, Any]]
    allow_tools: tuple[str, ...] = ()
    max_callbacks: int = 32


@dataclass(frozen=True)
class RunRequest:
    run_id: str
    files: list[dict[str, str]]
    entrypoint: str
    runtime: str
    timeout: float
    question: str
    context: dict[str, Any]
    agent_name: str
    agent_description: str
    agent_markdown: str
    env: dict[str, str] = field(default_factory=dict)
    allow_exec: bool = True
    #: Code Mode callback channel; ``None`` keeps the classic one-shot run.
    #: Only runners that opt in (``LocalSubprocessRunner`` today) honor it.
    code_mode: CodeModeSpec | None = None


@dataclass
class RunResult:
    ran: bool
    reason: str = ""
    command: str = ""
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    duration_ms: int = 0
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    runner: str = "local"
    run_id: str = ""
    #: Code Mode callback trace (one record per host-tool callback).
    #: Populated only by callback-enabled runs; kept out of ``to_dict`` when
    #: empty so legacy payloads stay byte-identical (P3).
    callbacks: list[dict[str, Any]] = field(default_factory=list)
    #: True when the run was interrupted because ``max_callbacks`` was hit.
    callback_over_limit: bool = False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ran": self.ran,
            "reason": self.reason,
            "command": self.command,
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "timed_out": self.timed_out,
            "duration_ms": self.duration_ms,
            "artifacts": self.artifacts,
            "runner": self.runner,
            "run_id": self.run_id,
        }
        if self.callbacks:
            out["callbacks"] = self.callbacks
        if self.callback_over_limit:
            out["callback_over_limit"] = True
        return out


class SandboxRunner(Protocol):
    name: str

    def run(self, request: RunRequest) -> RunResult: ...


RunnerFactory = Callable[[Any], SandboxRunner]
_FACTORIES: dict[str, RunnerFactory] = {}


def register_runner(name: str, factory: RunnerFactory) -> None:
    _FACTORIES[name.strip().lower()] = factory


def available_runners() -> list[str]:
    return sorted(_FACTORIES)


def build_sandbox_runner(settings: Any) -> SandboxRunner:
    name = str(getattr(settings, "sandbox", "local") or "local").strip().lower()
    factory = _FACTORIES.get(name)
    if factory is None:
        raise ValueError(
            f"未知沙箱 runner: {name!r}；已注册：{', '.join(available_runners()) or '无'}"
        )
    return factory(settings)


def _register_builtin() -> None:
    from .apple import AppleContainerRunner
    from .hardened import LocalHardenedRunner
    from .local import LocalSubprocessRunner

    register_runner("local-hardened", lambda settings: LocalHardenedRunner(settings))
    register_runner("local", lambda settings: LocalSubprocessRunner(settings))
    register_runner("apple-container", lambda settings: AppleContainerRunner(settings))
    register_runner("apple", lambda settings: AppleContainerRunner(settings))


_register_builtin()
