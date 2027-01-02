"""Versioned JSON Schema contracts for Top5 unvalidated blobs (J1/J2/J5/J7/J20).

Every schema has a valid-sample acceptance test and an invalid-sample rejection
test; write-path tests assert P2 explicit failure (ContractValidationError), not
warning-only handling.
"""
from __future__ import annotations

import ast
import copy
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from webchat import repository
from webchat.bots import BotStore, refresh_bot_state
from webchat.contracts import (
    ContractValidationError,
    SCHEMA_DIR,
    audit_metadata,
    load_schema,
    validate_contract,
)
from webchat.db import connect, init_db
from webchat.observability import AuditLog
from webchat.user_memory import UserMemoryService
from webchat.workflow import WorkflowEngine

FIXTURE_PATH = (
    Path(__file__).resolve().parents[1]
    / "evals/workflows/fixtures/expense-3hop.workflow.json"
)

J1_VALID = {
    "mode": "agent",
    "engine": "local",
    "answer_mode": "kb",
    "confidence": 0.9,
    "request_id": "req_1",
    "auto_skill": True,
    "skill_match": {"id": "s1", "name": "报销", "score": 0.9, "source": "x", "method": "name", "department": "财务部"},
}
J2_VALID = {
    "schema_ver": 1,
    "op": "delete",
    "memory_id": "umem_1",
    "snapshot": {"id": "umem_1", "status": "active"},
}
J5_VALID = {"项目": "北极星", "进度": "方案设计", "待办": ["核对发票", "归档"]}
J7_VALID = [{"id": "s1", "input": {"topic": "报销"}, "expect_nodes": ["intake", "gate"]}]
J20_VALID = {
    "id": "umem_1",
    "user_id": "u1",
    "kind": "fact",
    "content": "偏好中文",
    "status": "active",
    "scope": "personal",
    "scope_id": "u1",
    "importance": 0.6,
    "confidence": 0.7,
    "valid_to": None,
    "superseded_by": "",
}

SAMPLES = {
    "message_meta": (J1_VALID, {"mode": "agent", "engine": "local", "unregistered_key": 1}),
    "audit_metadata": (
        J2_VALID,
        {"schema_ver": 2, "op": "delete", "snapshot": {"id": "umem_1"}},
    ),
    "bot_state": (J5_VALID, {"a": {"b": {"c": {"d": {"e": "too-deep"}}}}}),
    "eval_scenarios": (J7_VALID, [{"input": {}, "expect_nodes": []}]),
    "user_memory_row": (
        J20_VALID,
        {**J20_VALID, "status": "bogus"},
    ),
}


