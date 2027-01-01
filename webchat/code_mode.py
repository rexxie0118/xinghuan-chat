"""Code Mode 原型：模型写代码，确定性计算在沙箱内完成。

动机（P8）：pi 工具循环是 JSON tool calling，每轮工具结果全量回上下文，
长任务会撑爆 token 预算（selfiter 曾因 20k TokenThresholdReached 提前中止，
commit f3d9e5e）。Code Mode 把「多轮取数 + 汇总」交给一段代码：模型只发
一次 ``code_mode.run`` 调用，代码在 ``LocalSubprocessRunner`` 沙箱里通过
stdio 回调协议调用白名单内的宿主工具，最后只把 ``## RESULT`` 段（≤4000
字符）还给模型；callback 明细进 trace/audit，不进模型上下文。

分层（P6 接口先行）：

* 协议与契约 —— ``webchat/sandbox/__init__.py``（``CALLBACK_MARKER`` /
  ``CodeModeSpec`` / ``RunRequest.code_mode``）；
* 执行 —— ``webchat/sandbox/local.py``（仅 LocalSubprocessRunner 实现，
  Apple Container / Docker 是预留扩展点，见各文件注记）；
* 本模块 —— stub 生成（``build_tool_stubs``）、入口包装、结果截取与
  ``code_mode.run`` 工具注册（gate ``Settings.code_mode_enabled`` 默认关）。
"""

from __future__ import annotations

import json
import keyword
import re
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from .sandbox import CALLBACK_MARKER, CodeModeSpec, RunRequest, build_sandbox_runner
from .tools import ToolRegistry, ToolResult
from .tools import ToolRegistry, ToolResult

#: stdout 尾部结果段的分隔标记；其后内容作为返回给模型的聚合结果。
RESULT_MARKER = "## RESULT"
#: 返回给模型的结果段上限（字符）。回调明细不占这个预算。
MAX_RESULT_CHARS = 4000
#: code_run 入参 timeout 的默认值与硬上限（秒）。
DEFAULT_TIMEOUT_SECONDS = 30.0
MAX_TIMEOUT_SECONDS = 120.0
#: code 源码长度上限（字符），防止把上下文预算搬进代码里。
MAX_CODE_CHARS = 20_000

_STUB_TEMPLATE = '''\
"""xh_tools —— Code Mode 宿主工具桥（自动生成，勿手改）。

沙箱内代码通过本模块调用 webchat 进程里的白名单工具：每次调用向
stdout 写一行 `{marker} {{json}}`，父进程执行后把结果 JSON 写回 stdin。
返回 dict：{{ok, content, structured?, is_error}}；协议/白名单/超限错误
抛 ``XhToolError``。工具本身的失败（is_error=True）不抛异常，由代码自查。
"""
import json
import sys

_MARKER = "{marker}"


class XhToolError(RuntimeError):
    """工具回调失败：白名单拒绝、超限、工具异常或回调通道关闭。"""


_seq = 0


def _call(tool, arguments):
    global _seq
    _seq += 1
    request = {{"seq": _seq, "tool": tool, "arguments": arguments}}
    try:
        sys.stdout.write(_MARKER + " " + json.dumps(request, ensure_ascii=False) + "\\n")
        sys.stdout.flush()
    except Exception as exc:  # noqa: BLE001
        raise XhToolError(f"xh_tools: 无法写入回调请求（{{tool}}）：{{exc}}") from exc
    line = sys.stdin.readline()
    if not line:
        raise XhToolError(f"xh_tools: 回调通道已关闭（{{tool}}）")
    try:
        response = json.loads(line)
    except ValueError as exc:
        raise XhToolError(f"xh_tools: 回调响应不是 JSON（{{tool}}）：{{exc}}") from exc
    if response.get("seq") != _seq:
        raise XhToolError(f"xh_tools: 回调响应 seq 不匹配（{{tool}}）")
    if response.get("error"):
        raise XhToolError(f"{{tool}}: {{response['error']}}")
    return response.get("result") or {{}}
'''

