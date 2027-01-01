"""Unit tests for execution-level run checkpoints (P9: resume, never re-run).

Fast directory: no kernel, no sandbox. Covers phase ordering, the store
round trip and the JSON serialisation round trips the resume path relies on.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from webchat.agent import AgentResult
from webchat.complexity import ComplexityResult
from webchat.db import connect, init_db
from webchat.repository import create_conversation, create_user
from webchat.run_checkpoints import (
    PHASE_FINAL,
    PHASE_ORDER,
    PHASE_PIPELINE,
    PHASE_RAG,
    PHASE_SANDBOX,
    RunCheckpointStore,
    classification_from_state,
    classification_to_state,
    phase_reached,
    result_from_state,
    result_to_state,
    skill_match_from_state,
    skill_match_to_state,
)
from webchat.skill_router import SkillMatch


def _skill_match() -> SkillMatch:
    return SkillMatch(
        id="dept_finance_report",
        name="财务周报",
        score=0.87,
        source="department",
        method="embedding",
        markdown="# 财务周报\n\n按部门汇总",
        department="财务部",
    )


def _classification() -> ComplexityResult:
    return ComplexityResult(
        level="standard",
        source="model",
        reason="需要多步检索",
        model="deepseek-chat",
        duration_ms=412,
        cached=True,
    )


def _result() -> AgentResult:
    return AgentResult(
        answer="这是答案 [1]",
        citations=[{"n": 1, "source": "a.md", "score": 0.9}],
        trace=[{"title": "检索", "kind": "think"}],
        suggestions=["下一步做什么？"],
        engine="imported",
        mode="agent",
        graph={"nodes": [{"id": "a"}], "edges": []},
        warnings=["示例警告"],
        meta={"answer_mode": "script", "execution": {"run_id": "run_1", "exit_code": 0}},
    )


class PhaseOrderTest(unittest.TestCase):
    def test_phases_are_ordered_by_execution_sequence(self):
        self.assertEqual(
            [PHASE_RAG, PHASE_PIPELINE, PHASE_SANDBOX, PHASE_FINAL],
            sorted(PHASE_ORDER, key=PHASE_ORDER.get),
        )

    def test_later_phase_reached_implies_earlier_ones(self):
        phases = [PHASE_RAG, PHASE_PIPELINE, PHASE_SANDBOX, PHASE_FINAL]
        for index, resume_phase in enumerate(phases):
            for phase in phases[: index + 1]:
                self.assertTrue(
                    phase_reached(resume_phase, phase),
                    f"{resume_phase} should reach {phase}",
                )
            for phase in phases[index + 1:]:
                self.assertFalse(
                    phase_reached(resume_phase, phase),
                    f"{resume_phase} must not reach {phase}",
                )

    def test_unknown_resume_phase_reaches_nothing(self):
        for phase in PHASE_ORDER:
            self.assertFalse(phase_reached("not_a_phase", phase))
        self.assertFalse(phase_reached("", PHASE_RAG))


class CheckpointStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="xh-run-cp-"))
        self.db_path = self.tmp / "webchat.sqlite3"
        init_db(self.db_path)
        conn = connect(self.db_path)
        try:
            user = create_user(conn, username="cp_user", display_name="CP", password_hash="x")
            conv = create_conversation(conn, user_id=user["id"])
            self.user_id, self.conv_id = user["id"], conv["id"]
        finally:
            conn.close()
        self.store = RunCheckpointStore(self.db_path)

    def test_save_load_and_clear_round_trip(self):
        self.assertIsNone(self.store.load("job_missing"))

        self.store.save(
            job_id="job_a", user_id=self.user_id, conversation_id=self.conv_id,
            phase=PHASE_RAG, state={"retrieval_ms": 12, "result": {"hits": []}},
        )
        loaded = self.store.load("job_a")
        self.assertEqual(loaded["phase"], PHASE_RAG)
        self.assertEqual(loaded["state"], {"retrieval_ms": 12, "result": {"hits": []}})

    def test_save_upserts_latest_phase_only(self):
        kwargs = {"job_id": "job_a", "user_id": self.user_id, "conversation_id": self.conv_id}
        self.store.save(phase=PHASE_RAG, state={"retrieval_ms": 1}, **kwargs)
        self.store.save(phase=PHASE_SANDBOX, state={"run_id": "run_9"}, **kwargs)
        loaded = self.store.load("job_a")
        self.assertEqual(loaded, {"phase": PHASE_SANDBOX, "state": {"run_id": "run_9"}})
        conn = connect(self.db_path)
        try:
            rows = conn.execute("SELECT COUNT(*) FROM run_checkpoints").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(rows, 1)

    def test_clear_removes_checkpoint_and_is_idempotent(self):
        self.store.save(
            job_id="job_a", user_id=self.user_id, conversation_id=self.conv_id,
            phase=PHASE_FINAL, state={"answer": "done"},
        )
        self.store.clear("job_a")
        self.assertIsNone(self.store.load("job_a"))
        self.store.clear("job_a")  # no error on a missing row
        self.store.clear("never_saved")

    def test_missing_or_corrupt_state_loads_as_empty(self):
        self.store.save(
            job_id="job_a", user_id=self.user_id, conversation_id=self.conv_id,
            phase=PHASE_RAG, state=None,
        )
        self.assertEqual(self.store.load("job_a"), {"phase": PHASE_RAG, "state": {}})


class StateSerialisationTest(unittest.TestCase):
    """Everything persisted goes through JSON; the objects must survive it."""

    def test_skill_match_round_trip(self):
        state = json.loads(json.dumps(skill_match_to_state(_skill_match()), ensure_ascii=False))
        self.assertEqual(skill_match_from_state(state), _skill_match())

    def test_skill_match_none_and_malformed(self):
        self.assertIsNone(skill_match_to_state(None))
        self.assertIsNone(skill_match_from_state(None))
        self.assertIsNone(skill_match_from_state({"name": "no id"}))
        self.assertIsNone(skill_match_from_state({"id": "x", "score": "not a number"}))

    def test_classification_round_trip(self):
        state = json.loads(json.dumps(classification_to_state(_classification())))
        self.assertEqual(classification_from_state(state), _classification())

    def test_classification_none_and_malformed(self):
        self.assertIsNone(classification_to_state(None))
        self.assertIsNone(classification_from_state(None))
        self.assertEqual(classification_from_state({}), ComplexityResult())
        self.assertIsNone(classification_from_state({"duration_ms": "soon"}))

    def test_result_round_trip(self):
        state = json.loads(json.dumps(result_to_state(_result()), ensure_ascii=False))
        restored = result_from_state(state)
        self.assertEqual(restored, _result())
        self.assertEqual(restored.message_meta(), _result().message_meta())

    def test_result_from_empty_state_is_a_safe_default(self):
        restored = result_from_state({})
        self.assertEqual(restored.answer, "")
        self.assertEqual(restored.citations, [])
        self.assertEqual(restored.engine, "local")


if __name__ == "__main__":
    unittest.main()