class SchemaSampleTest(unittest.TestCase):
    def test_all_five_schemas_versioned_in_repo(self):
        for name in SAMPLES:
            path = SCHEMA_DIR / f"{name}.schema.json"
            self.assertTrue(path.is_file(), f"missing versioned schema: {path}")
            schema = load_schema(name)
            self.assertEqual(schema["$schema"], "http://json-schema.org/draft-07/schema#")
            self.assertTrue(schema.get("title"))

    def test_valid_samples_pass(self):
        for name, (valid, _) in SAMPLES.items():
            with self.subTest(schema=name):
                self.assertEqual(validate_contract(name, copy.deepcopy(valid)), valid)

    def test_invalid_samples_rejected_explicitly(self):
        for name, (_, invalid) in SAMPLES.items():
            with self.subTest(schema=name), self.assertRaises(ContractValidationError):
                validate_contract(name, copy.deepcopy(invalid))

    def test_audit_metadata_stamps_schema_ver_and_rejects_wrong_version(self):
        stamped = audit_metadata({"op": "approve", "previous_status": "pending"})
        self.assertEqual(stamped["schema_ver"], 1)
        with self.assertRaises(ContractValidationError):
            audit_metadata({"schema_ver": 99})
        with self.assertRaises(ContractValidationError):
            audit_metadata({"op": "delete", "snapshot": {"no_id": 1}})
        with self.assertRaises(ContractValidationError):
            audit_metadata({"op": "bogus"})

    def test_bot_state_bounds_size_and_nesting(self):
        validate_contract("bot_state", {"k": "v" * 2000})
        with self.assertRaises(ContractValidationError):
            validate_contract("bot_state", {"k": "v" * 2001})
        with self.assertRaises(ContractValidationError):
            validate_contract("bot_state", {"": "empty key"})
        with self.assertRaises(ContractValidationError):
            validate_contract("bot_state", {f"k{i}": i for i in range(33)})

    def test_j1_allowlist_covers_production_meta_keys(self):
        """Guard: every statically visible producer key must be in the schema."""
        root = Path(__file__).resolve().parents[1]
        allowed = set(load_schema("message_meta")["properties"])
        keys: set[str] = set()
        for path in root.glob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store):
                    target = node.value
                    is_meta = (
                        (isinstance(target, ast.Attribute) and target.attr == "meta")
                        or (isinstance(target, ast.Name) and target.id == "meta")
                    )
                    key = node.slice
                    if is_meta and isinstance(key, ast.Constant) and isinstance(key.value, str):
                        keys.add(key.value)
                if isinstance(node, ast.Call):
                    name = node.func.id if isinstance(node.func, ast.Name) else (
                        node.func.attr if isinstance(node.func, ast.Attribute) else ""
                    )
                    if name not in {"add_message", "AgentResult"}:
                        continue
                    for kw in node.keywords:
                        if kw.arg == "meta" and isinstance(kw.value, ast.Dict):
                            for k in kw.value.keys:
                                if isinstance(k, ast.Constant) and isinstance(k.value, str):
                                    keys.add(k.value)
        self.assertTrue(keys, "no producer keys discovered")
        missing = keys - allowed
        self.assertEqual(missing, set(), f"unregistered J1 meta keys: {sorted(missing)}")

    def test_eval_scenarios_fixture_valid_and_wrong_terminal_rejected(self):
        fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        validate_contract("eval_scenarios", fixture["eval_scenarios"])
        bad = copy.deepcopy(fixture["eval_scenarios"])
        bad[0]["expect_terminal"] = "bogus"
        with self.assertRaises(ContractValidationError):
            validate_contract("eval_scenarios", bad)


class WritePathContractTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="blob-contracts-"))
        self.db = self.tmp / "webchat.sqlite3"
        init_db(self.db)
        self.user = {"id": "u1", "role": "member", "department": "研发部"}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _seed_conversation(self) -> str:
        conn = connect(self.db)
        try:
            with conn:
                conn.execute(
                    "INSERT INTO users(id, username, display_name, password_hash, department, role, created_at)"
                    " VALUES('u1','u1','u1','x','研发部','member','2026-01-01')"
                )
                conn.execute(
                    "INSERT INTO conversations(id, user_id, title, created_at, updated_at)"
                    " VALUES('c1','u1','t','2026-01-01','2026-01-01')"
                )
            return "c1"
        finally:
            conn.close()

    # ------------------------------------------------------------------ J1
    def test_j1_add_message_rejects_unknown_meta_and_keeps_db_clean(self):
        self._seed_conversation()
        conn = connect(self.db)
        try:
            with self.assertRaises(ContractValidationError):
                repository.add_message(
                    conn,
                    conversation_id="c1",
                    user_id="u1",
                    role="assistant",
                    content="hi",
                    meta={"mode": "agent", "engine": "local", "surprise": 1},
                )
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
            msg = repository.add_message(
                conn,
                conversation_id="c1",
                user_id="u1",
                role="assistant",
                content="hi",
                meta=J1_VALID,
            )
            self.assertEqual(msg["meta"], J1_VALID)
        finally:
            conn.close()

    # ------------------------------------------------------------------ J2
    def test_j2_audit_log_stamps_version_and_rejects_invalid(self):
        audit = AuditLog(self.db)
        with self.assertRaises(ContractValidationError):
            audit.record(event_type="x", metadata={"op": "delete", "snapshot": {"bad": 1}})
        self.assertEqual(audit.query(), [])
        audit.record(event_type="x", metadata=J2_VALID)
        rows = audit.query()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["metadata"]["schema_ver"], 1)

    def test_j2_all_private_in_txn_writers_stamp_version(self):
        from webchat.user_memory import _record_audit

        conn = connect(self.db)
        try:
            with conn:
                _record_audit(
                    conn, event_type="memory_write", action="create",
                    user_id="u1", memory_id="umem_1", metadata={"op": "create"},
                )
            row = conn.execute("SELECT metadata_json FROM audit_events").fetchone()
            self.assertEqual(json.loads(row[0])["schema_ver"], 1)
        finally:
            conn.close()

    # ------------------------------------------------------------------ J5
    def test_j5_set_state_rejects_invalid_llm_state_and_preserves_old(self):
        bot = BotStore(self.db).create(self.user, name="b", persona="p")
        store = BotStore(self.db)
        store.set_state(bot["id"], J5_VALID)
        with self.assertRaises(ContractValidationError):
            store.set_state(bot["id"], {"a": {"b": {"c": {"d": {"e": 1}}}}})
        self.assertEqual(store.get(bot["id"])["state"], J5_VALID)

    def test_j5_refresh_bot_state_propagates_validation_failure(self):
        bot = BotStore(self.db).create(self.user, name="b", persona="p")
        service = SimpleNamespace(provider=SimpleNamespace(chat=None, is_mock=False))
        provider = SimpleNamespace(
            chat=SimpleNamespace(complete=lambda *_a, **_kw: '{"a":{"b":{"c":{"d":{"e":1}}}}}'),
            is_mock=False,
        )
        service.provider = provider
        with self.assertRaises(ContractValidationError):
            refresh_bot_state(BotStore(self.db), service, bot, question="q", answer="a")
        self.assertEqual(BotStore(self.db).get(bot["id"])["state"], {})

    # ------------------------------------------------------------------ J7
    def test_j7_create_definition_validates_eval_scenarios(self):
        fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        dsl = {k: v for k, v in fixture.items() if k not in ("_comment", "eval_scenarios")}
        engine = WorkflowEngine(
            self.db,
            settings=SimpleNamespace(workflow_engine_enabled=True),
            kb=SimpleNamespace(cfg={"workflow": {"enabled": True}}),
        )
        valid = engine.create_definition(
            self.user, dsl, eval_scenarios=copy.deepcopy(fixture["eval_scenarios"])
        )
        self.assertEqual(
            len(engine.get_definition(valid["id"])["eval_scenarios"]),
            len(fixture["eval_scenarios"]),
        )
        with self.assertRaises(ContractValidationError):
            engine.create_definition(
                self.user, dsl, eval_scenarios=[{"input": {}, "expect_nodes": []}]
            )

    # ----------------------------------------------------------------- J20
    def test_j20_service_row_schema_and_u2_transition_delegation(self):
        self._seed_conversation()
        service = UserMemoryService(self.db)
        rec = service.remember("u1", kind="fact", content="偏好中文")
        self.assertEqual(rec["status"], "created")
        self.assertEqual(rec["snapshot"]["status"], "active")
        # Illegal status transition is still enforced by U2 validate_transition.
        with self.assertRaises(ValueError):
            service._validate_row(
                {**J20_VALID, "status": "active"},
                previous_status="deleted",
                via="undo",
            )
        # Corrupt row snapshot restore is rejected by J20 schema (P2).
        with self.assertRaises(ContractValidationError):
            service._restore_snapshot({**J20_VALID, "importance": 5})
        archived = service.archive(rec["id"], now="2027-01-02T00:00:00+00:00")
        self.assertEqual(archived["status"], "archived")
        self.assertTrue(archived["valid_to"])


if __name__ == "__main__":
    unittest.main()
