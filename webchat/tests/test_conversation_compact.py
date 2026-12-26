"""auto-compact: rolling history summary with watermark + degradation guards."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from kb.context_assembler import ContextAssembler
from webchat.conversation_compact import HistoryCompactor, message_key
from webchat.db import connect, init_db


class FakeChat:
    def __init__(self, reply="摘要：项目预算 5 万，负责人林晓，计划周五交付。", raises=None):
        self.reply = reply
        self.raises = raises
        self.calls = 0
        self.prompts: list[str] = []

    def complete(self, system, prompt, *, max_tokens=300, **_kw):
        self.calls += 1
        self.prompts.append(prompt)
        if self.raises is not None:
            raise self.raises
        return self.reply


def settings_with_db(path: Path, **extra):
    base = {
        "context_max_tokens": 12000,
        "context_reserve_tokens": 1200,
        "db_path": path,
    }
    base.update(extra)
    return SimpleNamespace(**base)


def build_history(turns: int = 30) -> list[dict[str, str]]:
    messages: list[dict[str, str]] = []
    for index in range(turns):
        messages.append({
            "id": f"m{index * 2}",
            "role": "user",
            "content": f"第{index + 1}轮：讨论项目进度，负责人林晓确认预算 5 万，计划周五交付。" + "明细" * 12,
        })
        messages.append({
            "id": f"m{index * 2 + 1}",
            "role": "assistant",
            "content": f"已记录第{index + 1}轮结论：预算 5 万元，负责人林晓。" + "说明" * 12,
        })
    return messages


class ConversationCompactTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "webchat.sqlite3"
        init_db(self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def _assembler(self, chat=None, *, kb=None, **settings_kw):
        return ContextAssembler(
            settings_with_db(self.db_path, **settings_kw),
            kb=kb,
            db_connector=connect,
            chat_provider=chat,
        )

    def test_compaction_summarizes_older_and_keeps_tail(self):
        chat = FakeChat()
        history = build_history(30)  # 60 messages / 30 turns
        assembler = self._assembler(chat)
        context = assembler.assemble(
            "现在进展如何",
            mode="rag",
            user={"id": "u1"},
            history=history,
            conversation={"id": "conv-1"},
            result={"hits": [], "graph": {}},
        )
        compact = context.settings["history_compact"]
        self.assertTrue(compact["compacted"])
        self.assertGreater(compact["tokens_before"], 1200)
        self.assertLessEqual(compact["tokens_after"], 1200 * 1.1)
        self.assertEqual(chat.calls, 1)

        # summary retained early facts; tail (6 turns) kept verbatim; early turn dropped.
        self.assertIn("早期对话摘要：", context.text)
        self.assertIn("预算 5 万", context.text)
        self.assertIn("第30轮", context.text)
        self.assertNotIn("第1轮：讨论项目进度", context.text)

        section_tokens = context.report.public()["section_tokens"]
        self.assertLessEqual(section_tokens.get("history_recent", 0), 1200 * 1.1 + 5)

    def test_watermark_idempotent_and_incremental(self):
        chat = FakeChat()
        history = build_history(30)
        assembler = self._assembler(chat)
        kwargs = dict(
            mode="rag", user={"id": "u1"}, conversation={"id": "conv-2"},
            result={"hits": [], "graph": {}},
        )
        assembler.assemble("q1", history=history, **kwargs)
        self.assertEqual(chat.calls, 1)
        # Second assembly with the same history must not call the LLM again.
        assembler.assemble("q2", history=history, **kwargs)
        self.assertEqual(chat.calls, 1)

        # New turns appended -> incremental re-summary triggers exactly once.
        extended = history + [
            {"id": "m90", "role": "user", "content": "补充：交付改到下周一。"},
            {"id": "m91", "role": "assistant", "content": "已记录改期。"},
        ]
        context = assembler.assemble("q3", history=extended, **kwargs)
        self.assertEqual(chat.calls, 2)
        # Two former tail turns moved into the older window and are summarized.
        self.assertIn("第25轮", chat.prompts[-1])
        # Newest turns stay verbatim in the fresh tail.
        self.assertIn("交付改到下周一", context.text)

    def test_llm_failure_degrades_to_truncation(self):
        chat = FakeChat(raises=RuntimeError("provider down"))
        history = build_history(30)
        assembler = self._assembler(chat)
        context = assembler.assemble(
            "现在进展如何",
            mode="rag",
            user={"id": "u1"},
            history=history,
            conversation={"id": "conv-3"},
            result={"hits": [], "graph": {}},
        )
        compact = context.settings["history_compact"]
        self.assertTrue(compact["compacted"])
        self.assertTrue(compact["degraded"])
        # Answer still assembled with the fresh tail; early turns truncated away.
        self.assertIn("近期对话历史：", context.text)
        self.assertIn("第30轮", context.text)
        self.assertNotIn("第1轮：讨论项目进度", context.text)

    def test_short_history_unchanged(self):
        chat = FakeChat()
        history = [
            {"role": "user", "content": "新假期政策是什么"},
            {"role": "assistant", "content": "政策已经发布"},
        ]
        assembler = self._assembler(chat)
        context = assembler.assemble(
            "它什么时候生效？",
            mode="rag",
            user={"id": "u1"},
            history=history,
            conversation={"id": "conv-4"},
            result={"hits": [], "graph": {}},
        )
        self.assertFalse(context.settings["history_compact"]["compacted"])
        self.assertEqual(chat.calls, 0)
        self.assertIn("近期对话历史：", context.text)
        self.assertIn("政策已经发布", context.text)
        self.assertNotIn("早期对话摘要：", context.text)

    def test_threshold_from_kb_config(self):
        chat = FakeChat()
        kb = SimpleNamespace(cfg={"history_compact": {"threshold": 80, "keep_turns": 2}})
        history = build_history(6)  # 12 messages / 6 turns
        assembler = self._assembler(chat, kb=kb)
        context = assembler.assemble(
            "q",
            mode="rag",
            user={"id": "u1"},
            history=history,
            conversation={"id": "conv-5"},
            result={"hits": [], "graph": {}},
        )
        compact = context.settings["history_compact"]
        self.assertTrue(compact["compacted"])
        self.assertEqual(compact["threshold"], 80)
        self.assertEqual(compact["keep_turns"], 2)
        # keep_turns=2 -> last 4 messages kept, older summarized.
        self.assertIn("早期对话摘要：", context.text)
        self.assertIn("第6轮", context.text)
        self.assertNotIn("第1轮：讨论项目进度", context.text)

    def test_compactor_watermark_persistence(self):
        history = build_history(30)
        inner = connect(self.db_path)
        try:
            compactor = HistoryCompactor(inner, FakeChat())
            outcome = compactor.compact("conv-persist", history, threshold=100, keep_turns=2)
            self.assertTrue(outcome["compacted"])
            expected = message_key(
                [m for m in history if m.get("content")][: -4][-1]
            )
            self.assertEqual(outcome["watermark"], expected)
            row = compactor.get("conv-persist")
            self.assertIsNotNone(row)
            self.assertEqual(row["covered_until"], expected)
            self.assertIn("预算 5 万", row["summary"])
        finally:
            inner.close()


if __name__ == "__main__":
    unittest.main()
