"""R1: audit_events 写入口收敛 —— 单一写面 ``observability.record_event`` 行为钉子。

钉住三件事：
1. 全仓 webchat 侧只有 observability.py 持有 ``INSERT INTO audit_events``；
2. 各调用方（AuditLog.record / grounding / user_memory / memory_curator）
   走单一写面后行语义与 R1 前逐字段兼容（含 schema_ver、截断、软失败）；
3. Item 17（J2）的 audit_metadata() 校验时机不变：软失败方先显式校验，
   事务内写方失败即回滚。
"""
from __future__ import annotations

import json
import re
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from webchat.contracts import ContractValidationError
from webchat.db import connect, init_db
from webchat.grounding import record_grounding_check
from webchat.memory_curator import MemoryCurator
from webchat.observability import AuditLog, record_event
from webchat.user_memory import _record_audit

INVALID_METADATA = {"schema_ver": 2, "op": "delete", "snapshot": {"id": "x"}}


class RecordEventFaceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="audit-face-"))
        self.db = self.tmp / "audit.sqlite3"
        init_db(self.db)

    def _row(self):
        conn = connect(self.db)
        try:
            rows = [dict(r) for r in conn.execute("SELECT * FROM audit_events").fetchall()]
            return rows
        finally:
            conn.close()

    def test_writes_full_row_with_schema_ver(self):
        conn = connect(self.db)
        try:
            with conn:
                event_id = record_event(
                    conn,
                    event_type="face_test",
                    component="comp",
                    action="act",
                    status="warn",
                    duration_ms=5,
                    failure_class="fc",
                    metadata={"k": "v"},
                    user_id="u1",
                    conversation_id="c1",
                    run_id="r1",
                    request_id="rq1",
                )
        finally:
            conn.close()
        rows = self._row()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["id"], event_id)
        self.assertTrue(row["id"].startswith("evt_"))
        self.assertEqual(row["request_id"], "rq1")
        self.assertEqual(row["user_id"], "u1")
        self.assertEqual(row["conversation_id"], "c1")
        self.assertEqual(row["run_id"], "r1")
        self.assertEqual(row["event_type"], "face_test")
        self.assertEqual(row["component"], "comp")
        self.assertEqual(row["action"], "act")
        self.assertEqual(row["status"], "warn")
        self.assertEqual(row["duration_ms"], 5)
        self.assertEqual(row["failure_class"], "fc")
        metadata = json.loads(row["metadata_json"])
        self.assertEqual(metadata["k"], "v")
        self.assertEqual(metadata["schema_ver"], 1)
        # default created_at: iso() with microseconds, parseable
        self.assertIsNotNone(datetime.fromisoformat(row["created_at"]))
        self.assertIn(".", row["created_at"])

    def test_rejects_invalid_metadata_and_writes_nothing(self):
        conn = connect(self.db)
        try:
            with self.assertRaises(ContractValidationError):
                with conn:
                    record_event(conn, event_type="x", metadata=INVALID_METADATA)
        finally:
            conn.close()
        self.assertEqual(self._row(), [])

    def test_default_truncation_matches_historical_slices(self):
        conn = connect(self.db)
        try:
            with conn:
                record_event(
                    conn,
                    event_type="x",
                    action="a" * 200,
                    failure_class="f" * 100,
                    metadata={"pad": "p" * 9000},
                )
        finally:
            conn.close()
        row = self._row()[0]
        self.assertEqual(len(row["action"]), 160)
        self.assertEqual(len(row["failure_class"]), 80)
        self.assertEqual(len(row["metadata_json"]), 8000)

    def test_metadata_max_len_none_keeps_full_payload(self):
        payload = {"pad": "p" * 9000}
        conn = connect(self.db)
        try:
            with conn:
                record_event(conn, event_type="x", metadata=payload, metadata_max_len=None)
        finally:
            conn.close()
        metadata = json.loads(self._row()[0]["metadata_json"])
        self.assertEqual(metadata["pad"], payload["pad"])
        self.assertEqual(metadata["schema_ver"], 1)

    def test_pg_facade_gets_qmark_sql(self):
        """R1 face relies on the PgConnection ?→%s translation, not manual replace."""

        class RecordingConn:
            def __init__(self):
                self.calls = []

            def execute(self, sql, params):
                self.calls.append((sql, params))

        fake = RecordingConn()
        record_event(fake, event_type="x")
        sql, params = fake.calls[0]
        self.assertNotIn("%s", sql)
        self.assertIn("INSERT INTO audit_events", sql)
        self.assertEqual(len(params), 13)


class AuditLogRecordTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="audit-log-"))
        self.db = self.tmp / "audit.sqlite3"
        init_db(self.db)
        self._env = {name: None for name in ("WEBCHAT_DB_URL",)}
        for name in self._env:
            self._env[name] = __import__("os").environ.get(name)
            __import__("os").environ.pop(name, None)

    def tearDown(self):
        import os

        for name, value in self._env.items():
            if value is not None:
                os.environ[name] = value
            else:
                os.environ.pop(name, None)

    def test_record_stamps_schema_ver(self):
        audit = AuditLog(self.db)
        audit.record(event_type="t", component="c", metadata={"op": "create"})
        rows = audit.query()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["metadata"]["schema_ver"], 1)

    def test_record_soft_fails_on_unusable_db(self):
        audit = AuditLog(self.tmp)  # a directory: connect/execute must fail
        audit.record(event_type="t")  # must not raise
        # explicit metadata failure still raises before the soft-fail try (J2)
        with self.assertRaises(ContractValidationError):
            audit.record(event_type="t", metadata=INVALID_METADATA)


class UserMemoryAuditAdapterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="audit-umem-"))
        self.db = self.tmp / "audit.sqlite3"
        init_db(self.db)

    def _write(self, metadata):
        conn = connect(self.db)
        try:
            with conn:
                _record_audit(
                    conn,
                    event_type="memory_write",
                    action="create",
                    user_id="u1",
                    memory_id="umem_1",
                    metadata=metadata,
                )
        finally:
            conn.close()
        conn = connect(self.db)
        try:
            return dict(conn.execute("SELECT * FROM audit_events").fetchone())
        finally:
            conn.close()

    def test_row_contract_keeps_memory_defaults(self):
        row = self._write({"op": "create", "snapshot": {"id": "umem_1"}})
        self.assertEqual(row["component"], "memory")
        self.assertEqual(row["event_type"], "memory_write")
        self.assertEqual(row["action"], "create")
        self.assertEqual(row["user_id"], "u1")
        self.assertEqual(row["status"], "ok")
        # pre-R1 the 8-column INSERT relied on DB defaults; the face must
        # pass the same values explicitly.
        self.assertEqual(row["request_id"], "")
        self.assertEqual(row["conversation_id"], "")
        self.assertEqual(row["run_id"], "")
        self.assertEqual(row["duration_ms"], 0)
        self.assertEqual(row["failure_class"], "")
        metadata = json.loads(row["metadata_json"])
        self.assertEqual(metadata["memory_id"], "umem_1")
        self.assertEqual(metadata["schema_ver"], 1)
        self.assertTrue(row["id"].startswith("evt_"))

    def test_large_snapshot_survives_untruncated(self):
        snapshot = {"id": "umem_1", "content": "x" * 9000}
        row = self._write({"op": "delete", "snapshot": snapshot})
        metadata = json.loads(row["metadata_json"])
        self.assertEqual(metadata["snapshot"]["content"], snapshot["content"])
        self.assertEqual(metadata["schema_ver"], 1)


