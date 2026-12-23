"""LLM-assisted relevance stages for the RAG pipeline.

Both stages are deliberately fail-open: a malformed response, provider error, or
timeout never changes retrieval into a hard failure. Corrective audit records
contain queries and score distributions only; prompts and model output text are
not persisted.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from typing import Any, Sequence

from .util import truncate

LABEL_SCORE = {"relevant": 1.0, "marginal": 0.5, "irrelevant": 0.0}


def parse_json_object(raw: str) -> dict[str, Any]:
    """Parse the first JSON object embedded in an LLM response."""
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("response has no JSON object")
    data = json.loads(raw[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("response JSON is not an object")
    return data


def score_labels(items: Sequence[Any], raw: str) -> dict[int, float]:
    """Normalize item labels to 0/0.5/1; unknown items and labels are ignored."""
    data = parse_json_object(raw)
    values = data.get("labels") or data.get("items") or []
    out: dict[int, float] = {}
    if not isinstance(values, list):
        return out
    for value in values:
        if not isinstance(value, dict):
            continue
        try:
            index = int(value.get("i") or value.get("index") or 0)
        except (TypeError, ValueError):
            continue
        if index < 1 or index > len(items):
            continue
        label = str(value.get("label") or "").strip().lower()
        if label not in LABEL_SCORE:
            continue
        out[index] = LABEL_SCORE[label]
    return out


def score_relevance(
    provider: Any,
    query: str,
    items: Sequence[Any],
    *,
    max_chars: int = 320,
    max_tokens: int = 450,
) -> dict[int, float]:
    """Ask a small JSON model to label each candidate as relevant/marginal/irrelevant."""
    if not items:
        return {}
    listing = "\n\n".join(
        f"[{index}] {truncate(str(item), max_chars)}" for index, item in enumerate(items, 1)
    )
    prompt = (
        f"问题：{query}\n\n候选片段：\n{listing}\n\n"
        "判断每个片段能否回答问题。只输出 JSON："
        '{"labels":[{"i":1,"label":"relevant"}]}，'
        'label 只能是 relevant/marginal/irrelevant。'
    )
    raw = provider.chat.complete(
        "你是检索证据相关性判定器，只输出 JSON。", prompt, json_mode=True, max_tokens=max_tokens
    )
    return score_labels(items, raw)


def rewrite_query(provider: Any, query: str, evidence: Sequence[Any], *, max_tokens: int = 160) -> str:
    """Rewrite an ambiguous query from low-scoring evidence; return the original on failure."""
    keywords = "\n".join(f"- {truncate(str(item), 220)}" for item in evidence[:5])
    prompt = (
        f"原问题：{query}\n\n低相关证据片段：\n{keywords}\n\n"
        "基于低相关证据中的实体、别名和时间信息改写检索查询：消歧、去掉口语和停用词，"
        "必要时补充同义词。只输出一行查询，不要解释。"
    )
    rewritten = provider.chat.complete(
        "你是检索查询改写器。", prompt, max_tokens=max_tokens
    ).strip()
    lines = [line.strip(" -\t") for line in rewritten.splitlines() if line.strip()]
    rewritten = lines[0] if lines else ""
    if len(rewritten) > 240:
        rewritten = rewritten[:240].strip()
    return rewritten or query


def rerank_scores(
    provider: Any,
    query: str,
    items: Sequence[Any],
    max_chars: int = 280,
    max_tokens: int = 900,
    *,
    normalize: bool = True,
) -> dict[int, float]:
    """Pointwise rerank candidates with 0-10 relevance scores in one JSON call."""
    if not items:
        return {}
    listing = "\n\n".join(
        f"[{index}] {truncate(str(item), max_chars)}" for index, item in enumerate(items, 1)
    )
    prompt = (
        f"问题：{query}\n\n候选片段：\n{listing}\n\n"
        "逐个给片段与问题的相关性打分（0-10，10 最相关）。只输出 JSON："
        '{"scores":[{"i":1,"score":7}]}，不要解释。'
    )
    raw = provider.chat.complete(
        "你是检索结果重排器，只输出 JSON。", prompt, json_mode=True, max_tokens=max_tokens
    )
    data = parse_json_object(raw)
    values = data.get("scores") or []
    out: dict[int, float] = {}
    if not isinstance(values, list):
        return out
    for value in values:
        if not isinstance(value, dict):
            continue
        try:
            index = int(value.get("i") or value.get("index") or 0)
            score = float(value.get("score"))
        except (TypeError, ValueError):
            continue
        if 1 <= index <= len(items):
            value = max(0.0, min(score, 10.0))
            out[index] = value / 10.0 if normalize else value
    return out


def judge_and_score(
    provider: Any,
    query: str,
    items: Sequence[Any],
    *,
    max_chars: int = 280,
    max_tokens: int = 1200,
) -> tuple[dict[int, str], dict[int, float]]:
    """One bounded pointwise call for both corrective labels and rerank scores.

    Corrective resolution still happens before final ordering; combining the
    wire calls prevents two sequential model round trips on every request.
    """
    if not items:
        return {}, {}
    listing = "\n\n".join(
        f"[{index}] {truncate(str(item), max_chars)}" for index, item in enumerate(items, 1)
    )
    prompt = (
        f"问题：{query}\n\n候选片段：\n{listing}\n\n"
        "对每个片段：判断 label（relevant/marginal/irrelevant）并打相关性 score（0-10）。"
        '只输出 JSON：{"items":[{"i":1,"label":"relevant","score":8}]}。'
    )
    raw = provider.chat.complete(
        "你是检索证据判定和重排器，只输出 JSON。", prompt, json_mode=True, max_tokens=max_tokens
    )
    data = parse_json_object(raw)
    values = data.get("items") or []
    labels: dict[int, str] = {}
    scores: dict[int, float] = {}
    if not isinstance(values, list):
        return labels, scores
    for value in values:
        if not isinstance(value, dict):
            continue
        try:
            index = int(value.get("i") or value.get("index") or 0)
            score = float(value.get("score"))
        except (TypeError, ValueError):
            continue
        label = str(value.get("label") or "").strip().lower()
        if 1 <= index <= len(items) and label in LABEL_SCORE:
            labels[index] = label
        if 1 <= index <= len(items):
            scores[index] = max(0.0, min(score, 10.0))
    return labels, scores


def labels_for(indices: dict[int, float]) -> list[str]:
    values = indices.values() if isinstance(indices, dict) else indices
    return [
        "relevant" if value >= 1.0 else "marginal" if value >= 0.5 else "irrelevant"
        for value in values
    ]


def distribution(labels: Sequence[str]) -> dict[str, int]:
    counts = Counter(labels)
    return {name: int(counts.get(name, 0)) for name in ("relevant", "marginal", "irrelevant")}


def enabled(name: str, default: bool = True) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}
