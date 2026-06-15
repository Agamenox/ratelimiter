"""
ratelimiter — multi-provider rate limiter for LLM API pipelines.

Drop-in module for any Python pipeline that calls LLM APIs and must avoid 429s.
Supports per-(provider, model) RPM/TPM/RPD limits, sliding window token buckets,
thread-safe + async-safe operation, and automatic 429 backoff.

Zero dependencies — stdlib only.

Example:
    >>> from ratelimiter import RateLimiter
    >>> limiter = RateLimiter.from_yaml("plans.yaml")
    >>> limiter.acquire("tokenrouter", "MiniMax-M3")
    >>> response = call_model(...)
"""

from .plans import ProviderLimits, PlanRegistry
from .limiter import RateLimiter
from .wrappers import RateLimitedHTTPError, call_with_retry

__version__ = "0.1.0"
__all__ = [
    "ProviderLimits",
    "PlanRegistry",
    "RateLimiter",
    "RateLimitedHTTPError",
    "call_with_retry",
]