#: 入口包装：保持 `-I` 隔离（脚本目录不进 sys.path）的同时，
#: 让同目录的 xh_tools / 用户代码可导入。父进程物化后作为 entrypoint。
ENTRY_WRAPPER_SOURCE = '''\
"""Code Mode entry wrapper (generated): keeps -I isolation, imports xh_tools."""
import os
import runpy
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

_TARGET = os.path.join(_HERE, "user_code.py")
sys.argv = [_TARGET] + sys.argv[1:]
runpy.run_path(_TARGET, run_name="__main__")
'''

_IDENT_RE = re.compile(r"[^0-9a-zA-Z_]")
_PY_TYPES = {
    "string": "str",
    "integer": "int",
    "number": "float",
    "boolean": "bool",
    "array": "list",
    "object": "dict",
}
_BUILTIN_SHADOWS = {
    "abs", "all", "any", "bool", "dict", "dir", "filter", "float", "format",
    "id", "input", "int", "len", "list", "map", "max", "min", "next", "object",
    "open", "print", "range", "set", "str", "sum", "type", "vars",
}


def stub_function_name(tool_name: str) -> str:
    """registry 工具名 → stub 函数名：``xh-kb.search`` → ``xh_kb_search``。"""
    parts = _IDENT_RE.sub("_", tool_name).split("_")
    parts = [p for p in parts if p]
    name = "_".join(parts)
    if not name or name[0].isdigit():
        return ""
    return name


def _param_type(prop: dict[str, Any]) -> str:
    return _PY_TYPES.get(str(prop.get("type") or ""), "Any")


def _param_default(prop: dict[str, Any], required: bool) -> str:
    """返回参数默认值字面量（无默认且必填时为空串）。"""
    if "default" in prop:
        return repr(prop["default"])
    if required:
        return ""
    return "None"


def build_tool_stubs(registry: ToolRegistry, allowlist: list[str] | set[str] | tuple[str, ...]) -> str:
    """生成 ``xh_tools.py`` 源码：类型提示与 docstring 来自 list_tools 的 schema。

    每个白名单工具变成一个模块级函数；非白名单工具不出现在 stub 里
    （白名单外调用在父进程侧也会被拒绝）。
    """
    allow = {str(t).strip() for t in allowlist if str(t).strip()}
    blocks: list[str] = [_STUB_TEMPLATE.format(marker=CALLBACK_MARKER)]
    seen_funcs: set[str] = set()
    for spec in registry.list_tools():
        if spec.name not in allow:
            continue
        func = stub_function_name(spec.name)
        if not func or func in _BUILTIN_SHADOWS or func in ("XhToolError", "_call"):
            continue
        if func in seen_funcs:
            continue  # 不同工具名可能生成同一函数名，保留首个
        seen_funcs.add(func)
        schema = spec.input_schema or {}
        properties = schema.get("properties") or {}
        required = {str(r) for r in (schema.get("required") or [])}
        params: list[str] = []
        doc_args: list[str] = []
        arg_pairs: list[str] = []
        for raw_name, raw_prop in properties.items():
            prop = raw_prop if isinstance(raw_prop, dict) else {}
            safe = _IDENT_RE.sub("_", str(raw_name))
            if (
                not safe
                or safe[0].isdigit()
                or keyword.iskeyword(safe)
                or safe in ("tool", "arguments", "seq")
            ):
                # 参数名无法成为合法标识符：该工具退化为 **kwargs 形式
                params = None  # type: ignore[assignment]
                break
            default = _param_default(prop, safe in required)
            if default:
                params.append(f"{safe}: {_param_type(prop)} = {default}")
            else:
                params.append(f"{safe}: {_param_type(prop)}")
            doc_args.append(f"        {safe}: {str(prop.get('description') or '').strip()}")
            arg_pairs.append(f'"{raw_name}": {safe}')
        call_args = ", ".join(a for a in arg_pairs) or ""
        if params is None:
            sig = f"def {func}(**kwargs) -> dict:"
            doc_args = ["        kwargs: 工具原始参数（schema 参数名含非法标识符，未展开）"]
            call_literal = json.dumps(spec.name, ensure_ascii=False) + ", kwargs"
        else:
            sig = f"def {func}({', '.join(params)}) -> dict:"
            call_literal = f"{json.dumps(spec.name, ensure_ascii=False)}, {{{call_args}}}" if call_args else f"{json.dumps(spec.name, ensure_ascii=False)}, {{}}"
        desc = spec.description.replace('"""', "'''").strip()
        doc = [f'    """{desc}']
        if doc_args:
            doc.append("")
            doc.append("    Args:")
            doc.extend(doc_args)
        doc.append("")
        doc.append("    Returns:")
        doc.append("        dict: {ok, content, structured?, is_error}；协议层失败抛 XhToolError。")
        doc.append('    """')
        blocks.append(f"\n{sig}\n" + "\n".join(doc) + f"\n    return _call({call_literal})\n")
    return "\n".join(blocks)


