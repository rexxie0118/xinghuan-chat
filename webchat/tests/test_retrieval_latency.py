# -*- coding: utf-8 -*-

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from kb.retrieval import Retriever
from webchat.knowledge import KnowledgeService


class FakePgConnection:
    is_postgres = True

    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    def execute(self, sql: str, params: object = ()) -> object:
        self.calls.append((sql, params))
        return SimpleNamespace(
            fetchall=lambda: [
                {"id": "chunk-2", "text": "has SSO"},
                {"id": "chunk-1", "text": "has 登录 and SSO"},
            ]
        )


class FakeConnection:
    def close(self) -> None:
        return None


def make_retriever(conn=None, cfg: dict | None = None) -> Retriever:
    retriever = Retriever.__new__(Retriever)
    retriever.conn = conn
    retriever.cfg = cfg or {}
    retriever._vector_top_score = 0.0
    retriever._fts_top_score = 0.0
    return retriever


def test_postgres_fts_uses_one_batched_union_scan() -> None:
    conn = FakePgConnection()
    retriever = make_retriever(conn)

    hits = retriever._fts_search("统一登录 服务 SSO", k=5)

    assert len(conn.calls) == 1
    sql, params = conn.calls[0]
    assert "ILIKE ANY" in sql
    assert "LIMIT" in sql
    patterns = ["%统一%", "%一登%", "%登录%", "%服务%", "%sso%"]
    assert params == (patterns, 40)
    # Preserve the caller's term-hit ranking; SQLite RRF consumes ranks.
    assert hits == [("chunk-1", 2.0), ("chunk-2", 1.0)]


def test_unknown_terms_uses_retrieval_scores_without_corpus_scan() -> None:
    retriever = make_retriever(cfg={"unknown_top_score": 0.5})
    retriever._vector_top_score = 0.72
    retriever._fts_top_score = 0.0
    assert retriever._unknown_terms("统一登录服务") == []

    retriever._vector_top_score = 0.0
    retriever._fts_top_score = 0.49
    assert retriever._unknown_terms("统一登录服务") == ["统", "登", "录", "服", "务"]


def test_knowledge_service_pool_reuses_and_rebinds_retriever() -> None:
    service = KnowledgeService.__new__(KnowledgeService)
    service._retriever_pool = []
    service._retriever_pool_lock = __import__("threading").Lock()
    service.cfg = {}
    service.provider = object()
    service._config_k = lambda k=None: 6
    service._graph_for_result = lambda conn, result: {"nodes": [], "edges": []}
    connections = iter([FakeConnection(), FakeConnection()])
    service._connection = lambda: next(connections)

    fake = SimpleNamespace(bind_calls=0)
    fake.bind = lambda conn: setattr(fake, "bind_calls", fake.bind_calls + 1)
    fake.search = lambda question, k: SimpleNamespace(
        hits=[],
        seeds=[],
        unknown_terms=[],
        memories=[],
        timings={},
        to_dict=lambda: {"hits": []},
    )

    with patch("webchat.knowledge.Retriever", return_value=fake) as factory:
        service.retrieve("first question")
        service.retrieve("second question")

    assert factory.call_count == 1
    assert fake.bind_calls == 2
