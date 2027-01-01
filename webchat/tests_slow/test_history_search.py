"""L2 history search, owner migration, scope isolation and RAG evidence."""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
from kb.answer import build_prompt, synthesize
from kb.retrieval import ChunkHit, RetrievalResult

from webchat import repository as repo
from webchat.config import ROOT, Settings
from webchat.db import connect, init_db
from webchat.history_search import install_history_search, search_messages
from webchat.main import create_app
from webchat.plugins.rag import answer as rag_answer
from webchat.security import hash_password


class HistorySearchMigrationTest(unittest.TestCase):
    def test_owner_migration_is_idempotent_and_selects_trigram(self):
        class FakeConn:
            is_postgres = True

            def __init__(self):
                self.sql = []

            def execute(self, sql, _params=()):
                self.sql.append(" ".join(sql.split()))
                if "pg_available_extensions" in sql:
                    return SimpleNamespace(fetchall=lambda: [])
                if "pg_attrdef" in sql:
                    value = SimpleNamespace(
                        fetchall=lambda: [{"expression": "to_tsvector('simple', content)"}]
                    )
                    return value
                return SimpleNamespace(fetchall=lambda: [])

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        conn = FakeConn()
        first = install_history_search(conn)
        second = install_history_search(conn)
        self.assertEqual(first, {"strategy": "simple+trigram", "configuration": "simple"})
        self.assertEqual(second, first)
        self.assertTrue(any("CREATE EXTENSION IF NOT EXISTS pg_trgm" in sql for sql in conn.sql))
        self.assertTrue(any("idx_messages_search_vector_gin" in sql for sql in conn.sql))
        self.assertTrue(any("USING GIN (content gin_trgm_ops)" in sql for sql in conn.sql))
        self.assertFalse(any("ALTER TABLE messages" in sql for sql in conn.sql))

    def test_migration_rebuilds_generated_column_for_zhparser(self):
        class FakeConn:
            is_postgres = True

            def __init__(self):
                self.sql = []

            def execute(self, sql, _params=()):
                normalized = " ".join(sql.split())
                self.sql.append(normalized)
                if "pg_ts_config" in normalized:
                    return SimpleNamespace(
                        fetchall=lambda: [{"cfgname": "chinese_zh"}]
                    )
                if "pg_available_extensions" in normalized:
                    return SimpleNamespace(fetchall=lambda: [{"name": "zhparser"}])
                if "pg_attrdef" in normalized:
                    return SimpleNamespace(
                        fetchall=lambda: [{"expression": "to_tsvector('simple', content)"}]
                    )
                return SimpleNamespace(fetchall=lambda: [])

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        conn = FakeConn()
        report = install_history_search(conn)
        self.assertEqual(report["strategy"], "zhparser+trigram")
        self.assertTrue(any("DROP COLUMN search_vector" in sql for sql in conn.sql))
        self.assertTrue(any(
            "ADD COLUMN search_vector tsvector GENERATED ALWAYS AS"
            " (to_tsvector('chinese_zh', content)) STORED" in sql
            for sql in conn.sql
        ))


class HistorySearchScopeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="history-l2-"))
        self.path = self.tmp / "webchat.sqlite3"
        init_db(self.path)
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            self.alice = repo.create_user(conn, username="alice", display_name="A", password_hash="x")
            self.bob = repo.create_user(conn, username="bob", display_name="B", password_hash="x")
            conversation = repo.create_conversation(conn, user_id=self.alice["id"], mode="agent")
            repo.add_message(
                conn,
                conversation_id=conversation["id"],
                user_id=self.alice["id"],
                role="user",
                content="远期锚点：xh-cli deploy --release 2026Q4",
            )
        finally:
            conn.close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _search(self, user_id: str, query: str = "--release 2026Q4", limit: int = 10):
        db = connect(self.path)
        try:
            return search_messages(db, user_id=user_id, query=query, limit=limit)
        finally:
            db.close()

    def test_owner_finds_highlighted_remote_anchor(self):
        hits = self._search(self.alice["id"])
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["source_type"], "history")
        self.assertIn("<mark>--release 2026Q4</mark>", hits[0]["snippet"])
        self.assertIn("xh-cli deploy", hits[0]["snippet"])

    def test_other_user_has_no_results(self):
        self.assertEqual(self._search(self.bob["id"]), [])

    def test_limit_and_exact_match_boundaries(self):
        self.assertEqual(self._search(self.alice["id"], query="missing-anchor"), [])
        self.assertEqual(len(self._search(self.alice["id"], limit=1)), 1)


class HistorySearchApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="history-api-"))
        cls.settings = Settings(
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
        cls.app = create_app(cls.settings)
        conn = sqlite3.connect(cls.settings.db_path)
        conn.row_factory = sqlite3.Row
        try:
            alice = repo.find_user_by_username(conn, "demo")
            bob = repo.create_user(
                conn, username="history-peer", display_name="Peer",
                password_hash=hash_password("peer1234"),
            )
            conversation = repo.create_conversation(conn, user_id=alice["id"], mode="agent")
            repo.add_message(
                conn,
                conversation_id=conversation["id"],
                user_id=alice["id"],
                role="user",
                content="远期细节：审计命令 xh-audit --case 4177",
            )
        finally:
            conn.close()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def login(self, client, username="demo", password="demo1234"):
        resp = client.post("/api/auth/login", json={"username": username, "password": password})
        self.assertEqual(resp.status_code, 200, resp.text)

    def test_history_api_is_private_and_requires_login(self):
        with TestClient(self.app) as client:
            denied = client.get("/api/history/search", params={"q": "xh-audit"})
            self.assertEqual(denied.status_code, 401)
            self.login(client)
            own = client.get("/api/history/search", params={"q": "--case 4177"})
            self.assertEqual(own.status_code, 200, own.text)
            results = own.json()["results"]
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["source_type"], "history")
            self.assertEqual(results[0]["conversation_id"], results[0]["conversation_id"])
            peer = TestClient(self.app)
            with peer:
                self.login(peer, "history-peer", "peer1234")
                other = peer.get("/api/history/search", params={"q": "--case 4177"})
                self.assertEqual(other.status_code, 200)
                self.assertEqual(other.json()["results"], [])
            limited = client.get("/api/history/search", params={"q": "4177", "limit": 1})
            self.assertEqual(len(limited.json()["results"]), 1)


class RagHistoryEvidenceTest(unittest.TestCase):
    def _history(self):
        return [
            {
                "message_id": "msg-history-1",
                "conversation_id": "conv-remote",
                "snippet": "关键命令 <mark>xh-restore --checkpoint 42</mark>",
                "created_at": "2026-12-01T10:00:00+00:00",
                "score": 0.8,
            }
        ]

    def test_prompt_labels_history_separately_from_kb(self):
        kb = ChunkHit(
            chunk_id="chunk-1", doc_id="doc-1", doc_title="运维手册",
            heading_path="恢复", text="知识库恢复流程", score=0.2,
        )
        result = RetrievalResult(query="恢复命令", hits=[kb])
        prompt, citations = build_prompt(
            "恢复命令", result, session_evidence=self._history()
        )
        self.assertIn("KB文档 · 《运维手册》", prompt)
        self.assertIn("历史对话（会话记忆，非KB文档）", prompt)
        self.assertIn("会话记忆（非KB文档）", prompt)
        self.assertEqual([c.source_type for c in citations], ["kb", "history"])
        self.assertEqual(citations[1].doc_id, "conv-remote")

    def test_mock_answer_can_use_history_when_kb_is_empty(self):
        result = RetrievalResult(query="xh-restore --checkpoint 42", hits=[])
        answer = synthesize(
            "xh-restore --checkpoint 42",
            result,
            SimpleNamespace(is_mock=True),
            {},
            session_evidence=self._history(),
        )
        self.assertEqual(answer.mode, "extractive")
        self.assertTrue(any(c.source_type == "history" for c in answer.citations))
        self.assertIn("xh-restore --checkpoint 42", answer.text)

    def test_rag_plugin_passes_session_evidence_to_kb(self):
        captured = {}

        class FakeKB:
            def answer(self, _question, _result, **kwargs):
                captured.update(kwargs)

                class Answer:
                    def to_dict(self):
                        return {"answer": "ok", "citations": []}

                return Answer()

        payload = {
            "question": "恢复命令",
            "result": {"hits": []},
            "kb": FakeKB(),
            "history": [],
            "memories": [],
            "session_evidence": self._history(),
        }
        rag_answer(payload)
        self.assertEqual(captured["session_evidence"], self._history())


if __name__ == "__main__":
    unittest.main()