def stub_api_digest(registry: ToolRegistry, allowlist: list[str] | set[str]) -> str:
    """给工具描述用的紧凑 API 摘要（模型据此写代码，替代全量 schema 轮询）。"""
    allow = {str(t).strip() for t in allowlist if str(t).strip()}
    lines: list[str] = []
    for spec in registry.list_tools():
        if spec.name not in allow:
            continue
        func = stub_function_name(spec.name)
        if not func:
            continue
        schema = spec.input_schema or {}
        properties = schema.get("properties") or {}
        required = {str(r) for r in (schema.get("required") or [])}
        sig = ", ".join(
            f"{_IDENT_RE.sub('_', str(name))}{'=' if str(name) not in required else ''}"
            for name in properties
        )
        one_line = " ".join((spec.description or "").split())[:120]
        lines.append(f"- {func}({sig}) → dict: {one_line}")
    return "\n".join(lines)


def extract_result_section(stdout: str, limit: int = MAX_RESULT_CHARS) -> str:
    """取 stdout 尾部 ``## RESULT`` 段；无标记时退化为整段 stdout 尾部。"""
    text = (stdout or "").strip()
    idx = text.rfind(RESULT_MARKER)
    if idx >= 0:
        newline = text.find("\n", idx)
        text = text[newline + 1:] if newline >= 0 else ""
    text = text.strip()
    if len(text) > limit:
        text = "…（前文已截断）\n" + text[-limit:]
    return text


