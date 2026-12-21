"""混合 provider：真实 chat + mock 向量降级（embedding 无配额场景）。"""

from __future__ import annotations

import unittest

from kb.providers import build_provider
from kb.providers.mock import MockEmbedder
from kb.providers.openai_compat import OpenAICompatProvider


CONFIG = {
    "provider": {
        "kind": "openai-compatible",
        "base_url": "https://example.invalid/v1",
        "api_key": "test-key-123",
        "chat_model": "glm-4.6",
        "embedding_model": "embedding-3",
        "embedding_kind": "mock",
    }
}


class HybridProviderTest(unittest.TestCase):
    def test_chat_real_embedding_mock(self):
        provider = build_provider(CONFIG)
        self.assertFalse(provider.is_mock)
        self.assertIsInstance(provider.embedder, MockEmbedder)
        self.assertIsInstance(provider.chat, OpenAICompatProvider)
        self.assertEqual(provider.chat.chat_model, "glm-4.6")
        # mock 向量与既有 KB 向量同维（256），旧索引继续可用
        vecs = provider.embedder.embed(["年假制度"])
        self.assertEqual(vecs.shape, (1, 256))

    def test_default_embedding_follows_kind(self):
        config = {**CONFIG, "provider": {**CONFIG["provider"]}}
        config["provider"].pop("embedding_kind")
        provider = build_provider(config)
        self.assertIsInstance(provider.embedder, OpenAICompatProvider)


if __name__ == "__main__":
    unittest.main()
