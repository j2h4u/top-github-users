import http.client
import json
import os
import random
import threading
import unittest
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import replace
from email.message import Message
from unittest.mock import patch

import kazakhstan_ranking as ranking


def response_headers(headers: dict[str, str] | None) -> Message:
    result = Message()
    for name, value in (headers or {}).items():
        result.add_header(name, value)
    return result


def graphql_reply(
    status: int = 200,
    payload: Mapping[str, object] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Message, bytes]:
    body = json.dumps(payload if payload is not None else {"data": {"ok": True}}).encode()
    return status, response_headers(headers), body


def http_error_reply(
    status: int, headers: dict[str, str] | None = None, message: str = "rate limit"
) -> tuple[int, Message, bytes]:
    return status, response_headers(headers), message.encode()


class ApiTest(unittest.TestCase):
    def setUp(self):
        ranking.limiter.reset()
        self.enterContext(patch.dict(os.environ, {"GH_TOKEN": "test-only"}))
        self.addCleanup(ranking.limiter.reset)
        self.addCleanup(ranking.close_connections)

    def run_requests(self, replies: Sequence[object], calls: int = 1) -> tuple[int, list[object]]:
        with (
            patch.object(ranking, "_post_graphql", side_effect=replies) as fetch,
            patch.object(ranking.time, "time", return_value=1000),
            patch.object(ranking.time, "sleep") as sleep,
        ):
            for _ in range(calls):
                self.assertEqual(ranking.fetch_api("query", {}), {"ok": True})
            return fetch.call_count, [call.args[0] for call in sleep.call_args_list]

    def assert_retry_exhausted(self, replies: Sequence[object], message: str, delays: list[int]) -> None:
        with (
            patch.object(ranking, "_post_graphql", side_effect=replies) as fetch,
            patch.object(ranking.time, "time", return_value=1000),
            patch.object(ranking.time, "sleep") as sleep,
            self.assertRaisesRegex(RuntimeError, message),
        ):
            ranking.fetch_api("query", {})
        self.assertEqual(fetch.call_count, 5)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], delays)

    def test_successful_requests_have_no_fixed_pause(self):
        self.assertEqual(self.run_requests([graphql_reply(), graphql_reply()], calls=2), (2, []))

    def test_http_retry_after_is_respected(self):
        self.assertEqual(self.run_requests([http_error_reply(429, {"Retry-After": "7"}), graphql_reply()]), (2, [7]))
        self.assertEqual(self.run_requests([http_error_reply(403, {"Retry-After": "9"}), graphql_reply()]), (2, [9]))

    def test_primary_exhaustion_uses_reset_header(self):
        headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1010"}
        self.assertEqual(self.run_requests([http_error_reply(403, headers), graphql_reply()]), (2, [11]))
        self.assertEqual(self.run_requests([graphql_reply(headers=headers), graphql_reply()], calls=2), (2, [11]))

    def test_graphql_200_limits_are_retried(self):
        limited = {"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]}
        self.assertEqual(
            self.run_requests([graphql_reply(payload=limited, headers={"Retry-After": "4"}), graphql_reply()]),
            (2, [4]),
        )
        headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1020"}
        self.assertEqual(
            self.run_requests([graphql_reply(payload=limited, headers=headers), graphql_reply()]), (2, [21])
        )

    def test_secondary_limit_without_headers_backs_off(self):
        self.assertEqual(
            self.run_requests([http_error_reply(429), http_error_reply(429), graphql_reply()]), (3, [60, 120])
        )

    def test_retry_after_http_date_and_zero(self):
        headers = {"Retry-After": "Thu, 01 Jan 1970 00:17:00 GMT"}
        self.assertEqual(self.run_requests([http_error_reply(429, headers), graphql_reply()]), (2, [20]))
        self.assertEqual(self.run_requests([http_error_reply(429, {"Retry-After": "0"}), graphql_reply()]), (2, []))

    def test_transient_failures_use_bounded_backoff(self):
        self.assertEqual(self.run_requests([http_error_reply(503, {"Retry-After": "8"}), graphql_reply()]), (2, [8]))
        self.assertEqual(self.run_requests([http.client.RemoteDisconnected("disconnected"), graphql_reply()]), (2, [2]))
        self.assert_retry_exhausted(
            [http_error_reply(429) for _ in range(5)], "after five attempts", [60, 120, 240, 480]
        )

    def test_interrupted_response_body_is_retried(self):
        for error in (http.client.IncompleteRead(b"partial", 20), ConnectionResetError("reset")):
            self.assertEqual(self.run_requests([error, graphql_reply()]), (2, [2]))
        with (
            patch.object(ranking, "_post_graphql", side_effect=ConnectionResetError("last reset")),
            patch.object(ranking.time, "sleep"),
            self.assertRaisesRegex(RuntimeError, "last reset"),
        ):
            ranking.fetch_api("query", {})

    def test_not_found_preserves_valid_partial_data_only_at_null_alias(self):
        payload = {
            "data": {"u0": {"id": "A"}, "u1": None},
            "errors": [{"type": "NOT_FOUND", "path": ["u1"], "message": "deleted"}],
        }
        with patch.object(ranking, "_post_graphql", return_value=graphql_reply(payload=payload)):
            self.assertEqual(ranking.fetch_api("query", {}), payload["data"])
        for errors in (
            [{"type": "NOT_FOUND", "path": ["u0"]}],
            [{"type": "NOT_FOUND", "path": ["u1", "field"]}],
            [{"type": "FORBIDDEN", "path": ["u1"]}],
        ):
            payload["errors"] = errors
            with patch.object(ranking, "_post_graphql", return_value=graphql_reply(payload=payload)) as fetch:
                with self.assertRaises(RuntimeError):
                    ranking.fetch_api("query", {})
                self.assertEqual(fetch.call_count, 1)
        payload["data"] = {"u0": None, "u1": None}
        payload["errors"] = [{"type": "NOT_FOUND", "path": ["u0", "contributionsCollection"]}]
        with patch.object(ranking, "_post_graphql", return_value=graphql_reply(payload=payload)) as fetch:
            with self.assertRaises(RuntimeError):
                ranking.fetch_api("query", {})
            self.assertEqual(fetch.call_count, 1)

    def test_truncated_json_and_utf8_responses_are_retried(self):
        for body in (b'{"data":', b'{"data":{"text":"\xd0'):
            self.assertEqual(self.run_requests([(200, response_headers(None), body), graphql_reply()]), (2, [2]))

    def test_malformed_json_stops_after_five_attempts(self):
        replies = [(200, response_headers(None), b'{"data":') for _ in range(5)]
        self.assert_retry_exhausted(replies, "after five attempts", [2, 4, 8, 16])

    def test_permission_and_validation_errors_do_not_retry(self):
        for reply in [http_error_reply(401), http_error_reply(403, message="Resource not accessible")]:
            with patch.object(ranking, "_post_graphql", return_value=reply) as fetch:
                with self.assertRaises(RuntimeError):
                    ranking.fetch_api("query", {})
                self.assertEqual(fetch.call_count, 1)
        invalid = {"errors": [{"type": "GRAPHQL_VALIDATION_FAILED", "message": "Unknown field"}]}
        with patch.object(ranking, "_post_graphql", return_value=graphql_reply(payload=invalid)) as fetch:
            with self.assertRaises(RuntimeError):
                ranking.fetch_api("query", {})
            self.assertEqual(fetch.call_count, 1)

    def test_adaptive_limiter_ramps_up_holds_and_backs_off(self):
        limiter = ranking.AdaptiveLimiter(min_concurrency=1, max_concurrency=4, initial_concurrency=2, ramp_up_after=3)
        for _ in range(3):
            limiter.on_success({"x-ratelimit-remaining": "4000"})
        self.assertEqual(limiter.limit, 3)
        # Low remaining quota holds current concurrency without ramping up.
        for _ in range(3):
            limiter.on_success({"x-ratelimit-remaining": "50"})
        self.assertEqual(limiter.limit, 3)
        # Rate limit halves concurrency.
        limiter.on_throttle(1.0, limited=True)
        self.assertEqual(limiter.limit, 1)

    def test_http_3xx_and_non_dict_json_fail_fast(self):
        for reply in [
            (302, response_headers({"Location": "https://example.com"}), b""),
            (200, response_headers(None), b"null"),
        ]:
            with patch.object(ranking, "_post_graphql", return_value=reply) as fetch:
                with self.assertRaises(RuntimeError):
                    ranking.fetch_api("query", {})
                self.assertEqual(fetch.call_count, 1)

    def test_graphql_timeout_retries_without_discarding_connection(self):
        timeout_reply = graphql_reply(payload={"errors": [{"message": "timeout while computing"}]})
        with (
            patch.object(ranking, "_post_graphql", side_effect=[timeout_reply, graphql_reply()]) as fetch,
            patch.object(ranking, "_discard_connection") as discard,
            patch.object(ranking.time, "sleep"),
        ):
            self.assertEqual(ranking.fetch_api("query", {}), {"ok": True})
        self.assertEqual(fetch.call_count, 2)
        discard.assert_not_called()

    def test_slot_does_not_wipe_extended_cooldown(self):
        limiter = ranking.AdaptiveLimiter(min_concurrency=1, max_concurrency=2, initial_concurrency=2)
        now = [100.0]
        entered_sleep = threading.Event()
        allow_wake = threading.Event()

        def fake_sleep(seconds: float) -> None:
            entered_sleep.set()
            allow_wake.wait(timeout=2)
            now[0] += seconds

        with (
            patch.object(ranking.time, "time", side_effect=lambda: now[0]),
            patch.object(ranking.time, "sleep", side_effect=fake_sleep),
        ):
            limiter.on_throttle(10.0, limited=False)  # cooldown_until = 110.0
            worker = threading.Thread(target=lambda: limiter.slot().__enter__())
            worker.start()
            self.assertTrue(entered_sleep.wait(timeout=2))
            # Another thread extends cooldown while worker is sleeping.
            now[0] = 109.0
            limiter.on_throttle(10.0, limited=True)  # cooldown_until = 119.0
            allow_wake.set()
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(limiter.cooldown_until, 119.0)

    def _step_pbt(
        self, rng: random.Random, state: ranking.LimiterState, now: float, cfg: ranking.LimiterConfig
    ) -> tuple[ranking.LimiterState, float]:
        op = rng.choice(["acquire", "release", "success", "throttle", "reset", "tick"])
        if op == "acquire":
            ready, _ = ranking.can_acquire(state, now)
            return (ranking.limiter_on_acquire(state) if ready else state), now
        if op == "release":
            return (ranking.limiter_on_release(state) if state.in_flight > 0 else state), now
        if op == "success":
            rem = rng.choice([None, 0, 50, 4000])
            prev_cd = state.cooldown_until
            nxt, _ = ranking.limiter_on_success(state, remaining=rem, reset_delay=10.0, now=now, config=cfg)
            if rem == 0:
                self.assertGreaterEqual(nxt.cooldown_until, max(prev_cd, now + 10.0))
                self.assertEqual(nxt.limit, cfg.min_concurrency)
            return nxt, now
        if op == "throttle":
            prev_cd = state.cooldown_until
            nxt = ranking.limiter_on_throttle(
                state, delay=5.0, limited=rng.choice([True, False]), now=now, min_concurrency=cfg.min_concurrency
            )
            self.assertGreaterEqual(nxt.cooldown_until, max(prev_cd, now + 5.0))
            return nxt, now
        if op == "reset":
            return ranking.LimiterState(limit=2), now
        now += rng.uniform(0.5, 15.0)
        if state.cooldown_until > 0 and now >= state.cooldown_until:
            state = replace(state, cooldown_until=0.0)
        return state, now

    def test_limiter_stateful_model_based_pbt(self):
        rng = random.Random(20261213)
        cfg = ranking.LimiterConfig(min_concurrency=1, max_concurrency=4, ramp_up_after=3)
        for _ in range(200):
            state = ranking.LimiterState(limit=2)
            now = 1000.0
            for _ in range(30):
                state, now = self._step_pbt(rng, state, now, cfg)
                self.assertTrue(cfg.min_concurrency <= state.limit <= cfg.max_concurrency)
                self.assertTrue(0 <= state.in_flight <= cfg.max_concurrency)

    def test_limiter_bounded_state_space_invariants(self):
        cfg = ranking.LimiterConfig(min_concurrency=1, max_concurrency=3, ramp_up_after=2)
        start = ranking.LimiterState(limit=2)
        visited = {start}
        queue = deque([start])
        while queue:
            s = queue.popleft()
            self.assertTrue(cfg.min_concurrency <= s.limit <= cfg.max_concurrency)
            self.assertTrue(0 <= s.in_flight <= cfg.max_concurrency)
            if s.in_flight == 0 and s.cooldown_until == 0.0:
                self.assertTrue(ranking.can_acquire(s, 100.0)[0])
            candidates = [
                ranking.limiter_on_acquire(s) if ranking.can_acquire(s, 100.0)[0] else s,
                ranking.limiter_on_release(s) if s.in_flight > 0 else s,
                ranking.limiter_on_success(s, remaining=4000, reset_delay=5.0, now=100.0, config=cfg)[0],
                ranking.limiter_on_success(s, remaining=0, reset_delay=5.0, now=100.0, config=cfg)[0],
                ranking.limiter_on_throttle(s, delay=5.0, limited=True, now=100.0, min_concurrency=cfg.min_concurrency),
                replace(s, cooldown_until=0.0) if s.cooldown_until > 0 else s,
            ]
            for nxt in candidates:
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)
        self.assertGreater(len(visited), 10)


if __name__ == "__main__":
    unittest.main()
