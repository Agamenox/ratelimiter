"""
Convenience wrappers: auto-retry on 429, header parsing, call_with_retry.
"""

from __future__ import annotations
import time
import re
from typing import Callable, Any, Optional
from .limiter import RateLimiter


class RateLimitedHTTPError(Exception):
    """Raised when the API returns 429. Carries the recommended wait time."""
    def __init__(self, message: str, retry_after: float, status_code: int = 429,
                 body: str = ""):
        super().__init__(message)
        self.retry_after = retry_after
        self.status_code = status_code
        self.body = body


def parse_retry_after(value: str) -> float:
    """Parse a Retry-After header. Accepts either seconds (int) or HTTP-date."""
    if not value:
        return 60.0
    try:
        return float(value)
    except ValueError:
        # HTTP-date
        from email.utils import parsedate_to_datetime
        try:
            target = parsedate_to_datetime(value).timestamp()
            return max(0.0, target - time.time())
        except Exception:
            return 60.0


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
        try: out["limit"] = int(h["x-ratelimit-limit"])
        except ValueError: pass
    if "x-ratelimit-remaining" in h:
        try: out["remaining"] = int(h["x-ratelimit-remaining"])
        except ValueError: pass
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
            try: out["limit"] = int(h[f"x-ratelimit-limit{suffix}"])
            except ValueError: pass
        if f"x-ratelimit-remaining{suffix}" in h and "remaining" not in out:
            try: out["remaining"] = int(h[f"x-ratelimit-remaining{suffix}"])
            except ValueError: pass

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
        on_429_sleep: Optional override for the sleep (for async). Default: time.sleep.

    Returns:
        Whatever fn() returns.

    Raises:
        RateLimitedHTTPError: If 429s persist past max_retries.
        Any other exception from fn().
    """
    if on_429_sleep is None:
        on_429_sleep = time.sleep

    # Estimate tokens up front (optional)
    est_tokens = 0
    if estimated_tokens_fn is not None:
        try:
            est_tokens = max(0, int(estimated_tokens_fn(*args, **kwargs)))
        except Exception:
            est_tokens = 0

    # Acquire a slot
    if not limiter.acquire(provider, model, estimated_tokens=est_tokens):
        raise RateLimitedHTTPError(
            f"RateLimiter acquire() timed out for {provider}/{model}",
            retry_after=limiter.max_wait,
        )

    attempt = 0
    while True:
        try:
            return fn(*args, **kwargs)
        except RateLimitedHTTPError as e:
            # Native path: user raised RateLimitedHTTPError directly
            retry_after = e.retry_after
        except Exception as e:
            # Foreign path: urllib/requests/httpx may raise their own 429 types
            detected = is_http_429(e)
            if detected is None:
                # Non-429 error: refund the slot, re-raise
                limiter.release(provider, model, estimated_tokens=est_tokens)
                raise
            retry_after = detected

        attempt += 1
        if attempt > max_retries:
            # Refund the slot we acquired (the call won't be retried)
            limiter.release(provider, model, estimated_tokens=est_tokens)
            raise RateLimitedHTTPError(
                f"Exceeded {max_retries} 429 retries for {provider}/{model}",
                retry_after=retry_after,
            )
        # Determine wait time
        wait = retry_after
        if wait <= 0:
            wait = min(max_backoff, base_backoff * (2 ** (attempt - 1)))
            # jitter
            import random
            wait = wait * (0.5 + random.random())
        # Refund the consumed slot (the provider said no)
        limiter.release(provider, model, estimated_tokens=est_tokens)
        # Acquire a new slot after waiting
        on_429_sleep(wait)
        if not limiter.acquire(provider, model, estimated_tokens=est_tokens):
            raise RateLimitedHTTPError(
                f"RateLimiter acquire() timed out after 429 backoff for "
                f"{provider}/{model}",
                retry_after=limiter.max_wait,
            )


# Sentinel exception used internally; users raise RateLimitedHTTPError or any
# exception with .status_code == 429 and .retry_after (a float).
class _IsRateLimitedError(Exception):
    pass


def is_http_429(exc: BaseException) -> Optional[float]:
    """
    Inspect an exception to see if it represents an HTTP 429.
    Returns the recommended wait (seconds) if so, None otherwise.
    Recognizes: requests.exceptions.HTTPError, urllib.error.HTTPError, httpx.HTTPStatusError,
    and any object with .status_code == 429.
    """
    # urllib.error.HTTPError
    import urllib.error
    if isinstance(exc, urllib.error.HTTPError) and exc.code == 429:
        return parse_retry_after(exc.headers.get("Retry-After", "")) if exc.headers else 60.0
    # requests
    try:
        import requests
        if isinstance(exc, requests.exceptions.HTTPError) and getattr(exc.response, "status_code", None) == 429:
            return parse_retry_after(exc.response.headers.get("Retry-After", ""))
    except ImportError:
        pass
    # httpx
    try:
        import httpx
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
            return parse_retry_after(exc.response.headers.get("Retry-After", ""))
    except ImportError:
        pass
    # Generic
    if getattr(exc, "status_code", None) == 429:
        return float(getattr(exc, "retry_after", 60.0) or 60.0)
    return None


def make_retry_decorator(limiter: RateLimiter, provider: str, model: str,
                         **call_kwargs):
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
