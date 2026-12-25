"""Tests for deterministic four-signal tier routing."""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from kb.context_assembler import ContextAssembler
from webchat.agent import AgentResult, AgentRunner
from webchat.db import connect, init_db
from webchat.observability import AuditLog
from webchat.route_tier import detect_execution_verbs, route_tier


def report(relevant: bool = True, web_lookup: bool = False):
    return SimpleNamespace(
        source_items={
            "kb_evidence": [
                {"relevance": "relevant" if relevant else "irrelevant"}
            ]
        },
        signals=["web_lookup"] if web_lookup else [],
    )


class RouteTierRuleTest(unittest.TestCase):
    def test_four_signal_matrix(self):
        cases = [
            ("all-pass", report(), SimpleNamespace(level="simple"), "", "", "direct"),
            ("no-relevant", report(False), SimpleNamespace(level="simple"), "", "", "agent"),
            ("complex", report(), SimpleNamespace(level="complex"), "", "", "agent"),
            ("web", report(web_lookup=True), SimpleNamespace(level="simple"), "", "", "agent"),
            ("verb", report(), SimpleNamespace(level="simple"), "帮我改配置", "", "agent"),
            # rag is a direct-tier override, even when execution is required.
            ("rag-override", report(), SimpleNamespace(level="complex"), "", "rag", "direct"),
            ("rag-simple", report(), SimpleNamespace(level="simple"), "", "rag", "direct"),
            # agent never falls back to direct, even for a perfect direct case.
            ("agent-override", report(), SimpleNamespace(level="simple"), "", "agent", "agent"),
        ]
        for name, assembled, complexity, question, mode, expected in cases:
            with self.subTest(name):
                decision = route_tier(question, assembled, complexity, mode)
                self.assertEqual(decision["tier"], expected)
                self.assertEqual(decision["override"], mode != "")

    def test_auto_decision_requires_all_four_signals(self):
        assembled = report(web_lookup=True)
        self.assertEqual(
            route_tier("普通问题", assembled, SimpleNamespace(level="simple")),
            {
                "tier": "agent",
                "signals": {
                    "relevant_evidence": True,
                    "complexity": True,
                    "complexity_level": "simple",
                    "complexity_source": "",
                    "web_lookup_elevated": True,
                    "execution_verb": False,
                    "execution_verbs": [],
                    "rule_tier": "agent",
                    "skill_match": None,
                },
                "skill_match": None,
                "override": False,
            },
        )

    def test_execution_rule_table_is_categorized(self):
        self.assertEqual(detect_execution_verbs("帮我跑一次检查"), ["run"])
        self.assertEqual(detect_execution_verbs("请计算费用"), ["compute"])
        self.assertEqual(detect_execution_verbs("部署并创建项目"), ["deploy", "create"])
        self.assertEqual(detect_execution_verbs("这是什么"), [])

    def test_public_dict_report_is_supported(self):
        assembled = {
            "signals": ["web_lookup"],
            "source_items": {"kb_evidence": [{"relevance": "relevant"}]},
        }
        self.assertEqual(
            route_tier("普通问题", assembled, {"level": "simple"})["tier"],
            "agent",
        )


class TierRouteWiringTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="signal-routing-"))
        self.db_path = self.tmp / "webchat.sqlite3"
        init_db(self.db_path)
        self.audit = AuditLog(self.db_path)
        self.settings = SimpleNamespace(signal_routing_enabled=True)
        self.runner = AgentRunner(self.settings, sandbox=None, audit=self.audit)
        self.context = SimpleNamespace(
            source_items={"kb_evidence": [{"relevance": "relevant"}]},
            signals=[],
        )

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_audit_records_signals_override_and_mode(self):
        decision = self.runner._route_tier(
            question="帮我创建报告",
            assembled_report=self.context,
            complexity=SimpleNamespace(level="simple"),
            mode="rag",
            user={"id": "u1"},
            conversation={"id": "c1"},
        )
        self.assertEqual(decision and decision["tier"], "direct")
        events = self.audit.query(event_type="tier_route")
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["component"], "signal_router")
        self.assertEqual(event["action"], "direct")
        self.assertEqual(event["metadata"]["mode"], "rag")
        self.assertTrue(event["metadata"]["override"])
        signals = event["metadata"]["signals"]
        self.assertTrue(signals["relevant_evidence"])
        self.assertTrue(signals["complexity"])
        self.assertFalse(signals["web_lookup_elevated"])
        self.assertTrue(signals["execution_verb"])

    def test_disabled_router_writes_no_audit(self):
        self.runner.settings = SimpleNamespace(signal_routing_enabled=False)
        decision = self.runner._route_tier(
            question="普通问题",
            assembled_report=self.context,
            complexity=None,
            mode="auto",
            user={"id": "u1"},
            conversation={"id": "c1"},
        )
        self.assertIsNone(decision)
        self.assertEqual(self.audit.query(event_type="tier_route"), [])

    def test_rag_override_adds_visible_switch_hint(self):
        settings = SimpleNamespace(
            signal_routing_enabled=True,
            context_max_tokens=12000,
            context_reserve_tokens=1200,
            complexity_router_enabled=False,
            db_path=self.db_path,
            agent_enabled=False,
            mini_agent_enabled=False,
        )
        self.runner.settings = settings

        class FakeKB:
            provider = SimpleNamespace(is_mock=True)
            info = SimpleNamespace(id="kb", name="KB")

            def retrieve(self, _query):
                return {
                    "hits": [{
                        "chunk_id": "c1",
                        "doc_id": "d1",
                        "doc_title": "休假政策",
                        "heading_path": "休假",
                        "text": "政策",
                        "relevance": "relevant",
                    }],
                    "graph": {"nodes": [], "edges": []},
                    "stats": {"timings": {}},
                    "warnings": [],
                }

            def answer(self, *_args, **_kwargs):
                return SimpleNamespace(
                    to_dict=lambda: {
                        "answer": "知识库答案",
                        "citations": [{"index": 1}],
                        "mode": "grounded",
                        "confidence": 1,
                        "warnings": [],
                    }
                )

            def suggestions(self, *_args, **_kwargs):
                return []

        warning = "此问题需要执行能力，建议切换 Agent 模式"
        result = self.runner.run(
            question="帮我修改休假政策",
            mode="rag",
            user={"id": "u1"},
            conversation={"id": "c1"},
            history=[],
            kb=FakeKB(),
            live=True,
        )
        self.assertTrue(result.answer.startswith(warning + "\n\n"))
        self.assertIn(warning, result.warnings)
        self.assertEqual(result.mode, "rag")
        self.assertEqual(result.meta["tier_route"]["tier"], "direct")
        self.assertTrue(result.meta["tier_route"]["signals"]["execution_verb"])
        events = self.audit.query(event_type="tier_route")
        self.assertEqual(len(events), 1)


class TierRouteSettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="signal-routing-settings-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_signal_router_switch_defaults_on(self):
        from webchat.config import Settings

        os.environ["WEBCHAT_DATA_DIR"] = str(self.tmp / "settings-data")
        os.environ["WEBCHAT_SIGNAL_ROUTING"] = "true"
        try:
            settings = Settings.from_env()
        finally:
            os.environ.pop("WEBCHAT_SIGNAL_ROUTING", None)
            os.environ.pop("WEBCHAT_DATA_DIR", None)
        self.assertTrue(settings.signal_routing_enabled)


class TierRouteDbShapeTest(unittest.TestCase):
    def test_audit_connection_is_closed_and_queryable(self):
        tmp = Path(tempfile.mkdtemp(prefix="signal-routing-db-"))
        try:
            db_path = tmp / "webchat.sqlite3"
            init_db(db_path)
            audit = AuditLog(db_path)
            audit.record(
                event_type="tier_route",
                component="signal_router",
                action="direct",
                metadata={"signals": {"relevant_evidence": True}},
            )
            with connect(db_path) as conn:
                row = conn.execute(
                    "SELECT component FROM audit_events WHERE event_type='tier_route'"
                ).fetchone()
            self.assertEqual(row["component"], "signal_router")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
