"""Worker queue path: checkpoint resume and idempotent message writes (P9).

Covers the crash-recovery contract of ``Worker.process``:

- a ``final_done`` checkpoint completes the job without re-running the agent;
- the assistant message write is idempotent (deterministic id + race handling);
- a crashed run resumes from its stored checkpoint and skips finished phases;
- bot 现场 refresh runs after the job is completed, never before.
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from webchat.agent import AgentResult
from webchat.bot_scripts import ScriptStore
from webchat.bots import BotStore
from webchat.db import connect, init_db
from webchat.jobs import InMemoryJobQueue, Job
from webchat.repository import add_message, create_conversation, create_user, list_messages
from webchat.run_checkpoints import (
    PHASE_FINAL,
    PHASE_RAG,
    PHASE_SANDBOX,
    RunCheckpointStore,
    result_to_state,
)
from webchat.tests.test_worker_bots import _settings
from webchat.worker import Worker


class _RetryQueue(InMemoryJobQueue):
    """In-memory stand-in for the Redis retry loop.

    Retryable failures put the job back to ``queued`` (as RedisJobQueue does);
    non-retryable ones stay dead, like the plain in-memory queue.
    """

    def fail(self, job: Job, error: str, *, retryable: bool = True) -> None:
        if not retryable:
            super().fail(job, error, retryable=False)
            return
        job.status = "queued"
        job.error = error
        self._processing.discard(job.id)


class _CountingSandbox:
    def __init__(self, inner) -> None:
        self.inner = inner
        self.calls = 0

    def run(self, request):
        self.calls += 1
        return self.inner.run(request)


class _RecordingQueue(InMemoryJobQueue):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[str] = []

    def complete(self, job: Job, result: dict) -> None:
        self.events.append("complete")
        super().complete(job, result)


class WorkerCheckpointTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # One Worker for the whole class: building it (knowledge registry,
        # tool registry, sandbox) costs ~20s, processing a job costs ~0.1s.
        cls.tmp = Path(tempfile.mkdtemp(prefix="xh-worker-cp-"))
        init_db(cls.tmp / "webchat.sqlite3")
        cls.settings = _settings(cls.tmp)
        cls.worker = Worker(cls.settings, _RetryQueue())
        cls.checkpoints: RunCheckpointStore = cls.worker.checkpoints
        cls.bots = BotStore(cls.settings.db_path)
        cls.scripts = ScriptStore(cls.settings.bot_scripts_dir, None)
        conn = connect(cls.settings.db_path)
        try:
            cls.user = dict(create_user(conn, username="cp_user", display_name="CP",
                                        password_hash="x"))
        finally:
            conn.close()
        cls.sandbox = _CountingSandbox(cls.worker.kernel.runner.sandbox)
        cls.worker.kernel.runner.sandbox = cls.sandbox

    def setUp(self) -> None:
        # A fresh conversation per test keeps message counts isolated.
        conn = connect(self.settings.db_path)
        try:
            self.conv = create_conversation(conn, user_id=self.user["id"])
        finally:
            conn.close()
        self.queue = _RetryQueue()
        self.worker.queue = self.queue
        self.sandbox.calls = 0

    # ------------------------------------------------------------- helpers

    def _job(self, job_id: str, *, bot_id: str = "", content: str = "跑一下") -> Job:
        return Job(
            id=job_id,
            user_id=self.user["id"],
            conversation_id=self.conv["id"],
            kind="agent_run",
            payload={"content": content, "mode": "agent", "agent_id": "", "bot_id": bot_id},
        )

    def _assistant_messages(self) -> list[dict]:
        conn = connect(self.settings.db_path)
        try:
            msgs = list_messages(
                conn, conversation_id=self.conv["id"], user_id=self.user["id"]
            )
        finally:
            conn.close()
        return [m for m in msgs if m["role"] == "assistant"]

    def _approved_bot(self) -> dict:
        script = self.scripts.upload(
            self.user, scope="personal", filename="hello.py",
            content="print('script stdout answer')\n",
        )
        bot = self.bots.create(
            self.user, name="脚本Bot", persona="你是测试助手",
            script_path=script["path"],
        )
        return dict(self.bots.approve_scripts(bot["id"], self.user))

    def _persona_bot(self) -> dict:
        return dict(self.bots.create(self.user, name="人设Bot", persona="你是测试助手"))

    def _save_final(self, job: Job, result: AgentResult) -> None:
        self.checkpoints.save(
            job_id=job.id,
            user_id=job.user_id,
            conversation_id=job.conversation_id,
            phase=PHASE_FINAL,
            state=result_to_state(result),
        )

    # ------------------------------------------------- final_done fast path

    def test_final_done_checkpoint_completes_without_rerunning_agent(self):
        bot = self._persona_bot()
        job = self._job("cp_final", bot_id=bot["id"])
        self._save_final(job, AgentResult(answer="断点里的答案", mode="agent"))

        with mock.patch.object(self.worker.kernel, "run") as kernel_run, \
                mock.patch("webchat.worker.refresh_bot_state") as refresh:
            self.worker.process(job)

        kernel_run.assert_not_called()
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(job.result["content"], "断点里的答案")
        messages = self._assistant_messages()
        self.assertEqual([m["content"] for m in messages], ["断点里的答案"])
        self.assertEqual(messages[0]["id"], f"jobmsg-{job.id}")
        self.assertIsNone(self.checkpoints.load(job.id))
        # The crashed attempt never refreshed the bot 现场; the resumed
        # completion does, best-effort.
        refresh.assert_called_once()
        self.assertEqual(refresh.call_args.kwargs["answer"], "断点里的答案")
        self.assertEqual(self.sandbox.calls, 0)

    def test_completed_message_is_not_duplicated_on_final_done_retry(self):
        job = self._job("cp_final_twice")
        self._save_final(job, AgentResult(answer="只写一次"))
        self.worker.process(job)
        self.assertEqual(job.status, "completed", job.error)
        # Simulate the lease expiring between complete and checkpoint clear.
        self._save_final(job, AgentResult(answer="只写一次"))
        self.worker.process(job)
        self.assertEqual([m["content"] for m in self._assistant_messages()], ["只写一次"])

    # ------------------------------------------- idempotent message writing

    def test_existing_message_is_reused_instead_of_duplicated(self):
        job = self._job("cp_race_existing")
        conn = connect(self.settings.db_path)
        try:
            existing = add_message(
                conn,
                conversation_id=job.conversation_id,
                user_id=job.user_id,
                role="assistant",
                content="赢家先写入的回答",
                message_id=f"jobmsg-{job.id}",
            )
        finally:
            conn.close()

        db = connect(self.settings.db_path)
        try:
            got = self.worker._write_assistant_message(
                db, job, AgentResult(answer="迟到的重复回答")
            )
        finally:
            db.close()

        self.assertEqual(got["id"], existing["id"])
        self.assertEqual(got["content"], "赢家先写入的回答")
        self.assertEqual(len(self._assistant_messages()), 1)

    def test_integrity_error_race_keeps_the_winners_message(self):
        job = self._job("cp_race_integrity")
        message_id = f"jobmsg-{job.id}"
        real_add_message = add_message
        state = {"inserted": False}

        def racing_add_message(conn, **kwargs):
            # A concurrent lease retry inserts the row just before us, so our
            # own INSERT hits the UNIQUE constraint.
            if not state["inserted"]:
                state["inserted"] = True
                real_add_message(conn, **{**kwargs, "content": "并发赢家"})
            raise sqlite3.IntegrityError("UNIQUE constraint failed: messages.id")

        db = connect(self.settings.db_path)
        try:
            with mock.patch("webchat.worker.repo.add_message", side_effect=racing_add_message):
                got = self.worker._write_assistant_message(
                    db, job, AgentResult(answer="本进程的回答")
                )
        finally:
            db.close()

        self.assertEqual(got["id"], message_id)
        self.assertEqual(got["content"], "并发赢家")
        self.assertEqual(len(self._assistant_messages()), 1)

    def test_integrity_error_without_a_winner_is_raised(self):
        job = self._job("cp_race_orphan")
        db = connect(self.settings.db_path)
        try:
            with mock.patch(
                "webchat.worker.repo.add_message",
                side_effect=sqlite3.IntegrityError("UNIQUE constraint failed"),
            ):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.worker._write_assistant_message(db, job, AgentResult(answer="x"))
        finally:
            db.close()
        self.assertEqual(self._assistant_messages(), [])

    # ----------------------------------------------------- phase-level resume

    def test_crashed_run_resumes_from_sandbox_checkpoint(self):
        bot = self._approved_bot()
        job = self._job("cp_resume", bot_id=bot["id"], content="你好")
        real_run = self.worker.kernel.run

        def run_then_die(**kwargs):
            saved_cb = kwargs["checkpoint_cb"]

            def save_then_die(phase: str, state: dict) -> None:
                saved_cb(phase, state)
                if phase == PHASE_SANDBOX:
                    raise RuntimeError("worker died after sandbox")

            kwargs["checkpoint_cb"] = save_then_die
            return real_run(**kwargs)

        # Attempt 1: the worker dies right after the sandbox phase is saved.
        with mock.patch.object(self.worker.kernel, "run", side_effect=run_then_die), \
                self.assertLogs("webchat.worker", level="ERROR"):
            self.worker.process(job)
        self.assertEqual(job.status, "queued", job.error)
        self.assertIn("worker died after sandbox", job.error)
        self.assertEqual(self.checkpoints.load(job.id)["phase"], PHASE_SANDBOX)
        self.assertEqual(self.sandbox.calls, 1)
        self.assertEqual(self._assistant_messages(), [])

        # Attempt 2: resumes from sandbox_done and must not execute the script
        # again, only write the message and complete.
        with mock.patch.object(self.worker.kernel, "run", wraps=real_run) as kernel_run:
            self.worker.process(job)
        self.assertEqual(kernel_run.call_args.kwargs["resume"]["phase"], PHASE_SANDBOX)
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(self.sandbox.calls, 1)
        self.assertEqual(
            [m["content"] for m in self._assistant_messages()],
            [job.result["content"]],
        )
        self.assertIn("script stdout answer", job.result["content"])
        self.assertIsNone(self.checkpoints.load(job.id))

    def test_stored_checkpoint_is_passed_to_kernel_as_resume(self):
        job = self._job("cp_pass_resume")
        seen: list[dict | None] = []

        def kernel_run(**kwargs):
            seen.append(kwargs["resume"])
            if kwargs["resume"] is None:
                # First attempt: retrieval is done, then the worker dies.
                kwargs["checkpoint_cb"](PHASE_RAG, {"retrieval_ms": 7, "result": {}})
                raise RuntimeError("worker died after retrieval")
            return AgentResult(answer="续跑完成", mode="agent")

        with mock.patch.object(self.worker.kernel, "run", side_effect=kernel_run):
            with self.assertLogs("webchat.worker", level="ERROR"):
                self.worker.process(job)
            self.assertEqual(job.status, "queued", job.error)
            self.worker.process(job)

        self.assertEqual(
            seen,
            [None, {"phase": PHASE_RAG, "state": {"retrieval_ms": 7, "result": {}}}],
        )
        self.assertEqual(job.status, "completed", job.error)
        self.assertIsNone(self.checkpoints.load(job.id))

    def test_dead_lettered_job_drops_its_checkpoint(self):
        self.worker.queue = InMemoryJobQueue()  # every failure is terminal here
        job = self._job("cp_dead")
        self.checkpoints.save(
            job_id=job.id, user_id=job.user_id, conversation_id=job.conversation_id,
            phase=PHASE_RAG, state={},
        )
        with mock.patch.object(
            self.worker.kernel, "run", side_effect=RuntimeError("boom")
        ), self.assertLogs("webchat.worker", level="ERROR"):
            self.worker.process(job)
        self.assertEqual(job.status, "failed")
        self.assertIsNone(self.checkpoints.load(job.id))

    # ------------------------------------------------------ bot refresh order

    def test_bot_state_refresh_runs_after_job_completion(self):
        bot = self._persona_bot()
        queue = _RecordingQueue()
        self.worker.queue = queue
        job = self._job("cp_refresh", bot_id=bot["id"], content="你好")

        def refresh(_store, _kb, bot_row, *, question, answer):
            queue.events.append(f"refresh:{answer}")

        with mock.patch("webchat.worker.refresh_bot_state", side_effect=refresh):
            self.worker.process(job)

        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(queue.events, ["complete", f"refresh:{job.result['content']}"])


if __name__ == "__main__":
    unittest.main()
