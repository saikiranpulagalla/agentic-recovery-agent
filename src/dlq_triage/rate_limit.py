"""Small bounded in-memory sliding-window rate limiter."""

from __future__ import annotations

from collections import deque
from threading import Lock
import math
import time


class RateLimiter:
    def __init__(self, limit_per_minute: int, *, max_identifiers: int = 10_000) -> None:
        self.limit_per_minute = max(0, limit_per_minute)
        self.max_identifiers = max(1, max_identifiers)
        self._events: dict[str, deque[float]] = {}
        self._lock = Lock()
        self._next_sweep_at = 0.0

    def check(self, identifier: str, *, cost: int = 1) -> tuple[bool, int, int, int]:
        """Return allowed, retry_after_seconds, limit, remaining."""
        if self.limit_per_minute == 0:
            return True, 0, 0, 0
        if cost < 1:
            raise ValueError("Rate-limit cost must be at least one.")
        if cost > self.limit_per_minute:
            return False, 60, self.limit_per_minute, 0

        now = time.monotonic()
        window_start = now - 60.0
        with self._lock:
            if now >= self._next_sweep_at:
                self._sweep_expired(window_start)
                self._next_sweep_at = now + 60.0

            bucket = self._events.get(identifier)
            if bucket is None:
                if len(self._events) >= self.max_identifiers:
                    self._sweep_expired(window_start)
                    self._next_sweep_at = now + 60.0
                    if len(self._events) >= self.max_identifiers:
                        return False, 60, self.limit_per_minute, 0
                bucket = deque()
                self._events[identifier] = bucket
            while bucket and bucket[0] <= window_start:
                bucket.popleft()

            remaining = max(0, self.limit_per_minute - len(bucket))
            if remaining < cost:
                events_to_expire = cost - remaining
                retry_after = max(
                    1,
                    math.ceil(
                        60.0 - (now - bucket[events_to_expire - 1])
                    ),
                )
                return False, retry_after, self.limit_per_minute, 0

            bucket.extend([now] * cost)
            return True, 0, self.limit_per_minute, remaining - cost

    def _sweep_expired(self, window_start: float) -> None:
        for identifier, bucket in list(self._events.items()):
            while bucket and bucket[0] <= window_start:
                bucket.popleft()
            if not bucket:
                del self._events[identifier]
