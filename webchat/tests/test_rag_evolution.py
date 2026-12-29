"""Tests for corrective retrieval and pointwise reranking (RAG evolution wave 1)."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from kb.audit import record_corrective_events
from kb.config import load_config
from kb.context_assembler import ContextAssembler
from kb.rag import rerank_scores, rewrite_query, score_relevance
from kb.retrieval import ChunkHit, Retriever


class FakeChat:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[str] = []

    @property
    def model(self) -> str:
        return "fake-chat"

    def complete(self, system: str, user: str, **_kwargs) -> str:
        self.calls.append(user)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeProvider:
    is_mock = False
    kind = "fake"

    def __init__(self, responses):
        self.chat = FakeChat(responses)


def make_retriever(provider, config=None):
    retriever = Retriever.__new__(Retriever)
    config = dict(config or {})
    retriever.config = config
    retriever._web_research = config.pop("web_research", None)
    retriever.cfg = config
    retriever.provider = provider
    retriever._vocab = set()

    def recall(_query, _limit, _result):
        hits = [
            ChunkHit("c1", "d1", "Old Policy", "", "old text", 0.020),
            ChunkHit("c2", "d2", "Target Answer", "", "target evidence", 0.015),
            ChunkHit("c3", "d3", "Other Note", "", "unrelated evidence", 0.010),
        ]
        return [], [], hits, []

    retriever._recall = recall
    retriever._unknown_terms = lambda _query: []
    retriever.memory = type("Memory", (), {"recall": lambda *args, **kwargs: []})()
    retriever._check_vector_model = lambda _result: None
    return retriever


class RagEvolutionTest(unittest.TestCase):
    def test_config_switches_default_on_and_env_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "kb.json"
            path.write_text(json.dumps({"retrieval": {"use_rerank": False}}), encoding="utf-8")
            old = {
                name: os.environ.get(name)
                for name in (
                    "WEBCHAT_RAG_RERANK", "WEBCHAT_RAG_RERANK_TOP_N",
                    "WEBCHAT_RAG_CORRECTIVE",
                )
            }
            os.environ["WEBCHAT_RAG_RERANK"] = "1"
            os.environ["WEBCHAT_RAG_RERANK_TOP_N"] = "17"
            os.environ["WEBCHAT_RAG_CORRECTIVE"] = "0"
            try:
                cfg = load_config(str(path))
            finally:
                for name, value in old.items():
                    if value is None:
                        os.environ.pop(name, None)
                    else:
                        os.environ[name] = value
            self.assertTrue(cfg["retrieval"]["use_rerank"])
            self.assertEqual(cfg["retrieval"]["rerank_top_n"], 17)
            self.assertFalse(cfg["retrieval"]["use_corrective"])

    def test_web_fallback_config_off_respected_without_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "kb.json"
            path.write_text(
                json.dumps({"retrieval": {"use_web_fallback": False}}),
                encoding="utf-8",
            )
            old = os.environ.get("WEBCHAT_RAG_WEB_FALLBACK")
            os.environ.pop("WEBCHAT_RAG_WEB_FALLBACK", None)
            try:
                cfg = load_config(str(path))
            finally:
                if old is None:
                    os.environ.pop("WEBCHAT_RAG_WEB_FALLBACK", None)
                else:
                    os.environ["WEBCHAT_RAG_WEB_FALLBACK"] = old
            self.assertFalse(cfg["retrieval"]["use_web_fallback"])

    def test_web_fallback_env_still_overrides_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "kb.json"
            path.write_text(
                json.dumps({"retrieval": {"use_web_fallback": False}}),
                encoding="utf-8",
            )
            old = os.environ.get("WEBCHAT_RAG_WEB_FALLBACK")
            os.environ["WEBCHAT_RAG_WEB_FALLBACK"] = "1"
            try:
                cfg = load_config(str(path))
            finally:
                if old is None:
                    os.environ.pop("WEBCHAT_RAG_WEB_FALLBACK", None)
                else:
                    os.environ["WEBCHAT_RAG_WEB_FALLBACK"] = old
            self.assertTrue(cfg["retrieval"]["use_web_fallback"])

    def test_relevant_evidence_is_reranked_pointwise(self):
        provider = FakeProvider([json.dumps({"items": [
            {"i": 1, "label": "irrelevant", "score": 1},
            {"i": 2, "label": "relevant", "score": 9},
            {"i": 3, "label": "marginal", "score": 5},
        ]})])
        retriever = make_retriever(provider, {"rerank_top_n": 20})
        result = retriever.search("target evidence")
        self.assertEqual(result.hits[0].doc_id, "d2")
        self.assertEqual(result.hits[0].relevance, "relevant")
        self.assertGreaterEqual(result.hits[0].score, 0.011)
        self.assertEqual(result.corrective["score_distribution"]["relevant"], 1)
        self.assertEqual(result.corrective["rerank_status"], "ok")

    def test_zero_relevant_falls_back_to_web_evidence(self):
        provider = FakeProvider([
            json.dumps({"items": [
                {"i": i, "label": "irrelevant", "score": 1} for i in range(1, 4)
            ]}),
            " rewritten question ",
            json.dumps({"items": [
                {"i": i, "label": "irrelevant", "score": 1} for i in range(1, 4)
            ]}),
        ])
        retriever = make_retriever(provider)
        retriever._web_fallback = lambda _query: (
            [{"title": "Web", "url": "https://example.com", "snippet": "public", "source_type": "web"}],
            "ok",
        )
        result = retriever.search("original question")
        self.assertEqual(result.hits, [])
        self.assertEqual(result.web_evidence[0]["source_type"], "web")
        self.assertEqual(result.corrective["action"], "web_fallback")
        self.assertEqual(result.corrective["rewritten_query"], "rewritten question")

    def test_strong_rrf_top1_survives_corrective_and_rerank_noise(self):
        provider = FakeProvider([json.dumps({"items": [
            {"i": 1, "label": "irrelevant", "score": 2},
            {"i": 2, "label": "irrelevant", "score": 9},
            {"i": 3, "label": "irrelevant", "score": 9},
        ]})])
        retriever = make_retriever(provider)
        retriever.cfg["strong_rrf_score"] = 0.015
        result = retriever.search("strong evidence")
        self.assertEqual(result.hits[0].doc_id, "d1")
        self.assertEqual(result.corrective["action"], "none")
        self.assertEqual(len(provider.chat.calls), 1)

    def test_near_tied_rerank_scores_preserve_rrf_order(self):
        provider = FakeProvider([json.dumps({"items": [
            {"i": 1, "label": "relevant", "score": 8},
            {"i": 2, "label": "relevant", "score": 8.5},
            {"i": 3, "label": "irrelevant", "score": 1},
        ]})])
        retriever = make_retriever(provider)
        retriever.cfg["strong_rrf_score"] = 0.5
        result = retriever.search("target evidence")
        self.assertEqual([hit.doc_id for hit in result.hits[:2]], ["d1", "d2"])

    def test_web_fallback_uses_existing_research_interface(self):
        class FakeResearch:
            def research(self, args):
                self.args = args
                return {"sources": [{
                    "title": "Public", "url": "https://example.com/a",
                    "text": "page text", "domain": "example.com",
                }]}

        service = FakeResearch()
        retriever = make_retriever(FakeProvider([]), {"web_research": service})
        web, status = retriever._web_fallback("query")
        self.assertEqual(status, "ok")
        self.assertEqual(service.args["query"], "query")
        self.assertEqual(web[0]["title"], "Public")
        self.assertEqual(web[0]["source_type"], "web")

    def test_llm_failure_preserves_rrf_order_without_exception(self):
        retriever = make_retriever(FakeProvider([RuntimeError("503"), TimeoutError("slow")]))
        result = retriever.search("target evidence")
        self.assertEqual([hit.doc_id for hit in result.hits], ["d1", "d2", "d3"])
        self.assertEqual(result.corrective["status"], "score_failed")
        self.assertIn("failed", result.corrective["rerank_status"])

    def test_helpers_parse_soft_json_and_ignore_bad_values(self):
        provider = FakeProvider([])
        provider.chat.complete = lambda *_args, **_kwargs: 'bad {"scores":[{"i":2,"score":8}]} trailing'
        scores = rerank_scores(provider, "q", ["a", "b"])
        self.assertEqual(scores, {2: 0.8})
        provider.chat.complete = lambda *_args, **_kwargs: "not json"
        with self.assertRaises(ValueError):
            score_relevance(provider, "q", ["a"])
        provider.chat.complete = lambda *_args, **_kwargs: "rewritten"
        self.assertEqual(rewrite_query(provider, "q", []), "rewritten")

    def test_assembler_renders_web_evidence_as_distinct_source(self):
        assembler = ContextAssembler(type("S", (), {"context_max_tokens": 12000, "context_reserve_tokens": 0, "db_path": ""})())
        context = assembler.assemble(
            "question",
            mode="rag",
            result={"web_evidence": [{"title": "Web", "url": "https://example.com", "snippet": "text", "source_type": "web"}]},
        )
        self.assertIn("web_fallback", context.sources_hit)
        self.assertIn("[web 1] Web", context.text)
        self.assertIn("与知识库证据区分", context.text)

    def test_corrective_audit_records_metadata_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "audit.sqlite3"
            conn = sqlite3.connect(path)
            conn.execute("""CREATE TABLE audit_events (
                id TEXT PRIMARY KEY, request_id TEXT, user_id TEXT,
                conversation_id TEXT, run_id TEXT, event_type TEXT,
                component TEXT, action TEXT, status TEXT, duration_ms INTEGER,
                failure_class TEXT, metadata_json TEXT, created_at TEXT)""")
            conn.commit()
            conn.close()
            event = {
                "action": "query_rewrite", "original_query": "original",
                "rewritten_query": "rewritten",
                "score_distribution": {"relevant": 0, "marginal": 1, "irrelevant": 2},
            }
            self.assertEqual(record_corrective_events(path, [event], user_id="u1"), 1)
            conn = sqlite3.connect(path)
            row = conn.execute(
                "SELECT event_type, component, action, user_id, metadata_json FROM audit_events"
            ).fetchone()
            conn.close()
            self.assertEqual(row[0], "rag_corrective")
            self.assertEqual(row[2], "query_rewrite")
            self.assertEqual(row[3], "u1")
            metadata = json.loads(row[4])
            self.assertEqual(metadata["rewritten_query"], "rewritten")
            self.assertNotIn("prompt", metadata)


if __name__ == "__main__":
    unittest.main()
