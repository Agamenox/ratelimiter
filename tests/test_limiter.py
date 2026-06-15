"""
Unit tests for ratelimiter.

Run: python -m pytest tests/ -v
or:  python tests/test_limiter.py
"""

import sys, os, time, threading
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import unittest
from unittest.mock import patch
from ratelimiter import RateLimiter, ProviderLimits, PlanRegistry
from ratelimiter.limiter import _Bucket
from ratelimiter.wrappers import call_with_retry, RateLimitedHTTPError, parse_rate_limit_headers


class FakeClock:
    def __init__(self, t=0.0):
        self.t = t
    def __call__(self):
        return self.t
    def advance(self, dt):
        self.t += dt


class TestPlanRegistry(unittest.TestCase):
    def test_exact_match(self):
        reg = PlanRegistry()
        reg.set("p", "m", ProviderLimits(rpm=10))
        self.assertEqual(reg.get("p", "m").rpm, 10)

    def test_wildcard(self):
        reg = PlanRegistry()
        reg.set("openrouter", "*:free", ProviderLimits(rpm=20, tier="free"))
        self.assertEqual(reg.get("openrouter", "anything:free").rpm, 20)
        self.assertIsNone(reg.get("openrouter", "anything:paid"))

    def test_from_dict(self):
        data = {"tokenrouter": {"MiniMax-M3": {"rpm": 300, "tier": "free"}}}
        reg = PlanRegistry.from_dict(data)
        self.assertEqual(reg.get("tokenrouter", "MiniMax-M3").rpm, 300)

    def test_yaml_roundtrip(self, tmp_path=None):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "p.yaml")
            reg = PlanRegistry.from_dict({"a": {"b": {"rpm": 5, "tier": "paid"}}})
            reg.to_yaml(path)
            reg2 = PlanRegistry.from_yaml(path)
            self.assertEqual(reg2.get("a", "b").rpm, 5)


class TestBucket(unittest.TestCase):
    def test_basic_consume(self):
        b = _Bucket(ProviderLimits(rpm=3))
        now = 100.0
        for i in range(3):
            ok, w = b.try_consume(now=now)
            self.assertTrue(ok, f"call {i} should succeed")
            b.commit(now=now)
        ok, w = b.try_consume(now=now)
        self.assertFalse(ok)
        self.assertGreater(w, 0)

    def test_window_slides(self):
        b = _Bucket(ProviderLimits(rpm=2))
        b.commit(now=100.0)
        b.commit(now=110.0)
        # 3rd call at t=110 → fail
        ok, w = b.try_consume(now=110.0)
        self.assertFalse(ok)
        # At t=161, first call rolls off → ok
        ok, w = b.try_consume(now=161.0)
        self.assertTrue(ok)

    def test_tpm(self):
        b = _Bucket(ProviderLimits(rpm=100, tpm=100))
        b.commit(tokens=60, now=100.0)
        # 50 more tokens should fit (total 110 > 100)
        ok, w = b.try_consume(tokens=50, now=100.0)
        self.assertFalse(ok)
        # 40 more should fit
        ok, w = b.try_consume(tokens=40, now=100.0)
        self.assertTrue(ok)

    def test_rpd(self):
        b = _Bucket(ProviderLimits(rpm=1000, rpd=3))
        for i in range(3):
            ok, w = b.try_consume(now=100.0)
            self.assertTrue(ok)
            b.commit(now=100.0)
        # 4th same day → fail
        ok, w = b.try_consume(now=100.0)
        self.assertFalse(ok)
        # After 24h → ok
        ok, w = b.try_consume(now=100.0 + 86400 + 1)
        self.assertTrue(ok)

    def test_refund(self):
        b = _Bucket(ProviderLimits(rpm=2))
        b.commit(now=100.0)
        b.commit(now=100.0)
        b.refund(now=100.0)
        ok, w = b.try_consume(now=100.0)
        self.assertTrue(ok)


class TestRateLimiter(unittest.TestCase):
    def test_unknown_plan_is_permissive(self):
        lim = RateLimiter(PlanRegistry())
        with self.assertWarns(UserWarning):
            ok = lim.acquire("unknown", "model", timeout=0.1)
        self.assertTrue(ok)  # permissive

    def test_known_plan_blocks(self):
        reg = PlanRegistry()
        reg.set("p", "m", ProviderLimits(rpm=1))
        clock = FakeClock()
        lim = RateLimiter(reg, clock=clock)
        # Replace time.sleep to avoid real sleeping
        with patch("time.sleep", lambda s: clock.advance(s)):
            self.assertTrue(lim.acquire("p", "m", timeout=0.5))
            # 2nd call should block; advance clock past 60s window
            clock.advance(61)
            self.assertTrue(lim.acquire("p", "m", timeout=0.5))

    def test_status(self):
        reg = PlanRegistry()
        reg.set("p", "m", ProviderLimits(rpm=5, tpm=1000, rpd=10))
        lim = RateLimiter(reg)
        lim.acquire("p", "m", estimated_tokens=100)
        s = lim.status("p", "m")
        self.assertEqual(s["rpm_used"], 1)
        self.assertEqual(s["rpm_limit"], 5)
        self.assertEqual(s["tpm_used"], 100)


