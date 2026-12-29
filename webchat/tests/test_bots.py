"""Tests for resident bots (persona + state + approval-gated scripts)."""
from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from webchat.bots import BotError, BotStore, skill_body, skill_meta, validate_payload
from webchat.db import init_db


def _user(uid: str, role: str = "member", department: str = "研发部") -> dict:
    return {"id": uid, "role": role, "department": department}


class BotStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bots-test-"))
        self.db = self.tmp / "webchat.sqlite3"
        init_db(self.db)
        self.store = BotStore(self.db)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_personal_bot_active_immediately(self):
        bot = self.store.create(_user("u1"), name="小助手", persona="你是个温柔的助手")
        self.assertEqual(bot["status"], "active")
        self.assertEqual(bot["scope"], "personal")
        self.assertEqual(bot["script_status"], "none")
        self.assertEqual(bot["state"], {})

    def test_persona_required(self):
        with self.assertRaises(BotError):
            self.store.create(_user("u1"), name="x", persona="  ")

    def test_script_approval_flow_personal(self):
        bot = self.store.create(
            _user("u1"),
            name="脚本助手",
            persona="执行脚本",
            script_path="personal/u1/run.py",
        )
        self.assertEqual(bot["script_status"], "pending")
        # owner self-approves
        bot = self.store.approve_scripts(bot["id"], _user("u1"))
        self.assertEqual(bot["script_status"], "approved")
        # a different member cannot approve someone else's personal bot
        other = self.store.create(
            _user("u2"), name="别人的", persona="x", script_path="personal/u2/a.py"
        )
        with self.assertRaises(BotError):
            self.store.approve_scripts(other["id"], _user("u1"))

    def test_update_script_resets_approval(self):
        bot = self.store.create(
            _user("u1"), name="s", persona="x", script_path="personal/u1/a.py"
        )
        bot = self.store.approve_scripts(bot["id"], _user("u1"))
        self.assertEqual(bot["script_status"], "approved")
        bot = self.store.update(bot["id"], _user("u1"), script_path="personal/u1/b.py")
        self.assertEqual(bot["script_status"], "pending")

    def test_department_bot_requires_approval(self):
        bot = self.store.create(
            _user("u1", role="member", department="研发部"),
            name="部门助手", persona="部门人设", scope="department",
        )
        self.assertEqual(bot["status"], "pending")
        with self.assertRaises(BotError):
            self.store.approve(bot["id"], _user("u1", role="member", department="研发部"))
        with self.assertRaises(BotError):
            self.store.approve(bot["id"], _user("m2", role="manager", department="人事部"))
        bot = self.store.approve(
            bot["id"], _user("m1", role="manager", department="研发部")
        )
        self.assertEqual(bot["status"], "active")

    def test_org_bot_admin_only(self):
        with self.assertRaises(BotError):
            self.store.create(_user("u1"), name="公司助手", persona="x", scope="org")
        bot = self.store.create(
            _user("admin1", role="admin"), name="公司助手", persona="x", scope="org"
        )
        self.assertEqual(bot["status"], "pending")
        with self.assertRaises(BotError):
            self.store.approve(bot["id"], _user("m1", role="manager"))
        bot = self.store.approve(bot["id"], _user("admin1", role="admin"))
        self.assertEqual(bot["status"], "active")

    def test_visibility(self):
        self.store.create(_user("u1"), name="我的", persona="x")
        dept = self.store.create(
            _user("m1", role="manager", department="研发部"),
            name="部门共享", persona="x", scope="department",
        )
        self.store.approve(dept["id"], _user("m1", role="manager", department="研发部"))
        org = self.store.create(
            _user("admin1", role="admin"), name="全公司", persona="x", scope="org"
        )
        self.store.approve(org["id"], _user("admin1", role="admin"))

        names = {b["name"] for b in self.store.list_for(_user("u1", department="研发部"))}
        self.assertEqual(names, {"我的", "部门共享", "全公司"})
        names_hr = {b["name"] for b in self.store.list_for(_user("u3", department="人事部"))}
        self.assertEqual(names_hr, {"全公司"})

    def test_state_roundtrip(self):
        bot = self.store.create(_user("u1"), name="s", persona="x")
        self.store.set_state(bot["id"], {"项目": "北极星", "进度": "方案设计"})
        refreshed = self.store.get(bot["id"])
        self.assertEqual(refreshed["state"], {"项目": "北极星", "进度": "方案设计"})

    def test_validate_payload(self):
        payload = validate_payload(name="a", persona="人设", script_path="personal/u1/a.py")
        self.assertEqual(payload["script_path"], "personal/u1/a.py")

    def test_skill_md_stored_and_parsed(self):
        md = "---\nentrypoint: run.py\ntimeout: 15\n---\n# 职责\n值守"
        bot = self.store.create(
            _user("u1"), name="值守bot", persona="人设", skill_md=md,
        )
        self.assertEqual(bot["skill_md"], md)
        meta = skill_meta(md)
        self.assertEqual(meta["entrypoint"], "run.py")
        self.assertEqual(meta["timeout"], "15")
        self.assertEqual(skill_body(md), "# 职责\n值守")


if __name__ == "__main__":
    unittest.main()