def _dispatch_tool(registry: ToolRegistry) -> Any:
    def dispatch(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        # 在 webchat 进程内执行（registry 自带审计 tool_call 事件）
        result: ToolResult = registry.call(name, dict(arguments or {}))
        payload: dict[str, Any] = {
            "ok": bool(result.ok),
            "content": result.content,
            "is_error": bool(result.is_error),
        }
        if result.structured is not None:
            payload["structured"] = result.structured
        return payload

    return dispatch


def _clamp_timeout(value: Any, max_timeout: float) -> float:
    try:
        timeout = float(value) if value is not None else DEFAULT_TIMEOUT_SECONDS
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT_SECONDS
    return max(1.0, min(timeout, max_timeout))


def run_code_mode(
    *,
    registry: ToolRegistry,
    settings: Any,
    code: str,
    timeout: Any,
    allow_tools: tuple[str, ...] | list[str],
    max_callbacks: int,
    audit: Any = None,
    run_id: str = "",
) -> ToolResult:
    """执行一次 Code Mode 运行并组装返回给模型的聚合结果。"""
    started = time.perf_counter()
    # 按配置的沙箱档构建 runner（local / local-hardened 均支持回调协议）；
    # gate 已保证非这两档时工具不注册，不会把回调代码落到不支持的后端。
    runner = build_sandbox_runner(settings)
    run_id = run_id or f"cm_{uuid4().hex[:12]}"
    code = str(code or "")
    timeout = _clamp_timeout(timeout, float(getattr(settings, "code_mode_max_timeout", MAX_TIMEOUT_SECONDS) or MAX_TIMEOUT_SECONDS))
    stub = build_tool_stubs(registry, allow_tools)

    request = RunRequest(
        run_id=run_id,
        files=[
            {"name": "xh_tools.py", "content": stub},
            {"name": "_xh_entry.py", "content": ENTRY_WRAPPER_SOURCE},
            {"name": "user_code.py", "content": code},
        ],
        entrypoint="_xh_entry.py",
        runtime="python",
        timeout=timeout,
        question="",
        context={},
        agent_name="code_mode",
        agent_description="Code Mode 一次性代码运行",
        agent_markdown="",
        env={},
        allow_exec=bool(getattr(settings, "allow_script_exec", True)),
        code_mode=CodeModeSpec(
            dispatch=_dispatch_tool(registry),
            allow_tools=tuple(str(t) for t in allow_tools),
            max_callbacks=max(0, int(max_callbacks)),
        ),
    )
    execution = runner.run(request)
    duration_ms = int((time.perf_counter() - started) * 1000)
    callbacks = list(execution.callbacks)
    ok_callbacks = sum(1 for c in callbacks if c.get("ok"))
    summary = {
        "ran": bool(execution.ran),
        "exit_code": execution.exit_code,
        "timed_out": bool(execution.timed_out),
        "callback_over_limit": bool(execution.callback_over_limit),
        "callbacks_total": len(callbacks),
        "callbacks_ok": ok_callbacks,
        "callbacks_failed": len(callbacks) - ok_callbacks,
        "max_callbacks": max_callbacks,
        "duration_ms": execution.duration_ms,
        "stdout_chars": len(execution.stdout or ""),
    }

    # trace/audit：callback 明细全量入审计（不进模型上下文）
    if audit is not None:
        try:
            audit.record(
                event_type="code_mode_run",
                component="sandbox",
                action="code_mode.run",
                status="ok" if (execution.ran and execution.exit_code == 0 and not execution.timed_out) else "error",
                duration_ms=duration_ms,
                failure_class="" if execution.exit_code == 0 else "sandbox_error",
                metadata={
                    "run_id": run_id,
                    "timeout_seconds": timeout,
                    "allow_tools": sorted(allow_tools),
                    "stdout_head": (execution.stdout or "")[:500],
                    "stderr_tail": (execution.stderr or "")[-500:],
                    "callbacks": callbacks,
                },
            )
        except Exception:  # noqa: BLE001 - audit 是软失败（P4）
            pass

    def failure(message: str) -> ToolResult:
        return ToolResult(
            ok=False,
            tool="code_mode.run",
            content=message,
            server="plugin",
            duration_ms=duration_ms,
            is_error=True,
            structured=summary,
        )

    if not execution.ran:
        return failure(f"code_run 未执行：{execution.reason}")
    if execution.timed_out:
        return failure(f"code_run 超时（{timeout:.0f}s）被终止；callbacks={len(callbacks)}")
    if execution.callback_over_limit:
        return failure(
            f"code_run 因 callback 超过上限（{max_callbacks}）被中断；"
            f"已完成 callbacks={len(callbacks)}（ok {ok_callbacks}）"
        )
    if execution.exit_code != 0:
        stderr_tail = (execution.stderr or "").strip()[-800:]
        message = f"code_run 进程退出码 {execution.exit_code}；stderr 尾部：\n{stderr_tail}"
        if RESULT_MARKER in (execution.stdout or ""):
            message += f"\n{RESULT_MARKER}\n{extract_result_section(execution.stdout or '')}"
        return failure(message)
    header = (
        f"code_run ok · {execution.duration_ms}ms · "
        f"callbacks {ok_callbacks}/{max_callbacks}"
    )
    if RESULT_MARKER in (execution.stdout or ""):
        result_text = extract_result_section(execution.stdout or "")
        content = f"{header}\n{RESULT_MARKER}\n{result_text}"
    else:
        stdout_tail = (execution.stdout or "").strip()[-MAX_RESULT_CHARS:]
        content = f"{header}\n（stdout 无 {RESULT_MARKER} 段，以下为尾部输出）\n{stdout_tail}"
    return ToolResult(
        ok=True,
        tool="code_mode.run",
        content=content,
        server="plugin",
        duration_ms=duration_ms,
        is_error=False,
        structured=summary,
    )


def register_code_mode_tool(registry: ToolRegistry, settings: Any) -> None:
    """把 ``code_mode.run`` 注册进 ToolRegistry（gate 关闭时不注册，工具不可见）。

    P1：回调仅 local 系 runner 支持（LocalSubprocessRunner 及其沙箱子类
    LocalHardenedRunner）；当 ``settings.sandbox`` 不是 local 系时即使 gate
    打开也不注册（避免代码悄悄落到不支持回调的执行后端）。
    """
    if not bool(getattr(settings, "code_mode_enabled", False)):
        return
    sandbox_name = str(getattr(settings, "sandbox", "local") or "local").strip().lower()
    if sandbox_name and sandbox_name not in {"local", "local-subprocess", "local-hardened"}:
        import logging

        logging.getLogger("webchat.code_mode").warning(
            "code_mode enabled but sandbox=%s (callback 仅 local runner)，工具不注册", sandbox_name
        )
        return
    raw_allow = str(getattr(settings, "code_mode_allow_tools", "") or "")
    allow = tuple(t.strip() for t in raw_allow.split(",") if t.strip())
    max_callbacks = int(getattr(settings, "code_mode_max_callbacks", 32) or 0)
    max_callbacks = max(0, min(max_callbacks, 512))
    api_digest = stub_api_digest(registry, allow)
    description = (
        "Code Mode：执行一段 Python 代码完成多工具任务。沙箱内可 `from xh_tools import ...` "
        "调用以下宿主工具（返回 dict：ok/content/structured/is_error，协议错误抛 XhToolError）：\n"
        f"{api_digest or '（白名单为空：无可用工具）'}\n"
        "代码最后 print('## RESULT') 后输出聚合结论（≤4000 字符，只有该段返回给模型）；"
        "工具结果全文留在沙箱内，不回传。"
    )
    if len(description) > 6000:
        description = description[:6000] + "\n…（工具摘要已截断）"

    def handler(args: dict[str, Any]) -> dict[str, Any]:
        code = str(args.get("code") or "")
        if not code.strip():
            return {"content": "code_run：code 不能为空", "isError": True}
        if len(code) > MAX_CODE_CHARS:
            return {"content": f"code_run：code 超过 {MAX_CODE_CHARS} 字符上限", "isError": True}
        result = run_code_mode(
            registry=registry,
            settings=settings,
            code=code,
            timeout=args.get("timeout"),
            allow_tools=allow,
            max_callbacks=max_callbacks,
            audit=getattr(registry, "audit", None),
        )
        return {
            "content": result.content,
            "isError": bool(result.is_error),
            "structured": result.structured,
        }

    registry.register_local(
        name="code_mode.run",
        description=description,
        input_schema={
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "Python 代码；通过 from xh_tools import ... 调用白名单工具，结尾打印 ## RESULT 段",
                    "minLength": 1,
                },
                "timeout": {
                    "type": "number",
                    "description": "运行超时秒数（默认 30，硬上限由服务端限制）",
                    "minimum": 1,
                    "maximum": MAX_TIMEOUT_SECONDS,
                },
            },
            "required": ["code"],
        },
        handler=handler,
        timeout=float(getattr(settings, "code_mode_max_timeout", MAX_TIMEOUT_SECONDS) or MAX_TIMEOUT_SECONDS) + 5.0,
    )
