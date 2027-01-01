"""Sliding request and token windows shared by threads and asyncio tasks."""

from __future__ import annotations

import asyncio
import math
import threading
import time
import warnings
import weakref
from collections import OrderedDict
from collections.abc import Iterator
from typing import Callable, Optional

from .plans import PlanRegistry, ProviderLimits


def _owner():
    """Identify a legacy acquire/release pair without retaining the task."""
    try:
        task = asyncio.current_task()
    except RuntimeError:  # No running event loop in this thread.
        task = None
    return task if task is not None else threading.current_thread()


def _check_tokens(tokens: int) -> None:
    if type(tokens) is not int or tokens < 0:
        raise ValueError("tokens must be a non-negative integer")


class Reservation:
    """Opaque identity for a single admission, valid only on its issuing limiter."""

    __slots__ = ("_at", "_bucket", "_closed", "_owner", "_tokens")

    def __init__(self, bucket: _Bucket, at: float, tokens: int, owner=None):
        self._bucket = weakref.ref(bucket)
        self._at = at
        self._tokens = tokens
        self._owner = weakref.ref(owner) if owner is not None else None
        self._closed = False


class _Bucket:
    """All access to the two ordered sets and their counters uses one lock."""

    def __init__(
        self, key: tuple[str, str], limits: Optional[ProviderLimits], clock: Callable[[], float]
    ):
        self.key = key
        self.limits = limits
        self.clock = clock
        self.lock = threading.Lock()
        self._minute: OrderedDict[Reservation, None] = OrderedDict()
        self._day: OrderedDict[Reservation, None] = OrderedDict()
        self._tokens = 0
        self._blocked_until = float("-inf")

    def _evict(self, now: float) -> None:
        while self._minute and next(iter(self._minute))._at + 60 <= now:
            expired, _ = self._minute.popitem(last=False)
            self._tokens -= expired._tokens
        while self._day and next(iter(self._day))._at + 86400 <= now:
            self._day.popitem(last=False)

    def _wait(self, now: float, tokens: int) -> float:
        until = max(now, self._blocked_until)
        limits = self.limits
        if limits is not None:
            if len(self._minute) >= limits.rpm:
                until = max(until, next(iter(self._minute))._at + 60)
            if limits.rpd is not None and len(self._day) >= limits.rpd:
                until = max(until, next(iter(self._day))._at + 86400)
            if limits.tpm is not None and self._tokens + tokens > limits.tpm:
                needed = self._tokens + tokens - limits.tpm
                for entry in self._minute:
                    needed -= entry._tokens
                    if needed <= 0:
                        until = max(until, entry._at + 60)
                        break
        return until - now

    def try_reserve(
        self, tokens: int, owner, deadline: float, *, nonblocking: bool
    ) -> tuple[Optional[Reservation], float]:
        """Check all quotas and record the admission before unlocking."""
        with self.lock:
            # Read time inside the lock to keep both windows in insertion order.
            now = self.clock()
            if self.limits is not None and self.limits.tpm is not None and tokens > self.limits.tpm:
                raise ValueError("estimated_tokens exceeds the plan's TPM limit")
            if self._blocked_until > deadline or (not nonblocking and now > deadline):
                return None, 0.0
            self._evict(now)
            wait = self._wait(now, tokens)
            if wait > 0:
                return None, wait
            ticket = Reservation(self, now, tokens, owner)
            if self.limits is not None:
                self._minute[ticket] = None
                self._day[ticket] = None
                self._tokens += tokens
            return ticket, 0.0

    def _refund(self, ticket: Reservation) -> None:
        del self._day[ticket]
        if ticket in self._minute:
            del self._minute[ticket]
            self._tokens -= ticket._tokens
        ticket._closed = True

    def refund(self, ticket: Reservation, *, retry_after: float = 0.0) -> bool:
        with self.lock:
            now = self.clock()
            self._evict(now)
            if ticket._closed or (self.limits is not None and ticket not in self._day):
                return False
            # Publish a provider rejection before reopening the returned slot.
            if retry_after > 0:
                self._blocked_until = max(self._blocked_until, now + retry_after)
            if self.limits is None:
                ticket._closed = True
                return True
            self._refund(ticket)
            return True

    def release_legacy(self, tokens: int) -> None:
        owner = _owner()
        with self.lock:
            self._evict(self.clock())
            for ticket in reversed(self._day):
                if (
                    ticket._owner is not None
                    and ticket._owner() is owner
                    and ticket._tokens == tokens
                ):
                    self._refund(ticket)
                    return

    def settle(self, ticket: Reservation, actual_tokens: int) -> bool:
        with self.lock:
            self._evict(self.clock())
            if ticket._closed or (self.limits is not None and ticket not in self._day):
                return False
            if ticket in self._minute:
                self._tokens += actual_tokens - ticket._tokens
                ticket._tokens = actual_tokens
            ticket._closed = True
            return True

    def status(self) -> dict:
        with self.lock:
            now = self.clock()
            self._evict(now)
            delay = max(0.0, self._blocked_until - now)
            if self.limits is None:
                return {"retry_after": delay} if delay else {}
            return {
                "rpm_used": len(self._minute),
                "rpm_limit": self.limits.rpm,
                "tpm_used": self._tokens,
                "tpm_limit": self.limits.tpm,
                "rpd_used": len(self._day),
                "rpd_limit": self.limits.rpd,
                "tier": self.limits.tier,
                "retry_after": delay,
            }


