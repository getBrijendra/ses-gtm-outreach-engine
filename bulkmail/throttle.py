"""Rate limiting for the send loop.

``TokenBucket`` caps sends per second (SES MaxSendRate). ``DailyBudget`` caps
the number of sends this run may make so we stop before SES's rolling 24-hour
quota rejects us mid-job.
"""
from __future__ import annotations

import threading
import time


class TokenBucket:
    def __init__(self, rate_per_sec: float, burst: float | None = None, clock=time.monotonic,
                 sleep=time.sleep):
        if rate_per_sec <= 0:
            raise ValueError("rate must be > 0")
        self.rate = float(rate_per_sec)
        self.capacity = float(burst if burst is not None else max(1.0, rate_per_sec))
        self._tokens = self.capacity
        self._last = clock()
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()

    def _refill(self):
        now = self._clock()
        self._tokens = min(self.capacity, self._tokens + (now - self._last) * self.rate)
        self._last = now

    def acquire(self):
        """Block until one token is available."""
        while True:
            with self._lock:
                self._refill()
                if self._tokens >= 1:
                    self._tokens -= 1
                    return
                wait = (1 - self._tokens) / self.rate
            self._sleep(wait)


class DailyBudget:
    """Counts down the sends allowed in this run. ``take()`` -> False when spent."""

    def __init__(self, remaining: int):
        self.remaining = max(0, int(remaining))
        self._lock = threading.Lock()

    def take(self) -> bool:
        with self._lock:
            if self.remaining <= 0:
                return False
            self.remaining -= 1
            return True

    def give_back(self):
        with self._lock:
            self.remaining += 1


def compute_limits(quota: dict, *, rate_override: float | None, daily_cap: int | None,
                   rate_factor: float, margin: float = 0.01):
    """quota = ses.get_send_quota() response -> (rate_per_sec, remaining_today).

    The remaining budget is Max24HourSend - SentLast24Hours minus a small
    safety margin so parallel workers cannot tip us over the limit.
    """
    max_rate = float(quota.get("MaxSendRate", 1.0)) or 1.0
    max_24h = float(quota.get("Max24HourSend", 200.0))
    sent_24h = float(quota.get("SentLast24Hours", 0.0))

    rate = max_rate * rate_factor
    if rate_override:
        rate = min(rate_override, max_rate)     # never exceed what SES allows
    rate = max(rate, 0.05)

    remaining = int(max_24h - sent_24h - max(1.0, max_24h * margin))
    if max_24h < 0:                             # -1 means unlimited
        remaining = 10**9
    if daily_cap is not None:
        remaining = min(remaining, int(daily_cap))
    return rate, max(0, remaining)
