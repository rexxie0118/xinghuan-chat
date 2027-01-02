"""Tests for per-user long-term memory."""
from __future__ import annotations

import re
import shutil
import tempfile
import threading
import unittest
from pathlib import Path

from webchat import repository as repo
from webchat.db import connect, init_db
from webchat.user_profile import UserProfiler
from webchat.user_memory import (
    STATUS_TRANSITIONS,
    VALID_STATUSES,
    MemoryConflict,
    UserMemoryService,
    extract_candidates,
    validate_transition,
)


class UserMemoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="umem-test-"))
        self.db = self.tmp / "webchat.sqlite3"
        init_db(self.db)
        conn = connect(self.db)
        try:
            self.user = repo.create_user(
                conn, username="memory", display_name="Memory", password_hash="x"
            )
        finally:
            conn.close()
        self.service = UserMemoryService(self.db)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_extract_and_recall(self):
        text = "我叫林晓，我更喜欢简洁回答。请记住：项目代号北极星。"
        candidates = extract_candidates(text)
        self.assertTrue(any(c["predicate"] == "名字" for c in candidates))
        self.assertTrue(any(c["kind"] == "preference" for c in candidates))
        results = self.service.extract_and_remember(self.user["id"], text)
        self.assertEqual(len(results), 3)
        self.assertEqual(len(self.service.list(self.user["id"])), 3)
        recalled = self.service.recall(self.user["id"], "我叫什么？")
        self.assertTrue(recalled)
        self.assertTrue(any("林晓" in item["content"] for item in recalled))

    def test_low_quality_auto_write_is_skipped(self):
        result = self.service.remember(
            self.user["id"], kind="fact", content="临时", confidence=0.2, auto=True
        )
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(self.service.list(self.user["id"]), [])

    def test_near_duplicate_merges(self):
        first = self.service.remember(
            self.user["id"], kind="preference", content="我偏好简洁回答"
        )
        second = self.service.remember(
            self.user["id"], kind="preference", content="我偏好简洁回答。"
        )
        self.assertEqual(second["status"], "duplicate")
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(len(self.service.list(self.user["id"])), 1)

    def test_consolidate_archives_duplicate_rows(self):
        now = "2026-11-24T00:00:00+00:00"
        conn = connect(self.db)
        try:
            with conn:
                for i in (1, 2):
                    conn.execute(
                        "INSERT INTO user_memories(id, user_id, kind, content, subject,"
                        " predicate, object_text, importance, confidence, hits,"
                        " source_conversation_id, source_message_id, created_at,"
                        " updated_at, last_used_at, valid_from, valid_to, superseded_by)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            f"legacy{i}", self.user["id"], "fact", "回答尽量简洁",
                            "", "", "回答尽量简洁", 0.5, 0.7, 0,
                            "", "", now, now, now, now, None, "",
                        ),
                    )
        finally:
            conn.close()
        result = self.service.consolidate(self.user["id"])
        self.assertEqual(result["merged"], 1)
        self.assertEqual(result["stats"]["active"], 1)
        self.assertEqual(result["stats"]["superseded"], 1)

    def test_recall_respects_char_budget(self):
        for index in range(6):
            self.service.remember(
                self.user["id"],
                kind="preference",
                content=f"偏好{index}：" + "很长的记忆内容" * 10,
            )
        recalled = self.service.recall(self.user["id"], "偏好", k=6, max_chars=80)
        self.assertLessEqual(sum(len(item["content"]) for item in recalled), 80)
        self.assertLessEqual(len(recalled), 1)

    def test_department_and_org_scope_visibility(self):
        conn = connect(self.db)
        try:
            other = repo.create_user(
                conn, username="other", display_name="Other", password_hash="x",
                department="研发部",
            )
            admin = repo.create_user(
                conn, username="admin", display_name="Admin", password_hash="x",
                role="admin",
            )
        finally:
            conn.close()
        product = self.service.remember(
            self.user["id"], kind="fact", content="产品部共享经验",
            scope="department", scope_id="产品部",
        )
        org = self.service.remember(
            self.user["id"], kind="fact", content="全公司共享规范",
            scope="org", scope_id="org",
        )
        admin_user = repo.user_public(admin)
        self.service.approve(product["id"], approver=admin["id"], user=admin_user)
        self.service.approve(org["id"], approver=admin["id"], user=admin_user)
        other_recall = self.service.recall(
            other["id"], "共享", user=repo.user_public(other)
        )
        self.assertFalse(any(item["id"] == product["id"] for item in other_recall))
        self.assertTrue(any(item["id"] == org["id"] for item in other_recall))
        product_recall = self.service.recall(
            self.user["id"], "共享", user=repo.user_public(self.user)
        )
        self.assertTrue(any(item["id"] == product["id"] for item in product_recall))
        admin_recall = self.service.recall(
            admin["id"], "共享", user=repo.user_public(admin)
        )
        self.assertTrue(any(item["id"] == product["id"] for item in admin_recall))

    def test_provenance_is_stored(self):
        result = self.service.remember(
            self.user["id"], kind="fact", content="来源可追溯",
            source_uri="conversation:conv-1",
            evidence_snippet="用户原话：来源可追溯",
        )
        row = next(
            item for item in self.service.list(self.user["id"])
            if item["id"] == result["id"]
        )
        self.assertEqual(row["source_uri"], "conversation:conv-1")
        self.assertEqual(row["evidence_snippet"], "用户原话：来源可追溯")
        self.assertEqual(row["created_by"], self.user["id"])

    def test_shared_memory_requires_approval(self):
        conn = connect(self.db)
        try:
            manager = repo.create_user(
                conn, username="manager", display_name="Manager", password_hash="x",
                department="产品部", role="manager",
            )
        finally:
            conn.close()
        pending = self.service.remember(
            self.user["id"], kind="fact", content="产品部待审批经验",
            scope="department", scope_id="产品部",
        )
        self.assertEqual(pending["status"], "created")
        self.assertEqual(pending["snapshot"]["status"], "pending")
        self.assertEqual(self.service.recall(
            self.user["id"], "待审批", user=repo.user_public(self.user)
        ), [])
        approved = self.service.approve(
            pending["id"], approver=manager["id"], user=repo.user_public(manager)
        )
        self.assertEqual(approved["status"], "active")
        self.assertEqual(approved["approved_by"], manager["id"])
        self.assertTrue(self.service.recall(
            self.user["id"], "待审批", user=repo.user_public(self.user)
        ))

    def test_reject_shared_memory(self):
        conn = connect(self.db)
        try:
            manager = repo.create_user(
                conn, username="manager2", display_name="Manager", password_hash="x",
                department="产品部", role="manager",
            )
        finally:
            conn.close()
        pending = self.service.remember(
            self.user["id"], kind="fact", content="要拒绝的共享经验",
            scope="department", scope_id="产品部",
        )
        rejected = self.service.reject(
            pending["id"], approver=manager["id"], user=repo.user_public(manager)
        )
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(self.service.pending(user=repo.user_public(manager)), [])

    def test_undo_deleted_memory(self):
        created = self.service.remember(
            self.user["id"], kind="fact", content="可撤销删除的记忆"
        )
        snapshot = created["snapshot"]
        self.assertTrue(self.service.forget(self.user["id"], created["id"]))
        self.assertEqual(self.service.list(self.user["id"]), [])
        restored = self.service.undo_event({"op": "delete", "snapshot": snapshot})
        self.assertEqual(restored["action"], "restore")
        self.assertTrue(any(item["id"] == created["id"] for item in self.service.list(self.user["id"])))

    def test_consolidate_all_runs_for_users(self):
        self.service.remember(self.user["id"], kind="fact", content="后台整理测试")
        result = self.service.consolidate_all(expire_days=0)
        self.assertGreaterEqual(result["users"], 1)
        self.assertIn("merged", result)

    def test_same_message_key_retry_is_idempotent(self):
        first = self.service.remember(
            self.user["id"], kind="fact", content="我的名字是张三",
            subject="用户", predicate="名字", object_text="张三",
            source_message_id="msg-retry", source_ts="2026-01-01T00:00:00+00:00",
        )
        second = self.service.remember(
            self.user["id"], kind="fact", content="我的名字是张三",
            subject="用户", predicate="名字", object_text="张三",
            source_message_id="msg-retry", source_ts="2026-01-01T00:00:00+00:00",
        )
        self.assertEqual(second["status"], "duplicate")
        self.assertEqual(second["id"], first["id"])
        conn = connect(self.db)
        try:
            rows = conn.execute(
                "SELECT * FROM user_memories WHERE source_message_id=?", ("msg-retry",)
            ).fetchall()
            index = conn.execute("PRAGMA index_list(user_memories)").fetchall()
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(user_memories)")}
        finally:
            conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source_ts"], "2026-01-01T00:00:00+00:00")
        self.assertIn("uq_user_memories_active_idempotency", {row["name"] for row in index})
        self.assertLessEqual({"source_ts", "source_category", "use_authorized"}, columns)

    def test_concurrent_sqlite_writers_hit_unique_backstop(self):
        barrier = threading.Barrier(2)
        results = []

        def write():
            barrier.wait()
            results.append(UserMemoryService(self.db).remember(
                self.user["id"], kind="fact", content="并发幂等",
                subject="用户", predicate="并发", object_text="并发幂等",
                source_message_id="msg-race", source_ts="2026-01-01T00:00:00+00:00",
            ))

        threads = [threading.Thread(target=write) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual({item["status"] for item in results}, {"created", "duplicate"})
        self.assertEqual(len({item["id"] for item in results}), 1)
        conn = connect(self.db)
        try:
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM user_memories WHERE source_message_id='msg-race'"
            ).fetchone()["c"]
        finally:
            conn.close()
        self.assertEqual(count, 1)

    def test_late_older_write_is_retained_but_inactive_and_audited(self):
        newer = self.service.remember(
            self.user["id"], kind="fact", content="我的名字是李四",
            subject="用户", predicate="名字", object_text="李四",
            source_message_id="msg-new", source_ts="2026-02-01T00:00:00+00:00",
        )
        late = self.service.remember(
            self.user["id"], kind="fact", content="我的名字是张三",
            subject="用户", predicate="名字", object_text="张三",
            source_message_id="msg-old", source_ts="2026-01-01T00:00:00+00:00",
        )
        self.assertEqual(late["status"], "stale_write")
        self.assertIsNotNone(late["snapshot"]["valid_to"])
        conn = connect(self.db)
        try:
            audit = conn.execute(
                "SELECT * FROM audit_events WHERE action='stale_write'"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(len(audit), 1)
        self.assertIn("张三", late["snapshot"]["content"])
        recalled = self.service.recall(self.user["id"], "我叫什么")
        self.assertEqual([item["id"] for item in recalled], [newer["id"]])

    def test_late_inferred_candidate_is_pending_and_inactive(self):
        active = self.service.remember(
            self.user["id"], kind="fact", content="负责人是王五",
            subject="项目", predicate="负责人", object_text="王五",
            source_message_id="msg-inferred-new", source_ts="2026-02-01T00:00:00+00:00",
        )
        late = self.service.remember(
            self.user["id"], kind="fact", content="负责人是赵六",
            subject="项目", predicate="负责人", object_text="赵六",
            source_message_id="msg-inferred-old", source_ts="2026-01-01T00:00:00+00:00",
            source_category="inferred", confidence=0.9,
        )
        self.assertEqual(late["status"], "stale_write")
        self.assertEqual(late["snapshot"]["status"], "pending")
        self.assertIsNotNone(late["snapshot"]["valid_to"])
        self.assertFalse(any(
            item["id"] == late["id"]
            for item in self.service.recall(self.user["id"], "负责人")
        ))
        self.assertEqual(active["snapshot"]["status"], "active")

    def test_inferred_requires_second_evidence_and_then_recalls(self):
        candidate = self.service.remember(
            self.user["id"], kind="fact", content="用户偏好深夜工作",
            subject="用户", predicate="work_pattern", object_text="深夜工作",
            source_message_id="msg-infer-1", source_ts="2026-01-01T00:00:00+00:00",
            source_category="inferred", confidence=0.9,
        )
        self.assertEqual(candidate["status"], "created")
        self.assertEqual(candidate["snapshot"]["status"], "pending")
        self.assertEqual(self.service.recall(self.user["id"], "工作"), [])
        confirmed = self.service.remember(
            self.user["id"], kind="fact", content="用户偏好深夜工作",
            subject="用户", predicate="work_pattern", object_text="深夜工作",
            source_message_id="msg-infer-2", source_ts="2026-01-02T00:00:00+00:00",
            source_category="observed", confidence=0.9,
        )
        self.assertEqual(confirmed["status"], "duplicate")
        self.assertEqual(confirmed["snapshot"]["status"], "active")
        self.assertTrue(self.service.recall(self.user["id"], "工作"))

    def test_equal_causal_user_statements_are_disputed_not_silently_resolved(self):
        first = self.service.remember(
            self.user["id"], kind="fact", content="负责人是张三",
            subject="项目", predicate="负责人", object_text="张三",
            source_message_id="msg-dispute-1", source_ts="2026-01-01T00:00:00+00:00",
        )
        second = self.service.remember(
            self.user["id"], kind="fact", content="负责人是李四",
            subject="项目", predicate="负责人", object_text="李四",
            source_message_id="msg-dispute-2", source_ts="2026-01-01T00:00:00+00:00",
        )
        self.assertEqual(second["status"], "disputed")
        recalled = self.service.recall(self.user["id"], "负责人")
        self.assertEqual({item["id"] for item in recalled}, {first["id"], second["id"]})
        self.assertTrue(all(item["disputed"] for item in recalled))
        self.assertTrue(all("[争议·未裁决]" in item["content"] for item in recalled))
        ruling = self.service.remember(
            self.user["id"], kind="fact", content="负责人是王五",
            subject="项目", predicate="负责人", object_text="王五",
            source_message_id="msg-dispute-3", source_ts="2026-01-02T00:00:00+00:00",
        )
        self.assertEqual(ruling["status"], "superseded")
        self.assertEqual(len(self.service.list(self.user["id"])), 1)

    def test_tombstone_blocks_immediately_and_retry_and_invalidates_summary(self):
        conn = connect(self.db)
        try:
            conversation = repo.create_conversation(
                conn, user_id=self.user["id"], mode="chat"
            )
            message = repo.add_message(
                conn, conversation_id=conversation["id"], user_id=self.user["id"],
                role="user", content="请记住项目代号北极星",
            )
            with conn:
                conn.execute(
                    "INSERT INTO conversation_summaries(conversation_id, summary,"
                    " key_items, model, created_at, stale) VALUES(?,?,?,?,?,0)",
                    (conversation["id"], "项目代号北极星", "[]", "test", message["created_at"]),
                )
        finally:
            conn.close()
        created = self.service.remember(
            self.user["id"], kind="fact", content="项目代号北极星",
            subject="项目", predicate="代号", object_text="北极星",
            source_conversation_id=conversation["id"], source_message_id=message["id"],
        )
        self.assertTrue(self.service.forget(self.user["id"], created["id"]))
        self.assertEqual(self.service.list(self.user["id"]), [])
        self.assertEqual(self.service.recall(self.user["id"], "北极星"), [])
        self.assertIsNone(self.service.snapshot(created["id"]))
        retry = self.service.remember(
            self.user["id"], kind="fact", content="项目代号北极星",
            subject="项目", predicate="代号", object_text="北极星",
            source_conversation_id=conversation["id"], source_message_id=message["id"],
        )
        self.assertEqual(retry["status"], "deleted_write_blocked")
        conn = connect(self.db)
        try:
            row = conn.execute(
                "SELECT * FROM user_memories WHERE id=?", (created["id"],)
            ).fetchone()
            summary = conn.execute(
                "SELECT * FROM conversation_summaries WHERE conversation_id=?",
                (conversation["id"],),
            ).fetchone()
            events = {
                row["action"]
                for row in conn.execute(
                    "SELECT action FROM audit_events WHERE event_type='memory_delete'"
                ).fetchall()
            }
        finally:
            conn.close()
        self.assertEqual(row["status"], "deleted")
        self.assertIsNotNone(row["valid_to"])
        self.assertEqual(int(summary["stale"]), 1)
        self.assertEqual(events, {"tombstone", "derived_cleanup"})

    def test_semantic_judge_merges_paraphrase(self):
        class Judge:
            def __init__(self):
                self.calls = []

            def same(self, left, right, kind):
                self.calls.append((left, right, kind))
                return "简短" in right

        judge = Judge()
        service = UserMemoryService(self.db, semantic_judge=judge)
        first = service.remember(
            self.user["id"], kind="preference", content="我偏好简洁回答"
        )
        second = service.remember(
            self.user["id"], kind="preference", content="回答请尽量简短"
        )
        self.assertEqual(second["status"], "duplicate")
        self.assertEqual(second["id"], first["id"])
        self.assertTrue(judge.calls)
        self.assertEqual(len(service.list(self.user["id"])), 1)

    def test_pending_does_not_supersede_active(self):
        conn = connect(self.db)
        try:
            admin = repo.create_user(
                conn, username="admin2", display_name="Admin", password_hash="x",
                role="admin",
            )
            manager = repo.create_user(
                conn, username="manager3", display_name="Manager", password_hash="x",
                department="产品部", role="manager",
            )
        finally:
            conn.close()
        admin_user = repo.user_public(admin)
        manager_user = repo.user_public(manager)
        current = self.service.remember(
            self.user["id"], kind="fact", content="负责人是张三",
            subject="项目", predicate="负责人", object_text="张三",
            scope="department", scope_id="产品部",
        )
        self.service.approve(current["id"], approver=admin["id"], user=admin_user)
        pending = self.service.remember(
            self.user["id"], kind="fact", content="负责人是李四",
            subject="项目", predicate="负责人", object_text="李四",
            scope="department", scope_id="产品部",
        )
        before = self.service.recall(
            self.user["id"], "负责人", user=repo.user_public(self.user)
        )
        self.assertTrue(any(item["id"] == current["id"] for item in before))
        self.assertFalse(any(item["id"] == pending["id"] for item in before))
        with self.assertRaises(MemoryConflict):
            self.service.approve(pending["id"], approver=manager["id"], user=manager_user)

    def test_agent_owned_memory(self):
        self.service.remember(
            self.user["id"], kind="fact", content="Agent A 专属记忆",
            agent_id="agent-a",
        )
        self.service.remember(
            self.user["id"], kind="fact", content="通用个人记忆",
        )
        generic = self.service.recall(self.user["id"], "记忆", user=repo.user_public(self.user))
        self.assertFalse(any("Agent A" in item["content"] for item in generic))
        scoped = self.service.recall(
            self.user["id"], "记忆", user=repo.user_public(self.user), agent_id="agent-a"
        )
        self.assertTrue(any("Agent A" in item["content"] for item in scoped))

    def test_team_view_roles(self):
        conn = connect(self.db)
        try:
            manager = repo.create_user(
                conn, username="team_manager", display_name="M", password_hash="x",
                department="产品部", role="manager",
            )
            admin = repo.create_user(
                conn, username="team_admin", display_name="A", password_hash="x",
                role="admin",
            )
        finally:
            conn.close()
        self.service.remember(
            self.user["id"], kind="fact", content="部门团队记忆",
            scope="department", scope_id="产品部",
        )
        self.service.remember(
            self.user["id"], kind="fact", content="全公司团队记忆",
            scope="org", scope_id="org",
        )
        admin_user = repo.user_public(admin)
        manager_user = repo.user_public(manager)
        self.assertGreaterEqual(len(self.service.team(user=admin_user)), 2)
        manager_rows = self.service.team(user=manager_user)
        self.assertTrue(any(row["scope"] == "department" for row in manager_rows))
        self.assertEqual(self.service.team(user=repo.user_public(self.user)), [])

    def test_semantic_conflict_blocks_approval(self):
        class Judge:
            def relation(self, left, right, kind="fact"):
                return "conflict"

            def same(self, left, right, kind="fact"):
                return False

        conn = connect(self.db)
        try:
            admin = repo.create_user(
                conn, username="conflict_admin", display_name="A", password_hash="x",
                role="admin",
            )
        finally:
            conn.close()
        admin_user = repo.user_public(admin)
        service = UserMemoryService(self.db, semantic_judge=Judge())
        active = service.remember(
            self.user["id"], kind="fact", content="负责人是张三",
            subject="项目", predicate="负责人", object_text="张三",
            scope="department", scope_id="产品部",
        )
        service.approve(active["id"], approver=admin["id"], user=admin_user)
        pending = service.remember(
            self.user["id"], kind="fact", content="负责人是李四",
            subject="项目", predicate="负责人", object_text="李四",
            scope="department", scope_id="产品部",
        )
        with self.assertRaises(MemoryConflict):
            service.approve(pending["id"], approver=admin["id"], user=admin_user)

    def test_slot_supersede_and_forget(self):
        self.service.remember(
            self.user["id"], kind="fact", content="我的名字是张三",
            subject="用户", predicate="名字", object_text="张三",
        )
        self.service.remember(
            self.user["id"], kind="fact", content="我的名字是李四",
            subject="用户", predicate="名字", object_text="李四",
        )
        current = self.service.list(self.user["id"])
        self.assertEqual(len(current), 1)
        self.assertIn("李四", current[0]["content"])
        self.assertTrue(self.service.forget(self.user["id"], current[0]["id"]))
        self.assertEqual(self.service.list(self.user["id"]), [])


class RowSemanticsContractTest(unittest.TestCase):
    """U2: centralized status transition whitelist and validator (no behavior change)."""

    def test_whitelist_matches_valid_statuses_and_terminal_deleted(self):
        self.assertEqual(set(STATUS_TRANSITIONS), VALID_STATUSES)
        self.assertEqual(STATUS_TRANSITIONS["deleted"], frozenset())

    def test_legal_transitions_pass(self):
        validate_transition("pending", "active", via="approve")
        validate_transition("pending", "rejected", via="reject")
        validate_transition("active", "disputed", via="dispute")
        validate_transition("active", "archived", via="archive", valid_to="2026-12-01T00:00:00+00:00")
        validate_transition("active", "deleted", via="forget", valid_to="2026-12-01T00:00:00+00:00", superseded_by="tombstone:umem_1")
        validate_transition("active", "pending", via="undo")

    def test_illegal_transitions_and_missing_supersede_fields_raise(self):
        with self.assertRaises(ValueError):
            validate_transition("deleted", "active", via="undo")
        with self.assertRaises(ValueError):
            validate_transition("archived", "active", via="approve")
        with self.assertRaises(ValueError):
            validate_transition("bogus", "active")
        with self.assertRaises(ValueError):
            validate_transition("active", "archived", via="archive")
        with self.assertRaises(ValueError):
            validate_transition("active", "deleted", via="forget", valid_to="2026-12-01T00:00:00+00:00")
        with self.assertRaises(ValueError):
            validate_transition("active", "archived", via="supersede", superseded_by="umem_2")


class U1WriteSurfaceTest(unittest.TestCase):
    """U1: user_profile + curator write surfaces converge on UserMemoryService."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="umem-u1-"))
        self.db = self.tmp / "webchat.sqlite3"
        init_db(self.db)
        conn = connect(self.db)
        try:
            self.user = repo.create_user(
                conn, username="u1", display_name="U1", password_hash="x"
            )
            self.other = repo.create_user(
                conn, username="u1other", display_name="U1 Other", password_hash="x"
            )
        finally:
            conn.close()
        self.service = UserMemoryService(self.db)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_profile_delete_routes_through_service_archive(self):
        own = self.service.remember(self.user["id"], kind="fact", content="我的偏好 A")
        foreign = self.service.remember(self.other["id"], kind="fact", content="他人的偏好 B")
        profiler = UserProfiler(self.db, memory_service=self.service)
        self.assertIsNone(profiler.delete_memory(self.user["id"], foreign["id"]))
        snapshot = profiler.delete_memory(self.user["id"], own["id"])
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot["status"], "archived")
        self.assertTrue(snapshot["valid_to"])
        self.assertIsNone(profiler.delete_memory(self.user["id"], own["id"]))
        self.assertEqual(self.service.snapshot(foreign["id"])["status"], "active")

        curator_row = self.service.remember(self.user["id"], kind="fact", content="任务 C")
        archived = self.service.archive(
            curator_row["id"],
            now="2026-12-10T00:00:00+00:00",
            superseded_by="curator:ttl",
            touch_last_used=True,
        )
        self.assertEqual(archived["superseded_by"], "curator:ttl")
        self.assertEqual(archived["last_used_at"], "2026-12-10T00:00:00+00:00")

    def test_merge_supersede_and_hard_delete(self):
        earlier = self.service.remember(
            self.user["id"], kind="fact", content="旧说法", predicate="主题"
        )
        later = self.service.remember(
            self.user["id"], kind="fact", content="新说法", predicate="主题"
        )
        # remember() supersedes earlier via valid_to; use explicit ids for merge.
        conn = connect(self.db)
        try:
            with conn:
                conn.execute(
                    "UPDATE user_memories SET valid_to=NULL, superseded_by='' WHERE id=?",
                    (earlier["id"],),
                )
        finally:
            conn.close()
        self.assertTrue(
            self.service.merge_supersede(
                later["id"], earlier, now="2026-12-10T00:00:00+00:00", evidence="证据片段"
            )
        )
        row = self.service.snapshot(later["id"])
        self.assertEqual(row["superseded_by"], earlier["id"])
        self.assertEqual(row["valid_to"], "2026-12-10T00:00:00+00:00")
        self.assertEqual(self.service.snapshot(earlier["id"])["evidence_snippet"], "证据片段")

        self.assertFalse(self.service.hard_delete(earlier["id"], expected_status="archived"))
        self.assertIsNotNone(
            self.service.archive(earlier["id"], now="2026-12-11T00:00:00+00:00")
        )
        self.assertTrue(self.service.hard_delete(earlier["id"], expected_status="archived"))
        self.assertIsNone(self.service.snapshot(earlier["id"]))
        self.assertFalse(self.service.hard_delete(earlier["id"], expected_status="archived"))

    def test_curator_and_profile_have_no_direct_user_memories_writes(self):
        root = Path(__file__).resolve().parents[2]
        pattern = re.compile(
            r"""(?im)^\s*["']?(UPDATE|DELETE FROM|INSERT INTO)\s+user_memories\b"""
        )
        for rel in ("webchat/memory_curator.py", "webchat/user_profile.py"):
            source = (root / rel).read_text(encoding="utf-8")
            self.assertIsNone(pattern.search(source), f"direct user_memories write in {rel}")


if __name__ == "__main__":
    unittest.main()
