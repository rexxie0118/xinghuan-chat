"""Worker queue path: bot context (persona + approved script) end-to-end.

Covers the wiring that used to be missing: a queued agent_run job carrying
bot_id must resolve the bot, run its approved server-directory script via
the sandbox, and degrade to persona chat when the script is not approved.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from webchat.bot_scripts import ScriptStore
from webchat.bots import BotStore
from webchat.config import ROOT, Settings
from webchat.db import connect, init_db
from webchat.jobs import InMemoryJobQueue, Job
from webchat.repository import create_conversation, create_user, list_messages
from webchat.worker import Worker


def _settings(tmp: Path) -> Settings:
    return Settings(
        root=ROOT,
        data_dir=tmp,
        db_path=tmp / "webchat.sqlite3",
        kb_path=tmp / "kb.sqlite3",
        kb_config_path=ROOT / "kb.config.test.json",
        # Empty dir → KnowledgeRegistry skips corpus ingestion (no ONNX
        # embedding pass) so the worker tests stay fast.
        knowledge_dir=tmp / "knowledge_empty",
        static_dir=tmp / "static",
        agent_url=None,
        agent_token=None,
        agent_timeout=10,
        session_days=7,
        secure_cookie=False,
        kb_provider="mock",
        seed_demo_users=False,
        mini_agent_enabled=False,
        complexity_router_enabled=False,
        bot_scripts_dir=tmp / "bot_scripts",
    )


class WorkerBotQueueTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="xh-worker-bot-"))
        init_db(self.tmp / "webchat.sqlite3")
        self.settings = _settings(self.tmp)
        self.queue = InMemoryJobQueue()
        self.worker = Worker(self.settings, self.queue)
        self.bots = BotStore(self.settings.db_path)
        self.scripts = ScriptStore(
            self.settings.bot_scripts_dir, None
        )
        conn = connect(self.settings.db_path)
        self.user = dict(create_user(conn, username="wu", display_name="Wu",
                                     password_hash="x"))
        self.conv = create_conversation(conn, user_id=self.user["id"])
        conn.close()

    def _approved_bot(self) -> dict:
        script = self.scripts.upload(
            self.user, scope="personal", filename="hello.py",
            content="print('script stdout answer')\n",
        )
        bot = self.bots.create(
            self.user, name="脚本Bot", persona="你是测试助手",
            script_path=script["path"],
        )
        bot = self.bots.approve_scripts(bot["id"], self.user)
        return dict(bot)

    def test_queued_bot_job_runs_approved_script(self):
        bot = self._approved_bot()
        job = Job(id="jb1", user_id=self.user["id"],
                  conversation_id=self.conv["id"], kind="agent_run",
                  payload={"content": "跑一下", "mode": "agent",
                           "agent_id": "", "bot_id": bot["id"]})
        self.worker.process(job)
        self.assertEqual(job.status, "completed", job.error)
        conn = connect(self.settings.db_path)
        msgs = list_messages(conn, conversation_id=self.conv["id"],
                             user_id=self.user["id"])
        conn.close()
        assistant = [m for m in msgs if m["role"] == "assistant"]
        self.assertEqual(len(assistant), 1)
        self.assertIn("script stdout answer", assistant[0]["content"])
        self.assertEqual(assistant[0]["meta"].get("answer_mode"), "script")
        self.assertEqual(assistant[0]["id"], f"jobmsg-{job.id}")

    def test_unapproved_script_falls_back_to_persona_chat(self):
        script = self.scripts.upload(
            self.user, scope="personal", filename="pending.py",
            content="print('should not run')\n",
        )
        bot = dict(self.bots.create(
            self.user, name="待批Bot", persona="你是测试助手",
            script_path=script["path"],
        ))
        job = Job(id="jb2", user_id=self.user["id"],
                  conversation_id=self.conv["id"], kind="agent_run",
                  payload={"content": "你好", "mode": "agent",
                           "agent_id": "", "bot_id": bot["id"]})
        self.worker.process(job)
        self.assertEqual(job.status, "completed", job.error)
        conn = connect(self.settings.db_path)
        msgs = list_messages(conn, conversation_id=self.conv["id"],
                             user_id=self.user["id"])
        conn.close()
        assistant = [m for m in msgs if m["role"] == "assistant"]
        self.assertEqual(len(assistant), 1)
        self.assertNotIn("should not run", assistant[0]["content"])
        self.assertNotEqual(assistant[0]["meta"].get("answer_mode"), "script")

    def test_pending_persona_bot_is_rejected(self):
        bot = self.bots.create(
            {"id": "other", "role": "member", "department": "研发部"},
            name="部门Bot", persona="你是测试助手", scope="department",
        )
        job = Job(id="jb3", user_id=self.user["id"],
                  conversation_id=self.conv["id"], kind="agent_run",
                  payload={"content": "你好", "mode": "agent",
                           "agent_id": "", "bot_id": bot["id"]})
        self.worker.process(job)
        self.assertEqual(job.status, "failed")
        # wu（产品部）对该研发部部门 bot 既不可见也未批准：任一守卫拒绝都合法
        self.assertTrue(
            "尚未被批准" in job.error or "不存在或不属于你" in job.error,
            job.error,
        )


if __name__ == "__main__":
    unittest.main()
