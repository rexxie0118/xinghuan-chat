"""Tests for chat-triggered selfiter jobs: queue, command parsing, agent wiring."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from webchat import selfiter_queue as sq
from webchat.agent import AgentRunner
from webchat.selfiter_worker import process_one


class ParseCommandTest(unittest.TestCase):
    def test_slash_selfiter(self):
        self.assertEqual(sq.parse_selfiter_command("/selfiter 补 weekday 测试"), "补 weekday 测试")

    def test_chinese_prefix(self):
        self.assertEqual(sq.parse_selfiter_command("自我迭代：给 xh-time 补测试"), "给 xh-time 补测试")
        self.assertEqual(
            sq.parse_selfiter_command("你自己迭代一下 任务：给 scripts/xh-time 补边界测试"),
            "任务：给 scripts/xh-time 补边界测试",
        )

    def test_plain_question_does_not_match(self):
        self.assertIsNone(sq.parse_selfiter_command("怎么在星环里面自我迭代"))
        self.assertIsNone(sq.parse_selfiter_command("你认为自我迭代：是什么意思"))
        self.assertEqual(sq.parse_selfiter_command("/selfiter"), "")


class QueueFlowTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="selfiter-queue-"))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_enqueue_claim_finish(self):
        job = sq.enqueue(
            self.root,
            title="",
            instructions="任务：补测试\n范围：只改测试文件\n验收：3 个用例",
            created_by="u1",
            conversation_id="c1",
            backend="mini",
        )
        self.assertEqual(job["status"], "queued")
        self.assertTrue(Path(job["spec_path"]).exists())
        self.assertEqual(job["title"], "补测试")

        listed = sq.list_jobs(self.root)
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["id"], job["id"])

        claimed = sq.claim_next(self.root)
        self.assertIsNotNone(claimed)
        assert claimed is not None
        self.assertEqual(claimed["id"], job["id"])
        self.assertEqual(claimed["status"], "running")
        self.assertIsNone(sq.claim_next(self.root))

        done = sq.finish(
            self.root, job["id"], ok=True, phase="committed", commit="abc123",
            branch="selfiter/x", test_summary="OK", error="",
        )
        self.assertIsNotNone(done)
        assert done is not None
        self.assertEqual(done["status"], "done")
        self.assertTrue(done["ok"])
        self.assertEqual(sq.get_job(self.root, job["id"])["commit"], "abc123")
        self.assertIsNone(sq.claim_next(self.root))

    def test_finish_failure_marks_failed(self):
        job = sq.enqueue(self.root, instructions="x")
        sq.claim_next(self.root)
        done = sq.finish(self.root, job["id"], ok=False, phase="failed_impl", error="boom")
        assert done is not None
        self.assertEqual(done["status"], "failed")
        self.assertFalse(done["ok"])


class AgentCommandTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="selfiter-agent-"))
        self.settings = SimpleNamespace(
            data_dir=self.root,
            db_path=self.root / "webchat.sqlite3",
            selfiter_backend="mini",
        )
        self.runner = AgentRunner(self.settings, sandbox=None, audit=None)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_admin_command_enqueues_job(self):
        result = self.runner.run(
            question="/selfiter 任务：补测试\n验收：3 个用例",
            mode="agent",
            user={"id": "admin1", "role": "admin"},
            conversation={"id": "conv1"},
            history=[],
            kb=None,  # never reached for the selfiter command path
        )
        self.assertEqual(result.meta["answer_mode"], "selfiter_submitted")
        job = result.meta["selfiter_job"]
        self.assertEqual(job["created_by"], "admin1")
        self.assertEqual(job["conversation_id"], "conv1")
        self.assertEqual(job["backend"], "mini")
        stored = sq.get_job(sq.queue_root(self.settings), job["id"])
        assert stored is not None
        self.assertEqual(stored["status"], "queued")
        self.assertIn("已入队", result.answer)

    def test_non_admin_denied(self):
        result = self.runner.run(
            question="/selfiter 任务：补测试",
            mode="agent",
            user={"id": "member1", "role": "member"},
            conversation={"id": "conv1"},
            history=[],
            kb=None,
        )
        self.assertEqual(result.meta["answer_mode"], "selfiter_denied")
        self.assertEqual(sq.list_jobs(sq.queue_root(self.settings)), [])

    def test_missing_instructions(self):
        result = self.runner.run(
            question="/selfiter",
            mode="rag",
            user={"id": "admin1", "role": "admin"},
            conversation={"id": "conv1"},
            history=[],
            kb=None,
        )
        self.assertEqual(result.meta["answer_mode"], "selfiter_missing_instructions")


class WorkerTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="selfiter-worker-"))
        self.settings = SimpleNamespace(
            data_dir=self.root,
            db_path=self.root / "webchat.sqlite3",
            selfiter_backend="mini",
        )

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_process_one_with_missing_spec_marks_invalid(self):
        job = sq.enqueue(sq.queue_root(self.settings), instructions="x")
        Path(job["spec_path"]).unlink()
        worked = process_one(self.settings)
        self.assertTrue(worked)
        done = sq.get_job(sq.queue_root(self.settings), job["id"])
        assert done is not None
        self.assertEqual(done["status"], "failed")
        self.assertEqual(done["phase"], "invalid")

    def test_process_one_empty_queue(self):
        self.assertFalse(process_one(self.settings))


if __name__ == "__main__":
    unittest.main()
