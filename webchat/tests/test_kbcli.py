"""Tests for the knowledge-base agent CLI formatting and configuration guard."""

from __future__ import annotations

import io
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from webchat import kbcli


class FakeRows:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class FakeConnection:
    def __init__(self, row):
        self.row = row
        self.closed = False

    def execute(self, sql, params=None):
        assert "SELECT content FROM documents" in sql
        assert params == ("doc-1",)
        return FakeRows(self.row)

    def close(self):
        self.closed = True


class FakeService:
    def __init__(self, hits=None, documents=None):
        self.info = SimpleNamespace(id="personal")
        self.hits = hits or []
        self.documents = lambda: documents or []

    def retrieve(self, _query, *, k=None):
        assert k == 2
        return {"hits": self.hits}


class FakeRegistry:
    def __init__(self, service):
        self.service = service
        self.infos = [service.info]

    def get(self, kb_id):
        return self.service if kb_id == "personal" else None

    def all(self):
        return [self.service]


class KbCliTest(unittest.TestCase):
    def run_cli(self, argv):
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = kbcli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_search_formats_kb_labeled_single_kb_result(self):
        service = FakeService(
            [
                {
                    "kb_id": "personal",
                    "doc_title": "商鞅变法",
                    "heading_path": "战国 › 变法",
                    "text": " first\n second " + "字" * 140,
                }
            ]
        )
        registry = FakeRegistry(service)
        with patch.object(kbcli, "_settings", return_value=object()), patch.object(
            kbcli, "_registry", return_value=registry
        ):
            code, out, err = self.run_cli(
                ["search", "商鞅变法", "--kb", "personal", "--k", "2"]
            )
        self.assertEqual((code, err), (0, ""))
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 1)
        prefix = "1. [kb:personal] personal | 商鞅变法 | 战国 › 变法 | first second "
        self.assertTrue(out.startswith(prefix))
        body = lines[0].split(" | ", 3)[3]
        self.assertLessEqual(len(body), 120)

    def test_search_all_uses_multi_service_and_kb_annotation(self):
        service = FakeService()
        registry = FakeRegistry(service)

        class FakeMulti:
            def __init__(self, _settings, services):
                assert services == [service]

            def retrieve(self, _query, *, k=None):
                assert k == 6
                return {
                    "hits": [
                        {
                            "kb_id": "common",
                            "doc_title": "术语",
                            "heading_path": "词汇",
                            "text": "多库片段",
                        }
                    ]
                }

        with patch.object(kbcli, "_settings", return_value=object()), patch.object(
            kbcli, "_registry", return_value=registry
        ), patch.object(kbcli, "MultiKnowledgeService", FakeMulti):
            code, out, err = self.run_cli(["search", "术语", "--all"])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(
            out.strip(),
            "1. [kb:common] common | 术语 | 词汇 | 多库片段",
        )

    def test_doc_reads_exact_document_title(self):
        service = FakeService(
            documents=[{"id": "doc-1", "title": "商鞅变法"}]
        )
        service._connection = lambda: FakeConnection({"content": "# 商鞅变法\n\n正文"})
        registry = FakeRegistry(service)
        with patch.object(kbcli, "_settings", return_value=object()), patch.object(
            kbcli, "_registry", return_value=registry
        ):
            code, out, err = self.run_cli(["doc", " 商鞅变法 "])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, "[kb:personal] 商鞅变法\n\n# 商鞅变法\n\n正文\n")

    def test_missing_db_url_is_explicit_on_stderr(self):
        environment = {
            key: os.environ.get(key, "")
            for key in ("WEBCHAT_KB_CONFIG", "WEBCHAT_KB_DB_URL")
        }
        environment["WEBCHAT_KB_DB_URL"] = ""
        with patch.dict(os.environ, environment, clear=False):
            code, out, err = self.run_cli(["search", "任意", "--all"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("未配置 WEBCHAT_KB_DB_URL", err)


if __name__ == "__main__":
    unittest.main()
