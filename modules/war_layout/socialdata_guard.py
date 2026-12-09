"""Rate-limit SocialData requests to the documented free rolling-window budget.

The adapter waits for a free slot instead of making a request that could be billed.
Callers that cannot wait can use ``check_and_record`` for fail-closed behavior.
"""
from __future__ import annotations

import threading
import time
from collections import deque


class SocialDataBudgetExceeded(RuntimeError):
    """Raised before a request that could exceed the configured free budget."""

    stop_all_fetching = True


class SocialDataBudgetGuard:
    """Allow at most three requests in every rolling 60-second window."""

    FREE_REQUESTS_PER_MINUTE = 3
    FREE_WINDOW_SECONDS = 60.0

    def __init__(self, max_requests: int = FREE_REQUESTS_PER_MINUTE, window_seconds: float = FREE_WINDOW_SECONDS):
        if (
            max_requests < 1
            or max_requests > self.FREE_REQUESTS_PER_MINUTE
            or window_seconds < self.FREE_WINDOW_SECONDS
        ):
            raise ValueError("invalid SocialData free-budget guard configuration")
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._calls: deque[float] = deque()
        self._lock = threading.Lock()

    def _discard_expired(self, now: float) -> None:
        while self._calls and now - self._calls[0] >= self.window_seconds:
            self._calls.popleft()

    def check_and_record(self) -> None:
        """Reserve a slot or fail without sleeping."""
        now = time.monotonic()
        with self._lock:
            self._discard_expired(now)
            if len(self._calls) >= self.max_requests:
                raise SocialDataBudgetExceeded(
                    "SocialData free request budget reached; refusing additional request"
                )
            self._calls.append(now)

    def wait_and_record(self) -> None:
        """Wait for a free-budget slot, then reserve it before making a request."""
        while True:
            with self._lock:
                now = time.monotonic()
                self._discard_expired(now)
                if len(self._calls) < self.max_requests:
                    self._calls.append(now)
                    return
                wait_seconds = self.window_seconds - (now - self._calls[0])
            if wait_seconds > 0:
                time.sleep(wait_seconds)
