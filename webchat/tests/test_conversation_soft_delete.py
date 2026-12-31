"""Soft-delete (tombstone) semantics for conversations — P5 truth layer.

``repo.delete_conversation`` must never issue a physical DELETE. It flips the
conversation to ``status='deleted'`` and stamps ``deleted_at``, so the
conversation disappears from every read path while messages, summaries and
memories keep their provenance untouched.
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from webchat import repository as repo
from webchat.db import connect, init_db
from webchat.history_search import search_messages
from webchat.user_memory import UserMemoryService


class ConversationSoftDeleteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="conv-tombstone-"))
        self.db_path = self.tmp / "webchat.sqlite3"
        init_db(self.db_path)
        conn = connect(self.db_path)
        try:
            self.user = repo.create_user(
                conn, username="tombstone", display_name="Tombstone", password_hash="x"
            )
            self.other = repo.create_user(
                conn, username="peer", display_name="Peer", password_hash="x"
            )
            self.conversation = repo.create_conversation(
                conn, user_id=self.user["id"], mode="agent"
            )
            self.message = repo.add_message(
                conn,
                conversation_id=self.conversation["id"],
                user_id=self.user["id"],
                role="user",
                content="远期锚点：xh-audit --case 4177",
            )
            with conn:
                conn.execute(
                    "INSERT INTO conversation_summaries(conversation_id, summary,"
                    " key_items, model, created_at, stale) VALUES(?,?,?,?,?,0)",
                    (
                        self.conversation["id"],
                        "项目代号北极星",
                        "[]",
                        "test",
                        self.message["created_at"],
                    ),
                )
        finally:
            conn.close()
        self.service = UserMemoryService(self.db_path)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_delete_is_tombstone_not_physical_delete(self):
        conn = connect(self.db_path)
        try:
            ok = repo.delete_conversation(
                conn, conversation_id=self.conversation["id"], user_id=self.user["id"]
            )
            self.assertTrue(ok)
            row = conn.execute(
                "SELECT status, deleted_at FROM conversations WHERE id=?",
                (self.conversation["id"],),
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "deleted")
        self.assertTrue(row["deleted_at"])

    def test_deleted_conversation_hidden_from_list_and_get(self):
        conn = connect(self.db_path)
        try:
            self.assertEqual(len(repo.list_conversations(conn, self.user["id"])), 1)
            self.assertTrue(
                repo.delete_conversation(
                    conn, conversation_id=self.conversation["id"], user_id=self.user["id"]
                )
            )
            self.assertEqual(repo.list_conversations(conn, self.user["id"]), [])
            self.assertIsNone(
                repo.get_conversation(
                    conn, conversation_id=self.conversation["id"], user_id=self.user["id"]
                )
            )
            # The raw row survives — no cascade fired.
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM conversations WHERE id=?",
                (self.conversation["id"],),
            ).fetchone()
            self.assertEqual(int(row["c"]), 1)
        finally:
            conn.close()

    def test_messages_survive_and_are_hidden_from_search_and_context(self):
        conn = connect(self.db_path)
        try:
            self.assertTrue(
                repo.delete_conversation(
                    conn, conversation_id=self.conversation["id"], user_id=self.user["id"]
                )
            )
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM messages WHERE conversation_id=?",
                (self.conversation["id"],),
            ).fetchone()
            self.assertEqual(int(count["c"]), 1)
            self.assertEqual(
                repo.list_messages(
                    conn, conversation_id=self.conversation["id"], user_id=self.user["id"]
                ),
                [],
            )
            self.assertEqual(
                repo.conversation_context(
                    conn, conversation_id=self.conversation["id"], user_id=self.user["id"]
                ),
                [],
            )
            hits = search_messages(conn, user_id=self.user["id"], query="--case 4177")
        finally:
            conn.close()
        self.assertEqual(hits, [])

    def test_summary_and_memory_provenance_survive_soft_delete(self):
        memory = self.service.remember(
            self.user["id"],
            kind="fact",
            content="项目代号北极星",
            subject="项目",
            predicate="代号",
            object_text="北极星",
            source_conversation_id=self.conversation["id"],
            source_message_id=self.message["id"],
        )
        conn = connect(self.db_path)
        try:
            self.assertTrue(
                repo.delete_conversation(
                    conn, conversation_id=self.conversation["id"], user_id=self.user["id"]
                )
            )
            summary = conn.execute(
                "SELECT * FROM conversation_summaries WHERE conversation_id=?",
                (self.conversation["id"],),
            ).fetchone()
        finally:
            conn.close()

        memories = self.service.list(self.user["id"])
        kept = next(item for item in memories if item["id"] == memory["id"])
        self.assertEqual(kept["source_conversation_id"], self.conversation["id"])
        self.assertEqual(kept["source_message_id"], self.message["id"])
        self.assertEqual(kept["content"], "项目代号北极星")

        self.assertIsNotNone(summary)
        self.assertEqual(summary["summary"], "项目代号北极星")

    def test_delete_scoped_by_user_and_unknown_returns_false(self):
        conn = connect(self.db_path)
        try:
            self.assertFalse(
                repo.delete_conversation(
                    conn, conversation_id="conv-missing", user_id=self.user["id"]
                )
            )
            # Another user cannot tombstone this conversation.
            self.assertFalse(
                repo.delete_conversation(
                    conn, conversation_id=self.conversation["id"], user_id=self.other["id"]
                )
            )
            self.assertIsNotNone(
                repo.get_conversation(
                    conn, conversation_id=self.conversation["id"], user_id=self.user["id"]
                )
            )
        finally:
            conn.close()

    def test_repository_never_physically_deletes_conversations(self):
        source = Path(repo.__file__).read_text(encoding="utf-8")
        self.assertNotIn("DELETE FROM conversations", source)


if __name__ == "__main__":
    unittest.main()
