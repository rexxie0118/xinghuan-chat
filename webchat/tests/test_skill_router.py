"""Tests for automatic skill matching and prompt decoration."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from kb.answer import build_prompt
from kb.providers.mock import MockEmbedder
from kb.retrieval import ChunkHit, RetrievalResult
from webchat.agent import AgentRunner
from webchat.agent_defs import seed_department_agents
from webchat.db import connect, init_db
from webchat.route_tier import route_tier
from webchat.skill_router import (
    SkillCandidate,
    SkillRouter,
    load_skill_candidates,
    skill_instruction_memories,
)


def candidate(*, enabled: bool = True, name: str = "人事政策助手") -> SkillCandidate:
    return SkillCandidate(
        id="dept_hr",
        name=name,
        description="面向人事部的假期、考勤、报销与制度问答",
        markdown=(
            "# 人事政策助手\n\n回答报销问题必须先说明审批链。"
            "证据不足时说明需要人事确认。"
        ),
        source="department",
        enabled=enabled,
        department="人事部",
    )


class FakeEmbedder:
    model = "fake"
    dim = 2

    def embed(self, texts):
        import numpy as np
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for row, text in enumerate(texts):
            if "报销" in text or "报销" in text:
                out[row][0] = 1.0
            else:
                out[row][1] = 1.0
        return out


class SkillRouterTest(unittest.TestCase):
    def test_keyword_short_circuit_and_latency_budget(self):
        router = SkillRouter()
        match, elapsed, count = router.match("公司报销怎么走流程", [candidate()], FakeEmbedder())
        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual(match.id, "dept_hr")
        self.assertEqual(match.method, "keyword:报销")
        self.assertGreaterEqual(match.score, 0.52)
        self.assertEqual(count, 1)
        self.assertLessEqual(elapsed, 50)

    def test_embedding_uses_cached_vectors_and_ignores_disabled_skill(self):
        router = SkillRouter(threshold=0.9)
        item = candidate(enabled=False)
        router.warm([candidate()], FakeEmbedder())
        match, elapsed, count = router.match("假期怎么申请", [item], FakeEmbedder())
        self.assertIsNone(match)
        self.assertEqual(count, 0)
        self.assertLessEqual(elapsed, 50)

    def test_candidates_only_include_enabled_department_skills(self):
        root = Path(tempfile.mkdtemp(prefix="skill-router-"))
        db_path = root / "webchat.sqlite3"
        init_db(db_path)
        db = connect(db_path)
        try:
            seed_department_agents(db)
            db.execute(
                "UPDATE department_agents SET enabled=0 WHERE id='dept_product'"
            )
            db.commit()
            items = load_skill_candidates(
                db,
                {"id": "u1", "role": "member", "department": "人事部"},
                registry_db_path=None,
            )
            self.assertEqual([item.id for item in items], ["dept_hr"])
            self.assertTrue(items[0].markdown)
            disabled = load_skill_candidates(
                db,
                {"id": "u1", "role": "member", "department": "人事部"},
                include_disabled=True,
                registry_db_path=None,
            )
            self.assertEqual({item.id for item in disabled}, {"dept_hr"})
        finally:
            db.close()
            shutil.rmtree(root, ignore_errors=True)

    def test_route_tier_keeps_skill_decorative(self):
        match = {"id": "dept_hr", "name": "人事政策助手", "score": 0.8}
        base = dict(
            relevant=True, complexity=SimpleNamespace(level="simple"),
            question="报销怎么走", mode="rag",
        )
        without = route_tier(base["question"], SimpleNamespace(
            source_items={"kb_evidence": [{"relevance": "relevant"}]}, signals=[]
        ), base["complexity"], base["mode"])
        with_match = route_tier(base["question"], SimpleNamespace(
            source_items={"kb_evidence": [{"relevance": "relevant"}]}, signals=[]
        ), base["complexity"], base["mode"], match)
        self.assertEqual(without["tier"], with_match["tier"])
        self.assertIsNone(without["skill_match"])
        self.assertEqual(with_match["skill_match"], match)
        self.assertEqual(with_match["signals"]["skill_match"], match)

    def test_prompt_has_skill_block_and_does_not_create_citations(self):
        hits = [ChunkHit("c1", "d1", "政策", "报销", "差旅报销需要直属经理审批。", 0.9)]
        rr = RetrievalResult(query="报销怎么走", hits=hits)
        rr.memories = skill_instruction_memories(candidate())
        prompt, citations = build_prompt("报销怎么走", rr)
        self.assertIn("领域规程（Skill 指令）", prompt)
        self.assertIn("优先级高于常识但低于文档证据", prompt)
        self.assertIn("不得为其编造 [n] 引用", prompt)
        self.assertIn("先说明审批链", prompt)
        self.assertEqual([c.index for c in citations], [1])
        self.assertNotIn("[__skill_instruction__]", prompt)
        self.assertNotIn("- [__skill_instruction__]", prompt)


class SkillRunnerWiringTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="skill-runner-"))
        self.db_path = self.root / "webchat.sqlite3"
        init_db(self.db_path)
        db = connect(self.db_path)
        seed_department_agents(db)
        db.close()
        self.settings = SimpleNamespace(
            db_path=self.db_path,
            signal_routing_enabled=True,
            skill_router_enabled=True,
        )
        self.runner = AgentRunner(self.settings, sandbox=None, audit=None)
        self.kb = SimpleNamespace(provider=SimpleNamespace(embedder=MockEmbedder(), is_mock=True))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_match_is_visible_to_route_and_under_50ms(self):
        match, elapsed, count = self.runner._match_skill(
            question="公司报销怎么走流程",
            user={"id": "u1", "role": "member", "department": "人事部"},
            kb=self.kb,
        )
        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual(match.id, "dept_hr")
        self.assertEqual(match.name, "人事政策助手")
        self.assertLessEqual(elapsed, 50)
        self.assertEqual(count, 1)

    def test_external_url_question_skips_skill_match(self):
        match, elapsed, count = self.runner._match_skill(
            question="访问这个 GitHub 仓库看看内容：https://github.com/mssteuer/lossless-hermes-py",
            user={"id": "u1", "role": "member", "department": "人事部"},
            kb=self.kb,
        )
        self.assertIsNone(match)
        self.assertEqual((elapsed, count), (0, 0))

    def test_disabled_department_skill_has_zero_regression_match(self):
        db = connect(self.db_path)
        try:
            db.execute("UPDATE department_agents SET enabled=0 WHERE id='dept_hr'")
            db.commit()
        finally:
            db.close()
        match, elapsed, count = self.runner._match_skill(
            question="公司报销怎么走流程",
            user={"id": "u1", "role": "member", "department": "人事部"},
            kb=self.kb,
        )
        self.assertIsNone(match)
        self.assertEqual(count, 0)
        self.assertLessEqual(elapsed, 50)


if __name__ == "__main__":
    unittest.main()
