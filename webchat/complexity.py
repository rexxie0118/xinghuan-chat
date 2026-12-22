"""Lightweight pre-routing complexity classification.

The classifier is intentionally independent from execution: it only chooses
simple / medium / complex, while the current agent path remains responsible
for handling simple and medium requests. Complex requests are temporarily
routed as medium until the phase-2 Planner lands.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from typing import Any, Mapping

COMPLEXITY_LEVELS = ("simple", "medium", "complex")
DEFAULT_LEVEL = "medium"


@dataclass(frozen=True)
class ComplexityResult:
    level: str = DEFAULT_LEVEL
    source: str = "fallback"
    reason: str = ""
    model: str = ""
    duration_ms: int = 0
    cached: bool = False

    @property
    def routed_as(self) -> str:
        """The phase-1 route; Planner is not installed yet."""
        return "medium" if self.level == "complex" else self.level


class ComplexityError(Exception):
    """Raised by a chat backend; callers must fall back to medium."""


def _get(source: Any, name: str, default: Any = None) -> Any:
    if isinstance(source, Mapping):
        return source.get(name, default)
    value = getattr(source, name, default)
    return default if value is None and default is not None else value


def _chat_from_context(context: Any) -> Any | None:
    """Allow direct injection via context for tests and lightweight callers."""
    provider = _get(context, "chat_provider")
    if provider is not None:
        return provider
    kb = _get(context, "kb")
    if kb is not None:
        provider = getattr(kb, "provider", None)
        if provider is not None:
            return getattr(provider, "chat", None)
    return None


def _settings_from_context(context: Any) -> Any | None:
    return _get(context, "settings")


def _extract_json(raw: str) -> dict[str, Any]:
    """Best-effort JSON extraction for fenced or prefixed model output."""
    text = (raw or "").strip()
    if not text:
        raise ComplexityError("empty response")
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL | re.IGNORECASE)
    if fenced:
        text = fenced.group(1)
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            raise ComplexityError("response is not JSON") from None
        try:
            value = json.loads(match.group(0))
        except json.JSONDecodeError as exc:
            raise ComplexityError(f"invalid JSON: {exc.msg}") from exc
    if not isinstance(value, dict):
        raise ComplexityError("JSON root is not an object")
    return value


def _level_from_payload(payload: Mapping[str, Any]) -> str:
    aliases = {
        "simple": "simple", "low": "simple", "easy": "simple", "简单": "simple",
        "medium": "medium", "middle": "medium", "normal": "medium", "中等": "medium",
        "complex": "complex", "hard": "complex", "difficult": "complex", "复杂": "complex",
    }
    raw = ""
    for key in ("complexity", "level", "label", "classification", "result"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            raw = value
            break
    level = aliases.get(raw.strip().lower())
    if level is None:
        raise ComplexityError("unknown complexity level")
    return level


def _intent_key(context: Any, question: str) -> str:
    intent = str(_get(context, "intent", "") or question)
    normalized = re.sub(r"\s+", " ", intent.strip().lower())
    conversation_id = str(_get(context, "conversation_id", "") or "")
    digest = hashlib.sha256(normalized.encode("utf-8", "replace")).hexdigest()
    return f"{conversation_id}:{digest}"


def _new_chat_provider(settings: Any) -> Any:
    """Build a no-retry OpenAI-compatible client for the configured cheap model."""
    from kb.providers.openai_compat import OpenAICompatProvider

    provider_kind = str(_get(settings, "complexity_provider", "deepseek") or "deepseek").lower()
    if provider_kind not in {"deepseek", "openai-compatible", "openai"}:
        raise ComplexityError(f"unsupported complexity provider: {provider_kind}")
    key_env = str(_get(settings, "complexity_api_key_env", "DEEPSEEK_API_KEY") or "")
    api_key = (os.getenv(key_env) if key_env else "").strip()
    if not api_key:
        raise ComplexityError("complexity API key is not configured")
    base_url = str(_get(settings, "complexity_base_url", "") or "").strip()
    if not base_url:
        if provider_kind == "deepseek":
            base_url = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1")
        elif provider_kind == "openai":
            base_url = "https://api.openai.com/v1"
        else:
            raise ComplexityError("complexity base_url is not configured")
    return OpenAICompatProvider(
        base_url=base_url.rstrip("/"),
        api_key=api_key,
        chat_model=str(_get(settings, "complexity_model", "deepseek-chat") or "deepseek-chat"),
        # Classification never embeds. Keep the dependency shape without using
        # or persisting an embedding API key.
        embedding_model="mock-hash-256",
        timeout=max(0.1, float(_get(settings, "complexity_timeout", 0.5) or 0.5)),
        max_retries=1,
    )


def ClassifyComplexity(question: str, context: Any, *, classifier: Any | None = None) -> str:
    """Public lightweight entry point required by the phase-1 specification.

    ``context`` may carry settings/history/kb and usually comes from AgentRunner.
    A plain string is returned so callers do not depend on result metadata.
    """
    if classifier is None:
        classifier = ComplexityClassifier(_settings_from_context(context))
    result = classifier.classify(question, context)
    return result.level


class ComplexityClassifier:
    """One cheap model call per uncached intent, with a safe medium fallback."""

    def __init__(
        self,
        settings: Any,
        *,
        chat_provider: Any | None = None,
        cache: OrderedDict[str, tuple[float, ComplexityResult]] | None = None,
        clock: Any = time.monotonic,
    ) -> None:
        self.settings = settings
        self._chat_provider = chat_provider
        self._cache: OrderedDict[str, tuple[float, ComplexityResult]] = cache or OrderedDict()
        self._cache_lock = threading.Lock()
        self._clock = clock

    def _provider(self, context: Any) -> Any:
        if self._chat_provider is not None:
            return self._chat_provider
        provider_kind = str(_get(self.settings, "complexity_provider", "deepseek") or "deepseek").lower()
        if provider_kind == "kb":
            chat = _chat_from_context(context)
            if chat is not None:
                return chat
            raise ComplexityError("kb chat provider unavailable")
        return _new_chat_provider(self.settings)

    def _cache_ttl(self) -> float:
        return max(0.0, float(_get(self.settings, "complexity_cache_seconds", 300) or 0))

    def _cache_limit(self) -> int:
        return max(1, int(_get(self.settings, "complexity_cache_max_entries", 256) or 1))

    def _cached(self, key: str) -> ComplexityResult | None:
        now = self._clock()
        ttl = self._cache_ttl()
        if ttl <= 0:
            return None
        with self._cache_lock:
            item = self._cache.get(key)
            if item is None:
                return None
            expires_at, value = item
            if expires_at <= now:
                self._cache.pop(key, None)
                return None
            self._cache.move_to_end(key)
            return replace(value, cached=True)

    def _store(self, key: str, value: ComplexityResult) -> None:
        ttl = self._cache_ttl()
        if ttl <= 0:
            return
        now = self._clock()
        limit = self._cache_limit()
        with self._cache_lock:
            self._cache[key] = (now + ttl, value)
            self._cache.move_to_end(key)
            while len(self._cache) > limit:
                self._cache.popitem(last=False)

    def classify(self, question: str, context: Any) -> ComplexityResult:
        if not bool(_get(self.settings, "complexity_router_enabled", True)):
            return ComplexityResult(level=DEFAULT_LEVEL, source="disabled", model="")
        key = _intent_key(context, question)
        cached = self._cached(key)
        if cached is not None:
            return cached

        started = time.perf_counter()
        model = ""
        try:
            provider = self._provider(context)
            model = str(getattr(provider, "chat_model", "") or getattr(provider, "model", ""))
            history = _get(context, "history", []) or []
            recent = []
            for item in history[-6:]:
                if isinstance(item, Mapping) and item.get("role") == "user":
                    text = str(item.get("content") or "").strip()
                    if text:
                        recent.append(text[:300])
            prompt = "请判断当前用户请求的执行复杂度。\n\n当前问题：\n" + question.strip()[:1200]
            if recent:
                prompt += "\n\n近期对话（仅用于理解指代）：\n" + "\n".join(recent)
            prompt += (
                "\n\n判定维度：是否需要工具调用、是否需要多步执行、是否跨知识库/数据源、"
                "是否长时执行。简单事实查找或寒暄=simple；单步检索或常规助手任务=medium；"
                "需要多工具/跨库/长时编排=complex。只输出 JSON："
                '{"complexity":"simple|medium|complex"}。'
            )
            raw = provider.complete(
                "你是复杂度路由器。只输出一个 JSON 对象，不要输出解释。",
                prompt,
                json_mode=True,
                max_tokens=32,
            )
            level = _level_from_payload(_extract_json(raw))
            result = ComplexityResult(
                level=level,
                source="model",
                model=model,
                duration_ms=max(0, int((time.perf_counter() - started) * 1000)),
            )
        except Exception as exc:  # noqa: BLE001 - routing must never break chat
            result = ComplexityResult(
                level=DEFAULT_LEVEL,
                source="fallback",
                reason=type(exc).__name__,
                model=model,
                duration_ms=max(0, int((time.perf_counter() - started) * 1000)),
            )
        # Never cache a fallback: a transient outage would otherwise pin
        # "medium" for the whole TTL and suppress recovery.
        if result.source != "fallback":
            self._store(key, result)
        return result