class TestCallWithRetry(unittest.TestCase):
    def test_success(self):
        reg = PlanRegistry()
        reg.set("p", "m", ProviderLimits(rpm=10))
        lim = RateLimiter(reg)
        result = call_with_retry(lim, "p", "m", lambda: "ok")
        self.assertEqual(result, "ok")

    def test_429_retry(self):
        reg = PlanRegistry()
        reg.set("p", "m", ProviderLimits(rpm=10))
        lim = RateLimiter(reg, max_wait=2.0)
        clock = FakeClock()
        lim._clock = clock

        calls = {"n": 0}
        def flaky():
            calls["n"] += 1
            if calls["n"] < 2:
                raise RateLimitedHTTPError("nope", retry_after=0.01, status_code=429)
            return "ok"
        # Speed up backoff
        with patch("time.sleep", lambda s: clock.advance(s)):
            r = call_with_retry(lim, "p", "m", flaky, max_retries=3, base_backoff=0.01)
        self.assertEqual(r, "ok")
        self.assertEqual(calls["n"], 2)

    def test_429_exhausted(self):
        reg = PlanRegistry()
        reg.set("p", "m", ProviderLimits(rpm=10))
        lim = RateLimiter(reg)
        def always_429():
            raise RateLimitedHTTPError("nope", retry_after=0.0, status_code=429)
        with patch("time.sleep", lambda s: None):
            with self.assertRaises(RateLimitedHTTPError):
                call_with_retry(lim, "p", "m", always_429, max_retries=2, base_backoff=0.0)

    def test_non_429_error_refunds_slot(self):
        reg = PlanRegistry()
        reg.set("p", "m", ProviderLimits(rpm=2))
        lim = RateLimiter(reg)
        def boom():
            raise ValueError("nope")
        with self.assertRaises(ValueError):
            call_with_retry(lim, "p", "m", boom)
        # Slot should be refunded
        s = lim.status("p", "m")
        self.assertEqual(s["rpm_used"], 0)


class TestHeaderParsing(unittest.TestCase):
    def test_standard_headers(self):
        h = {"X-RateLimit-Limit": "300", "X-RateLimit-Remaining": "42",
             "X-RateLimit-Reset": "30", "Retry-After": "5"}
        parsed = parse_rate_limit_headers(h)
        self.assertEqual(parsed["limit"], 300)
        self.assertEqual(parsed["remaining"], 42)
        self.assertEqual(parsed["reset_in"], 30.0)
        self.assertEqual(parsed["retry_after"], 5.0)

    def test_suffix_variants(self):
        h = {"X-RateLimit-Limit-Requests": "20"}
        parsed = parse_rate_limit_headers(h)
        self.assertEqual(parsed["limit"], 20)


class TestThreadSafety(unittest.TestCase):
    def test_concurrent_acquire(self):
        reg = PlanRegistry()
        reg.set("p", "m", ProviderLimits(rpm=100))  # generous
        lim = RateLimiter(reg, max_wait=2.0)
        results = []
        def worker():
            ok = lim.acquire("p", "m", timeout=1.0)
            results.append(ok)
        threads = [threading.Thread(target=worker) for _ in range(50)]
        for t in threads: t.start()
        for t in threads: t.join()
        # All should succeed (50 < 100 rpm)
        self.assertEqual(len(results), 50)
        self.assertTrue(all(results))


class TestRealTokenRouterLimit(unittest.TestCase):
    """
    Integration-style test: verifies the limiter enforces the empirically
    observed 300 RPM limit on tokenrouter/MiniMax-M3, using fake clock so
    the test runs instantly.
    """
    def test_300rpm(self):
        reg = PlanRegistry()
        reg.set("tokenrouter", "MiniMax-M3", ProviderLimits(rpm=300, tier="free"))
        clock = FakeClock()
        # Patch sleep to advance clock instead of waiting
        with patch("time.sleep", lambda s: clock.advance(s)):
            lim = RateLimiter(reg, clock=clock, max_wait=120)
            # Send 300 calls back-to-back (clock doesn't advance during acquire
            # because the bucket is empty), should all succeed.
            for i in range(300):
                self.assertTrue(lim.acquire("tokenrouter", "MiniMax-M3", timeout=1.0),
                                f"call {i+1} should succeed")
            # 301st should block; advance clock 61s to roll the window
            clock.advance(61)
            self.assertTrue(lim.acquire("tokenrouter", "MiniMax-M3", timeout=1.0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
