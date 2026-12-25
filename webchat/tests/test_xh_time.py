"""Tests for the standalone Asia/Shanghai time CLI, including edge dates."""

from __future__ import annotations

import importlib.util
import unittest
from importlib.machinery import SourceFileLoader
from datetime import date
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "xh-time"
loader = SourceFileLoader("xh_time_under_test", str(SCRIPT))
spec = importlib.util.spec_from_loader(loader.name, loader)
xh_time = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(xh_time)


class XhTimeTest(unittest.TestCase):
    def test_fixed_timezone(self):
        self.assertEqual(xh_time.TZ.key, "Asia/Shanghai")

    def test_weekday_and_diff(self):
        self.assertEqual(xh_time._weekday(date(2024, 2, 29)), "星期四")
        self.assertEqual(xh_time._weekday(date(2024, 12, 31)), "星期二")
        self.assertEqual(xh_time._parse_date("2024-02-29"), date(2024, 2, 29))
        self.assertEqual(
            (date(2024, 3, 1) - date(2024, 2, 29)).days,
            1,
        )

    def test_plus_day_and_week_preserve_weekday(self):
        self.assertEqual(xh_time.plus_duration(date(2024, 2, 28), "1d"), date(2024, 2, 29))
        self.assertEqual(xh_time.plus_duration(date(2024, 2, 22), "1w"), date(2024, 2, 29))

    def test_plus_month_clamps_leap_and_normal_month_ends(self):
        self.assertEqual(xh_time.plus_duration(date(2023, 1, 31), "1m"), date(2023, 2, 28))
        self.assertEqual(xh_time.plus_duration(date(2024, 1, 31), "1m"), date(2024, 2, 29))
        self.assertEqual(xh_time.plus_duration(date(2024, 1, 31), "13m"), date(2025, 2, 28))
        self.assertEqual(xh_time.plus_duration(date(2024, 4, 30), "1m"), date(2024, 5, 30))
        self.assertEqual(xh_time.plus_duration(date(2024, 1, 30), "1m"), date(2024, 2, 29))
        self.assertEqual(xh_time.plus_duration(date(2024, 2, 29), "12m"), date(2025, 2, 28))

    def test_plus_month_increment_keeps_original_day_after_clamp(self):
        self.assertEqual(xh_time.plus_duration(date(2024, 1, 31), "2m"), date(2024, 3, 31))
        self.assertEqual(xh_time.plus_duration(date(2024, 4, 30), "2m"), date(2024, 6, 30))

    def test_invalid_duration_and_date(self):
        with self.assertRaises(ValueError):
            xh_time.plus_duration(date(2024, 1, 1), "0d")
        with self.assertRaises(ValueError):
            xh_time.plus_duration(date(2024, 1, 1), "1x")
        with self.assertRaises(ValueError):
            xh_time._parse_date("2023-02-29")


if __name__ == "__main__":
    unittest.main()
