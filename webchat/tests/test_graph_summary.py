"""Tests for KB graph communities, summaries, and aggregate-query injection."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from kb.context_assembler import ContextAssembler
from kb.db import init_schema
from kb.graph_summary import (
    GRAPH_COMMUNITIES_PG_DDL,
    discover_communities,
    ensure_schema,
    generate_graph_summaries,
    is_aggregate_query,
    load_community_summaries,
)
from kb.retrieval import ChunkHit, Retriever


class FakeChat:
    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.prompts = []

    @property
    def model(self) -> str:
        return "fake-cheap"

    def complete(self, _system, user, **_kwargs) -> str:
        self.prompts.append(user)
        item = self.outputs.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeProvider:
    is_mock = False
    kind = "fake"

    def __init__(self, outputs):
        self.chat = FakeChat(outputs)


class MockProvider:
    is_mock = True
    kind = "mock"

    def __init__(self):
        from kb.providers.mock import MockChat

        self.chat = MockChat()


class GraphSummaryTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        init_schema(self.conn)
        now = "2026-01-01T00:00:00+00:00"
        self.conn.execute(
            "INSERT INTO documents(id,source_uri,title,doc_type,content,content_hash,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
            ("d1", "file:///d1.md", "公司业务", "note", "公司业务", "h1", now, now),
        )
        self.conn.execute(
            "INSERT INTO chunks(id,doc_id,ord,heading_path,text,char_start,char_end,created_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            ("c1", "d1", 0, "", "公司业务覆盖企业服务。", 0, 20, now),
        )
        entities = [
            ("e1", "组织", "公司"),
            ("e2", "产品", "星环Chat"),
            ("e3", "流程", "入职流程"),
            ("e4", "文档", "员工手册"),
        ]
        for entity_id, type_name, name in entities:
            self.conn.execute(
                "INSERT INTO entities(id,type_name,name,name_norm,description,props_json,"
                "confidence,mention_count,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (entity_id, type_name, name, name.lower(), "", "{}", 0.8, 2, now, now),
            )
        relations = [
            ("r1", "包含", "e1", "e2", "c1"),
            ("r2", "包含", "e3", "e4", "c1"),
        ]
        for relation_id, type_name, src, dst, chunk_id in relations:
            self.conn.execute(
                "INSERT INTO relations(id,type_name,src_id,dst_id,weight,confidence,evidence,"
                "source_chunk_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (relation_id, type_name, src, dst, 1.0, 0.8, "", chunk_id, now, now),
            )

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def summary_output(self, label):
        return f"{label}的第一个要点。{label}的第二个要点。{label}的第三个要点。"

    def test_aggregate_query_signals_are_recognized(self):
        for query in ("总体有哪些政策", "总结主要业务", "全库概况", "主要风险"):
            self.assertTrue(is_aggregate_query(query))
        self.assertFalse(is_aggregate_query("年假有几天"))

    def test_connected_components_are_deterministic(self):
        first = discover_communities(self.conn)
        second = discover_communities(self.conn)
        self.assertEqual([set(ids) for ids in first], [{"e1", "e2"}, {"e3", "e4"}])
        self.assertEqual(first, second)

    def test_sqlite_ddl_is_lazy_and_idempotent(self):
        ensure_schema(self.conn)
        ensure_schema(self.conn)
        names = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(graph_communities)").fetchall()
        }
        self.assertEqual(
            names, {"kb_id", "community_id", "entity_ids", "summary", "level", "refreshed_at"}
        )
        self.assertIn("CREATE TABLE IF NOT EXISTS graph_communities", GRAPH_COMMUNITIES_PG_DDL[0])

    def test_fake_llm_generates_and_stores_communities(self):
        provider = FakeProvider([self.summary_output("业务"), self.summary_output("人事")])
        report = generate_graph_summaries(self.conn, provider, kb_id="product")
        self.assertEqual((report["communities"], report["generated"], report["failed"]), (2, 2, 0))
        rows = self.conn.execute(
            "SELECT kb_id,community_id,entity_ids,summary,level,refreshed_at"
            " FROM graph_communities ORDER BY summary"
        ).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["kb_id"] == "product" for row in rows))
        self.assertTrue(all(len(row["summary"].split("。")) >= 3 for row in rows))
        self.assertTrue(all(row["level"] == 0 and row["refreshed_at"] for row in rows))
        self.assertIn("公司", provider.chat.prompts[0])

    def test_llm_failure_is_soft_and_skips_one_community(self):
        provider = FakeProvider([RuntimeError("503"), self.summary_output("人事")])
        report = generate_graph_summaries(self.conn, provider, kb_id="product")
        self.assertEqual(report["generated"], 1)
        self.assertEqual(report["failed"], 1)
        self.assertEqual(report["skipped"][0]["error"].split(":", 1)[0], "RuntimeError")
        stored = self.conn.execute("SELECT COUNT(*) c FROM graph_communities").fetchone()["c"]
        self.assertEqual(stored, 1)

    def test_empty_and_malformed_llm_output_is_skipped(self):
        provider = FakeProvider(["", "[]"])
        report = generate_graph_summaries(self.conn, provider, kb_id="product")
        self.assertEqual(report["generated"], 0)
        self.assertEqual(report["failed"], 2)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) c FROM graph_communities").fetchone()["c"], 0)

    def test_mock_provider_skips_without_raising(self):
        report = generate_graph_summaries(self.conn, MockProvider(), kb_id="product")
        self.assertEqual((report["communities"], report["generated"], report["failed"]), (2, 0, 2))

    def make_retriever(self, conn):
        retriever = Retriever.__new__(Retriever)
        retriever.config = {"kb_id": "product"}
        retriever.cfg = {"use_corrective": False, "use_rerank": False, "top_k": 3}
        retriever.conn = conn
        retriever.provider = SimpleNamespace(is_mock=True, embedding_model="mock-hash-256")
        retriever._vocab = set()

        def recall(_query, _limit, _result):
            hit = ChunkHit(
                "c1", "d1", "公司业务", "", "公司业务覆盖企业服务。", 0.02
            )
            return [], [], [hit], []

        retriever._recall = recall
        retriever._unknown_terms = lambda _query: []
        retriever.memory = SimpleNamespace(recall=lambda *args, **kwargs: [])
        retriever._check_vector_model = lambda _result: None
        return retriever

    def store_one_summary(self, summary="公司提供企业服务与流程治理。"):
        ensure_schema(self.conn)
        now = "2026-01-02T00:00:00+00:00"
        self.conn.execute(
            "INSERT INTO mentions(id,entity_id,chunk_id,surface,confidence,created_at)"
            " VALUES(?,?,?,?,?,?)",
            ("m1", "e1", "c1", "公司", 0.9, now),
        )
        self.conn.execute(
            "INSERT INTO graph_communities(kb_id,community_id,entity_ids,summary,level,refreshed_at)"
            " VALUES(?,?,?,?,?,?)",
            ("product", "community_a", '["e1","e2"]', summary, 0, now),
        )

    def test_aggregate_query_injects_graph_community_evidence(self):
        self.store_one_summary()
        retriever = self.make_retriever(self.conn)
        result = retriever.search("总结主要业务")
        self.assertEqual(len(result.community_summaries), 1)
        item = result.community_summaries[0]
        self.assertEqual(item["source"], "graph_community")
        self.assertIn("公司", item["matched_entities"])
        self.assertIn("企业服务", result.to_dict()["community_summaries"][0]["summary"])

    def test_non_aggregate_query_does_not_inject_communities(self):
        self.store_one_summary()
        retriever = self.make_retriever(self.conn)
        result = retriever.search("星环Chat是什么")
        self.assertEqual(result.hits[0].chunk_id, "c1")
        self.assertEqual(result.community_summaries, [])

    def test_community_matching_is_scoped_by_kb_id(self):
        generate_graph_summaries(self.conn, FakeProvider([self.summary_output("产品")]), kb_id="product")
        generate_graph_summaries(self.conn, FakeProvider([self.summary_output("人事")]), kb_id="hr")
        hit = ChunkHit("c1", "d1", "公司业务", "", "公司业务覆盖企业服务。", 0.02)
        product = load_community_summaries(self.conn, "总结主要业务", [hit], kb_id="product")
        hr = load_community_summaries(self.conn, "总结主要流程", [hit], kb_id="hr")
        self.assertEqual(len(product), 1)
        self.assertIn("产品", product[0]["summary"])
        self.assertEqual(product[0]["matched_entities"], ["公司"])
        self.assertEqual(len(hr), 1)
        self.assertIn("人事", hr[0]["summary"])
        self.assertNotIn("产品", hr[0]["summary"])
        self.assertEqual(load_community_summaries(self.conn, "总结主要业务", [hit], kb_id="none"), [])

    def test_assembler_uses_distinct_organization_overview_source(self):
        settings = SimpleNamespace(context_max_tokens=2000, context_reserve_tokens=0, db_path="")
        result = {
            "community_summaries": [{
                "community_id": "community_a",
                "summary": "公司业务覆盖企业服务。",
                "matched_entities": ["公司"],
                "source": "graph_community",
            }],
            "hits": [{"doc_title": "公司业务", "text": "公司业务覆盖企业服务。"}],
        }
        context = ContextAssembler(settings).assemble("总结主要业务", mode="rag", result=result)
        self.assertIn("org_overview", context.sources_hit)
        self.assertIn("组织概览（来源：图谱社区）", context.text)
        self.assertIn("公司业务覆盖企业服务", context.text)
        self.assertEqual(context.priorities["org_overview"], 3)

    def test_pg_schema_is_owner_owned_and_not_created_by_runtime(self):
        executed = []

        class FakePg:
            is_postgres = True

            def execute(self, sql, _params=()):
                executed.append(sql)
                return SimpleNamespace(fetchone=lambda: {"ready": "graph_communities"})

        ensure_schema(FakePg())
        self.assertEqual(executed, ["SELECT to_regclass('public.graph_communities') AS ready"])


if __name__ == "__main__":
    unittest.main()
