"""Tests for SQL profile aggregation and the transparent profile API."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from webchat import repository as repo
from webchat.config import ROOT, Settings
from webchat.db import connect, init_db
from webchat.main import create_app
from webchat.user_profile import (
    UserProfiler,
    get_profile_aggregate,
    weighted_profile_confidence,
)
from webchat.user_memory import UserMemoryService


class CitedProfileChat:
    model = "profile-test-model"

    def complete(self, _system: str, user: str, **_kwargs):
        ids: list[str] = []
        payload = json.loads(user)
        for line in str(payload.get("active_memories") or "").splitlines():
            if line.strip():
                row = json.loads(line)
                ids.append(row["id"])
        # Keep the reply deterministic and within the hard 3-5 sentence rule;
        # after a deletion it may reuse remaining evidence to keep three sentences.
        if len(ids) >= 3:
            citations = ids[:3]
        else:
            selected = ids or ["missing"]
            citations = selected + [selected[0]] * (3 - len(selected))
        return json.dumps(
            {
                "sentences": [
                    {"text": f"用户偏好来自证据 {item}。", "memory_ids": [item]}
                    for item in citations
                ]
            },
            ensure_ascii=False,
        )


class UserProfileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="user-profile-test-"))
        self.db = self.tmp / "webchat.sqlite3"
        init_db(self.db)
        conn = connect(self.db)
        try:
            self.user = repo.create_user(
                conn, username="profile", display_name="Profile", password_hash="x"
            )
            self.other = repo.create_user(
                conn, username="other", display_name="Other", password_hash="x"
            )
        finally:
            conn.close()
        self.memory = UserMemoryService(self.db)
        self.profiler = UserProfiler(
            self.db, memory_service=self.memory, chat=CitedProfileChat()
        )

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _conversation_and_messages(self):
        now = "2026-12-01T09:30:00+00:00"
        conn = connect(self.db)
        try:
            with conn:
                conn.execute(
                    "INSERT INTO conversations(id, user_id, title, mode, kb_id,"
                    " created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
                    ("conv-profile", self.user["id"], "Profile conversation", "rag", "product", now, now),
                )
                conn.execute(
                    "INSERT INTO messages(id, conversation_id, user_id, role,"
                    " content, created_at) VALUES(?,?,?,?,?,?)",
                    ("msg-profile", "conv-profile", self.user["id"], "user", "帮我检索北极星发布流程", now),
                )
                conn.execute(
                    "INSERT INTO pi_usage_events(id, user_id, conversation_id,"
                    " total_tokens, cost_total, created_at) VALUES(?,?,?,?,?,?)",
                    ("usage-profile", self.user["id"], "conv-profile", 1200, 0.12, now),
                )
        finally:
            conn.close()

    def test_aggregate_preferences_and_memory_metrics(self):
        self.memory.remember(
            self.user["id"],
            kind="preference",
            content="我偏好简洁回答",
            subject="用户",
            predicate="output_style",
            object_text="简洁回答",
            importance=0.9,
            confidence=0.8,
        )
        aggregate = get_profile_aggregate(
            self.db,
            self.user["id"],
            memory_service=self.memory,
        )
        self.assertEqual(aggregate["preferences"]["output_style"], "简洁回答")
        self.assertEqual(aggregate["memory"]["memory_count"], 1)
        self.assertEqual(aggregate["memory"]["weighted_confidence"], 0.72)

    def test_behavior_inference_is_opt_in(self):
        self._conversation_and_messages()
        off = get_profile_aggregate(self.db, self.user["id"])
        self.assertNotIn("top_topics", off)
        self.assertNotIn("monthly_usage", off)
        self.assertNotIn("active_hours", off)
        self.assertNotIn("interaction_modes", off)
        on = get_profile_aggregate(self.db, self.user["id"], behavior_opt_in=True)
        self.assertEqual(on["interaction_modes"], {"rag": 1})
        self.assertEqual(on["monthly_usage"][0]["total_tokens"], 1200)
        self.assertEqual(on["active_hours"][0]["hour"], "09")
        self.assertTrue(any("北极" in item["topic"] for item in on["top_topics"]))

    def test_summary_has_valid_citations_and_sources(self):
        self.memory.extract_and_remember(self.user["id"], "我偏好简洁回答")
        self.memory.extract_and_remember(self.user["id"], "我偏好中文回答")
        self.memory.extract_and_remember(self.user["id"], "请记住：项目代号北极星")
        refreshed = self.profiler.refresh(self.user["id"])
        self.assertIsNotNone(refreshed)
        self.assertEqual(len(refreshed["sentences"]), 3)
        self.assertTrue(all(sentence["memory_ids"] for sentence in refreshed["sentences"]))
        self.assertEqual(
            set(refreshed["sources"]),
            {row["id"] for row in self.memory.list(self.user["id"])},
        )
        payload = self.profiler.payload(self.user["id"])
        self.assertEqual({item["id"] for item in payload["memory_entries"]}, set(refreshed["sources"]))

    def test_weighted_confidence_uses_importance_times_confidence_and_time(self):
        now = datetime.now(timezone.utc)
        recent = {"importance": 0.8, "confidence": 0.8, "updated_at": now.isoformat()}
        old = {
            "importance": 0.8,
            "confidence": 0.8,
            "updated_at": (now - timedelta(days=90)).isoformat(),
        }
        self.assertLess(weighted_profile_confidence([old]), 0.4)
        self.assertEqual(weighted_profile_confidence([recent]), 0.64)

    def test_soft_deleted_memory_is_refreshed_out(self):
        self.memory.extract_and_remember(self.user["id"], "我偏好简洁回答")
        self.memory.extract_and_remember(self.user["id"], "我偏好中文回答")
        self.memory.extract_and_remember(self.user["id"], "请记住：项目代号北极星")
        self.profiler.refresh(self.user["id"])
        deleted_id = self.memory.list(self.user["id"])[0]["id"]
        deleted_content = self.memory.snapshot(deleted_id)["content"]
        self.assertIsNotNone(self.profiler.delete_memory(self.user["id"], deleted_id))
        refreshed = self.profiler.refresh(self.user["id"])
        self.assertIsNotNone(refreshed)
        self.assertNotIn(deleted_id, refreshed["sources"])
        self.assertNotIn(deleted_content, refreshed["summary"])
        self.assertFalse(any(item == deleted_id for item in refreshed["sentences"][0]["memory_ids"]))
        conn = connect(self.db)
        try:
            row = conn.execute(
                "SELECT status, valid_to FROM user_memories WHERE id=?", (deleted_id,)
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["status"], "archived")
        self.assertTrue(row["valid_to"])

    def test_profile_memory_delete_is_owner_scoped(self):
        own = self.memory.remember(self.user["id"], kind="fact", content="我的私有事实")
        foreign = self.memory.remember(self.other["id"], kind="fact", content="他人的私有事实")
        self.assertIsNotNone(self.profiler.delete_memory(self.user["id"], own["id"]))
        self.assertIsNone(self.profiler.delete_memory(self.user["id"], foreign["id"]))
        conn = connect(self.db)
        try:
            own_row = conn.execute(
                "SELECT status FROM user_memories WHERE id=?", (own["id"],)
            ).fetchone()
            foreign_row = conn.execute(
                "SELECT status FROM user_memories WHERE id=?", (foreign["id"],)
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(own_row["status"], "archived")
        self.assertEqual(foreign_row["status"], "active")

    def test_lazy_refresh_is_triggered_at_five_active_memories(self):
        for text in (
            "我偏好简洁回答",
            "我偏好中文回答",
            "我偏好用列表展示",
            "请记住：发布流程",
            "请记住：值班规范",
        ):
            self.memory.extract_and_remember(self.user["id"], text)
        refreshed = self.profiler.get(self.user["id"], refresh_if_due=True)
        self.assertIsNotNone(refreshed)
        self.assertTrue(refreshed["sentences"])

    def test_invalid_llm_reply_fails_soft(self):
        self.memory.remember(self.user["id"], kind="fact", content="有效证据一")
        profiler = UserProfiler(
            self.db,
            memory_service=self.memory,
            chat=type("BadChat", (), {"model": "bad", "complete": lambda *args, **kwargs: "not json"})(),
        )
        self.assertIsNone(profiler.refresh(self.user["id"]))
        self.assertIsNone(profiler.get(self.user["id"]))


class ProfileApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="user-profile-api-"))
        cls.app = create_app(
            Settings(
                root=ROOT,
                data_dir=cls.tmp,
                db_path=cls.tmp / "webchat.sqlite3",
                kb_path=cls.tmp / "kb.sqlite3",
                kb_config_path=ROOT / "kb.config.json",
                knowledge_dir=ROOT / "knowledge",
                static_dir=ROOT / "static",
                agent_url=None,
                agent_token=None,
                agent_timeout=10,
                session_days=7,
                secure_cookie=False,
                kb_provider="mock",
                seed_demo_users=True,
            )
        )

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def login(self, client: TestClient, username: str = "demo", password: str = "demo1234"):
        response = client.post(
            "/api/auth/login", json={"username": username, "password": password}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["user"]

    def test_profile_api_is_authenticated_and_only_own(self):
        with TestClient(self.app) as client:
            self.assertEqual(client.get("/api/profile").status_code, 401)
            demo = self.login(client)
            demo_profile = client.get("/api/profile")
            self.assertEqual(demo_profile.status_code, 200)
            self.assertEqual(demo_profile.json()["aggregate"]["user_id"], demo["id"])
            self.assertFalse(demo_profile.json()["behavior_opt_in"])
            self.assertIn("禁止绩效", demo_profile.json()["compliance"]["prohibited_uses"])
            admin = self.login(client, "admin", "admin1234")
            admin_profile = client.get("/api/profile")
            self.assertEqual(admin_profile.status_code, 200)
            self.assertEqual(admin_profile.json()["aggregate"]["user_id"], admin["id"])

    def test_profile_delete_is_soft_and_permission_scoped(self):
        with TestClient(self.app) as client:
            self.login(client)
            created = client.post(
                "/api/memories",
                json={"kind": "fact", "content": "画像删除测试", "importance": 0.8},
            )
            memory_id = created.json()["memory"]["id"]
            self.login(client, "admin", "admin1234")
            denied = client.delete(f"/api/profile/memory/{memory_id}")
            self.assertEqual(denied.status_code, 404)
            self.login(client)
            deleted = client.delete(f"/api/profile/memory/{memory_id}")
            self.assertEqual(deleted.status_code, 200, deleted.text)
            self.assertNotIn(memory_id, deleted.json()["sources"])
            alice = self.login(client, "alice", "alice1234")
            foreign = client.get("/api/profile")
            self.assertEqual(foreign.json()["aggregate"]["user_id"], alice["id"])

    def test_behavior_opt_in_api_boundary(self):
        with TestClient(self.app) as client:
            self.login(client)
            enabled = client.post("/api/profile/behavior-opt-in", json={"enabled": True})
            self.assertEqual(enabled.status_code, 200, enabled.text)
            self.assertTrue(enabled.json()["behavior_opt_in"])
            disabled = client.post("/api/profile/behavior-opt-in", json={"enabled": False})
            self.assertEqual(disabled.status_code, 200)
            self.assertFalse(disabled.json()["behavior_opt_in"])

    def test_profile_ui_entry_is_served(self):
        with TestClient(self.app) as client:
            page = client.get("/")
            self.assertIn('id="profile-btn"', page.text)
            js = client.get("/static/app.js")
            self.assertIn("openProfilePanel", js.text)
            self.assertIn("禁止用于绩效", js.text)


if __name__ == "__main__":
    unittest.main()
