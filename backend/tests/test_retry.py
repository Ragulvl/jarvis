"""Tests for one-retry recoverable-error handling inside the execute closure (api.py).

The execute closure wraps every tool call. When _execute returns ok:false with a
transient error code (timeout, element-not-found, unavailable …) it waits 2 s and
retries once. If the second attempt also fails the error is returned as-is. Permission
denials and TaskStopped are never retried. The retry does not increment the loop-guard
done_calls counter — only the final outcome goes in.
"""
from __future__ import annotations

import asyncio
import sys
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "common")]

_tmp = tempfile.TemporaryDirectory()
os.environ.setdefault("JARVIS_DATA_DIR", _tmp.name)
os.environ.pop("JARVIS_PARENT_PID", None)


# ---------------------------------------------------------------------------
# Unit tests for _is_retryable (pure function, no server needed)
# ---------------------------------------------------------------------------

from jarvis_backend.api import _is_retryable  # noqa: E402


class IsRetryableTests(unittest.TestCase):
    def test_timeout_errors_are_retryable(self):
        self.assertTrue(_is_retryable("connection timeout"))
        self.assertTrue(_is_retryable("timed out after 30s"))
        self.assertTrue(_is_retryable("TIMEOUT"))

    def test_element_not_found_is_retryable(self):
        self.assertTrue(_is_retryable("element not found"))
        self.assertTrue(_is_retryable("Element Not Found: button"))
        self.assertTrue(_is_retryable("not found"))

    def test_unavailable_is_retryable(self):
        self.assertTrue(_is_retryable("service unavailable"))
        self.assertTrue(_is_retryable("temporarily unavailable"))
        self.assertTrue(_is_retryable("unavailable right now"))

    def test_network_errors_are_retryable(self):
        self.assertTrue(_is_retryable("network error"))
        self.assertTrue(_is_retryable("connection refused"))
        self.assertTrue(_is_retryable("connection reset"))
        self.assertTrue(_is_retryable("ECONNREFUSED"))
        self.assertTrue(_is_retryable("ECONNRESET"))

    def test_permission_denial_is_not_retryable(self):
        self.assertFalse(_is_retryable("declined by user"))
        self.assertFalse(_is_retryable("blocked in Settings"))
        self.assertFalse(_is_retryable("not allowed"))
        self.assertFalse(_is_retryable("permission denied"))

    def test_do_not_retry_instruction_is_not_retryable(self):
        self.assertFalse(_is_retryable(
            "The user declined (or did not answer within 2 minutes), "
            "so nothing was done and nothing is scheduled. Do not retry unless asked."
        ))

    def test_empty_error_is_not_retryable(self):
        self.assertFalse(_is_retryable(""))

    def test_generic_tool_error_is_not_retryable(self):
        self.assertFalse(_is_retryable("There is no tool named 'bogus'."))
        self.assertFalse(_is_retryable("Missing required argument"))


# ---------------------------------------------------------------------------
# Integration-level tests for the execute closure
# ---------------------------------------------------------------------------

# Stash the real asyncio.sleep before tests run so mock patches don't recurse.
_real_sleep = asyncio.sleep

import jarvis_backend.api as _api_mod  # noqa: E402
from jarvis_backend.api import call_key, repeat_of  # noqa: E402
from jarvis_backend.providers.base import ToolCall  # noqa: E402


async def _noop_sleep(_s: float) -> None:
    """Replacement for asyncio.sleep that returns immediately without blocking."""
    pass


def _make_execute(mock_inner):
    """Return (execute_coro, done_calls, actions).

    Builds a minimal execute() closure that mirrors api.py's logic exactly —
    with _execute replaced by mock_inner — and no FastAPI/server dependencies.
    """
    done_calls: dict = {}
    actions: list = []
    queue: asyncio.Queue = asyncio.Queue()

    async def execute(call: ToolCall) -> dict:
        step = len(actions)
        if (cached := repeat_of(call, done_calls, step)) is not None:
            return cached
        out = await mock_inner(call, queue, actions)
        if not out.get("ok") and _api_mod._is_retryable(out.get("error", "")):
            await asyncio.sleep(2)  # patched by tests to avoid real delay
            out = await mock_inner(call, queue, actions)
        key = call_key(call)
        _at, runs = done_calls.get(key, (0, 0, 0, {}))[:2]
        done_calls[key] = (len(actions), runs + 1, 0, out)
        return out

    return execute, done_calls, actions


