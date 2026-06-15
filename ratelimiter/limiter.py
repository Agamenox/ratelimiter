"""
Core rate limiter implementation.

Algorithm: sliding window log + token bucket hybrid.
- For RPM/RPD we keep a deque of timestamps and count how many fall within the
  window. When a request comes in, we evict old timestamps, then check capacity.
- For TPM we keep a deque of (timestamp, token_count) pairs.
- acquire() blocks (sync) or awaits (async) until capacity is available, with
  optional timeout.

Thread safety: threading.Lock per bucket. The same key always maps to the same
lock, so concurrent threads calling acquire() on the same (provider, model) are
serialized; different (provider, model) pairs run independently.

Async safety: the limiter exposes the same acquire() coroutine. The lock used is
selectable via SyncRateLimiter vs AsyncRateLimiter (same algorithm, different
primitive).
"""

from __future__ import annotations
import threading
import time
from collections import deque
from typing import Optional, Callable, Any
from .plans import PlanRegistry, ProviderLimits


class _Bucket:
    """Sliding-window counters for one (provider, model) pair."""
    def __init__(self, limits: ProviderLimits):
        self.limits = limits
        self.lock = threading.Lock()
        self.req_times: deque[float] = deque()        # request timestamps (60s window)
        self.tok_times: deque[tuple[float, int]] = deque()  # (timestamp, tokens) (60s)
        self.day_times: deque[float] = deque()        # request timestamps (24h window)

    def _evict(self, now: float) -> None:
        r60 = now - 60
        d24 = now - 86400
        while self.req_times and self.req_times[0] < r60:
            self.req_times.popleft()
        while self.tok_times and self.tok_times[0][0] < r60:
            self.tok_times.popleft()
        while self.day_times and self.day_times[0] < d24:
            self.day_times.popleft()

    def try_consume(self, tokens: int = 0, now: Optional[float] = None) -> tuple[bool, float]:
        """
        Try to consume 1 request and `tokens` tokens. Returns (ok, wait_seconds).
        If ok=False, wait_seconds is how long until capacity is available.
        """
        if now is None:
            now = time.monotonic()
        with self.lock:
            self._evict(now)
            # RPM
            if len(self.req_times) >= self.limits.rpm:
                wait = 60 - (now - self.req_times[0])
                return False, max(wait, 0.01)
            # RPD
            if self.limits.rpd is not None and len(self.day_times) >= self.limits.rpd:
                wait = 86400 - (now - self.day_times[0])
                return False, max(wait, 0.01)
            # TPM
            if self.limits.tpm is not None and tokens > 0:
                used = sum(t for _, t in self.tok_times)
                if used + tokens > self.limits.tpm:
                    # Wait until enough old tokens roll off
                    needed = (used + tokens) - self.limits.tpm
                    released = 0
                    wait = 0.0
                    for ts, t in self.tok_times:
                        if released >= needed:
                            break
                        if ts < now - 60:
                            continue
                        released += t
                        wait = max(wait, 60 - (now - ts))
                    return False, max(wait, 0.01)
            # OK
            return True, 0.0

    def commit(self, tokens: int = 0, now: Optional[float] = None) -> None:
        """Record the request after a successful acquire."""
        if now is None:
            now = time.monotonic()
        with self.lock:
            self.req_times.append(now)
            self.day_times.append(now)
            if tokens > 0:
                self.tok_times.append((now, tokens))

    def refund(self, tokens: int = 0, now: Optional[float] = None) -> None:
        """Undo a commit (e.g. if the actual call failed with a non-429 error
        and you want the slot back). Removes the most recent entry."""
        if now is None:
            now = time.monotonic()
        with self.lock:
            if self.req_times:
                self.req_times.pop()
            if self.day_times:
                self.day_times.pop()
            if tokens > 0 and self.tok_times:
                self.tok_times.pop()

    def status(self, now: Optional[float] = None) -> dict:
        """Snapshot of current usage. Useful for monitoring/dashboards."""
        if now is None:
            now = time.monotonic()
        with self.lock:
            self._evict(now)
            used_tokens = sum(t for _, t in self.tok_times)
            return {
                "rpm_used": len(self.req_times),
                "rpm_limit": self.limits.rpm,
                "tpm_used": used_tokens,
                "tpm_limit": self.limits.tpm,
                "rpd_used": len(self.day_times),
                "rpd_limit": self.limits.rpd,
                "tier": self.limits.tier,
            }


