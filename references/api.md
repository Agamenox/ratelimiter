# Reservation API

Share one `RateLimiter` between threads and asyncio tasks. Each exact
`(provider, model)` pair has its own counters, including models selected by the
same wildcard plan. Separate processes and separate instances have independent state.

## Admission

Create a limiter with `RateLimiter.from_yaml(path, max_wait=300)` or
`RateLimiter.from_dict(data, max_wait=300)`. The optional `clock` must return
monotonic seconds. Configure `rpm` as a positive integer. Optional `tpm` and
`rpd` limits must also be positive integers when present.

```python
from ratelimiter import RateLimiter

lim = RateLimiter.from_dict({"example": {"chat": {"rpm": 2, "tpm": 100}}})
a = lim.reserve("example", "chat", estimated_tokens=10, timeout=0)
b = lim.reserve("example", "chat", estimated_tokens=40, timeout=0)
assert a is not None and b is not None
assert lim.refund(a)                        # Cancelled before dispatch
assert not lim.refund(a)                    # No duplicate refund
assert lim.status("example", "chat")["tpm_used"] == 40
assert lim.settle(b, actual_tokens=32)      # Confirmed usage
assert lim.status("example", "chat")["tpm_used"] == 32
```

- `reserve(provider, model, *, estimated_tokens=0, timeout=None)` returns a
  `Reservation` or `None`. Use `await reserve_async(...)` with the same arguments.
  A zero timeout tries once. A missing timeout uses `max_wait`. Cancelling an
  async waiter leaves no reservation.
- Admission charges one request and the estimate together. The minute window
  expires at exactly 60 seconds and the daily window at 86400 seconds.
  Invalid token counts and estimates above the whole TPM limit raise
  `ValueError` before dispatch. A zero estimate reserves no token capacity.
- `refund(ticket)` removes only that admission. Use it for work cancelled before
  sending. If the outcome is unknown, leave the estimate charged.
- `settle(ticket, actual_tokens)` replaces the estimate at the original
  admission time. A larger actual count can temporarily put usage over quota.
  A late settlement cannot add old tokens to the current minute.
- `reject(ticket, retry_after)` refunds a rejected admission and blocks that
  provider/model for at least the specified number of seconds. Concurrent
  signals can extend the pause. They cannot shorten it.
- These three operations return `True` once. Reusing a closed ticket, using
  another limiter's ticket or finalizing an expired tracked ticket returns
  `False`. A successful request with no reported usage can simply retain its estimate.
- `status(provider, model)` reports RPM, TPM, RPD usage and limits, tier and
  `retry_after` in seconds. This field measures the provider pause only.
  Unknown plans warn once, allow requests and report only active pauses.

## Migrating existing callers

`acquire(...)` and `await acquire_async(...)` still return a boolean.
`release(provider, model, estimated_tokens=0)` now matches the latest legacy
admission with the same estimate in the same task or thread. Pass the original
estimate when releasing. For duplicate estimates, out-of-order completion or
cross-thread handoff, use explicit tickets instead. Never release a ticket
that belongs to `call_with_retry`.

## Synchronous retries

`call_with_retry(limiter, provider, model, fn, *args, max_retries=5,
base_backoff=1.0, max_backoff=60.0, estimated_tokens_fn=None,
on_429_sleep=None, **kwargs)` reserves each attempt. The callable must raise
on HTTP 429, for example by calling the client's `raise_for_status()`.
The wrapper does not inspect returned responses or resume partial streams.

A valid positive `Retry-After` in seconds or HTTP-date takes priority. Without
one, the wrapper applies bounded exponential backoff with jitter. The final
429 also updates the shared pause. A pause longer than the time available
fails immediately with `RateLimitedHTTPError.retry_after`. Waiting for quota
and retrying share a single `max_wait` budget. Set a separate network timeout
on the HTTP client because the wrapper cannot interrupt running code.

The estimator must return a non-negative integer. Its errors propagate before
dispatch. The wrapper assumes `ValueError` and `TypeError` without an attached
response are local validation errors and refunds them. Other exceptions,
including timeouts, keep the charge. Use explicit reservations when the
callable can raise these validation exceptions after dispatch or the provider
charges rejected requests. For async I/O, use `reserve_async` and finalize
the ticket explicitly.
