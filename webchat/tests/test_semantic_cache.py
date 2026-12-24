"""语义缓存（RAG P6）：命中/未命中、TTL、失效、审计、开关零开销。

覆盖验收清单：精确命中、trgm 命中、未命中回正常流程、TTL 过期、
reindex/文档变更清空、agent 模式不缓存、audit、开关关闭零开销。
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from webchat import repository as repo
from webchat import semantic_cache as sc
from webchat.agent import AgentRunner
from webchat.config import ROOT, Settings
from webchat.db import connect, init_db
from webchat.knowledge import KBInfo, KnowledgeService
from webchat.observability import AuditLog
from webchat.util import iso, utcnow


@contextmanager
def env(**values):
    """Temporarily export env vars; restore (or delete) on exit."""
    old = {key: os.environ.get(key) for key in values}
    try:
        for key, value in values.items():
            os.environ[key] = str(value)
        yield
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


QUESTION = "北极星项目的负责人是谁"

TRGM_BASE = (
    "星环chat知识库里北极星项目的当前负责人是谁以及第二季度的里程碑节奏"
    "和交付时间表在公司内部具体是如何安排的以及对外又是通过什么渠道来同步整体进度的请详细说明清楚"
)
TRGM_TYPO = TRGM_BASE.replace("负责人", "负贵人")  # 一字之差，相似度 ≈ 0.93

TRGM_NEAR = "星环chat知识库中北极星项目的当前负责人是谁以及第二季度的里程碑节奏和交付时间表是如何安排的"
# 与 TRGM_NEAR 相似度 ≈ 0.88：低于默认 0.92，不该命中


def kb_citation(index: int = 1, source_type: str = "kb") -> dict:
    return {
        "index": index,
        "chunk_id": f"chk_{index}",
        "doc_id": f"doc_{index}",
        "doc_title": "项目手册",
        "heading_path": "北极星",
        "snippet": "北极星项目的负责人是林晓。",
        "label": "《项目手册》 › 北极星",
        "source_type": source_type,
    }


class FakeKB:
    def __init__(self, answer: str = "北极星项目的负责人是林晓。[1]", citations=None,
                 answer_mode: str = "llm"):
        self.info = SimpleNamespace(id="common", name="Common KB")
        self.provider = SimpleNamespace(is_mock=True, kind="mock")
        self.answer_mode = answer_mode
        self.answer_text = answer
        self.citations = [kb_citation()] if citations is None else citations
        self.retrieve_calls = 0
        self.answer_calls = 0

    def retrieve(self, _query):
        self.retrieve_calls += 1
        return {
            "hits": [{"doc_title": "项目手册", "text": "北极星项目的负责人是林晓。"}],
            "graph": {"nodes": [], "edges": []},
            "stats": {"timings": {}},
        }

    def answer(self, _question, _result, *, memories=None):
        self.answer_calls += 1
        return SimpleNamespace(
            to_dict=lambda: {
                "answer": self.answer_text,
                "citations": list(self.citations),
                "mode": self.answer_mode,
                "confidence": 0.8,
                "warnings": [],
                "context": {},
            }
        )

    def suggestions(self, _question, _result):
        return []


def make_settings(tmp: Path) -> Settings:
    return Settings(
        root=ROOT,
        data_dir=tmp,
        db_path=tmp / "webchat.sqlite3",
        kb_path=tmp / "kb.sqlite3",
        kb_config_path=ROOT / "kb.config.json",
        knowledge_dir=ROOT / "knowledge",
        static_dir=tmp / "static",
        agent_url=None,
        agent_token=None,
        agent_timeout=10,
        session_days=7,
        secure_cookie=False,
        kb_provider="mock",
        seed_demo_users=False,
        mini_agent_enabled=False,
    )


class SemanticCacheRunnerTest(unittest.TestCase):
    """AgentRunner 入口 hook：命中秒回、未命中回正常流程。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="semantic-cache-"))
        self.settings = make_settings(self.tmp)
        init_db(self.settings.db_path)
        conn = connect(self.settings.db_path)
        try:
            self.user = repo.create_user(
                conn, username="rex", display_name="Rex", password_hash="x"
            )
        finally:
            conn.close()
        self.audit = AuditLog(self.settings.db_path)
        self.runner = AgentRunner(self.settings, sandbox=None, audit=self.audit)
        self.statuses: list[tuple[str, str]] = []
        self.conversation = {"id": "c1"}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_rag(self, kb, question=QUESTION):
        self.statuses = []
        return self.runner.run(
            question=question,
            mode="rag",
            user=self.user,
            conversation=self.conversation,
            history=[],
            kb=kb,
            on_status=lambda title, detail: self.statuses.append((title, detail)),
        )

    def cache_rows(self):
        conn = sqlite3.connect(self.settings.db_path)
        try:
            return conn.execute("SELECT * FROM query_cache").fetchall()
        except sqlite3.OperationalError:  # 表未创建 = 没有缓存写入
            return []
        finally:
            conn.close()

    def test_miss_falls_through_to_normal_flow_and_caches(self):
        kb = FakeKB()
        result = self.run_rag(kb)
        self.assertEqual(kb.retrieve_calls, 1)
        self.assertEqual(kb.answer_calls, 1)
        self.assertEqual(result.answer, kb.answer_text)
        self.assertFalse(result.meta.get("cache_hit"))
        self.assertEqual(result.meta.get("answer_mode"), "llm")
        rows = self.cache_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], sc.cache_query(QUESTION))      # versioned query key
        self.assertEqual(rows[0][1], "common")                      # kb_id
        self.assertEqual(rows[0][2], kb.answer_text)                # answer
        self.assertIn("北极星", rows[0][3])                          # citations_json
        events = self.audit.query(event_type="semantic_cache")
        self.assertEqual([e["action"] for e in events], ["write"])

    def test_exact_hit_skips_retrieval_and_llm(self):
        kb = FakeKB()
        first = self.run_rag(kb)
        second = self.run_rag(kb)
        self.assertEqual(kb.retrieve_calls, 1)
        self.assertEqual(kb.answer_calls, 1)
        self.assertEqual(second.answer, first.answer)
        self.assertEqual(second.citations, first.citations)
        self.assertEqual(second.mode, "rag")
        self.assertTrue(second.meta.get("cache_hit"))
        self.assertEqual(second.meta.get("answer_mode"), "cache")
        cache = second.meta.get("cache") or {}
        self.assertEqual(cache.get("match"), "exact")
        self.assertEqual(cache.get("hit_count"), 1)
        self.assertIn(("缓存命中", cache.get("detail")), self.statuses)
        trace_titles = [step["title"] for step in second.trace]
        self.assertIn("缓存命中", trace_titles)
        events = self.audit.query(event_type="semantic_cache")
        self.assertEqual([e["action"] for e in events], ["hit", "write"])

    def test_exact_hit_normalizes_case_punctuation_and_spacing(self):
        kb = FakeKB()
        self.run_rag(kb)
        result = self.run_rag(kb, "北极星项目  的负责人是谁？")
        self.assertEqual(kb.answer_calls, 1)
        self.assertTrue(result.meta.get("cache_hit"))
        self.assertEqual((result.meta.get("cache") or {}).get("match"), "exact")

    def test_trgm_hit_at_default_threshold(self):
        self.assertGreaterEqual(
            sc._trigram_similarity(
                sc.normalize_query(TRGM_BASE), sc.normalize_query(TRGM_TYPO)
            ),
            sc.similarity_threshold(),
        )
        kb = FakeKB()
        self.run_rag(kb, TRGM_BASE)
        result = self.run_rag(kb, TRGM_TYPO)
        self.assertEqual(kb.answer_calls, 1)
        self.assertTrue(result.meta.get("cache_hit"))
        cache = result.meta.get("cache") or {}
        self.assertEqual(cache.get("match"), "trgm")
        self.assertGreaterEqual(cache.get("similarity", 0.0), 0.92)

    def test_similar_below_threshold_falls_through(self):
        self.assertLess(
            sc._trigram_similarity(
                sc.normalize_query(TRGM_NEAR),
                sc.normalize_query(TRGM_NEAR.replace("负责人", "负贵人")),
            ),
            sc.similarity_threshold(),
        )
        kb = FakeKB()
        self.run_rag(kb, TRGM_NEAR)
        result = self.run_rag(kb, TRGM_NEAR.replace("负责人", "负贵人"))
        self.assertEqual(kb.answer_calls, 2)
        self.assertFalse(result.meta.get("cache_hit"))

    def test_threshold_is_configurable(self):
        pair = (TRGM_NEAR, TRGM_NEAR.replace("负责人", "负贵人"))
        sim = sc._trigram_similarity(
            sc.normalize_query(pair[0]), sc.normalize_query(pair[1])
        )
        self.assertLess(sim, 0.92)
        with env(WEBCHAT_SEMANTIC_CACHE_THRESHOLD="0.8"):
            self.assertEqual(sc.similarity_threshold(), 0.8)
            kb = FakeKB()
            self.run_rag(kb, pair[0])
            result = self.run_rag(kb, pair[1])
            self.assertEqual(kb.answer_calls, 1)
            self.assertTrue(result.meta.get("cache_hit"))

    def test_ttl_expiry_returns_miss(self):
        kb = FakeKB()
        self.run_rag(kb)
        cutoff = iso(utcnow() - timedelta(days=6))
        conn = sqlite3.connect(self.settings.db_path)
        with conn:
            conn.execute("UPDATE query_cache SET created_at = ?", (cutoff,))
        conn.close()
        result = self.run_rag(kb)  # 6 天：仍在 TTL 内
        self.assertTrue(result.meta.get("cache_hit"))
        expired = iso(utcnow() - timedelta(days=8))
        conn = sqlite3.connect(self.settings.db_path)
        with conn:
            conn.execute("UPDATE query_cache SET created_at = ?", (expired,))
        conn.close()
        result = self.run_rag(kb)  # 8 天：过期 → 未命中
        self.assertFalse(result.meta.get("cache_hit"))
        self.assertEqual(kb.answer_calls, 2)

    def test_ttl_is_configurable(self):
        kb = FakeKB()
        with env(WEBCHAT_SEMANTIC_CACHE_TTL_DAYS="0.5"):
            self.assertEqual(sc.ttl_days(), 0.5)
            self.run_rag(kb)
            stale = iso(utcnow() - timedelta(days=0.6))
            conn = sqlite3.connect(self.settings.db_path)
            with conn:
                conn.execute("UPDATE query_cache SET created_at = ?", (stale,))
            conn.close()
            result = self.run_rag(kb)
            self.assertFalse(result.meta.get("cache_hit"))

    def test_agent_mode_is_not_cached(self):
        kb = FakeKB()
        self.runner.run(
            question=QUESTION,
            mode="agent",
            user=self.user,
            conversation=self.conversation,
            history=[],
            kb=kb,
            on_status=lambda *_args: None,
        )
        self.assertEqual(kb.answer_calls, 1)
        self.assertEqual(self.cache_rows(), [])
        result = self.run_rag(kb)  # 换回 RAG 模式：不受 agent 模式影响
        self.assertFalse(result.meta.get("cache_hit"))
        self.assertEqual(kb.answer_calls, 2)

    def test_abstention_is_not_cached(self):
        kb = FakeKB(answer="知识库中没有足够证据回答这个问题。", citations=[],
                    answer_mode="no-answer")
        result = self.run_rag(kb)
        self.assertEqual(result.meta.get("answer_mode"), "no-answer")
        self.assertEqual(self.cache_rows(), [])

    def test_history_citations_are_not_cached(self):
        kb = FakeKB(citations=[kb_citation(source_type="history")])
        self.run_rag(kb)
        self.assertEqual(self.cache_rows(), [])

    def test_web_citations_are_not_cached(self):
        kb = FakeKB(citations=[kb_citation(source_type="web")])
        self.run_rag(kb)
        self.assertEqual(self.cache_rows(), [])

    def test_memory_flavoured_answers_are_not_cached(self):
        # 用户记忆参与生成的答案不跨用户复用（隐私边界）
        from webchat.user_memory import UserMemoryService

        memory = UserMemoryService(self.settings.db_path)
        memory.remember(
            self.user["id"],
            kind="preference",
            content="喜欢简短回答",
            subject="用户",
            predicate="output_style",
            object_text="简短回答",
        )
        self.runner = AgentRunner(
            self.settings, sandbox=None, audit=self.audit, memory_store=memory
        )
        kb = FakeKB()
        result = self.run_rag(kb)
        self.assertEqual(result.meta.get("memory_count"), 1)
        self.assertFalse(result.meta.get("cache_hit"))
        self.assertEqual(self.cache_rows(), [])

    def test_audit_records_summaries_not_answers(self):
        kb = FakeKB()
        self.run_rag(kb)
        self.run_rag(kb)
        events = self.audit.query(event_type="semantic_cache")
        self.assertEqual([e["action"] for e in events], ["hit", "write"])
        hit, write = events
        self.assertEqual(hit["metadata"]["kb_id"], "common")
        self.assertEqual(hit["metadata"]["match"], "exact")
        self.assertEqual(hit["metadata"]["question_summary"], QUESTION)
        self.assertEqual(write["metadata"]["citations"], 1)
        for event in events:
            self.assertNotIn("answer", event["metadata"])
            self.assertNotIn("citations_json", event["metadata"])

    def test_hit_count_increments_across_hits(self):
        kb = FakeKB()
        self.run_rag(kb)
        self.run_rag(kb)
        self.run_rag(kb)
        self.assertEqual(kb.answer_calls, 1)
        conn = sqlite3.connect(self.settings.db_path)
        try:
            row = conn.execute("SELECT hit_count FROM query_cache").fetchone()
        finally:
            conn.close()
        self.assertEqual(row[0], 2)

    def test_disabled_switch_has_zero_overhead(self):
        original = sc.connect
        calls = []

        def spy(*args, **kwargs):
            calls.append(args)
            return original(*args, **kwargs)

        kb = FakeKB()
        with env(WEBCHAT_SEMANTIC_CACHE="0"):
            self.assertFalse(sc.cache_enabled())
            sc.connect = spy
            try:
                first = self.run_rag(kb)
                second = self.run_rag(kb)
            finally:
                sc.connect = original
        self.assertEqual(calls, [])
        self.assertEqual(kb.answer_calls, 2)
        self.assertFalse(first.meta.get("cache_hit"))
        self.assertFalse(second.meta.get("cache_hit"))
        conn = sqlite3.connect(self.settings.db_path)
        try:
            names = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        finally:
            conn.close()
        self.assertNotIn("query_cache", names)

    def test_cache_failure_never_breaks_chat(self):
        def broken(*_args, **_kwargs):
            raise RuntimeError("db down")

        original = sc.connect
        sc.connect = broken
        try:
            kb = FakeKB()
            result = self.run_rag(kb)
        finally:
            sc.connect = original
        self.assertEqual(kb.answer_calls, 1)
        self.assertEqual(result.answer, kb.answer_text)
        self.assertFalse(result.meta.get("cache_hit"))


