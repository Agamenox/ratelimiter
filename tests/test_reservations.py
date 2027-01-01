"""Reservation invariants. No external calls or real quota waits."""

import asyncio
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from ratelimiter import RateLimitedHTTPError, RateLimiter, call_with_retry


def limiter(rpm=10, **limits):
    return RateLimiter.from_dict(
        {"p": {"m": {"rpm": rpm, **limits}, "other": {"rpm": 10}}},
        clock=lambda: 0.0,
        max_wait=0,
    )


class Reservations(unittest.TestCase):
    def rejection(self, headers):
        error = HTTPError("https://example.invalid", 429, "wait", headers, BytesIO())
        self.addCleanup(error.close)
        return error

    def test_last_slot(self):
        barrier = threading.Barrier(50, timeout=10)

        def compete(lim):
            barrier.wait()
            return lim.acquire("p", "m", timeout=0)

        with ThreadPoolExecutor(max_workers=50) as pool:
            for _ in range(100):
                lim = limiter(rpm=1)
                self.assertEqual(sum(pool.map(compete, [lim] * 50)), 1)
                self.assertEqual(lim.status("p", "m")["rpm_used"], 1)

    def test_refund_by_identity_and_only_once(self):
        lim = limiter(tpm=100, rpd=2)
        a = lim.reserve("p", "m", estimated_tokens=10)
        b = lim.reserve("p", "m", estimated_tokens=40)
        self.assertFalse(limiter().refund(a))
        self.assertTrue(lim.refund(a))
        self.assertFalse(lim.refund(a))
        self.assertEqual(lim.status("p", "m")["tpm_used"], 40)
        self.assertEqual(lim.status("p", "m")["rpd_used"], 1)
        self.assertTrue(lim.settle(b, actual_tokens=75))
        self.assertFalse(lim.settle(b, actual_tokens=5))
        self.assertFalse(lim.refund(b))
        self.assertIsNone(lim.reserve("p", "m", estimated_tokens=26))
        self.assertTrue(lim.acquire("p", "m", estimated_tokens=25))

    def test_legacy_release_matches_estimate(self):
        lim = limiter()
        lim.acquire("p", "m", estimated_tokens=10)
        lim.acquire("p", "m", estimated_tokens=40)
        lim.release("p", "m", estimated_tokens=10)
        self.assertEqual(lim.status("p", "m")["tpm_used"], 40)
        lim.release("p", "m", estimated_tokens=10)
        self.assertEqual(lim.status("p", "m")["rpm_used"], 1)

    def test_legacy_release_cannot_remove_another_threads_slot(self):
        lim = limiter()
        lim.acquire("p", "m")
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(lim.release, "p", "m").result()
        self.assertEqual(lim.status("p", "m")["rpm_used"], 1)

    def test_second_request_survives_first_wrapper_failure(self):
        lim = limiter(tpm=100)

        def fail_after_another_call():
            call_with_retry(lim, "p", "m", lambda: "ok", estimated_tokens_fn=lambda: 40)
            raise ValueError("local failure")

        with self.assertRaises(ValueError):
            call_with_retry(lim, "p", "m", fail_after_another_call, estimated_tokens_fn=lambda: 10)
        self.assertEqual(lim.status("p", "m")["tpm_used"], 40)
        lim.release("p", "m", estimated_tokens=40)
        self.assertEqual(lim.status("p", "m")["rpm_used"], 1)

    def test_boundaries_and_late_refund(self):
        lim = limiter(rpm=1, tpm=50, rpd=2)
        now = 0
        lim._clock = lambda: now
        old = lim.reserve("p", "m", estimated_tokens=30)
        now = 59.999
        self.assertFalse(lim.acquire("p", "m"))
        now = 60
        self.assertTrue(lim.acquire("p", "m", estimated_tokens=50))
        self.assertTrue(lim.refund(old))
        self.assertEqual(lim.status("p", "m")["tpm_used"], 50)
        self.assertEqual(lim.status("p", "m")["rpd_used"], 1)
        now += 86400
        self.assertEqual(lim.status("p", "m")["rpd_used"], 0)

    def test_concurrent_refund_or_settle_has_one_winner(self):
        lim = limiter()
        ticket = lim.reserve("p", "m", estimated_tokens=5)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(
                pool.map(
                    lambda i: lim.refund(ticket) if i % 2 else lim.settle(ticket, 10),
                    range(32),
                )
            )
        self.assertEqual(sum(results), 1)
        self.assertEqual(lim.status("p", "m")["tpm_used"], 0 if results.index(True) % 2 else 10)

    def test_invalid_estimates_fail_without_consuming(self):
        lim = limiter(tpm=10)
        for tokens in [-1, 11, 1.5, True]:
            with self.subTest(tokens=tokens), self.assertRaises(ValueError):
                lim.acquire("p", "m", estimated_tokens=tokens)
        self.assertEqual(lim.status("p", "m")["rpd_used"], 0)

    def test_overage_charged_until_original_window_expires(self):
        lim = limiter(tpm=10)
        ticket = lim.reserve("p", "m")
        with self.assertRaises(ValueError):
            lim.settle(ticket, -1)
        self.assertTrue(lim.settle(ticket, 15))
        self.assertFalse(lim.acquire("p", "m", estimated_tokens=1))
        lim._clock = lambda: 60
        self.assertTrue(lim.acquire("p", "m", estimated_tokens=10))

    def test_429_shared_even_after_last_attempt(self):
        lim = limiter()
        now = 0
        lim._clock = lambda: now

        def reject():
            raise RateLimitedHTTPError("temporarily limited", retry_after=120)

        with self.assertRaises(RateLimitedHTTPError):
            call_with_retry(lim, "p", "m", reject, max_retries=0)
        self.assertFalse(lim.acquire("p", "m"))
        self.assertTrue(lim.acquire("p", "other"))
        now = 5
        self.assertEqual(lim.status("p", "m")["retry_after"], 115)
        with self.assertRaises(RateLimitedHTTPError) as caught:
            call_with_retry(lim, "p", "m", self.fail)
        self.assertEqual(caught.exception.retry_after, 115)
        now = 120
        self.assertTrue(lim.acquire("p", "m"))

    def test_no_plan_cannot_overwrite_another_limiter(self):
        lim = limiter()
        ticket = lim.reserve("p", "m")
        other = RateLimiter.from_dict({})
        self.assertFalse(other.reject(ticket, retry_after=30))
        self.assertTrue(lim.refund(ticket))

    def test_unknown_model_honors_only_provider_pause(self):
        lim = RateLimiter.from_dict({}, clock=lambda: 0, max_wait=0)
        with self.assertWarns(UserWarning):
            ticket = lim.reserve("p", "unknown")
        self.assertEqual(lim.status("p", "unknown"), {})
        self.assertTrue(lim.reject(ticket, 5))
        self.assertFalse(lim.acquire("p", "unknown"))
        self.assertEqual(lim.status("p", "unknown")["retry_after"], 5)

    def test_uncertain_transport_failure_keeps_reservation(self):
        lim = limiter(rpm=1)
        with self.assertRaises(TimeoutError):
            call_with_retry(lim, "p", "m", Mock(side_effect=TimeoutError()))
        self.assertFalse(lim.acquire("p", "m"))

    def test_estimator_failure_does_not_bypass_tpm(self):
        lim = limiter(tpm=50)
        send = Mock()
        with self.assertRaises(ValueError):
            call_with_retry(lim, "p", "m", send, estimated_tokens_fn=lambda: -1)
        send.assert_not_called()
        self.assertEqual(lim.status("p", "m")["rpm_used"], 0)

    def test_shared_pause_can_only_be_extended(self):
        lim = limiter()
        now = 0
        lim._clock = lambda: now
        one, two, three = [lim.reserve("p", "m") for _ in range(3)]
        self.assertTrue(lim.reject(one, 120))
        now = 5
        self.assertTrue(lim.reject(two, 30))
        self.assertEqual(lim.status("p", "m")["retry_after"], 115)
        self.assertTrue(lim.reject(three, 130))
        self.assertFalse(lim.reject(one, 1000))
        self.assertEqual(lim.status("p", "m")["retry_after"], 130)

    def test_remote_delay_exceeds_total_budget(self):
        lim = limiter()
        lim.max_wait = 20
        error = self.rejection({"retry-after": "120"})
        send = Mock(side_effect=error)
        with patch("time.sleep") as sleep, self.assertRaises(RateLimitedHTTPError) as caught:
            call_with_retry(lim, "p", "m", send, max_backoff=1)
        self.assertEqual(caught.exception.retry_after, 120)
        send.assert_called_once()
        sleep.assert_not_called()
        self.assertEqual(lim.status("p", "m")["retry_after"], 120)
        self.assertFalse(lim.acquire("p", "m"))

    def test_backoff_is_bounded_and_reacquires(self):
        lim = limiter(rpm=1)
        lim.max_wait = 10
        now = 0
        lim._clock = lambda: now

        def advance(delta):
            nonlocal now
            self.assertFalse(lim.acquire("p", "m", timeout=0))
            now += delta

        send = Mock(
            side_effect=[
                self.rejection({}),
                self.rejection({"Retry-After": "NaN"}),
                "ok",
            ]
        )
        with patch("random.random", return_value=0.5):
            result = call_with_retry(
                lim,
                "p",
                "m",
                send,
                max_backoff=1.5,
                on_429_sleep=advance,
                estimated_tokens_fn=lambda: 4,
            )
        self.assertEqual((result, now, send.call_count), ("ok", 2.5, 3))
        self.assertEqual(lim.status("p", "m")["tpm_used"], 4)

    def test_invalid_plan_limits(self):
        for name in ("rpm", "tpm", "rpd"):
            for value in (0, -1, 3.5, True):
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    limiter(**{name: value})

    def test_invalid_retry_budget_never_dispatches(self):
        send = Mock()
        for value in (-1, float("nan"), 1.5, True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                call_with_retry(limiter(), "p", "m", send, max_retries=value)
        send.assert_not_called()

    def test_invalid_timeout(self):
        for value in (float("nan"), -1):
            with self.assertRaises(ValueError):
                limiter().reserve("p", "m", timeout=value)

    def test_deadline_does_not_grant_after_oversleep(self):
        lim = limiter(rpm=1)
        lim.acquire("p", "m")
        with patch("time.sleep", side_effect=lambda _: setattr(lim, "_clock", lambda: 61)):
            self.assertFalse(lim.acquire("p", "m", timeout=1))


class AsyncReservations(unittest.IsolatedAsyncioTestCase):
    async def test_mixed_admission(self):
        lim = limiter(tpm=50)
        with ThreadPoolExecutor(max_workers=10) as pool:
            ready = threading.Event()

            def worker():
                ready.wait(2)
                return lim.acquire("p", "m", estimated_tokens=10)

            sync = [pool.submit(worker) for _ in range(10)]
            tasks = [lim.acquire_async("p", "m", estimated_tokens=10) for _ in range(10)]
            ready.set()
            granted = sum(await asyncio.gather(*tasks))
            self.assertEqual(granted + sum(job.result() for job in sync), 5)
        self.assertEqual(lim.status("p", "m")["tpm_used"], 50)

    async def test_other_task_cannot_release_legacy_reservation(self):
        lim = limiter(rpm=1)
        self.assertTrue(await lim.acquire_async("p", "m"))

        async def other():
            lim.release("p", "m")
            return await lim.acquire_async("p", "m")

        self.assertFalse(await asyncio.create_task(other()))
        lim.release("p", "m")
        self.assertTrue(await lim.acquire_async("p", "m"))

    async def test_async_observes_sync_cooldown(self):
        lim = limiter()
        ticket = lim.reserve("p", "m")
        lim.reject(ticket, 90)
        self.assertIsNone(await lim.reserve_async("p", "m", timeout=20))
        self.assertTrue(await lim.acquire_async("p", "other"))

    async def test_cancel_waiter_and_reuse_permit(self):
        lim = limiter(rpm=1)
        ticket = await lim.reserve_async("p", "m")
        waiter = asyncio.create_task(lim.acquire_async("p", "m", timeout=30))
        await asyncio.sleep(0)
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        self.assertTrue(lim.refund(ticket))
        self.assertTrue(await lim.acquire_async("p", "m"))
        self.assertEqual(lim.status("p", "m")["rpd_used"], 1)
