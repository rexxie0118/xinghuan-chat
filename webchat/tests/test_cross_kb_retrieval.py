"""Cross-KB visibility, RRF fusion, graph aggregation, and "all" cache keys."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from webchat import semantic_cache as sc
from webchat.config import ROOT, Settings
from webchat.knowledge import MultiKnowledgeService, retrieve_multi


class FakeMultiKB:
    def __init__(self, kb_id: str, name: str, hits: list[dict]):
        self.info = SimpleNamespace(
            id=kb_id,
            name=name,
            directory="unused",
            color="#7ee0c0",
            sample_questions=(),
        )
        self.cfg = {"retrieval": {"rrf_k": 60}}
        self.provider = SimpleNamespace(
            kind="mock",
            is_mock=True,
            chat=SimpleNamespace(model="mock"),
            embedding_model="mock-hash-256",
        )
        self.hits = hits
        self.received_k = None
        self.calls = 0

    def _config_k(self, k):
        return max(3, min(int(k or 6), 12))

    def retrieve(self, _query, *, k=None):
        self.calls += 1
        self.received_k = k
        return {"hits": self.hits, "graph": {"nodes": [], "edges": []}}


def hit(chunk_id: str, text: str, score: float = 1.0) -> dict:
    return {
        "chunk_id": chunk_id,
        "doc_id": f"doc-{chunk_id}",
        "doc_title": "Shared handbook",
        "heading_path": "rules",
        "text": text,
        "score": score,
        "citation": "《Shared handbook》 › rules",
    }


class CrossKBFusionTest(unittest.TestCase):
    def test_rrf_is_stable_deduplicates_and_keeps_single_kb_budget(self):
        shared = hit("same", "The release owner is Lin.", 5.0)
        unique_a = hit("unique-a", "Release-only product fact.", 4.0)
        unique_b = hit("unique-b", "Release-only engineering fact.", 3.0)
        first = FakeMultiKB("product", "产品知识库", [shared, unique_a])
        second = FakeMultiKB("engineering", "研发知识库", [shared, unique_b])
        query = "Who owns release?"

        fused = retrieve_multi([first, second], query, k=6)
        self.assertEqual(first.received_k, 6)
        self.assertEqual(second.received_k, 6)
        self.assertEqual(len(fused["hits"]), 3)
        self.assertLessEqual(len(fused["hits"]), 6)
        self.assertEqual(fused["stats"]["hits"], 3)
        self.assertEqual(fused["stats"]["source_hits"], 4)
        self.assertEqual(fused["hits"][0]["kb_ids"], ["product", "engineering"])
        self.assertEqual(fused["hits"][0]["kb_names"], ["产品知识库", "研发知识库"])
        self.assertGreater(fused["hits"][0]["rrf_score"], fused["hits"][1]["rrf_score"])
        self.assertTrue(all(item["citation"].startswith("产品知识库：") for item in fused["hits"] if item["chunk_id"] == "unique-a"))
        self.assertTrue(all(item["citation"].startswith("研发知识库：") for item in fused["hits"] if item["chunk_id"] == "unique-b"))

        again = retrieve_multi([first, second], query, k=6)
        self.assertEqual(
            [item["chunk_id"] for item in fused["hits"]],
            [item["chunk_id"] for item in again["hits"]],
        )
        self.assertEqual(first.calls, 2)
        self.assertEqual(second.calls, 2)

    def test_zero_overlap_cross_kb_noise_is_filtered(self):
        query = "春秋战国有哪些变革？"
        relevant = hit("personal-hit", "春秋战国时期，铁器与牛耕推广，井田制瓦解。")
        semantic = hit("semantic-hit", "Completely unrelated surface text.", 4.0)
        semantic["relevance"] = "relevant"
        noise = hit("noise-hit", "常规发布时间冻结，紧急修复需要审批。", 9.0)
        personal = FakeMultiKB("personal", "个人知识库", [relevant, semantic])
        engineering = FakeMultiKB("engineering", "研发知识库", [noise])

        fused = retrieve_multi([personal, engineering], query, k=6)
        chunk_ids = [item["chunk_id"] for item in fused["hits"]]
        self.assertEqual(chunk_ids, ["personal-hit", "semantic-hit"])
        self.assertNotIn("noise-hit", chunk_ids)
        self.assertEqual(fused["stats"]["filtered_hits"], 1)
        self.assertEqual(fused["stats"]["source_hits"], 3)
        self.assertTrue(fused["warnings"])
        self.assertIn("无词面重叠", fused["warnings"][-1])

    def test_rrf_dominates_vector_score_in_ordering(self):
        # rank-1 命中即使向量分很低，也必须排在 rank-2 高向量分命中之前：
        # 向量分只在真正平手时裁决，不能颠覆 RRF 的 rank 排序。
        top = hit("rank1", "Release ownership primary fact.", 5.0)
        top["vector_score"] = 0.0
        second = hit("rank2", "Release ownership secondary fact.", 4.0)
        second["vector_score"] = 1.0
        kb = FakeMultiKB("single", "单库", [top, second])
        fused = retrieve_multi([kb], "release ownership", k=6)
        self.assertEqual(
            [item["chunk_id"] for item in fused["hits"]],
            ["rank1", "rank2"],
        )

    def test_vector_score_breaks_cross_kb_tie(self):
        # 两个 KB 各自的本地第 1 名拥有相同 RRF 贡献（1/61），此时向量分应决定
        # 顺序，而不是按 kb_id 字母序。
        weak = hit("weak", "Release ownership rules.", 5.0)
        weak["vector_score"] = 0.3
        strong = hit("strong", "Release ownership handbook.", 5.0)
        strong["vector_score"] = 0.9
        first = FakeMultiKB("alpha", "A库", [weak])
        second = FakeMultiKB("zulu", "Z库", [strong])
        fused = retrieve_multi([first, second], "release ownership", k=6)
        self.assertEqual(
            [item["chunk_id"] for item in fused["hits"]],
            ["strong", "weak"],
        )

    def test_multi_graph_communities_are_scoped_and_merged(self):
        def make_kb(kb_id: str, name: str):
            service = FakeMultiKB(kb_id, name, [])
            service.graph = {
                "nodes": [{"id": f"{kb_id}-entity", "name": name}],
                "edges": [{"src": f"{kb_id}-entity", "dst": f"{kb_id}-other", "weight": 2}],
            }
            service.summary = {
                "community_id": f"{kb_id}-community",
                "summary": f"{name} summary",
            }

            def retrieve(_query, *, k=None):
                return {
                    "hits": [],
                    "graph": service.graph,
                    "community_summaries": [service.summary],
                }

            service.retrieve = retrieve
            return service

        multi = MultiKnowledgeService(
            Settings(
                root=ROOT,
                data_dir=Path(tempfile.gettempdir()),
                db_path=Path(tempfile.gettempdir()) / "unused.sqlite3",
                kb_path=Path(tempfile.gettempdir()) / "unused-kb.sqlite3",
                kb_config_path=ROOT / "kb.config.json",
                knowledge_dir=ROOT / "knowledge",
                static_dir=ROOT / "static",
                agent_url=None,
                agent_token=None,
                agent_timeout=1,
                session_days=1,
                secure_cookie=False,
                kb_provider="mock",
                seed_demo_users=False,
            ),
            [make_kb("product", "产品知识库"), make_kb("hr", "人事知识库")],
        )
        result = multi.retrieve("总结主要业务")
        self.assertEqual(
            {item["kb_id"] for item in result["community_summaries"]},
            {"product", "hr"},
        )
        self.assertEqual(
            [item["kb_name"] for item in result["community_summaries"]],
            ["产品知识库", "人事知识库"],
        )
        self.assertEqual(
            {node["kb_id"] for node in result["graph"]["nodes"]},
            {"product", "hr"},
        )

    def test_all_cache_key_is_separate_from_single_kb(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            settings = Settings(
                root=ROOT,
                data_dir=tmp,
                db_path=tmp / "webchat.sqlite3",
                kb_path=tmp / "kb.sqlite3",
                kb_config_path=ROOT / "kb.config.json",
                knowledge_dir=ROOT / "knowledge",
                static_dir=ROOT / "static",
                agent_url=None,
                agent_token=None,
                agent_timeout=1,
                session_days=1,
                secure_cookie=False,
                kb_provider="mock",
                seed_demo_users=False,
            )

            class CacheKB:
                def __init__(self, kb_id: str, name: str):
                    self.info = SimpleNamespace(id=kb_id, name=name)
                    self.provider = SimpleNamespace(kind="mock")
                    self.directory = "unused"
                    self.color = "#7ee0c0"
                    self.sample_questions = ()

            def result(answer: str):
                return SimpleNamespace(
                    answer=answer,
                    mode="rag",
                    meta={"answer_mode": "llm"},
                    citations=[{
                        "index": 1,
                        "chunk_id": "chunk",
                        "doc_id": "doc",
                        "doc_title": "Doc",
                        "heading_path": "",
                        "snippet": answer,
                        "label": "《Doc》",
                        "source_type": "kb",
                    }],
                )

            self.assertTrue(sc.semantic_cache_store(
                settings,
                question="同一问题",
                kb=CacheKB("all", "全部知识库"),
                result=result("cross answer"),
            ))
            self.assertTrue(sc.semantic_cache_store(
                settings,
                question="同一问题",
                kb=CacheKB("common", "公共库"),
                result=result("single answer"),
            ))
            conn = sc._connect(settings)
            try:
                rows = [
                    dict(row)
                    for row in conn.execute(
                        "SELECT kb_id, answer FROM query_cache WHERE query_norm=? ORDER BY kb_id",
                        (sc.cache_query("同一问题"),),
                    ).fetchall()
                ]
            finally:
                conn.close()
            self.assertEqual(rows, [
                {"kb_id": "all", "answer": "cross answer"},
                {"kb_id": "common", "answer": "single answer"},
            ])
            self.assertEqual(
                sc.semantic_cache_lookup(settings, question="同一问题", kb=CacheKB("all", "全部知识库")).answer,
                "cross answer",
            )
            self.assertEqual(
                sc.semantic_cache_lookup(settings, question="同一问题", kb=CacheKB("common", "公共库")).answer,
                "single answer",
            )


if __name__ == "__main__":
    unittest.main()
