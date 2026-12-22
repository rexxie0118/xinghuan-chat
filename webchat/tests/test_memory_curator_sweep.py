"""Tests for the Curator lifecycle sweep (slice 2).

Covers: TTL expiry (kind=task 30d + explicit expires_at), duplicate merge sweep
(0.85-0.90 similarity band, LLM judged, both evidence snippets kept), archival
thresholds, hard delete with audit digest, the profile refresh hook, the lazy
daily sweep trigger, idempotency, soft failure and budget truncation.

Every test drives a real SQLite database through ``init_db``; the LLM is a
fake so no network is touched. L2 (``messages``) is never touched by the sweep.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from webchat import repository as repo
from webchat.db import connect, init_db
from webchat.memory_curator import MemoryCurator, SweepReport
from webchat.observability import AuditLog
from webchat.user_memory import UserMemoryService, _similarity


class FakeLLM:
    """Scripted chat provider for the merge judge."""

    def __init__(self, payload, *, error: Exception | None = None):
        self.payload = payload
        self.error = error
        self.calls = 0
        self.prompts: list[str] = []

    def complete(self, system, prompt, max_tokens=512):
        self.calls += 1
        self.prompts.append(prompt)
        if self.error is not None:
            raise self.error
        if callable(self.payload):
            return self.payload(system, prompt)
        if isinstance(self.payload, (list, tuple)):
            return self.payload.pop(0) if self.payload else ""
        return self.payload


class FakeProfile:
    """Stands in for UserProfiler: records refresh calls, may raise."""

    def __init__(self, *, error: Exception | None = None):
        self.calls: list[str] = []
        self.error = error

    def refresh_if_due(self, user_id):
        self.calls.append(user_id)
        if self.error is not None:
            raise self.error
        return {"user_id": user_id, "summary": "profile"}


def _ago(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="microseconds")


def _settings(db_path: Path) -> SimpleNamespace:
    return SimpleNamespace(db_path=db_path, memory_curator_budget_tokens=4096)


class SweepTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="curator-sweep-test-"))
        self.db = self.tmp / "webchat.sqlite3"
        init_db(self.db)
        conn = connect(self.db)
        try:
            self.user = repo.create_user(
                conn, username="sweeper", display_name="Sweeper", password_hash="x"
            )
            self.conversation = repo.create_conversation(conn, user_id=self.user["id"])
        finally:
            conn.close()
        self.store = UserMemoryService(self.db)
        self.audit = AuditLog(self.db)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------- helpers

    def curator(self, llm=None, *, profile=None, **sweep_config) -> MemoryCurator:
        return MemoryCurator(
            _settings(self.db),
            self.store,
            llm,
            audit=self.audit,
            profile=profile,
            sweep_config=sweep_config or None,
        )

    def seed_memory(
        self,
        content: str,
        *,
        kind: str = "fact",
        predicate: str = "主题",
        subject: str = "用户",
        evidence: str = "",
        hits: int = 0,
        age_days: float = 0.0,
        last_used_days: float | None = None,
        status: str = "active",
        expires_at: str = "",
        created_at: str | None = None,
        valid_to: str | None = None,
        importance: float = 0.7,
        confidence: float = 0.8,
    ) -> str:
        """Insert a memory row directly, with explicit clock fields."""
        memory_id = f"umem_{len(self.rows())}_{abs(hash(content)) % 10**8}"
        created = created_at or _ago(age_days)
        last_used = _ago(age_days if last_used_days is None else last_used_days)
        conn = connect(self.db)
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO user_memories(
                        id, user_id, kind, content, subject, predicate, object_text,
                        importance, confidence, hits, source_conversation_id,
                        source_message_id, source_ts, created_at, valid_from,
                        updated_at, last_used_at, scope, scope_id, agent_id,
                        source_uri, evidence_snippet, created_by, status,
                        approved_by, approved_at, authority, source_category,
                        use_authorized, valid_to, superseded_by, expires_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        memory_id, self.user["id"], kind, content, subject, predicate,
                        content, importance, confidence, hits, "",
                        f"msg_{memory_id}", created, created, created, created,
                        created, "personal", self.user["id"], "", "", evidence or content,
                        self.user["id"], status, "", "", 0, "user_stated", 1,
                        valid_to, "", expires_at,
                    ),
                )
        finally:
            conn.close()
        return memory_id

    def rows(self) -> list[dict]:
        conn = connect(self.db)
        try:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM user_memories WHERE user_id=? ORDER BY created_at, id",
                    (self.user["id"],),
                ).fetchall()
            ]
        finally:
            conn.close()

    def row(self, memory_id: str) -> dict | None:
        conn = connect(self.db)
        try:
            found = conn.execute(
                "SELECT * FROM user_memories WHERE id=?", (memory_id,)
            ).fetchone()
            return dict(found) if found else None
        finally:
            conn.close()

    def audit_rows(self, action: str) -> list[dict]:
        return [
            item
            for item in self.audit.query(limit=200)
            if item.get("event_type") in {"memory_curator", "memory_delete"}
            and item.get("action") == action
        ]


class TtlTest(SweepTestBase):
    def test_task_older_than_30_days_is_archived_not_deleted(self):
        old_task = self.seed_memory("任务：周五前提交报销单", kind="task", age_days=31)
        fresh_task = self.seed_memory("任务：下周评审", kind="task", age_days=5)
        # Fact never TTLs, but a fact untouched for 400 days is archived by
        # the separate zero-hit archival rule (hits=3 keeps it active here).
        fact = self.seed_memory(
            "事实：项目代号北极星", kind="fact", age_days=400, hits=4, last_used_days=10
        )

        report = self.curator().sweep_user_memories(self.user["id"])

        self.assertEqual(report.status, "ok")
        self.assertEqual([item["id"] for item in report.ttl_expired], [old_task])
        expired = self.row(old_task)
        self.assertEqual(expired["status"], "archived")
        self.assertTrue(expired["valid_to"], "soft expiry is auditable")
        self.assertEqual(expired["superseded_by"], "curator:ttl_expired")
        # Fresh task and old fact are untouched (fact/preference never TTL).
        self.assertEqual(self.row(fresh_task)["status"], "active")
        self.assertEqual(self.row(fact)["status"], "active")
        # Soft, not hard: the row is still there.
        self.assertEqual(len(self.rows()), 3)

    def test_explicit_expires_at_column_is_honoured(self):
        expired_fact = self.seed_memory(
            "事实：临时会议改期", kind="fact", expires_at=_ago(1)
        )
        future_fact = self.seed_memory(
            "事实：有效期到下月", kind="fact", expires_at=_ago(-30)
        )
        report = self.curator().sweep_user_memories(self.user["id"])
        self.assertEqual([item["id"] for item in report.ttl_expired], [expired_fact])
        self.assertEqual(self.row(expired_fact)["status"], "archived")
        self.assertEqual(self.row(future_fact)["status"], "active")

    def test_expires_at_column_exists_and_defaults_empty(self):
        memory_id = self.seed_memory("事实：无显式 TTL", kind="fact")
        self.assertEqual(self.row(memory_id)["expires_at"], "")
        conn = connect(self.db)
        try:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(user_memories)")}
        finally:
            conn.close()
        self.assertIn("expires_at", columns)
        # init_db is idempotent (the migration is re-run safely).
        init_db(self.db)


class MergeSweepTest(SweepTestBase):
    OLD = "部署脚本是 deploy.sh，运行前先执行 pytest 全量测试"
    NEW = "部署脚本是 deploy.sh，运行前先执行 pytest 测试"

    def test_similarity_band_is_the_merge_sweep_target(self):
        similarity = _similarity(self.OLD, self.NEW)
        self.assertGreaterEqual(similarity, 0.85)
        self.assertLess(similarity, 0.90)

    def test_llm_judged_merge_keeps_both_evidence_snippets(self):
        earlier = self.seed_memory(
            self.OLD, kind="fact", predicate="部署脚本", evidence="证据A：deploy.sh 前跑 pytest",
            age_days=10,
        )
        later = self.seed_memory(
            self.NEW, kind="fact", predicate="部署脚本", evidence="证据B：pytest 测试前置",
            age_days=2,
        )
        llm = FakeLLM('{"same": true, "reason": "同义补充"}')
        report = self.curator(llm).sweep_user_memories(self.user["id"])

        self.assertEqual(llm.calls, 1)
        self.assertEqual(len(report.merged), 1)
        kept = self.row(earlier)
        superseded = self.row(later)
        self.assertIsNone(kept["valid_to"])
        self.assertEqual(kept["status"], "active")
        self.assertTrue(superseded["valid_to"])
        self.assertEqual(superseded["superseded_by"], earlier)
        # Both evidence snippets survive: earlier keeps its own, later is kept
        # verbatim on the superseded row (never lost by the merge).
        self.assertEqual(kept["evidence_snippet"], "证据A：deploy.sh 前跑 pytest")
        self.assertEqual(superseded["evidence_snippet"], "证据B：pytest 测试前置")
        self.assertIn("证据A：deploy.sh 前跑 pytest", json.dumps(report.merged, ensure_ascii=False))
        self.assertIn("证据B：pytest 测试前置", json.dumps(report.merged, ensure_ascii=False))
        merge_audit = self.audit_rows("merge")
        self.assertEqual(len(merge_audit), 1)

    def test_judged_distinct_is_not_merged(self):
        earlier = self.seed_memory(self.OLD, kind="fact", predicate="部署脚本", age_days=10)
        later = self.seed_memory(self.NEW, kind="fact", predicate="部署脚本", age_days=2)
        llm = FakeLLM('{"same": false, "reason": "细节不同"}')
        report = self.curator(llm).sweep_user_memories(self.user["id"])
        self.assertEqual(report.merged, [])
        self.assertEqual(llm.calls, 1)
        self.assertIsNone(self.row(earlier)["valid_to"])
        self.assertIsNone(self.row(later)["valid_to"])

    def test_merge_keeps_earlier_and_ignores_pairs_outside_band(self):
        earlier = self.seed_memory(self.OLD, kind="fact", predicate="部署脚本", age_days=10)
        later = self.seed_memory(self.NEW, kind="fact", predicate="部署脚本", age_days=2)
        # A pair below the band must never reach the LLM.
        far = self.seed_memory("天气：今天晴", kind="fact", predicate="天气", age_days=10)
        unrelated = self.seed_memory("天气：今天晴，适合散步", kind="fact", predicate="天气", age_days=2)
        llm = FakeLLM('{"same": true, "reason": "同义"}')
        report = self.curator(llm).sweep_user_memories(self.user["id"])
        self.assertEqual(llm.calls, 1, "only the 0.85-0.90 pair is judged")
        self.assertEqual(report.merged[0]["kept_id"], earlier)
        self.assertEqual(report.merged[0]["superseded_id"], later)
        self.assertIsNone(self.row(far)["valid_to"])
        self.assertIsNone(self.row(unrelated)["valid_to"])


class ArchiveThresholdTest(SweepTestBase):
    def test_zero_hit_rows_idle_90_days_are_archived(self):
        stale = self.seed_memory("事实：长期没用到", kind="fact", hits=0, age_days=120, last_used_days=95)
        used = self.seed_memory("事实：用过的", kind="fact", hits=3, age_days=120, last_used_days=95)
        recent = self.seed_memory("事实：最近用过", kind="fact", hits=0, age_days=30, last_used_days=20)
        report = self.curator().sweep_user_memories(self.user["id"])
        self.assertEqual([item["id"] for item in report.archived], [stale])
        self.assertEqual(self.row(stale)["status"], "archived")
        self.assertEqual(self.row(stale)["superseded_by"], "curator:stale_unused")
        self.assertEqual(self.row(used)["status"], "active")
        self.assertEqual(self.row(recent)["status"], "active")

    def test_archive_threshold_is_configurable(self):
        row_id = self.seed_memory("事实：45 天未用", kind="fact", hits=0, age_days=45, last_used_days=45)
        self.assertEqual(self.curator(archive_days=90).sweep_user_memories(self.user["id"]).archived, [])
        report = self.curator(archive_days=30).sweep_user_memories(self.user["id"])
        self.assertEqual([item["id"] for item in report.archived], [row_id])


class HardDeleteAuditTest(SweepTestBase):
    def test_archived_past_retention_is_hard_deleted_with_audit_digest(self):
        gone = self.seed_memory(
            "事实：早该删掉的归档", kind="fact", status="archived",
            created_at=_ago(200), last_used_days=200,
            valid_to=_ago(181),
        )
        kept = self.seed_memory(
            "事实：归档但还在保留期", kind="fact", status="archived",
            created_at=_ago(100), last_used_days=100, valid_to=_ago(10),
        )
        report = self.curator().sweep_user_memories(self.user["id"])
        self.assertEqual([item["id"] for item in report.hard_deleted], [gone])
        self.assertIsNone(self.row(gone), "hard delete removes the row")
        self.assertIsNotNone(self.row(kept))
        audit = self.audit_rows("curator_hard_delete")
        self.assertEqual(len(audit), 1)
        meta = audit[0]["metadata"]
        self.assertEqual(meta["memory_id"], gone)
        self.assertEqual(meta["reason"], "archived_retention_expired")
        self.assertTrue(meta["digest"])
        # The audit keeps a digest summary, never the raw content.
        self.assertNotIn("早该删掉的归档", json.dumps(audit, ensure_ascii=False))

    def test_user_initiated_delete_is_immediate_and_refreshes_profile(self):
        profile = FakeProfile()
        curator = self.curator(profile=profile)
        memory_id = self.seed_memory("事实：用户要删的记忆", kind="fact", age_days=1)
        self.assertTrue(curator.forget_memory(self.user["id"], memory_id))
        self.assertIsNone(self.row(memory_id), "user delete is an immediate hard delete")
        audit = self.audit_rows("curator_hard_delete")
        self.assertEqual(audit[0]["metadata"]["reason"], "user_deleted")
        self.assertEqual(profile.calls, [self.user["id"]], "profile is refreshed on delete")


class ProfileHookTest(SweepTestBase):
    def _curate_once(self, curator: MemoryCurator):
        conn = connect(self.db)
        try:
            message = repo.add_message(
                conn,
                conversation_id=self.conversation["id"],
                user_id=self.user["id"],
                role="user",
                content="我偏好简洁回答",
            )
        finally:
            conn.close()
        llm = FakeLLM(
            json.dumps(
                {
                    "items": [
                        {
                            "segment": "longterm",
                            "kind": "preference",
                            "content": "我偏好简洁回答",
                            "predicate": "output_style",
                            "object": "简洁",
                            "importance": 0.9,
                            "confidence": 0.9,
                            "message_id": message["id"],
                        }
                    ]
                },
                ensure_ascii=False,
            )
        )
        curator.llm = llm
        return curator.curate_conversation(
            self.conversation["id"], [message], user_id=self.user["id"]
        )

    def test_longterm_write_triggers_profile_refresh(self):
        profile = FakeProfile()
        curator = self.curator(profile=profile)
        report = self._curate_once(curator)
        self.assertEqual(len(report.persisted), 1)
        self.assertTrue(report.profile_refreshed)
        self.assertEqual(profile.calls, [self.user["id"]])

    def test_profile_hook_is_throttled_and_skipped_without_write(self):
        profile = FakeProfile()
        curator = self.curator(profile=profile)
        self._curate_once(curator)
        self.assertEqual(len(profile.calls), 1)
        # A second run within the throttle window does not refresh again.
        curator2 = self.curator(profile=profile)
        curator2._profile_refreshed = dict(curator._profile_refreshed)
        self._curate_once(curator2)
        self.assertEqual(len(profile.calls), 1)

    def test_profile_hook_failure_is_soft(self):
        profile = FakeProfile(error=RuntimeError("profile down"))
        curator = self.curator(profile=profile)
        report = self._curate_once(curator)
        self.assertEqual(report.status, "ok")
        self.assertEqual(len(report.persisted), 1)
        self.assertFalse(report.profile_refreshed)
        self.assertIn("profile down", report.profile_error)
        # No profile service wired -> still a clean run.
        plain_report = self._curate_once(self.curator())
        self.assertEqual(plain_report.status, "ok")
        self.assertFalse(plain_report.profile_refreshed)


class SweepTriggerTest(SweepTestBase):
    def test_maybe_sweep_runs_once_per_20h_window(self):
        self.seed_memory("任务：过期任务", kind="task", age_days=31)
        curator = self.curator()
        first = curator.maybe_sweep(self.user["id"])
        self.assertIsInstance(first, SweepReport)
        self.assertEqual(len(first.ttl_expired), 1)
        self.assertEqual(len(self.audit_rows("last_sweep")), 1)
        # Within 20h the sweep is throttled.
        second = curator.maybe_sweep(self.user["id"])
        self.assertIsNone(second)
        self.assertEqual(len(self.audit_rows("last_sweep")), 1)
        # A fresh Curator instance reads the persisted marker too.
        self.assertIsNone(self.curator().maybe_sweep(self.user["id"]))
        # Age the marker past 20h: the next lazy trigger runs again.
        conn = connect(self.db)
        try:
            with conn:
                conn.execute(
                    "UPDATE audit_events SET created_at=? WHERE action='last_sweep'",
                    (_ago(1.0),),
                )
        finally:
            conn.close()
        third = self.curator().maybe_sweep(self.user["id"])
        self.assertIsInstance(third, SweepReport)
        self.assertEqual(len(self.audit_rows("last_sweep")), 2)


class IdempotencyTest(SweepTestBase):
    def test_second_sweep_is_a_noop(self):
        self.seed_memory("任务：过期任务", kind="task", age_days=31)
        self.seed_memory("事实：久未使用", kind="fact", hits=0, age_days=120, last_used_days=95)
        self.seed_memory("旧事实", kind="fact", status="archived", created_at=_ago(200),
                         last_used_days=200, valid_to=_ago(181))
        curator = self.curator()
        first = curator.sweep_user_memories(self.user["id"])
        self.assertEqual(first.changed, 3)
        snapshot = self.rows()
        second = curator.sweep_user_memories(self.user["id"])
        self.assertEqual(second.changed, 0, "sweep must be idempotent")
        self.assertEqual(snapshot, self.rows())

    def test_merge_is_idempotent(self):
        self.seed_memory(MergeSweepTest.OLD, kind="fact", predicate="部署脚本", age_days=10)
        self.seed_memory(MergeSweepTest.NEW, kind="fact", predicate="部署脚本", age_days=2)
        curator = self.curator(FakeLLM('{"same": true, "reason": "同义"}'))
        first = curator.sweep_user_memories(self.user["id"])
        self.assertEqual(len(first.merged), 1)
        second = curator.sweep_user_memories(self.user["id"])
        self.assertEqual(second.merged, [])
        self.assertEqual(second.changed, 0)


class SweepSoftFailureTest(SweepTestBase):
    def test_llm_exception_is_soft_and_rows_survive(self):
        earlier = self.seed_memory(MergeSweepTest.OLD, kind="fact", predicate="部署脚本", age_days=10)
        later = self.seed_memory(MergeSweepTest.NEW, kind="fact", predicate="部署脚本", age_days=2)
        llm = FakeLLM(None, error=RuntimeError("provider down"))
        report = self.curator(llm).sweep_user_memories(self.user["id"])
        self.assertEqual(report.status, "ok")
        self.assertEqual(report.merged, [])
        self.assertTrue(any(item["reason"] == "judge_unavailable" for item in report.skipped))
        self.assertIsNone(self.row(earlier)["valid_to"])
        self.assertIsNone(self.row(later)["valid_to"])

    def test_broken_sweep_reports_error_without_raising(self):
        class BrokenCurator(MemoryCurator):
            def _sweep_into(self, *args, **kwargs):
                raise ValueError("db gone")

        curator = BrokenCurator(_settings(self.db), self.store, None, audit=self.audit)
        report = curator.sweep_user_memories(self.user["id"])
        self.assertEqual(report.status, "error")
        self.assertIn("db gone", report.error)
        self.assertTrue(any(row["status"] == "failed" for row in self.audit_rows("sweep")))

    def test_no_user_and_no_db_are_soft(self):
        self.assertEqual(self.curator().sweep_user_memories("").status, "no_user")
        no_db = MemoryCurator(
            SimpleNamespace(db_path=None, memory_curator_budget_tokens=4096),
            self.store,
            None,
        )
        self.assertEqual(no_db.sweep_user_memories(self.user["id"]).status, "no_db")


class SweepBudgetTest(SweepTestBase):
    def test_merge_pairs_are_capped_by_budget(self):
        # Three independent 0.85-0.90 pairs.
        pairs = [
            ("部署脚本是 deploy.sh，运行前先执行 pytest 全量测试",
             "部署脚本是 deploy.sh，运行前先执行 pytest 测试", "部署脚本"),
            ("发布流程是先打 tag 再跑流水线，最后通知值班",
             "发布流程是先打 tag 再跑流水线，最后通知值班同事", "发布流程"),
            ("代码审查至少两人通过，CI 全绿才能合并到主干",
             "代码审查至少两人通过，CI 全绿才能合并到主分支", "代码审查"),
        ]
        seeded = []
        for left, right, predicate in pairs:
            similarity = _similarity(left, right)
            self.assertTrue(0.85 <= similarity < 0.90, (predicate, similarity))
            seeded.append(self.seed_memory(left, kind="fact", predicate=predicate, age_days=10))
            seeded.append(self.seed_memory(right, kind="fact", predicate=predicate, age_days=2))
        llm = FakeLLM('{"same": true, "reason": "同义"}')
        report = self.curator(llm, max_merge_pairs=2).sweep_user_memories(self.user["id"])
        self.assertEqual(llm.calls, 2, "the merge judge is capped")
        self.assertEqual(len(report.merged), 2)
        skipped = [item for item in report.skipped if item["reason"] == "merge_budget_exhausted"]
        self.assertEqual(len(skipped), 1)
        self.assertEqual(report.budget_max, 4096)
        self.assertGreater(report.budget_used, 0)
        # The unjudged pair stays untouched (both rows active).
        merged_ids = {item["superseded_id"] for item in report.merged}
        untouched = [
            row for row in self.rows() if row["id"] not in merged_ids
        ]
        self.assertEqual(len(untouched), 4, "3 pairs - 2 superseded + 1 intact pair = 4")

    def test_exhausted_token_budget_skips_merge_judging(self):
        self.seed_memory(MergeSweepTest.OLD, kind="fact", predicate="部署脚本", age_days=10)
        self.seed_memory(MergeSweepTest.NEW, kind="fact", predicate="部署脚本", age_days=2)
        curator = self.curator(FakeLLM('{"same": true, "reason": "同义"}'))
        # A previous curation run already spent the whole token budget.
        curator.budget_used = 4096
        curator._run_budget = curator._budget()
        curator._budget().record(
            prompt_tokens=4096, completion_tokens=0, estimated=True
        )
        report = curator.sweep_user_memories(self.user["id"])
        self.assertEqual(report.merged, [])
        self.assertTrue(any(item["reason"] == "budget_exhausted" for item in report.skipped))


class SweepL2IsolationTest(SweepTestBase):
    def test_sweep_never_touches_messages(self):
        conn = connect(self.db)
        try:
            repo.add_message(
                conn,
                conversation_id=self.conversation["id"],
                user_id=self.user["id"],
                role="user",
                content="原始日志内容",
            )
            before = [
                dict(row)
                for row in conn.execute("SELECT * FROM messages ORDER BY id").fetchall()
            ]
        finally:
            conn.close()
        self.seed_memory("任务：过期任务", kind="task", age_days=31)
        self.seed_memory("事实：久未使用", kind="fact", hits=0, age_days=120, last_used_days=95)
        self.seed_memory("事实：归档超期", kind="fact", status="archived",
                         created_at=_ago(200), last_used_days=200, valid_to=_ago(181))
        self.curator(FakeLLM('{"same": false}')).sweep_user_memories(self.user["id"])
        conn = connect(self.db)
        try:
            after = [
                dict(row)
                for row in conn.execute("SELECT * FROM messages ORDER BY id").fetchall()
            ]
        finally:
            conn.close()
        self.assertEqual(before, after, "L2 raw log must stay byte-identical")


if __name__ == "__main__":
    unittest.main()
