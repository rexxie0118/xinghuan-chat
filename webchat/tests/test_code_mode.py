"""Code Mode（code_mode.run 回调编排）测试。

覆盖任务验收点：协议往返、白名单拒绝、callback 超限中断、子进程崩溃不挂父、
stub 生成 schema 正确、enabled=false 时工具不可见，以及 run timeout 与
trace/audit 记录。
"""

from __future__ import annotations

import tempfile
import time
import unittest
from types import SimpleNamespace

from webchat.code_mode import (
    MAX_RESULT_CHARS,
    RESULT_MARKER,
    build_tool_stubs,
    extract_result_section,
    register_code_mode_tool,
    stub_function_name,
)
from webchat.sandbox import CALLBACK_MARKER, CodeModeSpec, RunRequest, RunResult
from webchat.sandbox.local import LocalSubprocessRunner
from webchat.tools import ToolError, ToolRegistry

KB_CONTENT = "商鞅变法要点：废井田、开阡陌、奖军功、行郡县。" * 40  # ~2KB，模拟检索结果


def _fake_registry(audit=None) -> ToolRegistry:
    registry = ToolRegistry({}, audit=audit)

    def kb_search(args: dict) -> dict:
        return {
            "content": KB_CONTENT + f"（query={args.get('query')}）",
            "structured": {"hits": [{"title": "商鞅变法", "score": 0.87}]},
            "ok": True,
        }

    def time_now(args: dict) -> dict:
        return {"content": "2026-12-31 13:00:00 +0800", "structured": {"iso": "2026-12-31T13:00:00+08:00"}}

    def fail_tool(args: dict) -> dict:
        return {"content": "kb 工具内部错误", "isError": True}

    registry.register_local(
        name="xh-kb.search",
        description="检索星环知识库，返回相关分块",
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索词"},
                "limit": {"type": "integer", "description": "返回条数", "default": 5},
            },
            "required": ["query"],
        },
        handler=kb_search,
    )
    registry.register_local(
        name="xh-time.now",
        description="取当前日期时间",
        input_schema={"type": "object", "properties": {}},
        handler=time_now,
    )
    registry.register_local(
        name="xh-kb.fail",
        description="总是失败的检索工具",
        input_schema={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
        handler=fail_tool,
    )
    return registry


class _FakeAudit:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def record(self, **kwargs) -> None:
        self.events.append(kwargs)


def _settings(tmp: str, *, enabled=True, allow="xh-kb.search,xh-time.now", max_callbacks=32):
    return SimpleNamespace(
        code_mode_enabled=enabled,
        code_mode_allow_tools=allow,
        code_mode_max_callbacks=max_callbacks,
        code_mode_max_timeout=60.0,
        allow_script_exec=True,
        data_dir=tmp,
        object_store="local",
    )


class StubGenerationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = _fake_registry()

    def test_stub_schema_types_defaults_and_docstrings(self):
        source = build_tool_stubs(self.registry, ["xh-kb.search", "xh-time.now"])
        self.assertIn('def xh_kb_search(query: str, limit: int = 5) -> dict:', source)
        self.assertIn('def xh_time_now() -> dict:', source)
        self.assertIn("检索星环知识库，返回相关分块", source)
        self.assertIn("检索词", source)  # 参数描述进 docstring
        self.assertIn('_call("xh-kb.search", {"query": query, "limit": limit})', source)
        self.assertIn(CALLBACK_MARKER, source)
        self.assertNotIn("xh_kb_fail", source)  # 白名单外工具不出现
        # 生成的源码可编译（语法正确）
        compile(source, "xh_tools.py", "exec")

    def test_stub_module_importable_and_callable_shape(self):
        source = build_tool_stubs(self.registry, ["xh-kb.search"])
        namespace: dict = {}
        exec(compile(source, "xh_tools.py", "exec"), namespace)
        self.assertTrue(callable(namespace["xh_kb_search"]))
        self.assertTrue(issubclass(namespace["XhToolError"], RuntimeError))
        self.assertIn("xh_tools", namespace["__doc__"])

    def test_stub_function_name_sanitization(self):
        self.assertEqual(stub_function_name("xh-kb.search"), "xh_kb_search")
        self.assertEqual(stub_function_name("web.fetch"), "web_fetch")
        self.assertEqual(stub_function_name("bad name"), "bad_name")
        self.assertEqual(stub_function_name("9tool"), "")


class CodeModeToolTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="wc_codemode_test_")
        self.audit = _FakeAudit()
        self.registry = _fake_registry(audit=self.audit)

    def _register(self, **kwargs) -> None:
        register_code_mode_tool(self.registry, _settings(self.tmp, **kwargs))

    def _run(self, code: str, timeout: float = 15.0):
        return self.registry.call("code_mode.run", {"code": code, "timeout": timeout})

    def test_protocol_roundtrip(self):
        """协议往返：子进程两次回调拿回结果，只回传 ## RESULT 聚合段。"""
        self._register()
        code = (
            "from xh_tools import xh_kb_search, xh_time_now\n"
            "kb = xh_kb_search('商鞅变法')\n"
            "now = xh_time_now()\n"
            "print('## RESULT')\n"
            "print('kb_ok=' + str(kb['ok']) + ' date=' + now['content'])\n"
        )
        result = self._run(code)
        self.assertTrue(result.ok, result.content)
        self.assertIn("code_run ok", result.content)
        self.assertIn("## RESULT", result.content)
        self.assertIn("kb_ok=True date=2026-12-31 13:00:00 +0800", result.content)
        # 检索工具的 ~2KB 全文留在沙箱，不回传
        self.assertNotIn("废井田", result.content)
        # callback 明细只进 trace（structured 是聚合计数，不是逐条记录）
        summary = result.structured
        self.assertEqual(summary["callbacks_total"], 2)
        self.assertEqual(summary["callbacks_ok"], 2)
        self.assertEqual(summary["callbacks_failed"], 0)
        self.assertNotIn("callbacks", summary)
        # 逐条 callback 与整体运行都入 audit（排除 code_mode.run 自身的调用记录）
        tool_calls = [
            e for e in self.audit.events
            if e["event_type"] == "tool_call" and e["action"] != "code_mode.run"
        ]
        self.assertEqual(len(tool_calls), 2)
        run_events = [e for e in self.audit.events if e["event_type"] == "code_mode_run"]
        self.assertEqual(len(run_events), 1)
        self.assertEqual(len(run_events[0]["metadata"]["callbacks"]), 2)

    def test_allowlist_denied(self):
        """白名单外工具：父进程拒绝，子进程收到 XhToolError。"""
        self._register(allow="xh-time.now")
        code = (
            "from xh_tools import _call, XhToolError\n"
            "try:\n"
            "    _call('xh-kb.search', {'query': 'x'})\n"
            "    print('## RESULT'); print('unexpected-ok')\n"
            "except XhToolError as exc:\n"
            "    print('## RESULT'); print('denied:' + str(exc)[:60])\n"
        )
        result = self._run(code)
        self.assertTrue(result.ok, result.content)
        self.assertIn("denied:", result.content)
        self.assertIn("白名单", result.content)
        self.assertEqual(result.structured["callbacks_total"], 1)
        self.assertEqual(result.structured["callbacks_failed"], 1)

    def test_callback_over_limit_interrupts_run(self):
        """callback 超限：回应错误并中断子进程，运行被终止。"""
        self._register(allow="xh-kb.search", max_callbacks=2)
        code = (
            "from xh_tools import _call\n"
            "ok = 0\n"
            "for i in range(10):\n"
            "    try:\n"
            "        _call('xh-kb.search', {'query': 'q%d' % i})\n"
            "        ok += 1\n"
            "    except Exception as exc:\n"
            "        print('## RESULT'); print('stopped at %d ok=%d: %s' % (i, ok, str(exc)[:50]))\n"
            "        break\n"
        )
        started = time.perf_counter()
        result = self._run(code)
        elapsed = time.perf_counter() - started
        self.assertFalse(result.ok)
        self.assertTrue(result.is_error)
        self.assertIn("超过上限", result.content)
        self.assertTrue(result.structured["callback_over_limit"])
        self.assertEqual(result.structured["callbacks_total"], 3)  # 2 成功 + 1 被拒
        self.assertLess(elapsed, 10.0)  # 中断及时，不挂父进程

    def test_child_crash_does_not_hang_parent(self):
        """子进程硬崩溃：父进程迅速回收，registry 之后仍可用。"""
        self._register()
        result = self._run("import os\nos._exit(3)\n")
        self.assertFalse(result.ok)
        self.assertIn("退出码 3", result.content)
        # 父进程与 registry 不受影响
        alive = self.registry.call("xh-kb.search", {"query": "alive"})
        self.assertTrue(alive.ok)

    def test_timeout_kills_run(self):
        self._register()
        code = "import time\ntime.sleep(8)\nprint('## RESULT')\nprint('late')\n"
        started = time.perf_counter()
        result = self._run(code, timeout=1.0)
        elapsed = time.perf_counter() - started
        self.assertFalse(result.ok)
        self.assertIn("超时", result.content)
        self.assertLess(elapsed, 5.0)

    def test_tool_internal_error_is_data_not_exception(self):
        """工具自身 isError=True：作为数据返回给子进程，不是协议错误。"""
        self._register(allow="xh-kb.fail,xh-time.now")
        code = (
            "from xh_tools import _call\n"
            "r = _call('xh-kb.fail', {'query': 'x'})\n"
            "print('## RESULT')\n"
            "print('is_error=' + str(r.get('is_error')) + ' content=' + r.get('content', ''))\n"
        )
        result = self._run(code)
        self.assertTrue(result.ok, result.content)
        self.assertIn("is_error=True content=kb 工具内部错误", result.content)

    def test_disabled_gate_hides_tool(self):
        """enabled=false：工具不注册，list_tools 不可见，调用报 ToolError。"""
        self._register(enabled=False)
        names = [spec.name for spec in self.registry.list_tools()]
        self.assertNotIn("code_mode.run", names)
        with self.assertRaises(ToolError):
            self.registry.call("code_mode.run", {"code": "print(1)"})

    def test_non_local_sandbox_hides_tool(self):
        """P1：sandbox 非 local 时即使 gate 打开也不注册（回调仅 local runner）。"""
        settings = _settings(self.tmp)
        settings.sandbox = "apple-container"
        register_code_mode_tool(self.registry, settings)
        names = [spec.name for spec in self.registry.list_tools()]
        self.assertNotIn("code_mode.run", names)

    def test_empty_code_rejected_without_subprocess(self):
        self._register()
        result = self._run("   \n")
        self.assertFalse(result.ok)
        self.assertIn("code 不能为空", result.content)

    def test_missing_result_marker_falls_back_to_stdout_tail(self):
        self._register()
        code = "print('plain output without marker')\n"
        result = self._run(code)
        self.assertTrue(result.ok, result.content)
        self.assertIn("无 ## RESULT 段", result.content)
        self.assertIn("plain output without marker", result.content)

