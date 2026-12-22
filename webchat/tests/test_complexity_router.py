"""Phase-1 complexity routing: model levels, fallback, cache, audit, wiring."""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from webchat.agent import AgentRunner
from webchat.complexity import (
    ClassifyComplexity,
    ComplexityClassifier,
    ComplexityResult,
)
from webchat.config import ROOT, Settings
from webchat.db import connect, init_db
from webchat.observability import AuditLog


class FakeChat:
    model = "cheap-router"

    def __init__(self, raw: str | None = None, error: Exception | None = None):
        self.raw = raw
        self.error = error
        self.calls = 0
        self.prompts = []

    def complete(self, system: str, user: str, *, json_mode=False, max_tokens=1200):
        self.calls += 1
        self.prompts.append({"system": system, "user": user})
        if self.error is not None:
            raise self.error
        return self.raw or ""


class FakeKB:
    def __init__(self):
        self.info = SimpleNamespace(id="common", name="Common")
        self.provider = SimpleNamespace(is_mock=True)

    def retrieve(self, _query):
        return {
            "hits": [{"doc_title": "手册", "text": "内容"}],
            "graph": {"nodes": [], "edges": []},
            "stats": {"timings": {}},
        }

    def answer(self, _question, _result, *, memories=None):
        return SimpleNamespace(
            to_dict=lambda: {
                "answer": "知识库回答",
                "citations": [],
                "mode": "llm",
                "confidence": 0.8,
                "warnings": [],
                "context": {},
            }
        )

    def suggestions(self, _question, _result):
        return []


