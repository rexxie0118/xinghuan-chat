"""L1 memory directory: conversation summaries keep retrieval anchors verbatim."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from webchat.conversation_summaries import (
    SummaryGenerator,
    maybe_generate_summary,
    parse_summary_output,
)
from webchat.db import connect, init_db


class FakeChat:
    """Minimal chat provider: records prompts, returns canned replies."""

    model = "fake-cheap-model"

    def __init__(self, reply=None, raises=None):
        self.reply = reply
        self.raises = raises
        self.calls = 0
        self.systems: list[str] = []
        self.prompts: list[str] = []
        self.max_tokens: list[int] = []

    def complete(self, system, prompt, *, max_tokens=1200, **_kw):
        self.calls += 1
        self.systems.append(system)
        self.prompts.append(prompt)
        self.max_tokens.append(max_tokens)
        if self.raises is not None:
            raise self.raises
        return self.reply


MESSAGES = [
    {
        "role": "user",
        "content": "跑 pytest webchat/tests/test_pg_migrate.py 报 E501，帮我修一下 webchat/db.py",
    },
    {
        "role": "assistant",
        "content": "已修复：修改 webchat/db.py 的 SCHEMA 声明，产出 report.json，pytest 全绿。",
    },
]

ANCHORS = [
    "pytest webchat/tests/test_pg_migrate.py",
    "webchat/db.py",
    "E501",
    "report.json",
]

SUMMARY_JSON = json.dumps(
    {
        "summary": (
            "定位并修复了 webchat/db.py 的迁移声明问题（E501）。"
            "验证命令 pytest webchat/tests/test_pg_migrate.py 通过，产出 report.json。"
        ),
        "key_items": ANCHORS,
    },
    ensure_ascii=False,
)

# The model dropped every anchor from the prose; the writer must keep them.
SUMMARY_JSON_LAZY = json.dumps(
    {
        "summary": "修复了 webchat/db.py 的格式问题并跑通了测试。",
        "key_items": ANCHORS,
    },
    ensure_ascii=False,
)


def _row(conn, conversation_id):
    return conn.execute(
        "SELECT * FROM conversation_summaries WHERE conversation_id = ?",
        (conversation_id,),
    ).fetchone()


class ConversationSummaryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test.sqlite3"
        init_db(self.db_path)
        self.conn = connect(self.db_path)

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    # ------------------------------------------------------------ schema

    def test_schema_has_expected_columns(self):
        cols = {
            row["name"]: row
            for row in self.conn.execute("PRAGMA table_info(conversation_summaries)")
        }
        self.assertEqual(
            set(cols) & {
                "conversation_id",
                "summary",
                "key_items",
                "model",
                "created_at",
                "stale",
            },
            {"conversation_id", "summary", "key_items", "model", "created_at", "stale"},
        )
        self.assertEqual(cols["stale"]["dflt_value"], "0")
        init_db(self.db_path)  # idempotent re-migration

    # ------------------------------------------------------------ anchors

    def test_anchors_preserved_in_summary_and_key_items(self):
        chat = FakeChat(SUMMARY_JSON)
        gen = SummaryGenerator(self.conn, chat)
        row = gen.generate("conv_1", MESSAGES)
        self.assertIsNotNone(row)
        stored = _row(self.conn, "conv_1")
        self.assertIsNotNone(stored)
        text = stored["summary"]
        for anchor in ANCHORS:
            self.assertIn(anchor, text, f"anchor lost from summary: {anchor}")
        items = json.loads(stored["key_items"])
        for anchor in ANCHORS:
            self.assertIn(anchor, items, f"anchor lost from key_items: {anchor}")
        self.assertEqual(stored["model"], "fake-cheap-model")
        self.assertEqual(stored["stale"], 0)

    def test_missing_anchor_in_prose_is_restored_verbatim(self):
        chat = FakeChat(SUMMARY_JSON_LAZY)
        row = SummaryGenerator(self.conn, chat).generate("conv_anchor", MESSAGES)
        self.assertIsNotNone(row)
        for anchor in ANCHORS:
            self.assertIn(anchor, row["summary"])
        # anchors that never appear in the transcript are not injected
        chat2 = FakeChat(
            json.dumps({"summary": "改了点东西。", "key_items": ["ghost/nowhere.py"]})
        )
        row2 = SummaryGenerator(self.conn, chat2).generate("conv_ghost", MESSAGES)
        self.assertNotIn("ghost/nowhere.py", row2["summary"])

    def test_system_prompt_hard_constraints(self):
        chat = FakeChat(SUMMARY_JSON)
        SummaryGenerator(self.conn, chat).generate("conv_prompt", MESSAGES)
        system = chat.systems[0]
        self.assertIn("3 句", system)
        for token in ("命令", "文件路径", "错误码", "工件名", "逐字", "key_items"):
            self.assertIn(token, system)
        self.assertIn("webchat/db.py", chat.prompts[0])
        self.assertLessEqual(chat.max_tokens[0], 600)

    # ------------------------------------------------------------ idempotency

    def test_idempotent_skip_when_fresh(self):
        chat = FakeChat(SUMMARY_JSON)
        gen = SummaryGenerator(self.conn, chat)
        first = gen.maybe_generate("conv_2", MESSAGES)
        self.assertIsNotNone(first)
        self.assertEqual(chat.calls, 1)
        second = gen.maybe_generate("conv_2", MESSAGES)
        self.assertIsNone(second)
        self.assertEqual(chat.calls, 1)

    def test_stale_flag_and_refresh(self):
        chat = FakeChat(SUMMARY_JSON)
        gen = SummaryGenerator(self.conn, chat)
        gen.maybe_generate("conv_3", MESSAGES)
        created_at = _row(self.conn, "conv_3")["created_at"]

        self.assertTrue(gen.mark_stale("conv_3"))
        self.assertEqual(_row(self.conn, "conv_3")["stale"], 1)
        self.assertFalse(gen.is_fresh("conv_3"))

        refreshed = gen.maybe_generate("conv_3", MESSAGES + [
            {"role": "user", "content": "再补一条：docker build -t x . 超时"}
        ])
        self.assertIsNotNone(refreshed)
        self.assertEqual(chat.calls, 2)
        stored = _row(self.conn, "conv_3")
        self.assertEqual(stored["stale"], 0)
        self.assertNotEqual(stored["created_at"], created_at)
        # mark_stale on unknown conversation is a no-op
        self.assertFalse(gen.mark_stale("conv_unknown"))

    # ------------------------------------------------------------ failure soft

    def test_llm_failure_is_soft(self):
        chat = FakeChat(raises=RuntimeError("upstream 502"))
        gen = SummaryGenerator(self.conn, chat)
        with self.assertLogs("webchat.conversation_summaries", level="WARNING"):
            row = gen.generate("conv_4", MESSAGES)
        self.assertIsNone(row)
        self.assertIsNone(_row(self.conn, "conv_4"))
        self.assertEqual(chat.calls, 1)
        # a later success still works
        gen2 = SummaryGenerator(self.conn, FakeChat(SUMMARY_JSON))
        self.assertIsNotNone(gen2.generate("conv_4", MESSAGES))

    def test_hook_helper_never_raises(self):
        class BrokenChat:
            model = "broken"

            def complete(self, *_a, **_kw):
                raise ValueError("bad")

        self.assertIsNone(
            maybe_generate_summary(self.conn, BrokenChat(), "conv_5", MESSAGES)
        )
        self.assertIsNone(maybe_generate_summary(self.conn, None, "conv_5", MESSAGES))

    # ------------------------------------------------------------ parsing

    def test_json_parsing_variants(self):
        fenced = "```json\n" + SUMMARY_JSON + "\n```"
        summary, items = parse_summary_output(fenced)
        self.assertIn("E501" if "E501" in summary else "webchat/db.py", summary)
        self.assertEqual(items, ANCHORS)

        # prose around JSON
        summary, items = parse_summary_output("结果如下：" + SUMMARY_JSON + " 以上。")
        self.assertTrue(summary.startswith("定位并修复"))
        self.assertEqual(items, ANCHORS)

        # duplicate anchors are collapsed
        _, items = parse_summary_output(
            json.dumps({"summary": "s", "key_items": ["a", "a", " b "], "x": 1})
        )
        self.assertEqual(items, ["a", "b"])

        # plain text fallback: still a usable summary
        summary, items = parse_summary_output("改了 webchat/db.py，pytest 绿了。")
        self.assertEqual(summary, "改了 webchat/db.py，pytest 绿了。")
        self.assertEqual(items, [])

        self.assertEqual(parse_summary_output(""), ("", []))
        self.assertEqual(parse_summary_output(None), ("", []))

    # ------------------------------------------------------------ empty

    def test_empty_messages_are_skipped(self):
        chat = FakeChat(SUMMARY_JSON)
        gen = SummaryGenerator(self.conn, chat)
        self.assertIsNone(gen.generate("conv_6", []))
        self.assertIsNone(gen.generate("conv_6", None))
        self.assertIsNone(gen.generate("conv_6", [{"role": "user", "content": "   "}]))
        self.assertIsNone(gen.generate("", MESSAGES))
        self.assertEqual(chat.calls, 0)
        self.assertIsNone(_row(self.conn, "conv_6"))


if __name__ == "__main__":
    unittest.main()
