"""
Convenience wrappers: auto-retry on 429, header parsing, call_with_retry.
"""

from __future__ import annotations

import math
import random
import time
from typing import Any, Callable, Optional

from .limiter import RateLimiter


class RateLimitedHTTPError(Exception):
    """Raised when the API returns 429. Carries the recommended wait time."""

    def __init__(self, message: str, retry_after: float, status_code: int = 429, body: str = ""):
        super().__init__(message)
        self.retry_after = retry_after
        self.status_code = status_code
        self.body = body


def parse_retry_after(value: str, *, default: float = 60.0) -> float:
    """Parse a Retry-After header. Accepts either seconds (int) or HTTP-date."""
    if value is None or value == "":
        return default
    try:
        delay = float(value)
        return delay if math.isfinite(delay) and delay >= 0 else default
    except (TypeError, ValueError, OverflowError):
        # HTTP-date
        from email.utils import parsedate_to_datetime

        try:
            target = parsedate_to_datetime(value).timestamp()
            return max(0.0, target - time.time())
        except (TypeError, ValueError, OverflowError, OSError):
            return default


def parse_rate_limit_headers(headers: dict) -> dict:
    """
    Extract rate limit info from response headers.
    Recognizes common conventions:
      - X-RateLimit-Limit, X-RateLimit-Remaining, X-RateLimit-Reset
      - X-RateLimit-Limit-Requests, X-RateLimit-Remaining-Requests
      - Retry-After
    Returns a dict like {"limit": 300, "remaining": 42, "reset_in": 23.4,
    "retry_after": 60.0}
    """
    out: dict[str, Any] = {}
    # Normalize keys
    h = {k.lower(): v for k, v in headers.items()}

    if "x-ratelimit-limit" in h:
        try:
            out["limit"] = int(h["x-ratelimit-limit"])
        except ValueError:
            pass
    if "x-ratelimit-remaining" in h:
        try:
            out["remaining"] = int(h["x-ratelimit-remaining"])
        except ValueError:
            pass
    if "x-ratelimit-reset" in h:
        v = h["x-ratelimit-reset"]
        try:
            out["reset_in"] = float(v)
        except ValueError:
            # Unix timestamp
            try:
                out["reset_in"] = float(v) - time.time()
            except ValueError:
                pass
    # Suffix variants
    for suffix in ("-requests", "-tokens"):
        if f"x-ratelimit-limit{suffix}" in h and "limit" not in out:
            try:
                out["limit"] = int(h[f"x-ratelimit-limit{suffix}"])
            except ValueError:
                pass
        if f"x-ratelimit-remaining{suffix}" in h and "remaining" not in out:
            try:
                out["remaining"] = int(h[f"x-ratelimit-remaining{suffix}"])
            except ValueError:
                pass

    if "retry-after" in h:
        out["retry_after"] = parse_retry_after(h["retry-after"])

    return out


def call_with_retry(
    limiter: RateLimiter,
    provider: str,
    model: str,
    fn: Callable[..., Any],
    *args,
    max_retries: int = 5,
    base_backoff: float = 1.0,
    max_backoff: float = 60.0,
    estimated_tokens_fn: Optional[Callable[..., int]] = None,
    on_429_sleep: Optional[Callable[[float], None]] = None,
    **kwargs,
) -> Any:
    """
    Call fn() with rate limiting + automatic 429 retry with exponential backoff.

    Args:
        limiter: RateLimiter instance
        provider, model: Identifies the plan
        fn: Callable to invoke (no args required; *args/**kwargs are forwarded)
        *args, **kwargs: Forwarded to fn()
        max_retries: Max consecutive 429s before giving up
        base_backoff: Initial backoff seconds
        max_backoff: Cap on backoff
        estimated_tokens_fn: Optional callable(*args, **kwargs) -> int. If you
            can predict token usage, this avoids TPM-429s.
        on_429_sleep: Optional synchronous sleep override. Default: time.sleep.

    Returns:
        Whatever fn() returns.

    Raises:
        RateLimitedHTTPError: If 429s persist past max_retries.
        Any other exception from fn().
    """
    if on_429_sleep is None:
        on_429_sleep = time.sleep

    if type(max_retries) is not int or max_retries < 0:
        raise ValueError("max_retries must be a non-negative integer")
    if any(not math.isfinite(v) or v < 0 for v in (base_backoff, max_backoff)):
        raise ValueError("backoff must be non-negative and finite")
    # An invalid estimate must never silently disable token accounting.
    est_tokens = estimated_tokens_fn(*args, **kwargs) if estimated_tokens_fn is not None else 0

    deadline = limiter._clock() + limiter.max_wait
    attempt = 0
    backoff = base_backoff
    while True:
        remaining = deadline - limiter._clock()
        ticket = None
        if attempt == 0 or remaining >= 0:
            ticket = limiter.reserve(
                provider, model, estimated_tokens=est_tokens, timeout=max(0.0, remaining)
            )
        if ticket is None:
            delay = limiter.status(provider, model).get("retry_after")
            raise RateLimitedHTTPError(
                f"RateLimiter admission timed out for {provider}/{model}",
                retry_after=delay or limiter.max_wait,
            )
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            delay = is_http_429(exc)
            if delay is None:
                # Only local validation failures are assumed to precede dispatch.
                # A timeout or remote error can still have consumed quota.
                if (
                    isinstance(exc, (ValueError, TypeError))
                    and getattr(exc, "response", None) is None
                ):
                    limiter.refund(ticket)
                raise

            if delay <= 0 or not math.isfinite(delay):
                jitter = 0.5 + random.random()
                delay = min(max_backoff, backoff * jitter)
            # Even the final rejection must protect other callers.
            limiter.reject(ticket, retry_after=delay)
            if attempt >= max_retries or delay > deadline - limiter._clock():
                raise RateLimitedHTTPError(
                    f"Retry budget exhausted for {provider}/{model}",
                    retry_after=max(delay, limiter.status(provider, model).get("retry_after", 0)),
                ) from exc
        attempt += 1
        backoff = min(backoff * 2, max_backoff)
        on_429_sleep(delay)


def is_http_429(exc: BaseException) -> Optional[float]:
    """Return None for other errors, zero for a 429 without usable timing."""
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if status is None:
        status = getattr(exc, "status_code", getattr(exc, "code", None))
    if status != 429:
        return None
    headers = getattr(response, "headers", None) or getattr(exc, "headers", None) or {}
    value = next(
        (v for k, v in headers.items() if k.lower() == "retry-after"),
        getattr(exc, "retry_after", None),
    )
    return parse_retry_after(value, default=0.0)


def make_retry_decorator(limiter: RateLimiter, provider: str, model: str, **call_kwargs):
    """
    Decorator factory: wraps a function with call_with_retry.
    Usage:
        limiter = RateLimiter.from_yaml("plans.yaml")

        @make_retry_decorator(limiter, "tokenrouter", "MiniMax-M3")
        def call_m3(prompt):
            return openai_call(...)

        result = call_m3("hello")
    """

    def deco(fn):
        def wrapped(*args, **kwargs):
            return call_with_retry(limiter, provider, model, fn, *args, **kwargs, **call_kwargs)

        wrapped.__name__ = fn.__name__
        wrapped.__doc__ = fn.__doc__
        return wrapped

    return deco