class SemanticCacheUnitTest(unittest.TestCase):
    """模块级单元：归一化、相似度、向量接口桩。"""

    def test_normalize_query_strips_case_space_punctuation(self):
        self.assertEqual(
            sc.normalize_query("  HSBC 报销 Policy！"),
            sc.normalize_query("hsbc报销policy"),
        )
        self.assertEqual(
            sc.normalize_query("年假，有几天？"),
            sc.normalize_query("年假有几天"),
        )
        self.assertEqual(sc.normalize_query("？！。 ，"), "")

    def test_trigram_similarity_bounds(self):
        self.assertEqual(
            sc._trigram_similarity("北极星项目", "北极星项目"), 1.0
        )
        self.assertEqual(
            sc._trigram_similarity("北极星项目", "完全无关内容"), 0.0
        )

    def test_defaults_and_env_parsing(self):
        self.assertTrue(sc.cache_enabled())
        self.assertEqual(sc.similarity_threshold(), 0.92)
        self.assertEqual(sc.ttl_days(), 7.0)
        with env(
            WEBCHAT_SEMANTIC_CACHE="0",
            WEBCHAT_SEMANTIC_CACHE_THRESHOLD="0.5",
            WEBCHAT_SEMANTIC_CACHE_TTL_DAYS="3",
        ):
            self.assertFalse(sc.cache_enabled())
            self.assertEqual(sc.similarity_threshold(), 0.5)
            self.assertEqual(sc.ttl_days(), 3.0)
        with env(
            WEBCHAT_SEMANTIC_CACHE_THRESHOLD="not-a-number",
            WEBCHAT_SEMANTIC_CACHE_TTL_DAYS="-2",
        ):
            self.assertEqual(sc.similarity_threshold(), 0.92)
            self.assertEqual(sc.ttl_days(), 7.0)

    def test_vector_semantic_interface_is_stubbed(self):
        # 真实 embedding 上线前：向量接口恒为空，绝不用 mock 向量假装语义匹配
        self.assertEqual(sc._vector_candidates(None, [0.1, 0.2], "kb", ""), [])
        self.assertEqual(sc._vector_candidates(None, None, "kb", ""), [])

    def test_store_rejects_oversized_citations(self):
        tmp = Path(tempfile.mkdtemp(prefix="semantic-cache-unit-"))
        try:
            settings = make_settings(tmp)
            huge = [dict(kb_citation(index=i), snippet="x" * 40000) for i in range(3)]
            result = SimpleNamespace(
                mode="rag",
                answer="答案",
                citations=huge,
                meta={"answer_mode": "llm"},
            )
            kb = FakeKB()
            self.assertFalse(
                sc.semantic_cache_store(
                    settings, question=QUESTION, kb=kb, result=result
                )
            )
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class SemanticCacheInvalidationTest(unittest.TestCase):
    """reindex / 文档增删 → 清空对应 kb_id 缓存（真实 KnowledgeService）。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="semantic-cache-kb-"))
        self.kb_dir = self.tmp / "knowledge-cachetest"
        self.kb_dir.mkdir(parents=True)
        (self.kb_dir / "doc.md").write_text(
            "# 北极星项目\n\n北极星项目的负责人是林晓。北极星项目分三个里程碑交付。\n",
            encoding="utf-8",
        )
        self.settings = Settings(
            root=self.tmp,
            data_dir=self.tmp,
            db_path=self.tmp / "webchat.sqlite3",
            kb_path=self.tmp / "kb.sqlite3",
            kb_config_path=ROOT / "kb.config.json",
            knowledge_dir=self.tmp / "knowledge",
            static_dir=self.tmp / "static",
            agent_url=None,
            agent_token=None,
            agent_timeout=10,
            session_days=7,
            secure_cookie=False,
            kb_provider="mock",
            seed_demo_users=False,
            mini_agent_enabled=False,
        )
        init_db(self.settings.db_path)
        self.audit = AuditLog(self.settings.db_path)
        info = KBInfo(
            id="cachetest",
            name="Cache Test KB",
            department="all",
            description="",
            directory="knowledge-cachetest",
            color="#888888",
            sample_questions=(),
        )
        self.service = KnowledgeService(self.settings, info)
        self.runner = AgentRunner(self.settings, sandbox=None, audit=self.audit)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def cache_rows(self, kb_id="cachetest"):
        conn = sqlite3.connect(self.settings.db_path)
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM query_cache WHERE kb_id=?", (kb_id,)
            ).fetchone()[0]
        except sqlite3.OperationalError:  # 表未创建 = 没有缓存写入
            return 0
        finally:
            conn.close()

    def run_rag(self, question=QUESTION):
        return self.runner.run(
            question=question,
            mode="rag",
            user={"id": "u1"},
            conversation={"id": "c1"},
            history=[],
            kb=self.service,
            on_status=lambda *_args: None,
        )

    def test_rag_answer_is_cached_and_reindex_clears_it(self):
        retrieve_calls = []
        original = self.service.retrieve

        def counting(question, **kwargs):
            retrieve_calls.append(question)
            return original(question, **kwargs)

        self.service.retrieve = counting
        try:
            first = self.run_rag()
            self.assertEqual(len(retrieve_calls), 1)
            self.assertGreater(len(first.citations), 0)
            self.assertEqual(self.cache_rows(), 1)

            second = self.run_rag()
            self.assertEqual(len(retrieve_calls), 1)  # 命中：不再检索
            self.assertTrue(second.meta.get("cache_hit"))
            self.assertEqual(second.answer, first.answer)
            self.assertEqual(second.citations, first.citations)

            report = self.service.reindex()
            self.assertEqual(self.cache_rows(), 0)
            invalidated = self.audit.query(event_type="semantic_cache")
            self.assertIn(
                "invalidate", [event["action"] for event in invalidated]
            )

            third = self.run_rag()
            self.assertEqual(len(retrieve_calls), 2)  # 缓存清空 → 回正常流程
            self.assertFalse(third.meta.get("cache_hit"))
        finally:
            self.service.retrieve = original

    def test_document_ingest_and_delete_clear_cache(self):
        self.run_rag()
        self.assertEqual(self.cache_rows(), 1)

        extra = self.kb_dir / "extra.md"
        extra.write_text("# 补充制度\n\n加班调休按 1:1 折算。\n", encoding="utf-8")
        self.service.ingest_file(extra)
        self.assertEqual(self.cache_rows(), 0)

        self.run_rag()
        self.assertEqual(self.cache_rows(), 1)
        documents = self.service.documents()
        self.assertTrue(documents)
        removed = self.service.delete_document(documents[0]["id"])
        self.assertGreater(removed, 0)
        self.assertEqual(self.cache_rows(), 0)

    def test_invalidate_is_noop_for_other_kbs(self):
        self.run_rag()
        removed = sc.semantic_cache_invalidate(
            self.settings, "other-kb", reason="reindex"
        )
        self.assertEqual(removed, 0)
        self.assertEqual(self.cache_rows(), 1)


if __name__ == "__main__":
    unittest.main()
