"""Selection, routing, frozen snapshot, and memory-tool behavior."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from kb.context_assembler import ContextAssembler
from webchat import repository as repo
from webchat.db import connect, init_db
from webchat.user_memory import UserMemoryService, extract_candidates


class FakeSettings:
    context_max_tokens = 12000
    context_reserve_tokens = 1200
    db_path = ""


def settings_with_db(path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        context_max_tokens=12000,
        context_reserve_tokens=1200,
        db_path=path,
    )


class ContextAssemblerTest(unittest.TestCase):
    def test_registry_and_default_kb_priority(self):
        assembler = ContextAssembler(FakeSettings())
        self.assertEqual(
            list(assembler._sources),
        [
            "kb_evidence", "org_overview", "user_memory", "history_recent", "graph",
            "memory_l1", "history_l2", "web_lookup",
        ],
        )
        context = assembler.assemble(
            "年假制度是什么",
            mode="rag",
            user={"id": "u"},
            result={"hits": [{"doc_title": "手册", "text": "年假 10 天"}], "graph": {}},
        )
        self.assertEqual(context.signals, [])
        self.assertEqual(context.priorities["kb_evidence"], 1)
        self.assertEqual(context.priorities["history_recent"], 3)
        self.assertIn("手册", context.text)
        self.assertIn("budget", context.public())

    def test_history_signal_boosts_two_l2_cases(self):
        cases = [
            ("上次部署说了什么", "旧部署结论：exit code 1"),
            ("之前那天的错误码是什么", "错误码 HTTP 502"),
        ]
        for question, anchor in cases:
            with self.subTest(question=question):
                assembler = ContextAssembler(
                    FakeSettings(),
                    history_search=lambda _db, **_kw: [{
                        "conversation_id": "old",
                        "conversation_title": "old",
                        "snippet": anchor,
                    }],
                    db_connector=lambda _path: object(),
                    summary_loader=lambda _cid: {
                        "summary": "旧会话目录",
                        "key_items": ["exit code 1"],
                    },
                )
                context = assembler.assemble(
                    question,
                    mode="rag",
                    user={"id": "u"},
                    conversation={"id": "current"},
                )
                self.assertIn("history_recall", context.signals)
                self.assertEqual(context.priorities["memory_l1"], 2)
                self.assertEqual(context.priorities["history_l2"], 2)
                self.assertIn("history_l2", context.sources_hit)
                self.assertIn("memory_l1", context.sources_hit)
                self.assertIn(anchor, context.text)

    def test_include_history_false_omits_history_recent(self):
        assembler = ContextAssembler(FakeSettings())
        context = assembler.assemble(
            "继续",
            mode="agent",
            user={"id": "u"},
            history=[{"role": "user", "content": "上一句"}],
            result={"hits": [], "graph": {}},
            include_history=False,
        )
        self.assertNotIn("history_recent", context.sources_hit)
        self.assertNotIn("上一句", context.text)

    def test_followup_boosts_recent_history(self):
        assembler = ContextAssembler(FakeSettings())
        context = assembler.assemble(
            "它什么时候生效？",
            mode="rag",
            history=[
                {"role": "user", "content": "新假期政策是什么"},
                {"role": "assistant", "content": "政策已经发布"},
            ],
        )
        self.assertIn("continuous_conversation", context.signals)
        self.assertEqual(context.priorities["history_recent"], 1)
        self.assertIn("政策已经发布", context.text)

    def test_frozen_snapshot_prefix_is_stable_until_threshold(self):
        state_values = []

        def extractor(text: str) -> list[dict]:
            value = text.rsplit("=", 1)[-1]
            state_values.append(value)
            return [{
                "kind": "preference",
                "content": f"我偏好{value}",
                "object_text": value,
                "predicate": "output_style",
            }]

        assembler = ContextAssembler(FakeSettings(), candidate_extractor=extractor)
        assembler.start_session({"id": "u"})
        first = assembler.snapshot.version
        assembler.observe_question("我偏好简洁")
        self.assertEqual(assembler.snapshot.version, first)
        self.assertEqual(assembler.snapshot.changes, ["output_style=我偏好简洁"])
        assembler.observe_question("我偏好详细")
        self.assertEqual(assembler.snapshot.version, first)
        assembler.observe_question("我偏好表格")
        self.assertNotEqual(assembler.snapshot.version, first)
        self.assertEqual(assembler.snapshot.changes, [])

    def test_session_state_is_immediate_without_persistence(self):
        assembler = ContextAssembler(FakeSettings(), candidate_extractor=extract_candidates)
        assembler.start_session({"id": "u"})
        pending = assembler.observe_question("以后叫我阿林，我偏好简洁回答")
        self.assertEqual(len(pending), 2)
        context = assembler.assemble("好的", mode="rag", history=[])
        self.assertIn("阿林", context.text)
        self.assertIn("output_style=", context.text)
        self.assertEqual(context.session_state.pending_persistence, pending)

    def test_budget_report_has_source_and_drop_audit(self):
        tiny = SimpleNamespace(context_max_tokens=35, context_reserve_tokens=0, db_path="")
        assembler = ContextAssembler(tiny)
        context = assembler.assemble(
            "问题",
            mode="rag",
            result={"hits": [{"doc_title": "a", "text": "证据内容。" * 30}]},
            history=[{"role": "user", "content": "历史内容。" * 30}],
        )
        report = context.report.public()
        self.assertGreater(report["used_tokens"], 0)
        self.assertTrue(report["truncated"])
        self.assertTrue(report["dropped_sections"])
        self.assertTrue(report["section_tokens"])


class AssemblerMemoryToolsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="assembler-tools-"))
        self.db_path = self.tmp / "webchat.sqlite3"
        init_db(self.db_path)
        conn = connect(self.db_path)
        try:
            self.alice = repo.create_user(
                conn, username="alice", display_name="Alice", password_hash="x"
            )
            self.bob = repo.create_user(
                conn, username="bob", display_name="Bob", password_hash="x"
            )
        finally:
            conn.close()
        self.memory = UserMemoryService(self.db_path)
        self.memory.remember(
            self.alice["id"],
            kind="preference",
            content="我偏好简洁回答",
            subject="用户",
            predicate="output_style",
            object_text="简洁回答",
            source_conversation_id="conv-old",
            source_message_id="msg-old",
            source_uri="conversation:conv-old",
            evidence_snippet="我偏好简洁回答",
        )
        self.assembler = ContextAssembler(
            settings_with_db(self.db_path),
            memory_store=self.memory,
            db_connector=connect,
            history_search=lambda db, *, user_id, query, limit, exclude_conversation_id: [
                {"message_id": "m1", "snippet": "上次修复 exit code 1"}
            ],
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_memory_search_includes_relevance_and_trust_fields(self):
        items = self.assembler.memory_search("简洁", user=self.alice)
        self.assertTrue(items)
        item = items[0]
        self.assertIn("importance", item)
        self.assertIn("confidence", item)
        self.assertEqual(item["source_category"], "user_memory")

    def test_memory_read_is_scoped_and_has_provenance(self):
        listed = self.memory.list(self.alice["id"])
        memory_id = listed[0]["id"]
        item = self.assembler.memory_read(memory_id, user=self.alice)
        self.assertIsNotNone(item)
        assert item is not None
        self.assertEqual(item["provenance"]["message_id"], "msg-old")
        self.assertIsNone(self.assembler.memory_read(memory_id, user=self.bob))

    def test_session_search_uses_scoped_history_wrapper(self):
        hits = self.assembler.session_search("exit code", user=self.alice)
        self.assertEqual(hits[0]["message_id"], "m1")


if __name__ == "__main__":
    unittest.main()
