"""Optional PG smoke test. Set WEBCHAT_TEST_PG_URL to a disposable database."""
from __future__ import annotations

import os
import unittest
import uuid
from pathlib import Path


@unittest.skipUnless(os.getenv("WEBCHAT_TEST_PG_URL"), "WEBCHAT_TEST_PG_URL not configured")
class PostgresSmokeTest(unittest.TestCase):
    def test_dual_dialect_connection_and_pi_usage_write(self):
        from webchat.db import connect, init_db
        from webchat.pi_report import report
        from webchat.pi_usage import PiUsageStore

        dsn = os.environ["WEBCHAT_TEST_PG_URL"]
        init_db(Path("unused.sqlite3"))
        conn = connect(Path("unused.sqlite3"))
        try:
            self.assertTrue(getattr(conn, "is_postgres", False))
        finally:
            conn.close()
        store = PiUsageStore(os.environ["WEBCHAT_TEST_PG_URL"])
        marker = "smoke-" + uuid.uuid4().hex
        store.record(
            user_id="pg-smoke", conversation_id=marker, total_tokens=3,
            cost_total=0.001, request_id=marker,
        )
        result = report(dsn, window_hours=1, user_id="pg-smoke")
        self.assertEqual(result["backend"], "postgres")
        self.assertEqual(result["totals"]["total_tokens"], 3)
        conn = connect(Path("unused.sqlite3"))
        try:
            conn.execute(
                "DELETE FROM pi_usage_events WHERE user_id=? AND conversation_id=?",
                ("pg-smoke", marker),
            )
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
