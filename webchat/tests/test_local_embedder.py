"""macOS NaturalLanguage 本地 embedder：接口、工厂与确定性边界。"""

from __future__ import annotations

import unittest
from unittest import mock

import numpy as np

from kb.providers import build_embedder, build_provider
from kb.providers.base import ProviderError
from kb.providers.macos_nl import AppleNLEmbedder


class FakeEmbedding:
    """Vector per token; whitespace still follows Apple's nil behavior."""

    def __init__(self, dim: int = 5):
        self._dim = dim

    def dimension(self) -> int:
        return self._dim

    def vectorForString_(self, text: str):
        if not text.strip():
            return None
        length = float(len(text.strip()))
        # Deliberately non-unit so the embedder has to normalize.
        return [length, -length / 2, 0.25, -0.125, length / 4]


class AppleNLEmbedderTest(unittest.TestCase):
    def test_batches_normalize_and_report_stable_identity(self):
        embedder = AppleNLEmbedder(language="zh-Hans", embedding_factory=lambda _: FakeEmbedding(5))
        vectors = embedder.embed(["年假申请流程", "  \n  "])
        self.assertEqual(embedder.model, "macos-nl-word-zh-hans-5")
        self.assertEqual(embedder.language, "zh-Hans")
        self.assertEqual(embedder.dim, 5)
        self.assertEqual(vectors.shape, (2, 5))
        self.assertEqual(vectors.dtype, np.float32)
        np.testing.assert_allclose(np.linalg.norm(vectors, axis=1), [1.0, 1.0], atol=1e-6)
        np.testing.assert_allclose(vectors[1], [1.0, 0.0, 0.0, 0.0, 0.0], atol=1e-7)

    def test_missing_model_is_an_actionable_provider_error(self):
        with self.assertRaisesRegex(ProviderError, "没有 xx-yy 词向量模型"):
            AppleNLEmbedder(language="xx-YY", embedding_factory=lambda _: None)

    def test_invalid_dimension_is_rejected(self):
        with self.assertRaisesRegex(ProviderError, "维度无效"):
            AppleNLEmbedder(language="zh", embedding_factory=lambda _: FakeEmbedding(0))


class LocalEmbedderFactoryTest(unittest.TestCase):
    def test_openai_chat_can_pair_with_local_macos_embedding(self):
        fake = AppleNLEmbedder(embedding_factory=lambda _: FakeEmbedding(5))
        config = {
            "provider": {
                "kind": "openai-compatible",
                "base_url": "https://example.invalid/v1",
                "api_key": "test-key-123",
                "chat_model": "test-chat",
                "embedding_kind": "macos-nl",
                "embedding_language": "zh",
            }
        }
        with mock.patch("kb.providers.AppleNLEmbedder", return_value=fake) as factory:
            provider = build_provider(config)
        self.assertIs(provider.embedder, fake)
        self.assertEqual(provider.embedding_model, "macos-nl-word-zh-hans-5")
        self.assertEqual(provider.chat.chat_model, "test-chat")
        factory.assert_called_once_with(language="zh")

    def test_deepseek_first_class_path_respects_embedding_override(self):
        fake = AppleNLEmbedder(embedding_factory=lambda _: FakeEmbedding(5))
        with mock.patch("kb.providers.AppleNLEmbedder", return_value=fake):
            embedder = build_embedder(
                {"embedding_kind": "macos-nl", "embedding_language": "zh"},
                default_kind="mock",
            )
        self.assertIs(embedder, fake)

    def test_unknown_embedding_kind_fails_without_silent_mock(self):
        with self.assertRaisesRegex(ProviderError, "未知 embedding_kind=onnx"):
            build_embedder({"embedding_kind": "onnx"}, default_kind="mock")


if __name__ == "__main__":
    unittest.main()
