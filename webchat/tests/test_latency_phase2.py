"""Latency phase 2: provider streaming, final replacement, and query reuse."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np

import kb.providers.local_fastembed as local_fastembed
from kb.answer import synthesize
from kb.providers.openai_compat import OpenAICompatProvider
from kb.retrieval import ChunkHit, RetrievalResult
from webchat.plugins.rag import answer as rag_answer


class StreamingChat:
    def __init__(self) -> None:
        self.deltas: list[list[str]] = []

    def stream_complete(
        self,
        _system: str,
        _user: str,
        *,
        max_tokens: int = 1200,
        on_delta: Any = None,
    ) -> str:
        deltas: list[str] = []
        for chunk in ("公司支持", "远程办公 [1]。"):
            deltas.append(chunk)
            if on_delta is not None:
                on_delta(chunk)
        self.deltas.append(deltas)
        return "".join(deltas)


class StreamingProvider:
    is_mock = False
    kind = "test"

    def __init__(self) -> None:
        self.chat = StreamingChat()


def retrieval_result() -> RetrievalResult:
    return RetrievalResult(
        query="远程办公怎么执行",
        hits=[
            ChunkHit(
                "c1", "d1", "制度", "远程办公",
                "公司支持每周两天远程办公。", 0.9,
            )
        ],
    )


class FakeSseResponse:
    def __init__(self, lines: list[bytes]) -> None:
        self.lines = lines

    def __enter__(self) -> "FakeSseResponse":
        return self

    def __exit__(self, *_args: Any) -> None:
        return None

    def __iter__(self):
        return iter(line.encode("utf-8") for line in self.lines)


def test_openai_compat_stream_emits_each_content_delta(monkeypatch) -> None:
    provider = OpenAICompatProvider(
        base_url="https://llm.example/v1",
        api_key="test-key",
        chat_model="test-flash",
        embedding_model="unused",
    )
    lines = [
        'data: {"choices":[{"delta":{"content":"第一"}}]}\n\n',
        'data: {"choices":[{"delta":{"content_list":true}}]}\n\n',
        'data: {"choices":[{"delta":{"content":"第二 [1]。"}}]}\n\n',
        "data: [DONE]\n\n",
    ]
    seen: list[str] = []

    def fake_urlopen(_request: Any, *, timeout: float) -> FakeSseResponse:
        assert timeout > 0
        return FakeSseResponse(lines)

    monkeypatch.setattr(
        "kb.providers.openai_compat.urllib.request.urlopen", fake_urlopen
    )
    text = provider.stream_complete("system", "user", on_delta=seen.append)

    assert text == "第一第二 [1]。"
    assert seen == ["第一", "第二 [1]。"]


def test_compose_streams_deltas_then_final_marked_answer() -> None:
    provider = StreamingProvider()
    deltas: list[str] = []
    statuses: list[str] = []
    finals: list[str] = []

    answer = synthesize(
        "远程办公怎么执行",
        retrieval_result(),
        provider,
        {},
        on_delta=deltas.append,
        on_status=lambda title, _detail: statuses.append(title),
        on_final=finals.append,
    )

    assert provider.chat.deltas == [["公司支持", "远程办公 [1]。"]]
    assert deltas == ["公司支持", "远程办公 [1]。"]
    assert finals and finals[-1] == answer.text
    assert "接地校验" in statuses
    assert answer.text == "公司支持远程办公 [1]。"


def test_fastembed_query_vector_is_reused_across_embedders(monkeypatch) -> None:
    calls = 0

    class FakeModel:
        def embed(self, values: list[str], *, batch_size: int = 32):
            nonlocal calls
            calls += 1
            assert batch_size == 32
            return np.asarray([[1.0, 0.0] for _ in values], dtype=np.float32)

    monkeypatch.setattr(local_fastembed, "_MODEL_CACHE", {})
    monkeypatch.setattr(local_fastembed, "_QUERY_CACHE", type(local_fastembed._QUERY_CACHE)())
    monkeypatch.setattr(local_fastembed, "_load_model", lambda *_args: FakeModel())

    left = local_fastembed.LocalFastembedEmbedder(dim=2)
    right = local_fastembed.LocalFastembedEmbedder(dim=2)
    left_vector = left.embed(["同一个查询"])
    right_vector = right.embed(["同一个查询"])

    assert calls == 1
    np.testing.assert_allclose(left_vector, right_vector)


def test_fastembed_document_batches_do_not_pollute_query_cache(monkeypatch) -> None:
    class FakeModel:
        def embed(self, values: list[str], *, batch_size: int = 32):
            return np.asarray(
                [[1.0, 0.0] for _ in values], dtype=np.float32
            )

    monkeypatch.setattr(local_fastembed, "_MODEL_CACHE", {})
    monkeypatch.setattr(local_fastembed, "_QUERY_CACHE", type(local_fastembed._QUERY_CACHE)())
    monkeypatch.setattr(local_fastembed, "_load_model", lambda *_args: FakeModel())
    embedder = local_fastembed.LocalFastembedEmbedder(dim=2)

    embedder.embed(["document one", "document two"])

    assert len(local_fastembed._QUERY_CACHE) == 0


def test_rag_capability_forwards_stream_callbacks() -> None:
    seen: dict[str, object] = {}

    class StreamingKB:
        def answer(self, _question, _result, **kwargs):
            seen.update(kwargs)
            return "ok"

    assert rag_answer(
        {
            "question": "q",
            "result": {},
            "kb": StreamingKB(),
            "on_delta": "delta-callback",
            "on_status": "status-callback",
            "on_final": "final-callback",
        }
    ) == "ok"
    assert seen["on_delta"] == "delta-callback"
    assert seen["on_status"] == "status-callback"
    assert seen["on_final"] == "final-callback"


def test_frontend_renders_stream_and_final_without_losing_old_delta() -> None:
    root = Path(__file__).parents[1]
    source = (root / "static/app.js").read_text(encoding="utf-8")
    assert 'name === "answer_delta"' in source
    assert 'name === "answer_final"' in source
    assert 'name === "delta"' in source


def test_compose_sends_marked_grounding_answer_as_final(monkeypatch) -> None:
    provider = StreamingProvider()
    finals: list[str] = []
    audits: list[dict] = []
    marked = "公司支持远程办公 [1]。（模型扩展）"

    monkeypatch.setattr(
        "webchat.grounding.judge_grounding", lambda *_args, **_kwargs: [False, True]
    )
    monkeypatch.setattr(
        "webchat.grounding.grounding_report",
        lambda supported, **_kwargs: {
            "status": "ok",
            "marked": True,
            "ratio": 0.0,
        },
    )
    monkeypatch.setattr(
        "webchat.grounding.render_marked_sentences", lambda *_args: marked
    )
    monkeypatch.setattr(
        "webchat.grounding.record_grounding_check",
        lambda _path, report, **_kwargs: audits.append(report),
    )

    answer = synthesize(
        "远程办公怎么执行",
        retrieval_result(),
        provider,
        {},
        on_delta=[],
        on_final=finals.append,
    )

    assert answer.text == marked
    assert finals == [marked]
    assert audits[-1]["marked"] is True
