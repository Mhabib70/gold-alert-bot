"""Simple in-memory rate limiting helpers (per user, per chat)."""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Callable


class SlidingWindowRateLimiter:
    """Allows at most `max_events` actions per `window_sec` for each key."""

    def __init__(self, window_sec: float = 60.0, clock: Callable[[], float] = time.monotonic) -> None:
        self._window = window_sec
        self._clock = clock
        self._events: dict[int, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: int, max_events: int) -> bool:
        now = self._clock()
        with self._lock:
            bucket = self._events.setdefault(key, deque())
            while bucket and now - bucket[0] > self._window:
                bucket.popleft()
            if len(bucket) >= max_events:
                return False
            bucket.append(now)
            return True

    def reset(self, key: int | None = None) -> None:
        with self._lock:
            if key is None:
                self._events.clear()
            else:
                self._events.pop(key, None)


class DuplicateGuard:
    """Drops repeated identical events (e.g. double-tapped inline buttons) within a window."""

    def __init__(self, window_sec: float = 2.0, clock: Callable[[], float] = time.monotonic) -> None:
        self._window = window_sec
        self._clock = clock
        self._seen: dict[tuple[int, str], float] = {}
        self._lock = threading.Lock()

    def is_duplicate(self, key: tuple[int, str]) -> bool:
        now = self._clock()
        with self._lock:
            last = self._seen.get(key)
            self._seen[key] = now
            if len(self._seen) > 5000:  # opportunistic cleanup
                cutoff = now - self._window
                self._seen = {k: v for k, v in self._seen.items() if v > cutoff}
            return last is not None and (now - last) < self._window