class RateLimiter:
    """One shared limiter per pipeline. All waits happen outside bucket locks."""

    def __init__(
        self,
        registry: PlanRegistry,
        *,
        max_wait: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        if math.isnan(max_wait) or max_wait < 0:
            raise ValueError("max_wait must be non-negative")
        self.registry = registry
        self.max_wait = max_wait
        self._clock = clock
        self._buckets_lock = threading.Lock()
        self._buckets: dict[tuple[str, str], _Bucket] = {}

    @classmethod
    def from_yaml(cls, path: str, **kwargs) -> RateLimiter:
        return cls(PlanRegistry.from_yaml(path), **kwargs)

    @classmethod
    def from_dict(cls, data: dict, **kwargs) -> RateLimiter:
        return cls(PlanRegistry.from_dict(data), **kwargs)

    def _get_bucket(self, provider: str, model: str) -> _Bucket:
        key = (provider, model)
        with self._buckets_lock:
            bucket = self._buckets.get(key)
            if bucket is not None and bucket.limits is not None:
                return bucket
            limits = self.registry.get(provider, model)
            if bucket is not None:
                if limits is not None:
                    with bucket.lock:
                        bucket.limits = limits
                return bucket
            bucket = _Bucket(key, limits, lambda: self._clock())
            self._buckets[key] = bucket
        if limits is None:
            warnings.warn(
                f"No rate-limit plan registered for {provider}/{model}. "
                "Only provider cooldowns apply.",
                stacklevel=3,
            )
        return bucket

    def _attempts(
        self,
        provider: str,
        model: str,
        tokens: int,
        timeout: Optional[float],
        *,
        legacy: bool = False,
    ) -> Iterator[tuple[Optional[Reservation], float]]:
        _check_tokens(tokens)
        bucket = self._get_bucket(provider, model)
        owner = _owner() if legacy else None
        duration = self.max_wait if timeout is None else timeout
        if math.isnan(duration) or duration < 0:
            raise ValueError("timeout must be non-negative")
        deadline = self._clock() + duration
        # A zero timeout still permits a single non-blocking attempt.
        while True:
            ticket, wait = bucket.try_reserve(tokens, owner, deadline, nonblocking=duration == 0)
            if ticket is not None:
                yield ticket, 0.0
                return
            remaining = deadline - self._clock()
            if remaining <= 0 or wait <= 0:
                return
            yield None, min(wait, remaining, 1.0)

    @staticmethod
    def _wait_sync(attempts) -> Optional[Reservation]:
        for ticket, delay in attempts:
            if ticket is not None:
                return ticket
            time.sleep(delay)
        return None

    @staticmethod
    async def _wait_async(attempts) -> Optional[Reservation]:
        for ticket, delay in attempts:
            if ticket is not None:
                return ticket
            await asyncio.sleep(delay)
        return None

    def reserve(
        self,
        provider: str,
        model: str,
        *,
        estimated_tokens: int = 0,
        timeout: Optional[float] = None,
    ) -> Optional[Reservation]:
        """Return a unique ticket, or None if admission times out."""
        return self._wait_sync(self._attempts(provider, model, estimated_tokens, timeout))

    async def reserve_async(
        self,
        provider: str,
        model: str,
        *,
        estimated_tokens: int = 0,
        timeout: Optional[float] = None,
    ) -> Optional[Reservation]:
        """Async equivalent of reserve, with cancellable waits."""
        return await self._wait_async(self._attempts(provider, model, estimated_tokens, timeout))

    def acquire(
        self,
        provider: str,
        model: str,
        *,
        estimated_tokens: int = 0,
        timeout: Optional[float] = None,
    ) -> bool:
        """Return True on admission, False on timeout."""
        attempts = self._attempts(provider, model, estimated_tokens, timeout, legacy=True)
        return self._wait_sync(attempts) is not None

    async def acquire_async(
        self,
        provider: str,
        model: str,
        *,
        estimated_tokens: int = 0,
        timeout: Optional[float] = None,
    ) -> bool:
        """Async equivalent of acquire."""
        attempts = self._attempts(provider, model, estimated_tokens, timeout, legacy=True)
        return await self._wait_async(attempts) is not None

    def _issuing_bucket(self, ticket: Reservation) -> Optional[_Bucket]:
        bucket = ticket._bucket()
        with self._buckets_lock:
            if bucket is not None and self._buckets.get(bucket.key) is bucket:
                return bucket
        return None

    def refund(self, ticket: Reservation) -> bool:
        """Undo this reservation once. Returns False for unknown or closed tickets."""
        bucket = self._issuing_bucket(ticket)
        return bucket is not None and bucket.refund(ticket)

    def reject(self, ticket: Reservation, retry_after: float) -> bool:
        """Refund a rejected request and pause this provider/model atomically."""
        if not math.isfinite(retry_after) or retry_after < 0:
            raise ValueError("retry_after must be finite and non-negative")
        bucket = self._issuing_bucket(ticket)
        return bucket is not None and bucket.refund(ticket, retry_after=retry_after)

    def settle(self, ticket: Reservation, actual_tokens: int) -> bool:
        """Replace the estimate once, preserving the request's original timestamp."""
        _check_tokens(actual_tokens)
        bucket = self._issuing_bucket(ticket)
        return bucket is not None and bucket.settle(ticket, actual_tokens)

    def release(self, provider: str, model: str, *, estimated_tokens: int = 0) -> None:
        """Refund the latest matching acquire by this thread or asyncio task."""
        self._get_bucket(provider, model).release_legacy(estimated_tokens)

    def status(self, provider: str, model: str) -> dict:
        """Snapshot of usage and seconds left on the provider cooldown."""
        return self._get_bucket(provider, model).status()
