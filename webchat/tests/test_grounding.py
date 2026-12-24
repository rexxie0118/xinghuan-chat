"""Tests for advisory sentence-level RAG grounding validation."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from kb.answer import synthesize
from kb.retrieval import ChunkHit, RetrievalResult
from webchat.grounding import (
    audit_db_path,
    judge_grounding,
    record_grounding_check,
    render_marked_sentences,
)


class FakeChat:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[str] = []

    def complete(self, system: str, user: str, **_kwargs) -> str:
        self.calls.append(user)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeEmbedder:
    def __init__(self, vectors, error=None):
        self.vectors = dict(vectors)
        self.error = error

    def embed(self, texts):
        if self.error:
            raise self.error
        return [self.vectors[text] for text in texts]


class FakeProvider:
    is_mock = False
    kind = "fake"

    def __init__(self, responses, embedder=None):
        self.chat = FakeChat(responses)
        self.embedder = embedder


def retrieval_result() -> RetrievalResult:
    return RetrievalResult(
        query="远程办公",
        hits=[
            ChunkHit(
                chunk_id="c1",
                doc_id="d1",
                doc_title="制度",
                heading_path="办公",
                text="公司支持每周两天远程办公。",
                score=0.2,
            )
        ],
    )


class GroundingTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rag-grounding-"))
        self.audit_path = self.tmp / "audit.sqlite3"
        conn = sqlite3.connect(self.audit_path)
        conn.execute(
            """CREATE TABLE audit_events (
                id TEXT PRIMARY KEY, request_id TEXT, user_id TEXT,
                conversation_id TEXT, run_id TEXT, event_type TEXT,
                component TEXT, action TEXT, status TEXT, duration_ms INTEGER,
                failure_class TEXT, metadata_json TEXT, created_at TEXT)"""
        )
        conn.commit()
        conn.close()
        self.old_env = {
            name: os.environ.get(name)
            for name in (
                "WEBCHAT_RAG_GROUNDING", "WEBCHAT_RAG_AUDIT",
                "WEBCHAT_DB_URL", "WEBCHAT_DB", "WEBCHAT_DATA_DIR",
            )
        }
        for name in self.old_env:
            os.environ.pop(name, None)

    def tearDown(self):
        for name, value in self.old_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def config(self):
        return {"answer": {"grounding_audit_path": str(self.audit_path)}}

    def embedder(self, error=None):
        return FakeEmbedder(
            {
                "公司支持远程办公 [1]。": [1.0, 0.0],
                "公司将额外发放交通补贴。": [0.0, 1.0],
                "公司将取消办公室。": [0.0, 1.0],
                "公司支持每周两天远程办公。": [1.0, 0.0],
            },
            error=error,
        )

    def audit_rows(self):
        conn = sqlite3.connect(self.audit_path)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute("SELECT * FROM audit_events").fetchall()
        finally:
            conn.close()

    def test_judges_sentences_with_direct_semantic_comparison(self):
        provider = FakeProvider([], self.embedder())
        flags = judge_grounding(
            provider,
            "公司支持远程办公 [1]。公司将额外发放交通补贴。第三句。",
            ["公司支持每周两天远程办公。", "无关证据"],
            question="远程办公",
        )
        self.assertEqual(flags, [True, False, False])

    def test_unsupported_sentences_get_extension_marker(self):
        marked = render_marked_sentences(
            "公司支持远程办公 [1]。公司没有额外要求。", [True, False]
        )
        self.assertEqual(
            marked, "公司支持远程办公 [1]。 公司没有额外要求。（模型扩展）"
        )

    def test_answer_is_marked_with_only_one_chat_call(self):
        provider = FakeProvider(
            ["公司支持远程办公 [1]。公司将额外发放交通补贴。"], self.embedder()
        )
        answer = synthesize("远程办公", retrieval_result(), provider, self.config())
        self.assertEqual(answer.mode, "llm")
        self.assertIn("公司将额外发放交通补贴。（模型扩展）", answer.text)
        report = answer.context["grounding"]
        self.assertEqual(report["sentence_count"], 2)
        self.assertEqual(report["supported_count"], 1)
        self.assertEqual(report["unsupported_indexes"], [2])
        self.assertEqual(report["threshold"], 0.45)
        self.assertTrue(report["marked"])
        self.assertEqual(len(provider.chat.calls), 1)

    def test_wholly_unsupported_answer_degrades_to_extractive(self):
        provider = FakeProvider(["公司将取消办公室。"], self.embedder())
        answer = synthesize("远程办公", retrieval_result(), provider, self.config())
        self.assertEqual(answer.mode, "extractive")
        self.assertIn("公司支持每周两天远程办公。", answer.text)
        self.assertIn("生成回答没有证据支撑", answer.warnings[-1])
        self.assertFalse(answer.context["grounding"]["supported_count"])
        self.assertEqual(len(provider.chat.calls), 1)

    def test_embedding_failure_uses_lexical_fallback(self):
        provider = FakeProvider(
            ["公司支持远程办公 [1]。"], self.embedder(error=RuntimeError("embed down"))
        )
        answer = synthesize("远程办公", retrieval_result(), provider, self.config())
        self.assertEqual(answer.mode, "llm")
        self.assertNotIn("（模型扩展）", answer.text)
        report = answer.context["grounding"]
        self.assertEqual(report["supported_count"], 1)
        self.assertFalse(report["failed"])
        self.assertEqual(len(provider.chat.calls), 1)

    def test_switch_off_has_zero_extra_processing_and_report(self):
        os.environ["WEBCHAT_RAG_GROUNDING"] = "0"
        provider = FakeProvider(["公司支持远程办公 [1]。"], self.embedder())
        answer = synthesize("远程办公", retrieval_result(), provider, self.config())
        self.assertEqual(answer.text, "公司支持远程办公 [1]。")
        self.assertNotIn("grounding", answer.context)
        self.assertEqual(len(provider.chat.calls), 1)
        self.assertEqual(len(self.audit_rows()), 0)

    def test_grounding_check_is_audited_with_ratio(self):
        report = {
            "status": "ok", "sentence_count": 2, "supported_count": 1,
            "ratio": 0.5, "marked": True, "unsupported_indexes": [2],
        }
        written = record_grounding_check(self.audit_path, report, user_id="u1")
        self.assertEqual(written, 1)
        conn = sqlite3.connect(self.audit_path)
        conn.row_factory = sqlite3.Row
        row = dict(conn.execute("SELECT * FROM audit_events").fetchone())
        row["metadata"] = json.loads(row.pop("metadata_json") or "{}")
        conn.close()
        self.assertEqual(row["event_type"], "grounding_check")
        self.assertEqual(row["component"], "kb_answer")
        self.assertEqual(row["user_id"], "u1")
        self.assertEqual(row["metadata"]["supported_ratio"], 0.5)

    def test_audit_database_failure_does_not_block_answer(self):
        provider = FakeProvider(["公司支持远程办公 [1]。"], self.embedder())
        answer = synthesize(
            "远程办公",
            retrieval_result(),
            provider,
            {"answer": {"grounding_audit_path": str(self.tmp / "missing.sqlite3")}},
        )
        self.assertEqual(answer.text, "公司支持远程办公 [1]。")
        self.assertEqual(answer.context["grounding"]["ratio"], 1.0)

    def test_audit_path_prefers_config_and_then_webchat_db(self):
        self.assertEqual(audit_db_path(self.config()), str(self.audit_path))
        os.environ["WEBCHAT_DB"] = str(self.tmp / "webchat.sqlite3")
        self.assertEqual(str(audit_db_path({})), str(self.tmp / "webchat.sqlite3"))
