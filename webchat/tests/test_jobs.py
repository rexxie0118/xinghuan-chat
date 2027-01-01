"""Job failure semantics: permanent errors are never retried (P9).

A retry of a validation failure (unknown user, no permission, missing bot…)
fails the same way, so ``fail(job, error, retryable=False)`` must send the
job straight to the dead-letter list, and the worker must use it on every
validation-type failure while keeping real execution errors retryable.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from webchat.bot_scripts import ScriptStore
from webchat.bots import BotStore
from webchat.db import connect, init_db
from webchat.jobs import InMemoryJobQueue, Job, RedisJobQueue
from webchat.repository import create_conversation, create_user
from webchat.tests.test_worker_bots import _settings
from webchat.worker import Worker


class _FakeRedis:
    """Just the commands RedisJobQueue.fail() touches (same shape as test_infra)."""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.lists = {"ready": [], "processing": [], "dead": []}

    def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    def hset(self, key, mapping=None, **_kwargs):
        self.hashes.setdefault(key, {}).update(mapping or {})

    def lrem(self, name, _count, value):
        self.lists[name] = [item for item in self.lists[name] if item != value]

    def lpush(self, name, value):
        self.lists[name].insert(0, value)

    def llen(self, name):
        return len(self.lists[name])


def _redis_queue() -> tuple[RedisJobQueue, _FakeRedis]:
    fake = _FakeRedis()
    queue = object.__new__(RedisJobQueue)
    queue.redis = fake
    queue.ready = "ready"
    queue.processing = "processing"
    queue.dead = "dead"
    queue.key = "job"
    queue.lease_seconds = 600
    queue._redis_errors = (TimeoutError,)
    return queue, fake


class NonRetryableFailureTest(unittest.TestCase):
    def test_in_memory_non_retryable_failure_is_dead(self):
        queue = InMemoryJobQueue()
        job = Job("j1", "u1", "c1", "agent_run", {})
        queue.fail(job, "会话不存在", retryable=False)
        self.assertEqual(job.status, "failed")
        self.assertEqual(job.error, "会话不存在")
        self.assertEqual(queue.metrics()["dead"], 1)
        self.assertEqual(queue.metrics()["ready"], 0)

    def test_redis_non_retryable_failure_goes_straight_to_dead(self):
        queue, fake = _redis_queue()
        fake.lists["processing"] = ["j1"]
        fake.hashes["job:j1"] = {"attempts": "1", "max_retries": "3"}
        job = Job("j1", "u1", "c1", "agent_run", {}, attempts=1, max_retries=3)

        queue.fail(job, "会话不存在", retryable=False)

        self.assertEqual(job.status, "failed")
        self.assertEqual(job.error, "会话不存在")
        self.assertIn("j1", fake.lists["dead"])
        self.assertNotIn("j1", fake.lists["ready"])
        self.assertNotIn("j1", fake.lists["processing"])
        self.assertEqual(fake.hashes["job:j1"]["status"], "failed")

    def test_redis_retryable_failure_is_still_requeued(self):
        queue, fake = _redis_queue()
        fake.lists["processing"] = ["j1"]
        fake.hashes["job:j1"] = {"attempts": "1", "max_retries": "3"}
        job = Job("j1", "u1", "c1", "agent_run", {}, attempts=1, max_retries=3)

        queue.fail(job, "RuntimeError: transient")

        self.assertEqual(job.status, "queued")
        self.assertIn("j1", fake.lists["ready"])
        self.assertNotIn("j1", fake.lists["dead"])


class _RecordingQueue(InMemoryJobQueue):
    def __init__(self) -> None:
        super().__init__()
        self.failures: list[tuple[str, bool]] = []

    def fail(self, job: Job, error: str, *, retryable: bool = True) -> None:
        self.failures.append((error, retryable))
        super().fail(job, error, retryable=False)


class WorkerValidationFailuresTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="xh-worker-jobs-"))
        init_db(cls.tmp / "webchat.sqlite3")
        cls.settings = _settings(cls.tmp)
        cls.queue = _RecordingQueue()
        cls.worker = Worker(cls.settings, cls.queue)
        cls.bots = BotStore(cls.settings.db_path)
        cls.scripts = ScriptStore(cls.settings.bot_scripts_dir, None)
        conn = connect(cls.settings.db_path)
        try:
            cls.user = dict(create_user(conn, username="jv", display_name="JV",
                                        password_hash="x"))
            cls.conv = create_conversation(conn, user_id=cls.user["id"])
        finally:
            conn.close()

    def setUp(self) -> None:
        self.queue.failures.clear()

    def _job(self, **overrides) -> Job:
        fields = {
            "id": "jv_job",
            "user_id": self.user["id"],
            "conversation_id": self.conv["id"],
            "payload": {"content": "你好", "mode": "agent", "agent_id": "", "bot_id": ""},
        }
        payload = dict(fields.pop("payload"))
        payload.update(overrides.pop("payload", {}))
        fields.update(overrides)
        return Job(kind="agent_run", payload=payload, **fields)

    def _assert_permanent(self, job: Job, *error_fragments: str) -> None:
        with self.assertNoLogs("webchat.worker", level="ERROR"):
            # Validation failures return before the run; only a real
            # exception would be logged (and retried).
            self.worker.process(job)
        self.assertEqual(job.status, "failed")
        self.assertEqual(len(self.queue.failures), 1, self.queue.failures)
        error, retryable = self.queue.failures[0]
        self.assertFalse(retryable, f"{error!r} must not be retried")
        self.assertTrue(
            any(fragment in error for fragment in error_fragments), error
        )

    def test_unknown_user_is_permanent(self):
        self._assert_permanent(
            self._job(user_id="no_such_user"), "用户不存在"
        )

    def test_unknown_conversation_is_permanent(self):
        self._assert_permanent(
            self._job(conversation_id="no_such_conv"), "会话不存在"
        )

    def test_missing_knowledge_base_permission_is_permanent(self):
        conn = connect(self.settings.db_path)
        try:
            conv = create_conversation(conn, user_id=self.user["id"], kb_id="no_such_kb")
        finally:
            conn.close()
        self._assert_permanent(self._job(conversation_id=conv["id"]), "没有知识库访问权限")

    def test_unknown_agent_is_permanent(self):
        self._assert_permanent(
            self._job(payload={"agent_id": "no_such_agent"}), "Agent 不存在"
        )

    def test_empty_message_is_permanent(self):
        self._assert_permanent(self._job(payload={"content": "   "}), "消息为空")

    def test_unknown_bot_is_permanent(self):
        self._assert_permanent(
            self._job(payload={"bot_id": "no_such_bot"}), "bot 不存在或不属于你"
        )

    def test_unapproved_bot_is_permanent(self):
        bot = self.bots.create(
            {"id": "other", "role": "member", "department": "研发部"},
            name="部门Bot", persona="你是测试助手", scope="department",
        )
        self._assert_permanent(
            self._job(payload={"bot_id": bot["id"]}),
            "尚未被批准", "不存在或不属于你",
        )

    def test_missing_script_file_is_permanent(self):
        script = self.scripts.upload(
            self.user, scope="personal", filename="gone.py", content="print('x')\n"
        )
        bot = self.bots.create(
            self.user, name="脚本Bot", persona="你是测试助手", script_path=script["path"]
        )
        bot = self.bots.approve_scripts(bot["id"], self.user)
        (self.scripts.root() / script["path"]).unlink()

        self._assert_permanent(
            self._job(payload={"bot_id": bot["id"]}), "脚本不可用"
        )

    def test_execution_error_stays_retryable(self):
        job = self._job()
        with mock.patch.object(
            self.worker.kernel, "run", side_effect=RuntimeError("sandbox timeout")
        ), self.assertLogs("webchat.worker", level="ERROR"):
            self.worker.process(job)

        self.assertEqual(job.status, "failed")
        self.assertEqual(self.queue.failures, [("RuntimeError: sandbox timeout", True)])


if __name__ == "__main__":
    unittest.main()