class GroundingAuditTest(unittest.TestCase):
    def setUp(self):
        import os

        self.tmp = Path(tempfile.mkdtemp(prefix="audit-ground-"))
        self.db = self.tmp / "audit.sqlite3"
        init_db(self.db)
        self._env = {}
        for name in ("WEBCHAT_RAG_AUDIT", "WEBCHAT_DB_URL"):
            self._env[name] = os.environ.get(name)
            os.environ.pop(name, None)

    def tearDown(self):
        import os

        for name, value in self._env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def _report(self, **overrides):
        report = {
            "status": "ok",
            "sentence_count": 2,
            "supported_count": 1,
            "ratio": 0.5,
            "marked": True,
            "regenerated": False,
            "failure_class": "",
        }
        report.update(overrides)
        return report

    def _rows(self):
        conn = connect(self.db)
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM audit_events").fetchall()]
        finally:
            conn.close()

    def test_row_fields_preserved(self):
        written = record_grounding_check(
            self.db,
            self._report(failure_class="f" * 100),
            user_id="u1",
            conversation_id="c1",
            request_id="rq1",
            duration_ms=42,
        )
        self.assertEqual(written, 1)
        row = self._rows()[0]
        self.assertEqual(row["event_type"], "grounding_check")
        self.assertEqual(row["component"], "kb_answer")
        self.assertEqual(row["action"], "sentence_grounding")
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["duration_ms"], 42)
        self.assertEqual(len(row["failure_class"]), 80)
        self.assertEqual(row["run_id"], "")
        self.assertEqual(row["user_id"], "u1")
        self.assertEqual(row["conversation_id"], "c1")
        self.assertEqual(row["request_id"], "rq1")
        # grounding rows keep the historical second-precision created_at
        self.assertRegex(row["created_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00$")
        metadata = json.loads(row["metadata_json"])
        self.assertEqual(metadata["supported_ratio"], 0.5)
        self.assertEqual(metadata["schema_ver"], 1)

    def test_failed_status_row(self):
        written = record_grounding_check(self.db, self._report(status="unsupported"))
        self.assertEqual(written, 1)
        self.assertEqual(self._rows()[0]["status"], "failed")

    def test_missing_db_is_soft_noop_and_creates_no_file(self):
        missing = self.tmp / "missing.sqlite3"
        self.assertEqual(record_grounding_check(missing, self._report()), 0)
        self.assertFalse(missing.exists())

    def test_invalid_metadata_raises_before_soft_fail(self):
        with mock.patch(
            "webchat.grounding.audit_metadata",
            side_effect=ContractValidationError("bad"),
        ):
            with self.assertRaises(ContractValidationError):
                record_grounding_check(self.db, self._report())


class CuratorAuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="audit-curator-"))
        self.db = self.tmp / "audit.sqlite3"
        init_db(self.db)

    def _curator(self, db_path=None):
        return MemoryCurator(
            SimpleNamespace(db_path=str(db_path or self.db)),
            memory_store=None,
            backfill=False,
        )

    def _rows(self):
        conn = connect(self.db)
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM audit_events").fetchall()]
        finally:
            conn.close()

    def test_record_audit_row_defaults(self):
        curator = self._curator()
        conn = connect(self.db)
        try:
            with conn:
                curator._record_audit_row(
                    conn,
                    event_type="memory_curator",
                    component="memory",
                    action="merge",
                    status="ok",
                    user_id="u1",
                    metadata={"kept_id": "a", "superseded_id": "b"},
                    conversation_id="c1",
                )
        finally:
            conn.close()
        row = self._rows()[0]
        self.assertEqual(row["request_id"], "")
        self.assertEqual(row["run_id"], "")
        self.assertEqual(row["duration_ms"], 0)
        self.assertEqual(row["failure_class"], "")
        self.assertEqual(row["conversation_id"], "c1")
        metadata = json.loads(row["metadata_json"])
        self.assertEqual(metadata["kept_id"], "a")
        self.assertEqual(metadata["schema_ver"], 1)

    def test_ledger_row_keeps_full_message_ids(self):
        curator = MemoryCurator(
            SimpleNamespace(db_path=str(self.db)),
            memory_store=None,
            backfill=False,
            audit=AuditLog(self.db),
        )
        turns = [{"_curator_id": f"msg_{i:024d}"} for i in range(400)]
        curator._record_ledger("c1", turns)
        row = self._rows()[0]
        self.assertEqual(row["event_type"], "memory_curator")
        self.assertEqual(row["component"], "memory")
        self.assertEqual(row["action"], "ledger")
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["user_id"], "")
        self.assertEqual(row["request_id"], "")
        self.assertEqual(row["conversation_id"], "c1")
        metadata = json.loads(row["metadata_json"])
        self.assertEqual(len(metadata["message_ids"]), 400)
        self.assertEqual(metadata["schema_ver"], 1)

    def test_ledger_soft_fails_on_unusable_db(self):
        curator = MemoryCurator(
            SimpleNamespace(db_path=str(self.tmp)),  # a directory
            memory_store=None,
            backfill=False,
            audit=AuditLog(self.db),
        )
        curator._record_ledger("c1", [{"_curator_id": "m1"}])  # must not raise
        self.assertEqual(self._rows(), [])


class SingleInsertGuardTest(unittest.TestCase):
    """R1 守卫：webchat 生产模块里 INSERT INTO audit_events 只允许在 observability.py。"""

    def test_only_observability_holds_the_insert(self):
        root = Path(__file__).resolve().parents[1]
        holders = set()
        for path in root.rglob("*.py"):
            if "tests" in path.relative_to(root).parts:
                continue
            if "INSERT INTO audit_events" in path.read_text(encoding="utf-8"):
                holders.add(path.relative_to(root).as_posix())
        self.assertEqual(holders, {"observability.py"})


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