def settings(**overrides):
    values = {
        "complexity_router_enabled": True,
        "complexity_provider": "kb",
        "complexity_model": "cheap-router",
        "complexity_cache_seconds": 300,
        "complexity_cache_max_entries": 8,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class ComplexityClassifierTest(unittest.TestCase):
    def test_simple_level(self):
        chat = FakeChat('{"complexity":"simple"}')
        result = ComplexityClassifier(settings(), chat_provider=chat).classify(
            "公司年假有几天？", {"conversation_id": "c1"}
        )
        self.assertEqual(result.level, "simple")
        self.assertEqual(result.routed_as, "simple")
        self.assertEqual(result.source, "model")
        self.assertEqual(chat.calls, 1)

    def test_medium_level_and_json_prompt(self):
        chat = FakeChat('```json\n{"level": "MEDIUM"}\n```')
        result = ComplexityClassifier(settings(), chat_provider=chat).classify(
            "总结这份文档", {"conversation_id": "c1"}
        )
        self.assertEqual(result.level, "medium")
        self.assertEqual(chat.prompts[0]["user"].count("只输出 JSON"), 1)

    def test_complex_level_routes_as_medium_before_planner(self):
        chat = FakeChat('{"complexity":"complex"}')
        result = ComplexityClassifier(settings(), chat_provider=chat).classify(
            "迁移知识库并对比三套路由评测", {"conversation_id": "c1"}
        )
        self.assertEqual(result.level, "complex")
        self.assertEqual(result.routed_as, "medium")

    def test_public_function_supports_context_chat_provider(self):
        chat = FakeChat('{"complexity":"complex"}')
        level = ClassifyComplexity(
            "跨库迁移并生成报告",
            {"chat_provider": chat, "settings": settings()},
        )
        self.assertEqual(level, "complex")

    def test_invalid_json_falls_back_to_medium(self):
        chat = FakeChat("这是普通文本，不是 JSON")
        result = ComplexityClassifier(settings(), chat_provider=chat).classify(
            "解释这个概念", {"conversation_id": "c1"}
        )
        self.assertEqual(result.level, "medium")
        self.assertEqual(result.source, "fallback")
        self.assertEqual(result.reason, "ComplexityError")

    def test_unknown_level_falls_back_to_medium(self):
        chat = FakeChat('{"complexity":"ultra"}')
        result = ComplexityClassifier(settings(), chat_provider=chat).classify(
            "解释这个概念", {"conversation_id": "c1"}
        )
        self.assertEqual(result.level, "medium")
        self.assertEqual(result.source, "fallback")
        self.assertEqual(result.reason, "ComplexityError")

    def test_fallback_result_is_not_cached(self):
        chat = FakeChat('{"complexity":"simple"}')
        original_complete = chat.complete
        attempts = {"n": 0}

        def flaky(system, user, *, json_mode=False, max_tokens=1200):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("transient outage")
            return original_complete(
                system, user, json_mode=json_mode, max_tokens=max_tokens
            )

        chat.complete = flaky
        classifier = ComplexityClassifier(settings(), chat_provider=chat)
        first = classifier.classify("跨库迁移", {"conversation_id": "c1"})
        self.assertEqual(first.source, "fallback")
        self.assertEqual(first.level, "medium")
        second = classifier.classify("跨库迁移", {"conversation_id": "c1"})
        self.assertEqual(second.source, "model", "a transient outage must not pin medium")
        self.assertEqual(second.level, "simple")
        self.assertEqual(attempts["n"], 2)

    def test_provider_failure_falls_back_to_medium(self):
        chat = FakeChat(error=RuntimeError("provider unavailable"))
        result = ComplexityClassifier(settings(), chat_provider=chat).classify(
            "解释这个概念", {"conversation_id": "c1"}
        )
        self.assertEqual(result.level, "medium")
        self.assertEqual(result.source, "fallback")
        self.assertEqual(result.reason, "RuntimeError")

    def test_same_session_intent_is_cached_for_five_minutes(self):
        chat = FakeChat('{"complexity":"simple"}')
        now = [100.0]
        classifier = ComplexityClassifier(
            settings(), chat_provider=chat, clock=lambda: now[0]
        )
        context = {"conversation_id": "c1", "intent": "公司 年假  policy"}
        first = classifier.classify("公司年假 policy", context)
        now[0] += 299
        second = classifier.classify("  公司  年假  policy  ", context)
        self.assertEqual(first.level, second.level)
        self.assertFalse(first.cached)
        self.assertTrue(second.cached)
        self.assertEqual(chat.calls, 1)

        now[0] += 2
        third = classifier.classify("公司年假 policy", context)
        self.assertFalse(third.cached)
        self.assertEqual(chat.calls, 2)

    def test_cache_is_scoped_to_session(self):
        chat = FakeChat('{"complexity":"medium"}')
        classifier = ComplexityClassifier(settings(), chat_provider=chat)
        intent = {"intent": "same intent"}
        first = classifier.classify("same intent", {"conversation_id": "c1", **intent})
        second = classifier.classify("same intent", {"conversation_id": "c2", **intent})
        self.assertFalse(first.cached)
        self.assertFalse(second.cached)
        self.assertEqual(chat.calls, 2)

    def test_disabled_classifier_uses_safe_medium_without_model_call(self):
        chat = FakeChat('{"complexity":"complex"}')
        result = ComplexityClassifier(
            settings(complexity_router_enabled=False), chat_provider=chat
        ).classify("任意问题", {"conversation_id": "c1"})
        self.assertEqual(result.level, "medium")
        self.assertEqual(result.source, "disabled")
        self.assertEqual(chat.calls, 0)


class ComplexityRoutingAuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="complexity-router-"))
        self.db_path = self.tmp / "webchat.sqlite3"
        init_db(self.db_path)
        self.audit = AuditLog(self.db_path)
        self.chat = FakeChat('{"complexity":"complex"}')
        classifier = ComplexityClassifier(settings(), chat_provider=self.chat)
        self.runner = AgentRunner(
            settings(),
            sandbox=None,
            audit=self.audit,
            complexity_classifier=classifier,
        )

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_audit_records_question_summary_and_route(self):
        result = self.runner._classify_complexity(
            question="请迁移知识库并  对比路由评测",
            intent="请迁移知识库并  对比路由评测",
            kb=FakeKB(),
            history=[{"role": "user", "content": "背景"}],
            user={"id": "u1"},
            conversation={"id": "c1"},
        )
        assert result is not None
        self.assertEqual(result.level, "complex")
        events = self.audit.query(event_type="complexity_classify")
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["action"], "medium")
        self.assertEqual(event["conversation_id"], "c1")
        self.assertEqual(event["metadata"]["classification"], "complex")
        self.assertEqual(event["metadata"]["routed_as"], "medium")
        self.assertEqual(event["metadata"]["question_summary"], "请迁移知识库并 对比路由评测")
        self.assertNotIn("history", event["metadata"])

    def test_audit_records_cache_hit_without_second_model_call(self):
        context = dict(
            question="same intent",
            intent="same intent",
            kb=FakeKB(),
            history=[],
            user={"id": "u1"},
            conversation={"id": "c1"},
        )
        self.runner._classify_complexity(**context)
        self.runner._classify_complexity(**context)
        self.assertEqual(self.chat.calls, 1)
        events = self.audit.query(event_type="complexity_classify")
        self.assertEqual(len(events), 2)
        self.assertFalse(events[1]["metadata"]["cached"])
        self.assertTrue(events[0]["metadata"]["cached"])

    def test_agent_result_carries_complex_as_medium(self):
        settings_obj = Settings(
            root=ROOT,
            data_dir=self.tmp,
            db_path=self.db_path,
            kb_path=self.tmp / "kb.sqlite3",
            kb_config_path=ROOT / "kb.config.json",
            knowledge_dir=ROOT / "knowledge",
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
        classifier = ComplexityClassifier(settings(), chat_provider=self.chat)
        runner = AgentRunner(
            settings_obj,
            sandbox=None,
            audit=self.audit,
            complexity_classifier=classifier,
        )
        result = runner.run(
            question="迁移知识库并对比三套路由评测",
            mode="agent",
            user={"id": "u1", "role": "member"},
            conversation={"id": "c1"},
            history=[],
            kb=FakeKB(),
            on_status=lambda *_args: None,
        )
        self.assertEqual(result.meta["complexity"]["classification"], "complex")
        self.assertEqual(result.meta["complexity"]["routed_as"], "medium")
        router_steps = [step for step in result.trace if step["title"] == "复杂度路由"]
        self.assertEqual(len(router_steps), 1)
        self.assertEqual(router_steps[0]["data"]["routed_as"], "medium")
        self.assertEqual(self.chat.calls, 1)


class ComplexityOverlapTest(unittest.TestCase):
    """The classifier must overlap retrieval, never be a serial prelude."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="complexity-overlap-"))
        self.db_path = self.tmp / "webchat.sqlite3"
        init_db(self.db_path)
        self.audit = AuditLog(self.db_path)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _settings(self, **overrides):
        values = {
            "root": ROOT,
            "data_dir": self.tmp,
            "db_path": self.db_path,
            "kb_path": self.tmp / "kb.sqlite3",
            "kb_config_path": ROOT / "kb.config.json",
            "knowledge_dir": ROOT / "knowledge",
            "static_dir": self.tmp / "static",
            "agent_url": None,
            "agent_token": None,
            "agent_timeout": 10,
            "session_days": 7,
            "secure_cookie": False,
            "kb_provider": "mock",
            "seed_demo_users": False,
            "mini_agent_enabled": False,
        }
        values.update(overrides)
        return Settings(**values)

    def test_classification_overlaps_retrieval(self):
        retrieval_started = threading.Event()

        class GatedChat(FakeChat):
            def complete(self, system, user, *, json_mode=False, max_tokens=1200):
                # Deadlocks (and times out to fallback) unless retrieval is
                # already running concurrently.
                assert retrieval_started.wait(timeout=2), "retrieval never overlapped"
                return super().complete(
                    system, user, json_mode=json_mode, max_tokens=max_tokens
                )

        class GatedKB(FakeKB):
            def retrieve(self, query):
                retrieval_started.set()
                return super().retrieve(query)

        chat = GatedChat('{"complexity":"complex"}')
        classifier = ComplexityClassifier(
            settings(complexity_timeout=0.5), chat_provider=chat
        )
        runner = AgentRunner(
            self._settings(),
            sandbox=None,
            audit=self.audit,
            complexity_classifier=classifier,
        )
        result = runner.run(
            question="迁移知识库并对比三套路由评测",
            mode="agent",
            user={"id": "u1", "role": "member"},
            conversation={"id": "c1"},
            history=[],
            kb=GatedKB(),
            on_status=lambda *_args: None,
        )
        self.assertEqual(result.meta["complexity"]["source"], "model")
        self.assertEqual(result.meta["complexity"]["classification"], "complex")
        self.assertEqual(chat.calls, 1)
        # The audit event still carries the request-scoped context.
        events = self.audit.query(event_type="complexity_classify")
        self.assertEqual(len(events), 1)

    def test_slow_classifier_is_bounded_by_wait_timeout(self):
        class SlowChat(FakeChat):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.gate = threading.Event()
                self.finished = threading.Event()

            def complete(self, system, user, *, json_mode=False, max_tokens=1200):
                self.gate.wait(timeout=2)
                try:
                    return super().complete(
                        system, user, json_mode=json_mode, max_tokens=max_tokens
                    )
                finally:
                    self.finished.set()

        slow = SlowChat("{}")
        classifier = ComplexityClassifier(
            settings(complexity_timeout=0.05), chat_provider=slow
        )
        runner = AgentRunner(
            self._settings(complexity_timeout=0.05),
            sandbox=None,
            audit=self.audit,
            complexity_classifier=classifier,
        )
        started = time.perf_counter()
        result = runner.run(
            question="迁移知识库并对比三套路由评测",
            mode="agent",
            user={"id": "u1", "role": "member"},
            conversation={"id": "c1"},
            history=[],
            kb=FakeKB(),
            on_status=lambda *_args: None,
        )
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 0.6, "a slow classifier must not stall the turn")
        self.assertEqual(result.meta["complexity"]["classification"], "medium")
        self.assertEqual(result.meta["complexity"]["source"], "fallback")
        # Let the orphaned worker finish before tearDown removes the database.
        slow.gate.set()
        slow.finished.wait(timeout=1)

    def test_retrieval_failure_still_releases_the_classifier(self):
        class BrokenKB(FakeKB):
            def retrieve(self, _query):
                raise RuntimeError("retrieval exploded")

        chat = FakeChat('{"complexity":"simple"}')
        classifier = ComplexityClassifier(settings(), chat_provider=chat)
        runner = AgentRunner(
            self._settings(),
            sandbox=None,
            audit=self.audit,
            complexity_classifier=classifier,
        )
        started = time.perf_counter()
        result = runner.run(
            question="迁移知识库并对比三套路由评测",
            mode="agent",
            user={"id": "u1", "role": "member"},
            conversation={"id": "c1"},
            history=[],
            kb=BrokenKB(),
            on_status=lambda *_args: None,
        )
        self.assertIn("知识库检索暂时不可用", result.answer)
        self.assertLess(time.perf_counter() - started, 2.0)


if __name__ == "__main__":
    unittest.main()
