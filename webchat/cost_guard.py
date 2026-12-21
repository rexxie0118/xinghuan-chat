"""Cost guardrails for autonomous mini-agent runs.

Two protections live here:

1. a per-run token budget that prefers provider-reported usage and falls back
   to the same conservative estimator used by KB context packing;
2. a DeepSeek balance preflight that can stop a run before spending money.

The guard never logs or returns an API key; balance requests only use it in an
Authorization header.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from kb.context_budget import estimate_tokens


class TokenBudgetExceeded(RuntimeError):
    """Raised after usage has been recorded and the configured cap is reached."""

    def __init__(self, usage: "TokenUsage") -> None:
        self.usage = usage
        super().__init__(
            f"token 配额已用尽：{usage.total_tokens}/{usage.max_total_tokens} tokens"
        )


class ProviderCallBlocked(RuntimeError):
    """Provider refused a request with a cost/capacity status (402/429)."""

    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        super().__init__(message)

    @property
    def kind(self) -> str:
        return "out_of_balance" if self.status_code == 402 else "rate_limited"


@dataclass
class TokenUsage:
    max_total_tokens: int
    prompt_tokens: int = 0
    completion_tokens: int = 0
    estimated_calls: int = 0
    provider_calls: int = 0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    @property
    def remaining_tokens(self) -> int:
        return max(0, self.max_total_tokens - self.total_tokens)

    def public(self) -> dict[str, int]:
        return {
            "max_total_tokens": self.max_total_tokens,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "remaining_tokens": self.remaining_tokens,
            "estimated_calls": self.estimated_calls,
            "provider_calls": self.provider_calls,
        }


@dataclass
class CostGuardWarnings:
    items: list[str] = field(default_factory=list)

    def add(self, message: str) -> str:
        self.items.append(message)
        return message

    def public(self) -> list[str]:
        return list(dict.fromkeys(self.items))


class TokenBudget:
    """Per-run hard cap. A call needs input estimate plus its output reserve."""

    def __init__(self, max_total_tokens: int) -> None:
        self.usage = TokenUsage(max_total_tokens=max(0, int(max_total_tokens)))
        self.warnings = CostGuardWarnings()

    @property
    def max_total_tokens(self) -> int:
        return self.usage.max_total_tokens

    def check_headroom(self, prompt_estimate: int, completion_reserve: int) -> None:
        if self.usage.max_total_tokens <= 0:  # 0 means explicitly unlimited
            return
        required = prompt_estimate + max(1, completion_reserve)
        if self.usage.total_tokens + required > self.usage.max_total_tokens:
            self.warnings.add(
                f"token 配额不足：已用 {self.usage.total_tokens}/"
                f"{self.usage.max_total_tokens} tokens，本次需预留约 {required} tokens。"
            )
            raise TokenBudgetExceeded(self.usage)

    def record(self, *, prompt_tokens: int, completion_tokens: int, estimated: bool) -> None:
        self.usage.prompt_tokens += max(0, int(prompt_tokens))
        self.usage.completion_tokens += max(0, int(completion_tokens))
        if estimated:
            self.usage.estimated_calls += 1
        else:
            self.usage.provider_calls += 1
        if self.usage.max_total_tokens > 0 and self.usage.total_tokens > self.usage.max_total_tokens:
            self.usage.prompt_tokens = max(
                0,
                self.usage.prompt_tokens - (self.usage.total_tokens - self.usage.max_total_tokens),
            )
            self.warnings.add(
                f"token 配额已达上限：{self.usage.total_tokens}/{self.usage.max_total_tokens} tokens。"
            )
            raise TokenBudgetExceeded(self.usage)

    def snapshot(self) -> dict[str, int]:
        return self.usage.public()


def _provider_status(exc: BaseException) -> int | None:
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status
    match = re.search(r"\bHTTP[-/ ](\d{3})\b", str(exc))
    return int(match.group(1)) if match else None


def _take_provider_usage(chat: Callable[..., str]) -> dict[str, Any] | None:
    """Read usage from a bound provider without requiring a concrete class."""
    owner = getattr(chat, "__self__", None)
    take = getattr(owner, "take_last_chat_usage", None)
    if not callable(take):
        return None
    try:
        usage = take()
    except Exception:  # noqa: BLE001 - usage telemetry must never break a reply
        return None
    return usage if isinstance(usage, dict) else None


class BudgetedChat:
    """Adapter around ``complete`` which enforces a run-level token cap."""

    def __init__(self, chat: Callable[..., str], budget: TokenBudget) -> None:
        self.chat = chat
        self.budget = budget

    def __call__(self, system: str, user: str, *, max_tokens: int = 3000) -> str:
        prompt_estimate = estimate_tokens(system) + estimate_tokens(user) + 8
        try:
            self.budget.check_headroom(prompt_estimate, max_tokens)
            reply = str(self.chat(system, user, max_tokens=max_tokens) or "").strip()
            raw_usage = _take_provider_usage(self.chat)
            prompt = raw_usage.get("prompt_tokens") if raw_usage else None
            completion = raw_usage.get("completion_tokens") if raw_usage else None
            estimated = not isinstance(prompt, int) or not isinstance(completion, int)
            if estimated:
                prompt = prompt_estimate
                completion = estimate_tokens(reply)
            self.budget.record(
                prompt_tokens=int(prompt or 0),
                completion_tokens=int(completion or 0),
                estimated=estimated,
            )
            return reply
        except ProviderCallBlocked:
            raise
        except Exception as exc:  # noqa: BLE001
            status = _provider_status(exc)
            if status == 402:
                self.budget.warnings.add("Provider 402：余额不足，自主任务已停止。")
                raise ProviderCallBlocked(status, "provider 余额不足（402）") from exc
            if status == 429:
                self.budget.warnings.add("Provider 429：触发限流，自主任务已停止。")
                raise ProviderCallBlocked(status, "provider 限流（429）") from exc
            raise


@dataclass
class BalanceStatus:
    total_balance: float | None
    currency: str
    is_available: bool | None
    threshold: float
    warning: str = ""
    blocked: bool = False

    @property
    def low(self) -> bool:
        return self.total_balance is not None and self.total_balance < self.threshold

    def public(self) -> dict[str, Any]:
        return {
            "currency": self.currency,
            "total_balance": self.total_balance,
            "threshold": self.threshold,
            "available": self.is_available,
            "low": self.low,
            "blocked": self.blocked,
            "warning": self.warning,
        }


def _deepseek_root(base_url: str) -> str | None:
    try:
        parsed = urlsplit(base_url)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if host != "api.deepseek.com":
        return None
    return f"{parsed.scheme or 'https'}://{parsed.netloc}"


def fetch_deepseek_balance(
    *,
    base_url: str,
    api_key: str,
    threshold: float,
    timeout: float = 5.0,
    opener: Callable[[urllib.request.Request], Any] | None = None,
) -> BalanceStatus:
    """Query DeepSeek's public balance endpoint without exposing the key."""
    root = _deepseek_root(base_url)
    if not root or not api_key:
        return BalanceStatus(
            total_balance=None,
            currency="",
            is_available=None,
            threshold=threshold,
            warning="非 DeepSeek provider 或缺少 key，跳过余额预检。",
        )
    req = urllib.request.Request(
        f"{root}/user/balance",
        headers={"Authorization": f"Bearer {api_key}"},
        method="GET",
    )
    do_open = opener or urllib.request.urlopen
    try:
        with do_open(req) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - transient probe failure must not leak details
        return BalanceStatus(
            total_balance=None,
            currency="",
            is_available=None,
            threshold=threshold,
            warning=f"余额预检暂时不可用（{type(exc).__name__}），本次继续但不会提前告警。",
        )
    infos = payload.get("balance_infos") or []
    info = infos[0] if infos else {}
    try:
        balance = float(info.get("total_balance"))
    except (TypeError, ValueError):
        balance = None
    available = payload.get("is_available")
    status = BalanceStatus(
        total_balance=balance,
        currency=str(info.get("currency") or "CNY"),
        is_available=bool(available) if isinstance(available, bool) else None,
        threshold=threshold,
    )
    if balance is None:
        status.warning = "DeepSeek 响应缺少可用余额字段，本次继续但无法提前告警。"
    elif status.low:
        status.blocked = True
        status.warning = (
            f"DeepSeek 低余额：{status.total_balance:.2f} {status.currency} "
            f"低于阈值 {status.threshold:.2f}，已阻止自主任务。"
        )
    else:
        if balance < status.threshold * 2:
            status.warning = (
                f"DeepSeek 余额偏低：当前 {status.total_balance:.2f} {status.currency}，"
                f"阈值 {status.threshold:.2f}。"
            )
    return status


def balance_from_config(
    config: Mapping[str, Any],
    *,
    threshold: float | None = None,
    key_reader: Callable[[Mapping[str, Any]], str | None] | None = None,
    **kwargs: Any,
) -> BalanceStatus:
    """Best-effort preflight; transient API failures do not block a run."""
    from kb.config import api_key as read_api_key

    prov = config.get("provider") or {}
    base_url = str(prov.get("base_url") or "")
    if _deepseek_root(base_url) is None:
        return BalanceStatus(
            total_balance=None,
            currency="",
            is_available=None,
            threshold=float(threshold or 0),
            warning="非 DeepSeek provider，跳过余额预检。",
        )
    key = key_reader(config) if key_reader else read_api_key(config)
    limit = float(
        threshold
        if threshold is not None
        else os.getenv("WEBCHAT_DEEPSEEK_MIN_BALANCE_CNY", "2.0")
    )
    return fetch_deepseek_balance(
        base_url=base_url,
        api_key=str(key or ""),
        threshold=limit,
        **kwargs,
    )


def load_balance_from_config_path(path: str | Path | None) -> BalanceStatus:
    from kb.config import load_config

    return balance_from_config(load_config(str(path) if path else None))
