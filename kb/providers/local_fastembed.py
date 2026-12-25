"""本地 fastembed 向量后端。

BAAI/bge-small-zh-v1.5 运行在 ONNX Runtime/CPU 上；模型进程内懒加载并按配置缓存，
因此 ingest 与查询可以各自构造 embedder，但不会重复占用模型内存。
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from typing import Any, Sequence

import numpy as np

from .base import l2_normalize

DEFAULT_MODEL = "BAAI/bge-small-zh-v1.5"
DEFAULT_DIM = 512
DEFAULT_BATCH_SIZE = 32

_MODEL_CACHE: dict[tuple[str, str | None, int | None], Any] = {}
_MODEL_LOCK = threading.Lock()
_QUERY_CACHE: "OrderedDict[tuple[str, str | None, int | None, str], Any]" = OrderedDict()
_QUERY_CACHE_LOCK = threading.Lock()
_QUERY_CACHE_MAX = 128


def _load_model(model: str, cache_dir: str | None, threads: int | None) -> Any:
    """Load the ONNX model outside the hot embedding path."""
    from fastembed import TextEmbedding

    return TextEmbedding(model_name=model, cache_dir=cache_dir, threads=threads)


class LocalFastembedEmbedder:
    """EmbeddingProvider backed by a process-wide fastembed ONNX model."""

    def __init__(
        self,
        *,
        model: str = DEFAULT_MODEL,
        dim: int = DEFAULT_DIM,
        batch_size: int = DEFAULT_BATCH_SIZE,
        cache_dir: str | None = None,
        threads: int | None = None,
    ) -> None:
        self.model = model
        self._dim = int(dim)
        self.batch_size = max(1, int(batch_size))
        self.cache_dir = cache_dir
        self.threads = threads
        self._model: Any | None = None

    @property
    def dim(self) -> int:
        return self._dim

    def _model_instance(self) -> Any:
        if self._model is None:
            key = (self.model, self.cache_dir, self.threads)
            with _MODEL_LOCK:
                if self._model is None:
                    self._model = _MODEL_CACHE.get(key)
                    if self._model is None:
                        self._model = _load_model(*key)
                        _MODEL_CACHE[key] = self._model
        return self._model

    def embed(self, texts: Sequence[str]) -> np.ndarray:
        values = list(texts)
        if not values:
            return np.zeros((0, self._dim), dtype=np.float32)
        # Retrieval embeds one query; document batches can be large and must
        # not evict the small process-wide query working set.
        cache_key = (
            (self.model, self.cache_dir, self.threads, values[0])
            if len(values) == 1
            else None
        )
        with _QUERY_CACHE_LOCK:
            if cache_key is not None:
                cached = _QUERY_CACHE.get(cache_key)
                if cached is not None:
                    _QUERY_CACHE.move_to_end(cache_key)
                    return cached.copy()
        # 注意：这里不持模型锁 —— onnxruntime InferenceSession.Run 线程安全，
        # fastembed 的 HF tokenizers 内部有锁，tokenize 亦安全；并发查询/接地
        # 判定的编码必须能并行。_model_instance 内部用模块级 _MODEL_LOCK 双重
        # 检查，保证模型只加载一次（跨实例也安全）。
        # 8 并发压测曾因全锁串行 ~48 次嵌入拖到 20s+ 首字。
        output = np.asarray(
            list(self._model_instance().embed(values, batch_size=self.batch_size)),
            dtype=np.float32,
        )
        if output.shape[0] != len(values):
            raise RuntimeError(
                f"fastembed 返回行数不匹配：期望 {len(values)}，实际 {output.shape[0]}"
            )
        if output.shape[1] != self._dim:
            raise RuntimeError(
                f"fastembed 返回维度不匹配：期望 {self._dim}，实际 {output.shape[1]}"
            )
        output = l2_normalize(output)
        if cache_key is not None:
            with _QUERY_CACHE_LOCK:
                _QUERY_CACHE[cache_key] = output.copy()
                _QUERY_CACHE.move_to_end(cache_key)
                while len(_QUERY_CACHE) > _QUERY_CACHE_MAX:
                    _QUERY_CACHE.popitem(last=False)
        return output