class ExtractResultTest(unittest.TestCase):
    def test_takes_tail_after_last_marker(self):
        text = f"noise\n{RESULT_MARKER}\nfirst\n{RESULT_MARKER}\nfinal-line\n"
        self.assertEqual(extract_result_section(text), "final-line")

    def test_truncated_to_limit(self):
        text = RESULT_MARKER + "\n" + "x" * (MAX_RESULT_CHARS + 500)
        out = extract_result_section(text)
        self.assertLessEqual(len(out), MAX_RESULT_CHARS + len("…（前文已截断）\n"))
        self.assertIn("…（前文已截断）", out)

    def test_no_marker_returns_stdout(self):
        self.assertEqual(extract_result_section("just stdout"), "just stdout")
        self.assertEqual(extract_result_section(""), "")


class RunnerCallbackTest(unittest.TestCase):
    """不经过 code_mode.run 工具，直接验证 LocalSubprocessRunner 的回调协议。"""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="wc_codemode_runner_")
        self.settings = SimpleNamespace(data_dir=self.tmp, object_store="local")
        self.runner = LocalSubprocessRunner(self.settings)

    def _request(self, code: str, spec: CodeModeSpec, stub: str, timeout: float = 10.0) -> RunRequest:
        from webchat.code_mode import ENTRY_WRAPPER_SOURCE

        return RunRequest(
            run_id="cm_test",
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
            agent_name="test",
            agent_description="",
            agent_markdown="",
            code_mode=spec,
        )

    def test_protocol_roundtrip_via_runner(self):
        registry = _fake_registry()

        def dispatch(name: str, arguments: dict) -> dict:
            result = registry.call(name, arguments)
            return {"ok": result.ok, "content": result.content, "is_error": result.is_error}

        spec = CodeModeSpec(dispatch=dispatch, allow_tools=("xh-kb.search",), max_callbacks=4)
        stub = build_tool_stubs(registry, ["xh-kb.search"])
        code = (
            "from xh_tools import xh_kb_search\n"
            "r = xh_kb_search('direct')\n"
            "print('## RESULT')\n"
            "print('len=%d' % len(r['content']))\n"
        )
        result = self.runner.run(self._request(code, spec, stub))
        self.assertTrue(result.ran)
        self.assertEqual(result.exit_code, 0)
        self.assertIn("## RESULT", result.stdout)
        self.assertEqual(len(result.callbacks), 1)
        self.assertTrue(result.callbacks[0]["ok"])
        self.assertEqual(result.callbacks[0]["tool"], "xh-kb.search")
        self.assertFalse(result.callback_over_limit)
        # RunResult.to_dict 带 callback trace（仅在非空时）
        payload = result.to_dict()
        self.assertEqual(payload["callbacks"][0]["tool"], "xh-kb.search")

    def test_legacy_run_payload_shape_unchanged(self):
        """code_mode=None 的经典运行：to_dict 键集合与旧版一致（P3 零回归）。"""
        request = RunRequest(
            run_id="legacy",
            files=[{"name": "main.py", "content": "print('hi')"}],
            entrypoint="main.py",
            runtime="python",
            timeout=10,
            question="q",
            context={},
            agent_name="a",
            agent_description="",
            agent_markdown="",
        )
        result = self.runner.run(request)
        self.assertTrue(result.ran)
        self.assertEqual(result.exit_code, 0)
        self.assertIn("hi", result.stdout)
        self.assertEqual(
            set(result.to_dict()),
            {
                "ran", "reason", "command", "exit_code", "stdout", "stderr",
                "timed_out", "duration_ms", "artifacts", "runner", "run_id",
            },
        )


if __name__ == "__main__":
    unittest.main()
