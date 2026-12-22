"""AgentRunner migration: one assembler decides RAG material and its audit."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from webchat import repository as repo
from webchat.agent import AgentRunner
from webchat.config import ROOT, Settings
from webchat.db import connect, init_db
from webchat.observability import AuditLog


@dataclass
class Answer:
    answer: "根据历史记录，锚点相同。 [1]"
    citations: list = None
    mode: str = "llm"
    confidence: float = 0.8

    def to_dict(self):
        return {
            "answer": self.answer,
            "citations": self.citations or [],
            "mode": self.mode,
            "confidence": self.confidence,
            "warnings": [],
            "context": {},
        }


class FakeKB:
    def __init__(self):
        self.info = SimpleNamespace(id="common", name="Common")
        self.provider = SimpleNamespace(is_mock=True)
        self.answer_calls = []

    def retrieve(self, _query):
        return {
            "hits": [{"doc_title": "手册", "text": "当前手册内容"}],
            "graph": {"nodes": [], "edges": []},
            "stats": {"timings": {}},
        }

    def answer(self, question, result, *, memories=None):
        self.answer_calls.append({"memories": memories})
        return Answer("根据历史记录回答。")

    def suggestions(self, _question, _result):
        return []


class AgentAssemblerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agent-assembler-"))
        self.db_path = self.tmp / "webchat.sqlite3"
        init_db(self.db_path)
        self.settings = Settings(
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
        )
        conn = connect(self.db_path)
        try:
            self.user = repo.create_user(
                conn, username="rex", display_name="Rex", password_hash="x"
            )
            self.conversation = repo.create_conversation(
                conn, user_id=self.user["id"], mode="rag"
            )
            old_conversation = repo.create_conversation(
                conn, user_id=self.user["id"], mode="rag"
            )
            repo.add_message(
                conn,
                conversation_id=old_conversation["id"],
                user_id=self.user["id"],
                role="user",
                content="上次部署的固定锚点是 deploy-anchor-4177",
            )
        finally:
            conn.close()
        self.audit = AuditLog(self.db_path)
        self.kb = FakeKB()
        self.runner = AgentRunner(
            self.settings,
            sandbox=None,
            memory_store=None,
            audit=self.audit,
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_time_query_uses_history_l2_and_records_budget_audit(self):
        result = self.runner.run(
            question="上次 deploy-anchor-4177 是什么结果？",
            mode="rag",
            user=self.user,
            conversation=self.conversation,
            history=[],
            kb=self.kb,
            on_status=lambda *_args: None,
        )
        self.assertIn("history_l2", result.meta["context_assembler"]["sources_hit"])
        self.assertGreater(
            result.meta["context_assembler"]["budget"]["section_tokens"]["history_l2"], 0
        )
        self.assertEqual(
            result.meta["context_assembler"]["priorities"]["history_l2"], 2
        )
        events = self.audit.query(
            user_id=self.user["id"], event_type="context_assemble"
        )
        self.assertEqual(len(events), 1)
        report = events[0]["metadata"]["report"]
        self.assertGreater(report["used_tokens"], 0)
        self.assertIn("section_tokens", report)
        self.assertNotIn("text", events[0]["metadata"])
        self.assertGreater(report["section_tokens"]["history_l2"], 0)


if __name__ == "__main__":
    unittest.main()
