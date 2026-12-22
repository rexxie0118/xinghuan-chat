"""Preference dimension extraction, lifecycle, and recall tests."""
from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from webchat import repository as repo
from webchat.db import connect, init_db
from webchat.user_memory import PREFERENCE_DIMENSIONS, UserMemoryService, extract_candidates


class PreferenceDimensionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pref-dimensions-"))
        self.db = self.tmp / "webchat.sqlite3"
        init_db(self.db)
        conn = connect(self.db)
        try:
            self.user = repo.create_user(
                conn, username="pref_dimensions", display_name="P", password_hash="x"
            )
        finally:
            conn.close()
        self.service = UserMemoryService(self.db)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_dimension_whitelist(self):
        self.assertEqual(
            PREFERENCE_DIMENSIONS,
            {
                "output_style",
                "language",
                "address",
                "detail_level",
                "format",
                "tools_pref",
                "general",
            },
        )

    def test_extract_candidates_maps_preference_dimensions(self):
        cases = {
            "我偏好简洁回答": ("output_style", 0.8),
            "我偏好中文回答": ("language", 0.8),
            "我偏好深入的技术细节": ("detail_level", 0.8),
            "我偏好用列表展示": ("format", 0.8),
            "我偏好使用联网搜索": ("tools_pref", 0.8),
            "以后请叫我晓晓": ("address", 0.8),
            "我偏好随缘": ("general", 0.4),
        }
        for text, (dimension, importance) in cases.items():
            with self.subTest(text=text):
                candidates = extract_candidates(text)
                self.assertEqual(len(candidates), 1)
                candidate = candidates[0]
                self.assertEqual(candidate["kind"], "preference")
                self.assertEqual(candidate["subject"], "用户")
                self.assertEqual(candidate["predicate"], dimension)
                self.assertEqual(candidate["importance"], importance)

    def test_same_dimension_supersedes(self):
        first = self.service.extract_and_remember(self.user["id"], "我偏好简洁回答")[0]
        second = self.service.extract_and_remember(self.user["id"], "我偏好详细回答")[0]
        self.assertEqual(first["snapshot"]["predicate"], "output_style")
        self.assertEqual(second["status"], "superseded")
        self.assertEqual(first["id"], second["superseded"][0])
        active = self.service.list(self.user["id"])
        self.assertEqual(len(active), 1)
        self.assertIn("详细回答", active[0]["content"])
        self.assertEqual(active[0]["predicate"], "output_style")

    def test_cross_dimension_preferences_coexist(self):
        style = self.service.extract_and_remember(self.user["id"], "我偏好简洁回答")[0]
        language = self.service.extract_and_remember(self.user["id"], "我偏好中文回答")[0]
        self.assertEqual(style["status"], "created")
        self.assertEqual(language["status"], "created")
        active = self.service.list(self.user["id"])
        self.assertEqual(len(active), 2)
        self.assertEqual({row["predicate"] for row in active}, {"output_style", "language"})
        self.assertEqual(self.service.get_preference(self.user["id"], "output_style"), "简洁回答")
        self.assertEqual(self.service.get_preference(self.user["id"], "language"), "中文回答")

    def test_general_preference_has_low_authority(self):
        result = self.service.extract_and_remember(self.user["id"], "我偏好随缘")[0]
        self.assertEqual(result["snapshot"]["predicate"], "general")
        self.assertEqual(result["snapshot"]["importance"], 0.4)
        self.assertEqual(self.service.get_preference(self.user["id"], "general"), "随缘")

    def test_get_preference_returns_latest_active_value(self):
        self.service.extract_and_remember(self.user["id"], "我偏好简洁回答")
        self.service.extract_and_remember(self.user["id"], "我偏好详细回答")
        self.service.extract_and_remember(self.user["id"], "我偏好中文回答")
        self.assertEqual(self.service.get_preference(self.user["id"], "output_style"), "详细回答")
        self.assertIsNone(self.service.get_preference(self.user["id"], "format"))
        with self.assertRaises(ValueError):
            self.service.get_preference(self.user["id"], "secret_dimension")

    def test_recall_annotates_preference_dimension(self):
        self.service.extract_and_remember(self.user["id"], "我偏好简洁回答")
        recalled = self.service.recall(self.user["id"], "请回答", user=repo.user_public(self.user))
        self.assertEqual(len(recalled), 1)
        self.assertEqual(recalled[0]["preference_dimension"], "output_style")
        self.assertEqual(recalled[0]["content"], "[偏好·output_style] 简洁回答")

    def test_legacy_generic_preferences_are_preserved(self):
        legacy = self.service.remember(
            self.user["id"],
            kind="preference",
            content="旧泛化偏好",
            subject="用户",
            predicate="偏好",
            object_text="旧泛化偏好",
            importance=0.8,
        )
        extracted = self.service.extract_and_remember(self.user["id"], "我偏好中文回答")[0]
        old = self.service.snapshot(legacy["id"])
        self.assertEqual(old["predicate"], "偏好")
        self.assertIsNone(old["valid_to"])
        self.assertEqual(old["status"], "active")
        self.assertEqual(extracted["snapshot"]["predicate"], "language")
        self.assertEqual(self.service.get_preference(self.user["id"], "general"), "旧泛化偏好")
        recalled = self.service.recall(self.user["id"], "偏好", user=repo.user_public(self.user))
        self.assertTrue(any(
            row["preference_dimension"] == "general"
            and row["content"] == "[偏好·general] 旧泛化偏好"
            for row in recalled
        ))


if __name__ == "__main__":
    unittest.main()
