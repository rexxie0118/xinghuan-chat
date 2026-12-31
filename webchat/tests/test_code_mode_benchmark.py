"""Code Mode 度量对比（P7）：N 轮 tool loop vs 一次 code_run。

同一个多工具任务（xh-kb 检索 + xh-time 取日期 + 汇总），FakeChat 固定脚本：
- A 侧（tool loop）：模拟 JSON function-calling 循环——每轮工具结果全文
  追加进消息历史并随下一轮请求重发；
- B 侧（code mode）：一次 code_mode.run，代码在沙箱内通过回调协议取两个
  工具，只有 ## RESULT 段（≤4000 字符）回到消息历史。

度量口径：
- prompt token 估算：kb.context_budget.estimate_tokens / estimate_messages，
  含每轮重发的 tools schema（function calling 的真实行为）；
- LLM 调用次数：FakeChat 实际收到的请求数；
- 墙钟时间：实测（FakeChat 无 LLM 延迟，只含工具执行/子进程开销）；
  另给「按 1.8s/次 LLM 往返」的投影值（依据 GOALS G2 首字 1.31–2.33s）。

运行：python -m unittest webchat.tests.test_code_mode_benchmark -v
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from types import SimpleNamespace

from kb.context_budget import estimate_messages, estimate_tokens

from webchat.tools import ToolRegistry

# 假设的 LLM 每次往返延迟（用于投影，不是实测）：GOALS G2 首字 1.31–2.33s 取中值。
ASSUMED_LLM_LATENCY_S = 1.8

QUESTION = "检索知识库里商鞅变法的要点，再取今天的日期，汇总成一段话。"

# 模拟 xh-kb 检索结果：三路召回命中 4 块，正文 ~2KB（真实量级）。
KB_HITS = [
    {
        "chunk_id": f"c{i}",
        "doc_title": "商鞅变法",
        "heading_path": f"变法/{h}",
        "text": "商鞅变法是战国时期秦国的一次变法运动：废井田、开阡陌，奖励军功，"
        "实行郡县制，统一度量衡，重农抑商，燔诗书而明法令。" * 8,
        "score": 0.9 - i * 0.05,
    }
    for i, h in enumerate(["经济", "军事", "行政", "社会"])
]
KB_TOOL_CONTENT = "\n\n".join(
    f"[{i + 1}] {h['doc_title']} · {h['heading_path']}（score={h['score']:.2f}）\n{h['text']}"
    for i, h in enumerate(KB_HITS)
)
TIME_TOOL_CONTENT = "2026-12-31 13:00:00 +0800（星期四）"

CODE_MODE_PROGRAM = """\
from xh_tools import xh_kb_search, xh_time_now

