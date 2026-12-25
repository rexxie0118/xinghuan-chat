"""Tests for the local fastembed provider and embedding backfill."""
from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import numpy as np

from kb.backfill_embeddings import backfill_all
from kb.db import connect, init_schema
from kb.ingest import Ingester
from kb.providers import build_provider
from kb.providers.local_fastembed import (
    _MODEL_CACHE,
    _load_model,
    LocalFastembedEmbedder,
)


@dataclass
class FakeEmbedder:
    dim: int = 8
    loads: int = 0
    model: str = "fake-local"

    def embed(self, texts, batch_size=256):
        matrix = np.tile(np.arange(self.dim, dtype=np.float32) + 1, (len(texts), 1))
        norm = np.linalg.norm(matrix, axis=1, keepdims=True)
        return matrix / norm


@dataclass
class FakeProvider:
    embedder: FakeEmbedder
    kind: str = "local-fastembed"
    is_mock: bool = False

    @property
    def embedding_model(self):
        return self.embedder.model

    @property
    def dim(self):
        return self.embedder.dim


class LocalFastembedProviderTest(unittest.TestCase):
    def test_lazy_model_is_shared_and_normalized(self):
        saved_cache = dict(_MODEL_CACHE)
        _MODEL_CACHE.clear()
        calls: list[str] = []

        def loader(model, cache_dir, threads):
            calls.append(model)
            return FakeEmbedder()

        try:
            with patch("kb.providers.local_fastembed._load_model", loader):
                first = LocalFastembedEmbedder(dim=8)
                self.assertEqual(first.dim, 8)
                self.assertIsNone(first._model)
                vectors = first.embed(["测试", "local"])
                self.assertEqual(vectors.shape, (2, 8))
                self.assertEqual(vectors.dtype, np.float32)
                np.testing.assert_allclose(
                    np.linalg.norm(vectors, axis=1), np.ones(2), rtol=1e-6
                )
                second = LocalFastembedEmbedder(dim=8)
                second.embed(["reuse"])
                self.assertEqual(calls, ["BAAI/bge-small-zh-v1.5"])
                self.assertIs(first._model, second._model)
        finally:
            _MODEL_CACHE.clear()
            _MODEL_CACHE.update(saved_cache)

    def test_concurrent_first_embed_loads_model_once_across_instances(self):
        import threading
        import time

        saved_cache = dict(_MODEL_CACHE)
        _MODEL_CACHE.clear()
        n = 8
        load_lock = threading.Lock()
        calls: list[str] = []

        def loader(model, cache_dir, threads):
            time.sleep(0.02)  # 若锁回归，这里会放大竞态窗口便于发现重复加载
            with load_lock:
                calls.append(model)
            return FakeEmbedder()

        try:
            with patch("kb.providers.local_fastembed._load_model", loader):
                embedders = [LocalFastembedEmbedder(dim=8) for _ in range(n)]
                errors: list[Exception] = []

                def run(idx: int) -> None:
                    try:
                        embedders[idx].embed([f"q{idx}"])
                    except Exception as exc:  # noqa: BLE001
                        errors.append(exc)

                threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()

            self.assertEqual(errors, [])
            self.assertEqual(calls, ["BAAI/bge-small-zh-v1.5"])
            self.assertIsNotNone(embedders[0]._model)
            for embedder in embedders[1:]:
                self.assertIs(embedder._model, embedders[0]._model)
        finally:
            _MODEL_CACHE.clear()
            _MODEL_CACHE.update(saved_cache)

    def test_factory_accepts_embedding_override_and_stays_lazy(self):
        config = {
            "provider": {
                "kind": "openai-compatible",
                "api_key": "test-key",
                "embedding_kind": "local-fastembed",
                "embedding_model": "BAAI/bge-small-zh-v1.5",
                "embedding_dim": 512,
                "batch_size": 32,
            }
        }
        provider = build_provider(config)
        self.assertEqual(provider.kind, "openai-compatible")
        self.assertFalse(provider.is_mock)
        self.assertIsInstance(provider.embedder, LocalFastembedEmbedder)
        self.assertEqual(provider.embedding_model, "BAAI/bge-small-zh-v1.5")
        self.assertEqual(provider.dim, 512)
        self.assertIsNone(provider.embedder._model)

    def test_deployed_local_config_switches_embedding(self):
        path = Path(__file__).parents[1] / "kb.config.local.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(config["provider"]["embedding_kind"], "local-fastembed")
        self.assertEqual(config["provider"]["embedding_dim"], 512)
        self.assertNotIn("api_key", config["provider"])
        # The embedding comparison keeps RRF deterministic and avoids optional
        # LLM reranking; the answer/chat provider itself is unchanged.
        self.assertFalse(config["retrieval"]["use_rerank"])
        self.assertFalse(config["retrieval"]["use_corrective"])


class EmbeddingHookAndBackfillTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "kb_test.sqlite3"
        self.conn = connect(self.db)
        init_schema(self.conn)
        self.embedder = FakeEmbedder()
        self.provider = FakeProvider(self.embedder)

    def tearDown(self):
        self.conn.close()

    def test_new_document_is_embedded_incrementally(self):
        ingester = Ingester(
            self.conn,
            {"chunking": {}, "extraction": {"enabled": False}, "memory": {}},
            self.provider,
        )
        report = ingester.ingest_text(
            "# 新文档\n这是增量嵌入测试正文。",
            title="新文档",
            source_uri="/tmp/new-local.md",
        )
        self.assertEqual(report.chunks, 1)
        rows = self.conn.execute(
            "SELECT owner_id, model, dim, vec FROM vectors WHERE owner_kind='chunk'"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["model"], "fake-local")
        self.assertEqual(rows[0]["dim"], 8)
        vector = np.frombuffer(rows[0]["vec"], dtype=np.float32)
        np.testing.assert_allclose(np.linalg.norm(vector), 1.0, rtol=1e-6)
        self.assertEqual(self.embedder.loads, 0)

    def test_backfill_is_batched_and_resumable(self):
        now = "2026-12-24T00:00:00+00:00"
        self.conn.execute(
            "INSERT INTO documents(id,source_uri,title,doc_type,content,content_hash,"
            "created_at,updated_at,meta_json) VALUES(?,?,?,?,?,?,?,?,?)",
            ("doc", "/tmp/doc", "文档", "note", "body", "hash", now, now, "{}"),
        )
        for index in range(3):
            self.conn.execute(
                "INSERT INTO chunks(id,doc_id,ord,heading_path,text,char_start,char_end,"
                "created_at) VALUES(?,?,?,?,?,?,?,?)",
                (f"chk-{index}", "doc", index, "", f"text-{index}", 0, 1, now),
            )
        self.conn.execute(
            "INSERT INTO vectors(owner_kind,owner_id,model,dim,vec,updated_at)"
            " VALUES('chunk','chk-0','old-mock',3,?,?)",
            (np.zeros(3, dtype=np.float32).tobytes(), now),
        )
        self.conn.commit()
        with patch("kb.backfill_embeddings.build_provider", lambda cfg: self.provider):
            first = backfill_all(
                None, provider="mock", db_path=str(self.db), batch_size=2, limit=0
            )
            second = backfill_all(
                None, provider="mock", db_path=str(self.db), batch_size=2, limit=0
            )
        self.assertEqual(first["chunk_count"], 3)
        self.assertEqual(first["backfilled"], 3)
        self.assertEqual(first["batches"], 2)
        self.assertEqual(second["backfilled"], 0)
        rows = self.conn.execute(
            "SELECT model, dim FROM vectors WHERE owner_kind='chunk'"
        ).fetchall()
        self.assertEqual([(r["model"], r["dim"]) for r in rows], [("fake-local", 8)] * 3)


if __name__ == "__main__":
    unittest.main()
