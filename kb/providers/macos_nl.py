"""macOS NaturalLanguage word-vector embedder（完全本地，无网络、无 API Key）。

Apple's sentence embedding is available, but in tests on this host it produced
very high similarity (>0.9 cosine) even across unrelated Chinese HR, finance,
and meeting texts.  Aggregating Apple word vectors over the KB's existing
Chinese character/bigram tokens preserves useful relative ranking while staying
dependency-free at runtime.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

import numpy as np

from ..textutil import embed_tokens
from .base import ProviderError, l2_normalize

# macOS requires BCP-47 language ids. User config often says "zh", while Apple
# needs a script suffix for Simplified Chinese.
_LANGUAGE_ALIASES = {
    "zh": "zh-Hans",
    "zh-cn": "zh-Hans",
    "zh-hans": "zh-Hans",
    "zh-hans-cn": "zh-Hans",
    "zh-tw": "zh-Hant",
    "zh-hk": "zh-Hant",
    "zh-hant": "zh-Hant",
}


def _normalize_language(language: str | None) -> str:
    value = (language or "zh").strip().lower().replace("_", "-")
    return _LANGUAGE_ALIASES.get(value, value)


def load_word_embedding(language: str | None) -> Any:
    """Load Apple's word embedding; return ``None`` when the locale has no model."""
    language = _normalize_language(language)
    try:
        import NaturalLanguage as nl
    except Exception as exc:
        raise ProviderError(
            "macos-nl embedder 需要 PyObjC NaturalLanguage；请安装 "
            "pyobjc-framework-NaturalLanguage"
        ) from exc
    embedding = nl.NLEmbedding.wordEmbeddingForLanguage_(language)
    if embedding is None:
        raise ProviderError(f"macOS NaturalLanguage 没有 {language} 词向量模型")
    return embedding


class AppleNLEmbedder:
    """``EmbeddingProvider`` backed by NLEmbedding word vectors."""

    def __init__(
        self,
        *,
        language: str | None = None,
        embedding_factory: Callable[[str], Any] | None = None,
    ) -> None:
        self._language = _normalize_language(language)
        factory = embedding_factory or load_word_embedding
        self._embedding = factory(self._language)
        if self._embedding is None:
            raise ProviderError(f"macOS NaturalLanguage 没有 {self._language} 词向量模型")
        try:
            dimension = int(self._embedding.dimension())
        except (AttributeError, TypeError, ValueError) as exc:
            raise ProviderError("macOS NaturalLanguage 词向量缺少有效 dimension") from exc
        if dimension <= 0:
            raise ProviderError(f"macOS NaturalLanguage {self._language} 词向量维度无效")
        self._dim = dimension
        self._token_cache: dict[str, np.ndarray | None] = {}
        # Stable identity: language or Apple model dimension changes vectors, so
        # it must also produce a different KB embedding model id.
        self.model = f"macos-nl-word-{self._language.lower()}-{dimension}"

    @property
    def language(self) -> str:
        return self._language

    @property
    def dim(self) -> int:
        return self._dim

    def _token_vector(self, token: str) -> np.ndarray | None:
        if token in self._token_cache:
            return self._token_cache[token]
        raw = self._embedding.vectorForString_(token)
        vector = None if raw is None else np.asarray(raw, dtype=np.float32)
        if vector is not None and vector.shape != (self._dim,):
            raise ProviderError(
                f"macOS NaturalLanguage token 返回 {vector.shape} 维向量，期望 {self._dim}"
            )
        # Apple calls are relatively expensive during bulk ingestion. Bound the
        # cache so a very large multilingual corpus cannot grow without limit.
        if len(self._token_cache) >= 8192:
            self._token_cache.clear()
        self._token_cache[token] = vector
        return vector

    def embed(self, texts: Sequence[str]) -> np.ndarray:
        out = np.zeros((len(texts), self._dim), dtype=np.float32)
        for index, text in enumerate(texts):
            vector = np.zeros(self._dim, dtype=np.float32)
            total_weight = 0.0
            for token, weight in embed_tokens(text):
                token_vector = self._token_vector(token)
                if token_vector is not None:
                    vector += token_vector * float(weight)
                    total_weight += float(weight)
            if total_weight <= 0:
                # Deterministic fallback when every token is OOV or input is blank.
                out[index, 0] = 1.0
            else:
                out[index] = vector / total_weight
        return l2_normalize(out)
