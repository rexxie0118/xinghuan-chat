"""Memory tools share one per-answer retrieval budget."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from kb.context_assembler import ContextAssembler


class Settings:
    context_max_tokens = 12000
    context_reserve_tokens = 1200
    db_path = ""
    memory_tool_max_calls = 2
    memory_tool_max_chars = 120


class MemoryToolBudgetTest(unittest.TestCase):
    def test_search_calls_share_budget_and_reset_per_answer(self):
        assembler = ContextAssembler(
            Settings(),
            memory_store=SimpleNamespace(
                recall=lambda *_args, **_kwargs: [{
                    "id": "m", "content": "记忆", "importance": 0.5, "confidence": 0.5,
                }],
            ),
        )
        user = {"id": "u"}
        self.assertEqual(assembler.tool_budget["calls"], 0)
        self.assertEqual(assembler.memory_search("q", user=user), assembler.memory_search("q", user=user))
        self.assertEqual(assembler.tool_budget["calls"], 2)
        with self.assertRaisesRegex(RuntimeError, "budget exhausted"):
            assembler.memory_search("q", user=user)
        assembler.assemble("普通问题", mode="rag")
        self.assertEqual(assembler.tool_budget["calls"], 0)

    def test_session_results_are_clamped(self):
        assembler = ContextAssembler(
            Settings(),
            db_connector=lambda _path: object(),
            history_search=lambda _db, **_kw: [{"snippet": "x" * 200}],
        )
        hits = assembler.session_search("q", user={"id": "u"})
        self.assertEqual(len(hits[0]["snippet"]), 120)


if __name__ == "__main__":
    unittest.main()
