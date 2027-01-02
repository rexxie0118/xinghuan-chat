"""Tests for the background Memory Curator (slice 1).

Every test drives the five-step pipeline with a fake LLM: Judge (classification),
Route (longterm only), Structure (SPO + dimension), Dedup (semantic judge),
Increment (supersede) plus the guard rails: write-behind backfill, provenance,
budget truncation, idempotency and soft failure.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from webchat import repository as repo
from webchat.db import connect, init_db
from webchat.memory_curator import (
    CURATOR_SOURCE_CATEGORY,
    CuratedItem,
    MemoryCurator,
    _SWEEP_SYSTEM,
    _SYSTEM,
    _judge_system_prompt,
    parse_curator_output,
)
from webchat.memory_semantic import LLMSemanticJudge
from webchat.observability import AuditLog
from webchat.user_memory import UserMemoryService


class FakeLLM:
    """A scripted chat provider; records every prompt it was asked."""

    def __init__(self, payload, *, error: Exception | None = None):
        self.payload = payload
        self.error = error
        self.prompts: list[str] = []
        self.calls = 0

    def complete(self, system, prompt, max_tokens=512):
        self.calls += 1
        self.prompts.append(prompt)
        if self.error is not None:
            raise self.error
        if isinstance(self.payload, (list, tuple)):
            return self.payload.pop(0) if self.payload else ""
        if callable(self.payload):
            return self.payload(system, prompt)
        return self.payload


def _reply(items):
    return json.dumps({"items": items}, ensure_ascii=False)


def _settings(db_path: Path) -> SimpleNamespace:
    return SimpleNamespace(db_path=db_path, memory_curator_budget_tokens=4096)


class CuratorTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="curator-test-"))
        self.db = self.tmp / "webchat.sqlite3"
        init_db(self.db)
        conn = connect(self.db)
        try:
            self.user = repo.create_user(
                conn, username="curator", display_name="Curator", password_hash="x"
            )
            self.conversation = repo.create_conversation(
                conn, user_id=self.user["id"]
            )
        finally:
            conn.close()
        self.store = UserMemoryService(self.db)
        self.audit = AuditLog(self.db)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def curator(self, llm, *, semantic_judge=None, **kwargs) -> MemoryCurator:
        return MemoryCurator(
            _settings(self.db),
            self.store,
            llm,
            semantic_judge=semantic_judge,
            audit=self.audit,
            **kwargs,
        )

    def messages(self, pairs, *, prefix="m"):
        out = []
        conn = connect(self.db)
        try:
            for index, (role, content) in enumerate(pairs):
                out.append(
                    repo.add_message(
                        conn,
                        conversation_id=self.conversation["id"],
                        user_id=self.user["id"],
                        role=role,
                        content=content,
                    )
                )
        finally:
            conn.close()
        return out

    def memory_rows(self):
        conn = connect(self.db)
        try:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM user_memories WHERE user_id=? ORDER BY created_at",
                    (self.user["id"],),
                ).fetchall()
            ]
        finally:
            conn.close()


class ClassificationTest(CuratorTestBase):
    def test_judge_classifies_transient_session_longterm(self):
        llm = FakeLLM(
            _reply(
                [
                    {
                        "segment": "longterm",
                        "kind": "preference",
                        "content": "我偏好简洁回答",
                        "predicate": "output_style",
                        "object": "简洁回答",
                        "importance": 0.9,
                        "confidence": 0.9,
                    },
                    {"segment": "session", "kind": "fact", "content": "这次先看 A 文件"},
                    {"segment": "transient", "kind": "fact", "content": "哈哈好的"},
                ]
            )
        )
        messages = self.messages(
            [("user", "以后回答简洁点"), ("user", "这次先看 A 文件"), ("user", "哈哈好的")]
        )
        report = self.curator(llm).curate_conversation(
            self.conversation["id"], messages, user_id=self.user["id"]
        )
        self.assertEqual(report.status, "ok")
        self.assertEqual(llm.calls, 1)
        segments = [item.segment for item in report.classified]
        self.assertEqual(segments, ["longterm", "session", "transient"])
        # Only longterm is persisted.
        self.assertEqual(len(report.persisted), 1)
        self.assertEqual(report.persisted[0].content, "我偏好简洁回答")
        dropped = [item for item in report.skipped if item.route == "dropped"]
        self.assertEqual({item.segment for item in dropped}, {"session", "transient"})
        rows = self.memory_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "preference")

    def test_bad_json_reply_is_soft(self):
        llm = FakeLLM("not json at all")
        messages = self.messages([("user", "随便聊聊")])
        report = self.curator(llm).curate_conversation(
            self.conversation["id"], messages, user_id=self.user["id"]
        )
        self.assertEqual(report.persisted, [])
        self.assertEqual(self.memory_rows(), [])

    def test_parse_curator_output_accepts_fenced_and_bare_arrays(self):
        fenced = '```json\n{"items": [{"segment": "longterm", "content": "x"}]}\n```'
        self.assertEqual(parse_curator_output(fenced)[0]["content"], "x")
        bare = '[{"segment": "transient", "content": "y"}]'
        self.assertEqual(parse_curator_output(bare)[0]["segment"], "transient")
        self.assertEqual(parse_curator_output("oops"), [])


class RelativeTimeNormalizationTest(CuratorTestBase):
    """C1: relative time in longterm entries must become absolute dates."""

    def test_prompts_carry_the_normalization_rule(self):
        self.assertIn("相对时间", _SYSTEM)
        self.assertIn("绝对日期", _SYSTEM)
        self.assertIn("相对时间", _SWEEP_SYSTEM)
        self.assertIn("same=true", _SWEEP_SYSTEM)

    def test_judge_system_prompt_pins_today_as_anchor(self):
        prompt = _judge_system_prompt()
        self.assertIn(_SYSTEM, prompt)
        self.assertRegex(prompt, r"当前日期：\d{4}-\d{2}-\d{2}。$")

    def test_judge_sends_date_anchor_in_system_role(self):
        systems: list[str] = []

        class RecordingLLM(FakeLLM):
            def complete(self, system, prompt, max_tokens=512):
                systems.append(system)
                return super().complete(system, prompt, max_tokens=max_tokens)

        llm = RecordingLLM(_reply([]))
        messages = self.messages([("user", "昨天升级了节点")])
        self.curator(llm).curate_conversation(
            self.conversation["id"], messages, user_id=self.user["id"]
        )
        self.assertEqual(llm.calls, 1)
        self.assertRegex(systems[0], r"当前日期：\d{4}-\d{2}-\d{2}。$")
        # The user prompt stays the raw transcript (capping asserts line-exact).
        self.assertTrue(llm.prompts[0].startswith("[user#"))


class RoutingTest(CuratorTestBase):
    def test_longterm_routes_through_remember_with_dimension(self):
        llm = FakeLLM(
            _reply(
                [
                    {
                        "segment": "longterm",
                        "kind": "preference",
                        "content": "以后请用表格回答",
                        "predicate": "table",  # not a whitelisted dimension
                        "object": "表格",
                        "importance": 0.8,
                        "confidence": 0.8,
                    }
                ]
            )
        )
        messages = self.messages([("user", "以后请用表格回答")])
        report = self.curator(llm).curate_conversation(
            self.conversation["id"], messages, user_id=self.user["id"]
        )
        self.assertEqual(report.status, "ok")
        persisted = report.persisted[0]
        # Structure step: the whitelist wins over the model's predicate.
        self.assertEqual(persisted.dimension, "format")
        self.assertEqual(persisted.predicate, "format")
        self.assertEqual(persisted.object_text, "表格")
        self.assertEqual(persisted.subject, "用户")
        rows = self.memory_rows()
        self.assertEqual(rows[0]["predicate"], "format")
        self.assertEqual(rows[0]["object_text"], "表格")
        self.assertEqual(rows[0]["source_conversation_id"], self.conversation["id"])
        self.assertEqual(rows[0]["source_message_id"], messages[0]["id"])
        self.assertEqual(rows[0]["status"], "active")

    def test_fact_gets_spo_fallback_predicate(self):
        llm = FakeLLM(
            _reply(
                [
                    {
                        "segment": "longterm",
                        "kind": "fact",
                        "content": "项目代号=北极星",
                        "importance": 0.7,
                        "confidence": 0.7,
                    }
                ]
            )
        )
        messages = self.messages([("user", "项目代号=北极星")])
        report = self.curator(llm).curate_conversation(
            self.conversation["id"], messages, user_id=self.user["id"]
        )
        self.assertEqual(report.persisted[0].predicate, "项目代号")
        rows = self.memory_rows()
        self.assertEqual(rows[0]["predicate"], "项目代号")
        self.assertEqual(rows[0]["kind"], "fact")

    def test_no_user_id_skips_without_writing(self):
        llm = FakeLLM(
            _reply([{"segment": "longterm", "kind": "fact", "content": "项目代号北极星"}])
        )
        messages = self.messages([("user", "项目代号北极星")])
        report = self.curator(llm).curate_conversation(
            self.conversation["id"], messages
        )
        self.assertEqual(report.persisted, [])
        self.assertEqual(report.skipped[0].reason, "no_user")
        self.assertEqual(self.memory_rows(), [])


class ProvenanceTest(CuratorTestBase):
    def test_curator_memories_are_observed_and_inherit_source(self):
        llm = FakeLLM(
            _reply(
                [
                    {
                        "segment": "longterm",
                        "kind": "preference",
                        "content": "我偏好简洁回答",
                        "predicate": "output_style",
                        "object": "简洁",
                        "importance": 0.8,
                        "confidence": 0.8,
                    }
                ]
            )
        )
        messages = self.messages([("user", "我偏爱我偏好简洁回答")])
        self.curator(llm).curate_conversation(
            self.conversation["id"], messages, user_id=self.user["id"]
        )
        rows = self.memory_rows()
        self.assertEqual(rows[0]["source_category"], CURATOR_SOURCE_CATEGORY)
        self.assertEqual(rows[0]["source_category"], "observed")
        # Provenance: a second observation of the same item does not add a row
        # and does not inflate evidence (hits is retrieval frequency only).
        second_llm = FakeLLM(
            _reply(
                [
                    {
                        "segment": "longterm",
                        "kind": "preference",
                        "content": "我偏好简洁回答",
                        "predicate": "output_style",
                        "object": "简洁",
                        "importance": 0.8,
                        "confidence": 0.8,
                    }
                ]
            )
        )
        second_messages = self.messages([("user", "回答简洁点")])
        report = self.curator(second_llm).curate_conversation(
            self.conversation["id"], second_messages, user_id=self.user["id"]
        )
        self.assertEqual(report.duplicates, 1)
        self.assertEqual(len(self.memory_rows()), 1)


class DedupTest(CuratorTestBase):
    def test_semantic_judge_merges_same_dimension_paraphrase(self):
        llm = FakeLLM(
            _reply(
                [
                    {
                        "segment": "longterm",
                        "kind": "preference",
                        "content": "回答尽量简短",
                        "predicate": "output_style",
                        "object": "简短",
                        "importance": 0.8,
                        "confidence": 0.8,
                    },
                    {
                        "segment": "longterm",
                        "kind": "preference",
                        "content": "回答简洁",
                        "predicate": "output_style",
                        "object": "简洁",
                        "importance": 0.7,
                        "confidence": 0.8,
                    },
                ]
            )
        )
        judge = LLMSemanticJudge(FakeLLM('{"same": true, "reason": "同义表达"}'))
        messages = self.messages(
            [("user", "回答尽量简短"), ("user", "回答简洁")]
        )
        report = self.curator(llm, semantic_judge=judge).curate_conversation(
            self.conversation["id"], messages, user_id=self.user["id"]
        )
        self.assertEqual(len(report.persisted), 1)
        self.assertEqual(report.persisted[0].content, "回答尽量简短")
        self.assertTrue(
            any(item.reason == "duplicate_same_dimension" for item in report.skipped)
        )
        self.assertEqual(len(self.memory_rows()), 1)

    def test_cross_dimension_pairs_are_never_merged(self):
        llm = FakeLLM(
            _reply(
                [
                    {
                        "segment": "longterm",
                        "kind": "preference",
                        "content": "回答尽量简短",
                        "predicate": "output_style",
                        "object": "简短",
                        "importance": 0.8,
                        "confidence": 0.8,
                    },
                    {
                        "segment": "longterm",
                        "kind": "preference",
                        "content": "用中文回答",
                        "predicate": "language",
                        "object": "中文",
                        "importance": 0.8,
                        "confidence": 0.8,
                    },
                ]
            )
        )
        # The judge would happily say "same", but cross dimension never merges.
        judge = LLMSemanticJudge(FakeLLM('{"same": true, "reason": "强行同义"}'))
        messages = self.messages([("user", "回答简短"), ("user", "用中文回答")])
        report = self.curator(llm, semantic_judge=judge).curate_conversation(
            self.conversation["id"], messages, user_id=self.user["id"]
        )
        self.assertEqual(len(report.persisted), 2)
        dimensions = {item.dimension for item in report.persisted}
        self.assertEqual(dimensions, {"output_style", "language"})
        self.assertEqual(len(self.memory_rows()), 2)


class IncrementTest(CuratorTestBase):
    def test_same_dimension_new_value_supersedes_instead_of_deleting(self):
        first_llm = FakeLLM(
            _reply(
                [
                    {
                        "segment": "longterm",
                        "kind": "preference",
                        "content": "回答尽量简短",
                        "predicate": "output_style",
                        "object": "简短",
                        "importance": 0.8,
                        "confidence": 0.8,
                    }
                ]
            )
        )
        first_messages = self.messages([("user", "回答尽量简短")])
        self.curator(first_llm).curate_conversation(
            self.conversation["id"], first_messages, user_id=self.user["id"]
        )
        second_llm = FakeLLM(
            _reply(
                [
                    {
                        "segment": "longterm",
                        "kind": "preference",
                        "content": "回答尽量详细",
                        "predicate": "output_style",
                        "object": "详细",
                        "importance": 0.8,
                        "confidence": 0.8,
                    }
                ]
            )
        )
        second_messages = self.messages([("user", "改一下，回答详细")])
        report = self.curator(second_llm).curate_conversation(
            self.conversation["id"], second_messages, user_id=self.user["id"]
        )
        self.assertGreaterEqual(report.superseded, 1)
        rows = self.memory_rows()
        # Supersede, never delete: both rows stay, one carries valid_to.
        self.assertEqual(len(rows), 2)
        superseded = [row for row in rows if row["valid_to"]]
        self.assertEqual(len(superseded), 1)
        self.assertEqual(superseded[0]["content"], "回答尽量简短")
        self.assertTrue(superseded[0]["superseded_by"])


class BackfillTest(CuratorTestBase):
    def test_pending_preferences_are_backfilled_idempotently(self):
        llm = FakeLLM(_reply([]))
        message = self.messages([("user", "以后叫我阿林")])[0]
        pending = [
            {
                "kind": "preference",
                "content": "称呼偏好：阿林",
                "object_text": "阿林",
                "predicate": "address",
                "importance": 0.8,
                "confidence": 0.8,
                "source_message_id": message["id"],
            }
        ]
        curator = self.curator(llm)
        report = curator.curate_conversation(
            self.conversation["id"],
            [message],
            user_id=self.user["id"],
            pending_preferences=pending,
        )
        self.assertEqual(len(report.backfilled), 1)
        self.assertEqual(report.backfilled[0].status, "created")
        rows = self.memory_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["predicate"], "address")
        self.assertEqual(rows[0]["source_category"], "observed")
        # Downgrade: the persisted entry is no longer pending.
        self.assertEqual(
            curator.downgrade_pending(self.conversation["id"], pending), []
        )
        # Idempotent: re-offering the same message writes nothing new.
        second = curator.curate_conversation(
            self.conversation["id"],
            [message],
            user_id=self.user["id"],
            pending_preferences=pending,
        )
        self.assertEqual(second.backfilled, [])
        self.assertEqual(len(self.memory_rows()), 1)

    def test_failed_backfill_stays_pending_for_retry(self):
        class ExplodingStore:
            def __init__(self, inner):
                self.inner = inner
                self.calls = 0

            def remember(self, *args, **kwargs):
                self.calls += 1
                raise RuntimeError("db down")

        store = ExplodingStore(self.store)
        curator = MemoryCurator(
            _settings(self.db), store, FakeLLM(_reply([])), audit=self.audit
        )
        pending = [
            {
                "kind": "preference",
                "content": "称呼偏好：阿林",
                "object_text": "阿林",
                "predicate": "address",
                "source_message_id": "msg-pending-1",
            }
        ]
        report = curator.curate_conversation(
            self.conversation["id"], [], user_id=self.user["id"], pending_preferences=pending
        )
        self.assertEqual(report.backfilled, [])
        self.assertEqual(store.calls, 1)
        # Failure keeps the entry in session state for the next trigger.
        self.assertEqual(
            curator.downgrade_pending(self.conversation["id"], pending), pending
        )
        self.assertEqual(self.memory_rows(), [])


class BudgetTest(CuratorTestBase):
    def test_budget_truncates_to_highest_importance_candidates(self):
        llm = FakeLLM(
            _reply(
                [
                    {
                        "segment": "longterm",
                        "kind": "fact",
                        "content": "低价值事实：甲=1",
                        "predicate": "甲",
                        "importance": 0.3,
                        "confidence": 0.7,
                    },
                    {
                        "segment": "longterm",
                        "kind": "preference",
                        "content": "我偏好简洁回答",
                        "predicate": "output_style",
                        "importance": 0.95,
                        "confidence": 0.9,
                    },
                    {
                        "segment": "longterm",
                        "kind": "fact",
                        "content": "中价值事实：乙=2",
                        "predicate": "乙",
                        "importance": 0.6,
                        "confidence": 0.7,
                    },
                ]
            )
        )
        messages = self.messages([("user", "杂谈")] * 3)
        # A tight budget: room for the judge plus one candidate only.
        curator = self.curator(llm, max_tokens=512, budget_tokens=1536)
        report = curator.curate_conversation(
            self.conversation["id"], messages, user_id=self.user["id"]
        )
        self.assertEqual(len(report.persisted), 1)
        self.assertEqual(report.persisted[0].content, "我偏好简洁回答")
        dropped = [item for item in report.skipped if item.reason == "budget_exhausted"]
        self.assertEqual(len(dropped), 2)
        self.assertEqual(
            {item.content for item in dropped},
            {"低价值事实：甲=1", "中价值事实：乙=2"},
        )
        self.assertGreater(report.budget_used, 0)
        self.assertEqual(report.budget_max, 1536)
        self.assertEqual(len(self.memory_rows()), 1)


class IdempotencyTest(CuratorTestBase):
    def test_same_conversation_unchanged_is_not_recurated(self):
        llm = FakeLLM(
            _reply(
                [
                    {
                        "segment": "longterm",
                        "kind": "fact",
                        "content": "项目代号=北极星",
                        "predicate": "项目代号",
                        "importance": 0.7,
                        "confidence": 0.7,
                    }
                ]
            )
        )
        messages = self.messages([("user", "项目代号=北极星")])
        curator = self.curator(llm)
        first = curator.curate_conversation(
            self.conversation["id"], messages, user_id=self.user["id"]
        )
        self.assertEqual(first.status, "ok")
        self.assertEqual(llm.calls, 1)
        second = curator.curate_conversation(
            self.conversation["id"], messages, user_id=self.user["id"]
        )
        self.assertEqual(second.status, "unchanged")
        self.assertEqual(llm.calls, 1, "the ledger must prevent a second LLM call")
        self.assertEqual(len(self.memory_rows()), 1)
        # A new message re-triggers curation for the new turn only.
        extra = self.messages([("user", "顺便记住：部署脚本 deploy.sh")])
        third = curator.curate_conversation(
            self.conversation["id"], messages + extra, user_id=self.user["id"]
        )
        self.assertEqual(third.status, "ok")
        self.assertEqual(llm.calls, 2)
        self.assertIn(extra[0]["id"], llm.prompts[-1])

    def test_empty_judge_does_not_settle_turns(self):
        messages = self.messages([("user", "项目代号=北极星，记住")])
        first = self.curator(FakeLLM(_reply([]))).curate_conversation(
            self.conversation["id"], messages, user_id=self.user["id"]
        )
        self.assertEqual(first.status, "noop")
        self.assertEqual(first.persisted, [])
        self.assertEqual(self.memory_rows(), [])
        # The turns were NOT settled: a later run with a working Judge curates them.
        working = FakeLLM(
            _reply(
                [
                    {
                        "segment": "longterm",
                        "kind": "fact",
                        "content": "项目代号=北极星",
                        "predicate": "项目代号",
                        "importance": 0.7,
                        "confidence": 0.7,
                    }
                ]
            )
        )
        second = self.curator(working).curate_conversation(
            self.conversation["id"], messages, user_id=self.user["id"]
        )
        self.assertEqual(second.status, "ok")
        self.assertEqual(len(second.persisted), 1)
        self.assertEqual(len(self.memory_rows()), 1)


class CappingTest(CuratorTestBase):
    def test_long_conversation_first_curation_is_capped(self):
        messages = self.messages([("user", f"消息编号 {i:02d}") for i in range(30)])
        llm = FakeLLM(_reply([]))
        report = self.curator(llm).curate_conversation(
            self.conversation["id"], messages, user_id=self.user["id"]
        )
        self.assertEqual(report.deferred, 6)  # 30 fresh turns - 24 cap
        transcript = llm.prompts[0]
        lines = transcript.splitlines()
        self.assertEqual(len(lines), 24, "the Judge must see only the capped window")
        self.assertIn("消息编号 06", lines[0])
        self.assertIn("消息编号 29", lines[-1])
        self.assertNotIn("消息编号 05", transcript)


class SoftFailureTest(CuratorTestBase):
    def test_llm_exception_never_raises(self):
        llm = FakeLLM("{}", error=RuntimeError("provider down"))
        messages = self.messages([("user", "我偏好简洁回答")])
        report = self.curator(llm).curate_conversation(
            self.conversation["id"], messages, user_id=self.user["id"]
        )
        self.assertEqual(report.persisted, [])
        self.assertEqual(self.memory_rows(), [])

    def test_memory_store_exception_never_raises(self):
        class ExplodingStore:
            def remember(self, *args, **kwargs):
                raise RuntimeError("store exploded")

        curator = MemoryCurator(
            _settings(self.db),
            ExplodingStore(),
            FakeLLM(
                _reply(
                    [
                        {
                            "segment": "longterm",
                            "kind": "fact",
                            "content": "项目代号=北极星",
                        }
                    ]
                )
            ),
            audit=self.audit,
        )
        messages = self.messages([("user", "项目代号=北极星")])
        report = curator.curate_conversation(
            self.conversation["id"], messages, user_id=self.user["id"]
        )
        self.assertEqual(report.persisted, [])
        self.assertTrue(any("remember_failed" in item.reason for item in report.skipped))

    def test_unexpected_error_in_judge_is_contained(self):
        class BrokenCurator(MemoryCurator):
            def _curate_into(self, *args, **kwargs):
                raise ValueError("boom")

        curator = BrokenCurator(_settings(self.db), self.store, FakeLLM(_reply([])))
        report = curator.curate_conversation("conv-x", [], user_id=self.user["id"])
        self.assertEqual(report.status, "error")
        self.assertIn("boom", report.error)


class L1AnchorTest(CuratorTestBase):
    def _seed_summary(self, key_items):
        conn = connect(self.db)
        try:
            with conn:
                conn.execute(
                    "INSERT INTO conversation_summaries"
                    " (conversation_id, summary, key_items, model, created_at, stale)"
                    " VALUES (?,?,?,?,?,0)",
                    (
                        self.conversation["id"],
                        "已有摘要",
                        json.dumps(key_items, ensure_ascii=False),
                        "fake",
                        "2026-01-01T00:00:00+00:00",
                    ),
                )
        finally:
            conn.close()

    def _summary(self):
        conn = connect(self.db)
        try:
            row = conn.execute(
                "SELECT * FROM conversation_summaries WHERE conversation_id=?",
                (self.conversation["id"],),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def test_persisted_longterm_appends_l1_anchors_without_touching_text(self):
        self._seed_summary(["pytest -q", "webchat/db.py"])
        llm = FakeLLM(
            _reply(
                [
                    {
                        "segment": "longterm",
                        "kind": "preference",
                        "content": "我偏好简洁回答",
                        "predicate": "output_style",
                        "object": "简洁",
                        "importance": 0.9,
                        "confidence": 0.9,
                    },
                    {"segment": "transient", "kind": "fact", "content": "哈哈好的"},
                ]
            )
        )
        messages = self.messages([("user", "我偏好简洁回答"), ("user", "哈哈好的")])
        self.curator(llm).curate_conversation(
            self.conversation["id"], messages, user_id=self.user["id"]
        )
        summary = self._summary()
        self.assertEqual(summary["summary"], "已有摘要")
        key_items = json.loads(summary["key_items"])
        self.assertIn("pytest -q", key_items)
        self.assertIn("我偏好简洁回答", key_items)
        self.assertNotIn("哈哈好的", key_items)

    def test_no_summary_means_no_l1_write(self):
        llm = FakeLLM(
            _reply(
                [
                    {
                        "segment": "longterm",
                        "kind": "fact",
                        "content": "项目代号=北极星",
                        "importance": 0.7,
                        "confidence": 0.7,
                    }
                ]
            )
        )
        messages = self.messages([("user", "项目代号=北极星")])
        report = self.curator(llm).curate_conversation(
            self.conversation["id"], messages, user_id=self.user["id"]
        )
        self.assertEqual(len(report.persisted), 1)
        self.assertIsNone(self._summary())


class RawLogIsolationTest(CuratorTestBase):
    def test_curation_never_touches_l2_messages(self):
        pairs = [
            ("user", "以后叫我阿林，回答简洁点"),
            ("assistant", "好的，阿林。"),
            ("user", "项目代号=北极星，记一下"),
        ]
        messages = self.messages(pairs)

        def snapshot():
            conn = connect(self.db)
            try:
                return [
                    dict(row)
                    for row in conn.execute(
                        "SELECT * FROM messages ORDER BY created_at, id"
                    ).fetchall()
                ]
            finally:
                conn.close()

        before = snapshot()
        llm = FakeLLM(
            _reply(
                [
                    {
                        "segment": "longterm",
                        "kind": "preference",
                        "content": "称呼偏好：阿林",
                        "predicate": "address",
                        "object": "阿林",
                        "importance": 0.8,
                        "confidence": 0.8,
                    },
                    {
                        "segment": "longterm",
                        "kind": "fact",
                        "content": "项目代号=北极星",
                        "predicate": "项目代号",
                        "importance": 0.7,
                        "confidence": 0.7,
                    },
                ]
            )
        )
        report = self.curator(llm).curate_conversation(
            self.conversation["id"], messages, user_id=self.user["id"]
        )
        self.assertEqual(report.status, "ok")
        self.assertEqual(len(report.persisted), 2)
        after = snapshot()
        self.assertEqual(before, after, "L2 raw log must stay byte-identical")
        self.assertEqual(len(after), len(pairs))


class MemoryHealthReportTest(CuratorTestBase):
    """C2: read-only doctor view with four actionable lists, zero writes."""

    def insert_memory(self, mid: str, **overrides) -> None:
        row = {
            "id": mid,
            "user_id": self.user["id"],
            "kind": "fact",
            "content": "2026-12-01 升级了节点",
            "subject": "用户",
            "predicate": "工具",
            "object_text": "",
            "importance": 0.6,
            "confidence": 0.8,
            "created_at": "2026-12-01T00:00:00+00:00",
            "updated_at": "2026-12-01T00:00:00+00:00",
            "last_used_at": "2026-12-01T00:00:00+00:00",
            "status": "active",
            "source_ts": "2026-12-01T00:00:00+00:00",
        }
        row.update(overrides)
        cols = ",".join(row)
        marks = ",".join("?" for _ in row)
        conn = connect(self.db)
        try:
            with conn:
                conn.execute(
                    f"INSERT INTO user_memories({cols}) VALUES({marks})",
                    tuple(row.values()),
                )
        finally:
            conn.close()

    def snapshot(self) -> tuple[list[dict], list[dict]]:
        conn = connect(self.db)
        try:
            return (
                [dict(r) for r in conn.execute("SELECT * FROM user_memories ORDER BY id")],
                [dict(r) for r in conn.execute("SELECT * FROM audit_events ORDER BY id")],
            )
        finally:
            conn.close()

    def test_four_lists_digest_only_and_zero_writes(self):
        self.insert_memory("d1", content="预算 100 万", status="disputed", predicate="预算")
        self.insert_memory("d2", content="预算 60 万", status="disputed", predicate="预算")
        self.insert_memory("low", content="低置信内容", confidence=0.3)
        self.insert_memory("rel", content="最近在用 X 工具")
        self.insert_memory("c1")
        self.insert_memory("c2", superseded_by="c3", valid_to="2026-12-02T00:00:00+00:00")
        self.insert_memory("c3", superseded_by="c4", valid_to="2026-12-03T00:00:00+00:00")
        self.insert_memory("c4", superseded_by="c5", valid_to="2026-12-04T00:00:00+00:00")
        self.insert_memory("c5")

        before = self.snapshot()
        report = self.curator(FakeLLM("{}")).memory_health_report(self.user["id"])
        after = self.snapshot()
        self.assertEqual(before, after, "health report must never write")

        self.assertEqual(len(report["disputed_groups"]), 1)
        self.assertEqual(report["disputed_groups"][0]["size"], 2)
        self.assertEqual(
            [i["id"] for i in report["disputed_groups"][0]["items"]], ["d1", "d2"]
        )
        self.assertEqual([i["id"] for i in report["low_confidence"]], ["low"])
        self.assertEqual([i["id"] for i in report["relative_time"]], ["rel"])
        self.assertEqual(report["relative_time"][0]["expressions"], ["最近"])
        self.assertEqual(len(report["supersede_chains"]), 1)
        self.assertEqual(report["supersede_chains"][0]["length"], 3)
        self.assertEqual(
            [i["id"] for i in report["supersede_chains"][0]["items"]],
            ["c2", "c3", "c4", "c5"],
        )
        for secret in ("预算 100 万", "预算 60 万", "低置信内容", "最近在用 X 工具"):
            self.assertNotIn(secret, json.dumps(report, ensure_ascii=False))

    def test_two_link_chain_and_empty_user(self):
        self.insert_memory("a", superseded_by="b", valid_to="2026-12-02T00:00:00+00:00")
        self.insert_memory("b", superseded_by="c", valid_to="2026-12-03T00:00:00+00:00")
        self.insert_memory("c")
        report = self.curator(FakeLLM("{}")).memory_health_report(self.user["id"])
        self.assertEqual(report["supersede_chains"], [])
        self.assertEqual(report["disputed_groups"], [])
        self.assertEqual(report["low_confidence"], [])
        self.assertEqual(report["relative_time"], [])
        self.assertEqual(self.curator(FakeLLM("{}")).memory_health_report(""), {})


if __name__ == "__main__":
    unittest.main()
