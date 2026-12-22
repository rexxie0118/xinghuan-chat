from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from webchat.db import init_db
from webchat.pi_report import report


class PiReportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pi-report-"))
        self.db = self.tmp / "webchat.sqlite3"
        init_db(self.db)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_aggregates_usage_without_prompt_output(self):
        from webchat.pi_usage import PiUsageStore

        store = PiUsageStore(self.db)
        store.record(
            user_id="u1", conversation_id="c1", input_tokens=100,
            output_tokens=10, cache_read_tokens=40, cache_write_tokens=5,
            total_tokens=115, cost_total=0.12,
        )
        store.record(
            user_id="u2", conversation_id="c2", input_tokens=1,
            output_tokens=2, total_tokens=3, cost_total=0.01,
        )
        result = report(str(self.db), window_hours=24)
        self.assertEqual(result["backend"], "sqlite")
        self.assertEqual(result["totals"]["runs"], 2)
        self.assertEqual(result["totals"]["total_tokens"], 118)
        self.assertAlmostEqual(result["totals"]["cost_total"], 0.13)
        self.assertEqual(result["users"][0]["user_id"], "u1")
        for row in result["users"]:
            self.assertNotIn("prompt", row)
            self.assertNotIn("output_text", row)

    def test_user_filter_and_nonzero_window(self):
        from webchat.pi_usage import PiUsageStore

        PiUsageStore(self.db).record(user_id="u1", conversation_id="c1", total_tokens=7)
        result = report(str(self.db), window_hours=1, user_id="u1")
        self.assertEqual(result["totals"]["total_tokens"], 7)
        self.assertEqual(result["users"], [{"user_id": "u1", "runs": 1, "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "total_tokens": 7, "cost_total": 0.0, "first_run_at": result["users"][0]["first_run_at"], "last_run_at": result["users"][0]["last_run_at"]}])


if __name__ == "__main__":
    unittest.main()
