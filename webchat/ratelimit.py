"""In-process sliding-window rate limiting for auth endpoints.

基线实现：按 (client_ip, identifier) 记失败次数。多 Worker 部署时每个进程
独立计数（约为限额的 N 倍），对暴力破解仍然是数量级有效的减速带；
持久化封禁留给后续 Redis 版本。
"""

from __future__ import annotations

import time


class SlidingWindowLimiter:
    def __init__(self, max_events: int, window_seconds: float) -> None:
        self.max_events = max(1, int(max_events))
        self.window_seconds = max(1.0, float(window_seconds))
        self._events: dict[str, list[float]] = {}

    def _prune(self, key: str, now: float) -> list[float]:
        events = self._events.get(key)
        if not events:
            return []
        cutoff = now - self.window_seconds
        events[:] = [t for t in events if t > cutoff]
        if not events:
            self._events.pop(key, None)
            return []
        return events

    def blocked(self, key: str) -> bool:
        """超限返回 True（不记录新事件）。"""
        return len(self._prune(key, time.monotonic())) >= self.max_events

    def count(self, key: str) -> int:
        return len(self._prune(key, time.monotonic()))

    def blocked_for(self, key: str) -> int:
        """超限时还要等多久（秒）；未超限返回 0。"""
        now = time.monotonic()
        events = self._prune(key, now)
        if len(events) < self.max_events:
            return 0
        return max(1, int(events[0] + self.window_seconds - now))

    def record(self, key: str) -> None:
        now = time.monotonic()
        events = self._prune(key, now)
        events.append(now)
        self._events[key] = events

    def reset(self, key: str) -> None:
        self._events.pop(key, None)