class ExecuteRetryTests(unittest.TestCase):
    # ------------------------------------------------------------------
    # Test: fail once then succeed → single retry, 2s wait, success returned
    # ------------------------------------------------------------------
    def test_fail_once_then_succeed_retries_once_with_2s_sleep(self):
        transient = {"ok": False, "error": "connection timeout"}
        success = {"ok": True, "result": {"done": True}}
        results = iter([transient, success])

        async def inner(call, queue, actions):
            return next(results)

        execute, done_calls, _ = _make_execute(inner)
        call = ToolCall("1", "open_app", {"name": "outlook"})

        sleep_calls: list[float] = []

        async def recording_sleep(s: float) -> None:
            sleep_calls.append(s)

        async def run():
            with mock.patch("asyncio.sleep", new=recording_sleep):
                return await execute(call)

        result = asyncio.run(run())

        self.assertEqual(result, success)
        self.assertEqual(sleep_calls, [2], "Must sleep exactly 2 s before the retry")

        # done_calls must record runs=1 (the whole attempt-pair counts as one real run)
        key = call_key(call)
        _at, runs, _serves, out = done_calls[key]
        self.assertEqual(runs, 1)
        self.assertEqual(out, success)

    # ------------------------------------------------------------------
    # Test: fail twice with retryable code → both _execute calls made, error returned
    # ------------------------------------------------------------------
    def test_fail_twice_retryable_returns_error_after_two_attempts(self):
        err = {"ok": False, "error": "element not found: Send button"}
        call_count = {"n": 0}

        async def inner(call, queue, actions):
            call_count["n"] += 1
            return err

        execute, done_calls, _ = _make_execute(inner)
        call = ToolCall("2", "screen_click", {"target": "Send"})

        async def run():
            with mock.patch("asyncio.sleep", new=_noop_sleep):
                return await execute(call)

        result = asyncio.run(run())

        self.assertFalse(result.get("ok"))
        self.assertIn("not found", result.get("error", ""))
        self.assertEqual(call_count["n"], 2, "_execute must be called twice (first attempt + one retry)")

    # ------------------------------------------------------------------
    # Test: non-retryable error → no retry, returned immediately (no sleep)
    # ------------------------------------------------------------------
    def test_non_retryable_error_no_sleep_no_retry(self):
        perm_error = {"ok": False, "error": "blocked in Settings: this capability is off"}
        call_count = {"n": 0}

        async def inner(call, queue, actions):
            call_count["n"] += 1
            return perm_error

        execute, _, _ = _make_execute(inner)
        call = ToolCall("3", "open_url", {"url": "https://example.com"})

        sleep_calls: list[float] = []

        async def recording_sleep(s: float) -> None:
            sleep_calls.append(s)

        async def run():
            with mock.patch("asyncio.sleep", new=recording_sleep):
                return await execute(call)

        result = asyncio.run(run())

        self.assertFalse(result.get("ok"))
        self.assertEqual(call_count["n"], 1, "_execute must only be called once for non-retryable errors")
        self.assertEqual(sleep_calls, [], "No sleep for non-retryable errors")

    # ------------------------------------------------------------------
    # Test: permission denial → no retry
    # ------------------------------------------------------------------
    def test_permission_denial_not_retried(self):
        denial = {
            "ok": False,
            "error": (
                "The user declined (or did not answer within 2 minutes), "
                "so nothing was done and nothing is scheduled. Do not retry unless asked."
            ),
        }
        call_count = {"n": 0}

        async def inner(call, queue, actions):
            call_count["n"] += 1
            return denial

        execute, _, _ = _make_execute(inner)
        call = ToolCall("4", "delete_file", {"path": "C:\\important.txt"})

        async def run():
            with mock.patch("asyncio.sleep", new=_noop_sleep):
                return await execute(call)

        result = asyncio.run(run())

        self.assertFalse(result.get("ok"))
        self.assertEqual(call_count["n"], 1, "Permission denial must not be retried")

    # ------------------------------------------------------------------
    # Test: retry does not increment done_calls runs counter for the loop guard
    # ------------------------------------------------------------------
    def test_retry_does_not_inflate_done_calls_runs(self):
        """The retry is transparent to repeat_of: only the final outcome (runs=1) goes into done_calls."""
        transient = {"ok": False, "error": "timeout"}
        success = {"ok": True, "result": {"done": True}}
        results = iter([transient, success])

        async def inner(call, queue, actions):
            return next(results)

        execute, done_calls, _ = _make_execute(inner)
        call = ToolCall("5", "open_app", {"name": "calc"})

        async def run():
            with mock.patch("asyncio.sleep", new=_noop_sleep):
                return await execute(call)

        asyncio.run(run())

        key = call_key(call)
        self.assertIn(key, done_calls)
        _at, runs, _serves, out = done_calls[key]
        self.assertEqual(runs, 1, "Retry must not increment runs in done_calls; only one real call is recorded")
        self.assertTrue(out.get("ok"), "The success outcome is what should be stored")


if __name__ == "__main__":
    unittest.main(verbosity=2)
