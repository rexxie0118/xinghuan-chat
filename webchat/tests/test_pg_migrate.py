"""Tests for the SQLite -> PostgreSQL migration planner/copy loop."""
from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from webchat import repository as repo
from webchat.db import PgConnection, init_db
from webchat.pg_migrate import (
    TABLES,
    _insert_sql,
    _source_plan,
    _verify_table,
    migrate,
)


class PgMigrateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pg-migrate-test-"))
        self.db = self.tmp / "webchat.sqlite3"
        init_db(self.db)
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            user = repo.create_user(
                conn, username="migrate", display_name="M", password_hash="x"
            )
            conversation = repo.create_conversation(conn, user_id=user["id"], mode="rag")
            repo.add_message(
                conn,
                conversation_id=conversation["id"],
                user_id=user["id"],
                role="user",
                content="迁移测试",
            )
        finally:
            conn.close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_pg_context_commits_without_closing(self):
        class Raw:
            def __init__(self):
                self.commits = 0
                self.closes = 0
                self.rollbacks = 0

            def commit(self):
                self.commits += 1

            def rollback(self):
                self.rollbacks += 1

            def close(self):
                self.closes += 1

        raw = Raw()
        conn = object.__new__(PgConnection)
        conn._raw = raw
        with conn:
            pass
        self.assertEqual(raw.commits, 1)
        self.assertEqual(raw.closes, 0)
        try:
            with conn:
                raise RuntimeError("rollback")
        except RuntimeError:
            pass
        self.assertEqual(raw.rollbacks, 1)
        self.assertEqual(raw.closes, 0)

    def test_dry_run_plan_covers_all_tables(self):
        report = migrate(self.db, "", dry_run=True)
        names = {item["table"] for item in report["tables"]}
        self.assertEqual(names, {table for table, _ in TABLES})
        memory_plan = next(item for item in report["tables"] if item["table"] == "user_memories")
        self.assertIn("scope", memory_plan["columns"] if isinstance(memory_plan["columns"], list) else [])
        self.assertTrue(report["dry_run"])

    def test_plan_includes_runtime_metering_and_attachment_tables(self):
        names = {table for table, _ in TABLES}
        self.assertIn("pi_usage_events", names)
        self.assertIn("pi_escalations", names)
        self.assertIn("memory_attachments", names)

    def test_verify_matches_exact_rows_and_content(self):
        sqlite = sqlite3.connect(self.db)
        sqlite.row_factory = sqlite3.Row
        try:
            source_rows = [dict(row) for row in sqlite.execute("SELECT * FROM users").fetchall()]
        finally:
            sqlite.close()
        columns = list(source_rows[0])

        class Cursor:
            def __init__(self, value):
                self.value = value

            def fetchone(self):
                return self.value

            def fetchall(self):
                return self.value

            def __iter__(self):
                return iter(self.value)

        class Dest:
            def __init__(self, rows):
                self.rows = rows

            def execute(self, _sql, _params=()):
                if _sql.startswith("SELECT COUNT(*)"):
                    return Cursor(self.rows[0])
                return Cursor(self.rows[1])

            def close(self):
                pass

        verified = _verify_table(
            Dest([{"c": len(source_rows)}, source_rows]),
            table="users", primary_key="id", columns=columns,
            source_rows=source_rows,
        )
        self.assertEqual(verified["rows"], len(source_rows))
        self.assertEqual(verified["source_sha256"], verified["destination_sha256"])
        with self.assertRaisesRegex(RuntimeError, "row count mismatch"):
            _verify_table(
                Dest([{"c": len(source_rows) + 1}, source_rows]),
                table="users", primary_key="id", columns=columns,
                source_rows=source_rows,
            )

    def test_insert_sql_uses_postgres_upsert(self):
        sql = _insert_sql("users", ["id", "username"], "id", "upsert")
        self.assertIn("ON CONFLICT(id) DO UPDATE", sql)
        self.assertIn("excluded.username", sql)
        skip = _insert_sql("users", ["id", "username"], "id", "skip")
        self.assertIn("DO NOTHING", skip)

    def test_copy_loop_uses_destination(self):
        class Cursor:
            rowcount = 1

        class FakeDest:
            def __init__(self, *_args, **_kwargs):
                self.sql = []

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def execute(self, sql, params=()):
                self.sql.append((sql, params))
                return Cursor()

            def close(self):
                pass

        fake = FakeDest()
        with patch("webchat.pg_migrate.PgConnection", return_value=fake), patch(
            "webchat.pg_migrate.init_db"
        ):
            report = migrate(
                self.db, "postgresql://secret@example/db", mode="skip",
                skip_app_grants=True,
            )
        self.assertFalse(report["dry_run"])
        self.assertGreaterEqual(report["total_rows"], 3)
        self.assertTrue(any("INSERT INTO users" in sql for sql, _ in fake.sql))
        self.assertIn("users", {item["table"] for item in report["tables"]})

    def test_migration_applies_schema_wide_app_grants(self):
        class Cursor:
            rowcount = 1

        class FakeDest:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def execute(self, _sql, _params=()):
                return Cursor()

            def close(self):
                pass

        grants = {"created": False, "role": "xinghuan_app", "statements": 6}
        with patch("webchat.pg_migrate.PgConnection", return_value=FakeDest()), patch(
            "webchat.pg_migrate.init_db"
        ), patch("webchat.pg_migrate.setup_app_role", return_value=grants) as setup:
            report = migrate(
                self.db, "postgresql://owner@example/db", mode="skip",
                app_role="xinghuan_app", owner_role="xinghuan",
            )
        setup.assert_called_once_with(
            setup.call_args.args[0],
            app_role="xinghuan_app",
            owner_role="xinghuan",
            create_password_env=setup.call_args.kwargs["create_password_env"],
        )
        self.assertEqual(report["app_grants"], grants)


if __name__ == "__main__":
    unittest.main()