class RateLimiter:
    """
    Multi-provider rate limiter. One instance per pipeline.
    Thread-safe. For asyncio usage, use .acquire_async() or wrap with
    AsyncRateLimiter.
    """

    def __init__(self, registry: PlanRegistry, *, max_wait: float = 300.0,
                 clock: Callable[[], float] = time.monotonic):
        """
        Args:
            registry: PlanRegistry with provider/model limits.
            max_wait: Maximum seconds to wait in acquire() before raising.
            clock: Injectable clock for tests (default: time.monotonic).
        """
        self.registry = registry
        self.max_wait = max_wait
        self._clock = clock
        self._buckets_lock = threading.Lock()
        self._buckets: dict[tuple[str, str], _Bucket] = {}

    @classmethod
    def from_yaml(cls, path: str, **kwargs) -> "RateLimiter":
        return cls(PlanRegistry.from_yaml(path), **kwargs)

    @classmethod
    def from_dict(cls, data: dict, **kwargs) -> "RateLimiter":
        return cls(PlanRegistry.from_dict(data), **kwargs)

    def _get_bucket(self, provider: str, model: str) -> Optional[_Bucket]:
        limits = self.registry.get(provider, model)
        if limits is None:
            return None
        with self._buckets_lock:
            key = (provider, model)
            if key not in self._buckets:
                self._buckets[key] = _Bucket(limits)
            return self._buckets[key]

    def _resolve_or_warn(self, provider: str, model: str) -> Optional[_Bucket]:
        b = self._get_bucket(provider, model)
        if b is None:
            # No plan registered → permissive (no limit). Log a warning once.
            # We use a simple set to avoid spamming.
            if not hasattr(self, "_warned"):
                self._warned = set()
            key = (provider, model)
            if key not in self._warned:
                self._warned.add(key)
                import warnings
                warnings.warn(
                    f"No rate-limit plan registered for {provider}/{model}. "
                    f"Calls will NOT be limited. Add a plan to your registry.",
                    stacklevel=3,
                )
        return b

    # ---------- SYNC API ----------

    def acquire(self, provider: str, model: str, *, estimated_tokens: int = 0,
                timeout: Optional[float] = None) -> bool:
        """
        Block until a request slot is available, then commit it.
        Returns True if granted, False if timed out.

        Args:
            provider: e.g. "tokenrouter"
            model: e.g. "MiniMax-M3"
            estimated_tokens: Conservative estimate of tokens this call will use
                              (prompt + expected output). Used for TPM limits.
            timeout: Max seconds to wait. Default: self.max_wait.
        """
        if timeout is None:
            timeout = self.max_wait
        bucket = self._resolve_or_warn(provider, model)
        if bucket is None:
            return True  # no plan → unlimited

        deadline = self._clock() + timeout
        while True:
            ok, wait = bucket.try_consume(estimated_tokens, now=self._clock())
            if ok:
                bucket.commit(estimated_tokens, now=self._clock())
                return True
            remaining = deadline - self._clock()
            if remaining <= 0:
                return False
            time.sleep(min(wait, remaining, 1.0))  # cap sleep at 1s for responsiveness

    def release(self, provider: str, model: str, *, estimated_tokens: int = 0) -> None:
        """Refund a previously committed slot (use when call fails with non-429)."""
        bucket = self._get_bucket(provider, model)
        if bucket:
            bucket.refund(estimated_tokens, now=self._clock())

    def status(self, provider: str, model: str) -> dict:
        """Snapshot of current usage. Returns {} if no plan registered."""
        bucket = self._get_bucket(provider, model)
        if not bucket:
            return {}
        return bucket.status(now=self._clock())

    # ---------- ASYNC API ----------

    async def acquire_async(self, provider: str, model: str, *,
                            estimated_tokens: int = 0,
                            timeout: Optional[float] = None) -> bool:
        """Async equivalent of acquire(). Uses asyncio.sleep for the wait."""
        import asyncio
        if timeout is None:
            timeout = self.max_wait
        bucket = self._resolve_or_warn(provider, model)
        if bucket is None:
            return True
        deadline = self._clock() + timeout
        while True:
            ok, wait = bucket.try_consume(estimated_tokens, now=self._clock())
            if ok:
                bucket.commit(estimated_tokens, now=self._clock())
                return True
            remaining = deadline - self._clock()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(wait, remaining, 1.0))