kb = xh_kb_search("商鞅变法")
today = xh_time_now()
hits = (kb.get("structured") or {}).get("hits") or []
titles = [h.get("doc_title", "") for h in hits]
print("## RESULT")
print(f"检索命中 {len(hits)} 块（{('、'.join(titles))}）；今天 {today['content']}。")
print("要点：废井田开阡陌、奖军功、行郡县、统一度量衡、重农抑商。")
"""

FINAL_ANSWER = (
    "商鞅变法要点：废井田开阡陌、奖军功、行郡县、统一度量衡；今天是 2026-12-31。 [1]"
)

SYSTEM_PROMPT = (
    "你是星环 Chat 的回答助手。用工具取数，证据必须来自工具结果，"
    "回答末尾附 [n] 引用。"
)


def build_registry() -> ToolRegistry:
    registry = ToolRegistry({}, audit=None)

    def kb_search(args: dict) -> dict:
        return {
            "content": KB_TOOL_CONTENT,
            "structured": {"hits": KB_HITS, "query": args.get("query")},
            "ok": True,
        }

    def time_now(args: dict) -> dict:
        return {"content": TIME_TOOL_CONTENT, "structured": {"iso": "2026-12-31T13:00:00+08:00"}}

    registry.register_local(
        name="xh-kb.search",
        description="检索星环知识库，返回相关分块与得分",
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索词"},
                "limit": {"type": "integer", "description": "返回条数", "default": 4},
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
    return registry


class FakeChat:
    """固定脚本模型：A 侧两轮工具 + 终答；B 侧一次 code_run + 终答。"""

    def __init__(self, script: list[dict]) -> None:
        self.script = script
        self.calls = 0
        self.prompt_tokens = 0
        self.seen_contents: list[str] = []

    def complete_with_tools(self, messages: list[dict], tools: list[dict]) -> dict:
        self.calls += 1
        self.prompt_tokens += estimate_messages(messages) + estimate_tokens(
            json.dumps(tools, ensure_ascii=False)
        )
        self.seen_contents.append(str(messages[-1].get("content") or "")[:80])
        return self.script[self.calls - 1]


def _schema_tokens(specs: list) -> int:
    return estimate_tokens(json.dumps([s.public() for s in specs], ensure_ascii=False))


class CodeModeBenchmarkTest(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.mkdtemp(prefix="wc_codemode_bench_")
        cls.base_registry = build_registry()
        # B 侧注册 code_mode.run（A 侧也用同一个 registry，但脚本不调它）
        from webchat.code_mode import register_code_mode_tool

        cls.settings = SimpleNamespace(
            code_mode_enabled=True,
            code_mode_allow_tools="xh-kb.search,xh-time.now",
            code_mode_max_callbacks=32,
            code_mode_max_timeout=60.0,
            allow_script_exec=True,
            data_dir=cls.tmp,
            object_store="local",
        )
        register_code_mode_tool(cls.base_registry, cls.settings)

    def test_code_mode_beats_tool_loop_on_prompt_tokens_and_llm_calls(self):
        loop = self._run_tool_loop()
        code = self._run_code_mode()

        print("\n" + "=" * 72)
        print("Code Mode 度量对比（同一任务：xh-kb 检索 + xh-time 取日期 + 汇总）")
        print("=" * 72)
        rows = [
            ("prompt token 估算（含每轮重发 schema）", loop["prompt_tokens"], code["prompt_tokens"]),
            ("LLM 调用次数", loop["llm_calls"], code["llm_calls"]),
            ("墙钟（实测，FakeChat 无 LLM 延迟）", f"{loop['wall_s']:.3f}s", f"{code['wall_s']:.3f}s"),
            (
                f"端到端投影（+{ASSUMED_LLM_LATENCY_S}s/次 LLM 往返）",
                f"{loop['wall_s'] + loop['llm_calls'] * ASSUMED_LLM_LATENCY_S:.2f}s",
                f"{code['wall_s'] + code['llm_calls'] * ASSUMED_LLM_LATENCY_S:.2f}s",
            ),
            ("进入模型上下文的工具结果字符数", loop["tool_result_chars"], code["tool_result_chars"]),
        ]
        for name, a, b in rows:
            print(f"{name:<40} tool loop = {a!s:<12} code_run = {b}")
        print("=" * 72)

        # 数字说话（P7）：B 侧必须显著小于 A 侧
        self.assertLess(
            code["prompt_tokens"],
            loop["prompt_tokens"] / 2,
            "code_run 的 prompt token 估算应少于 tool loop 的一半",
        )
        self.assertLess(code["llm_calls"], loop["llm_calls"])
        self.assertLess(code["tool_result_chars"], loop["tool_result_chars"] / 2)
        # 两边任务语义等价：终答都引用同一证据
        self.assertIn("商鞅变法", code["final_answer"])
        self.assertIn("2026-12-31", code["final_answer"])
        # B 侧模型上下文里只有 ## RESULT 段，不含 2.2KB 检索原文
        self.assertLess(code["tool_result_chars"], 4000 + 200)

    # ---------------------------------------------------------------- A 侧

    def _run_tool_loop(self) -> dict:
        """模拟 JSON function-calling：每轮工具结果全文回上下文并重发。"""
        registry = self.base_registry
        specs = [s for s in registry.list_tools() if s.name != "code_mode.run"]
        chat = FakeChat(
            script=[
                {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "xh-kb.search", "arguments": json.dumps({"query": "商鞅变法"})},
                        }
                    ],
                    "finish_reason": "tool_calls",
                },
                {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_2",
                            "type": "function",
                            "function": {"name": "xh-time.now", "arguments": "{}"},
                        }
                    ],
                    "finish_reason": "tool_calls",
                },
                {"content": FINAL_ANSWER, "tool_calls": [], "finish_reason": "stop"},
            ]
        )
        messages: list[dict] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": QUESTION},
        ]
        tool_result_chars = 0
        started = time.perf_counter()
        while True:
            response = chat.complete_with_tools(messages, [s.public() for s in specs])
            tool_calls = response.get("tool_calls") or []
            if not tool_calls:
                break
            messages.append(
                {
                    "role": "assistant",
                    "content": response.get("content") or "",
                    "tool_calls": tool_calls,
                }
            )
            for call in tool_calls:
                name = call["function"]["name"]
                arguments = json.loads(call["function"]["arguments"] or "{}")
                result = registry.call(name, arguments)
                tool_result_chars += len(result.content)
                messages.append({"role": "tool", "content": result.content})
        wall = time.perf_counter() - started
        return {
            "prompt_tokens": chat.prompt_tokens,
            "llm_calls": chat.calls,
            "wall_s": wall,
            "tool_result_chars": tool_result_chars,
            "final_answer": response.get("content") or "",
        }

    # ---------------------------------------------------------------- B 侧

    def _run_code_mode(self) -> dict:
        """一次 code_mode.run：模型只见 ≤4000 字符的 ## RESULT 聚合段。"""
        registry = self.base_registry
        code_spec = registry.get("code_mode.run")
        specs = [code_spec]
        chat = FakeChat(
            script=[
                {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "code_mode.run",
                                "arguments": json.dumps(
                                    {"code": CODE_MODE_PROGRAM, "timeout": 20}
                                ),
                            },
                        }
                    ],
                    "finish_reason": "tool_calls",
                },
                {"content": FINAL_ANSWER, "tool_calls": [], "finish_reason": "stop"},
            ]
        )
        messages: list[dict] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": QUESTION},
        ]
        tool_result_chars = 0
        started = time.perf_counter()
        response = chat.complete_with_tools(messages, [s.public() for s in specs])
        tool_calls = response.get("tool_calls") or []
        self.assertTrue(tool_calls, "脚本第一轮应请求 code_mode.run")
        messages.append(
            {
                "role": "assistant",
                "content": response.get("content") or "",
                "tool_calls": tool_calls,
            }
        )
        result = None
        for call in tool_calls:
            arguments = json.loads(call["function"]["arguments"] or "{}")
            result = registry.call(call["function"]["name"], arguments)
            tool_result_chars += len(result.content)
            messages.append({"role": "tool", "content": result.content})
        # code_run 结果（≤4000 字符）回上下文后的下一轮即终答
        response = chat.complete_with_tools(messages, [s.public() for s in specs])
        wall = time.perf_counter() - started
        self.assertIsNotNone(result)
        self.assertTrue(result.ok, result.content)
        self.assertIn("## RESULT", result.content)
        self.assertIn("检索命中 4 块", result.content)
        return {
            "prompt_tokens": chat.prompt_tokens,
            "llm_calls": chat.calls,
            "wall_s": wall,
            "tool_result_chars": tool_result_chars,
            "final_answer": response.get("content") or "",
        }


if __name__ == "__main__":
    unittest.main()
