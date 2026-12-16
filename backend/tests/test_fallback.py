"""The LLM fallback chain: a busy model (429/5xx) is retried with exponential backoff, then the
provider's fallback models answer; a deprecated model is skipped for 6 hours; when every model is
out the local gateway answers (and the user is told), or a clear LLMError names what failed.
All mocked: no live key is needed."""
from __future__ import annotations

import asyncio
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

from jarvis_backend import gateway  # noqa: E402
from jarvis_backend.llm import LLM, LLMError  # noqa: E402
from jarvis_backend.providers.base import ProviderError  # noqa: E402

MODELS = ["primary", "secondary", "tertiary"]
GONE_S = 6 * 3600.0


class Script:
    """Per-model scripted outcomes: each call pops the next one; the last repeats."""

    def __init__(self, script: dict[str, list]) -> None:
        self.script = {m: ([v] if isinstance(v, (str, Exception)) else list(v)) for m, v in script.items()}
        self.seen: list[str] = []

    def outcome(self, model: str):
        seq = self.script.get(model) or []
        if not seq:
            return None
        return seq.pop(0) if len(seq) > 1 else seq[0]


def make_llm(script: dict[str, list]) -> tuple[LLM, Script, list[str]]:
    """An LLM wired to a scripted fake provider. Notices are collected in the third return."""
    s = Script(script)

    class FakeLLM(LLM):
        chat_model = MODELS[0]
        provider_id = "gemini"

    llm = object.__new__(FakeLLM)
    llm._cooldown, llm._failures, llm.usage, llm._told = {}, {}, None, {}
    llm._backup, llm._backup_retry_at, llm._models_cache = None, 0.0, []
    llm._models_retry_at = 0.0
    notices: list[str] = []
    llm._notices = notices

    class FakeStreamProvider:
        def stream_chat(self, model, system, history):
            async def g():
                s.seen.append(model)
                out = s.outcome(model)
                if isinstance(out, ProviderError):
                    raise out
                for t in (out if isinstance(out, list) else [out]):
                    if t:
                        yield t
            return g()

    llm.provider = lambda: FakeStreamProvider()  # type: ignore[method-assign]

    async def candidates():
        return llm._available(list(MODELS))

    async def no_backup():
        return None

    llm._chat_candidates = candidates  # type: ignore[method-assign]
    llm.backup = no_backup  # type: ignore[method-assign]
    return llm, s, notices


def run_stream(llm: LLM, on_notice=None) -> str:
    async def go():
        out = []
        async for t in llm.stream_chat("sys", [("user", "hi")], on_notice):
            out.append(t)
        return "".join(out)
    return asyncio.run(go())


def run_first_success(llm: LLM, s: Script, candidates: list[str], backup_call=None, on_notice=None):
    async def call(m):
        s.seen.append(m)
        out = s.outcome(m)
        if isinstance(out, ProviderError):
            raise out
        return out

    async def go():
        return await llm._first_success(list(candidates), call, timeout=5.0, backup_call=backup_call,
                                        on_notice=on_notice)
    return asyncio.run(go())


def no_sleep(recorded: list[float] | None = None):
    async def fake(s):
        if recorded is not None:
            recorded.append(s)
    return fake


class RetryBeforeSwitch(unittest.TestCase):
    def test_429_then_success_primary_recovers_no_switch(self) -> None:
        llm, s, notices = make_llm({"primary": [ProviderError("rate limited", 429, retry_after=0.1), "Primary answered."]})
        with mock.patch("asyncio.sleep", no_sleep()):
            self.assertEqual(run_stream(llm, notices.append), "Primary answered.")
        self.assertEqual(s.seen, ["primary", "primary"])  # retried the same model, never switched
        self.assertEqual(notices, [])
        self.assertEqual(llm._available(list(MODELS))[0], "primary")  # not on cooldown

    def test_persistent_429_falls_to_secondary_and_notifies_once(self) -> None:
        llm, s, notices = make_llm({"primary": [ProviderError("rate limited", 429)],
                                     "secondary": "From secondary."})
        with mock.patch("asyncio.sleep", no_sleep()):
            self.assertEqual(run_stream(llm, notices.append), "From secondary.")
            self.assertEqual(run_stream(llm, notices.append), "From secondary.")  # second reply within the hour
        self.assertEqual(s.seen, ["primary", "primary", "primary", "secondary", "secondary"])
        self.assertEqual(len(notices), 1)  # throttle: told once, not on every reply
        self.assertIn("secondary", notices[0])

    def test_persistent_5xx_falls_to_secondary(self) -> None:
        llm, s, notices = make_llm({"primary": [ProviderError("overloaded", 503)],
                                     "secondary": "From secondary."})
        with mock.patch("asyncio.sleep", no_sleep()):
            self.assertEqual(run_stream(llm, notices.append), "From secondary.")
        self.assertEqual(s.seen, ["primary", "primary", "primary", "secondary"])
        self.assertEqual(len(notices), 1)

    def test_404_deprecated_marks_model_gone_for_6_hours(self) -> None:
        llm, s, _ = make_llm({"primary": [ProviderError("model gemini-x is deprecated", 404)],
                              "secondary": "From secondary."})
        with mock.patch("asyncio.sleep", no_sleep()):
            self.assertEqual(run_stream(llm), "From secondary.")
        self.assertGreater(llm._usable_at("primary") - time.monotonic(), GONE_S - 60)
        self.assertEqual(llm._available(list(MODELS)), ["secondary", "tertiary"])  # skipped, not fatal


class Backoff(unittest.TestCase):
    def llm(self) -> LLM:
        llm, _, _ = make_llm({})
        return llm

    def test_cooldown_backoff_is_exponential_and_capped(self) -> None:
        llm = self.llm()
        waits = []
        for _ in range(6):
            llm._cool("m", ProviderError("overloaded", 503))
            waits.append(llm._cooldown["m"] - time.monotonic())
        for w, expected in zip(waits, [120.0, 240.0, 480.0, 960.0, 1800.0, 1800.0]):
            self.assertAlmostEqual(w, expected, delta=1.0)
        self.assertLessEqual(llm._cooldown["m"] - time.monotonic(), 1800.0 + 1e-9)

    def test_in_call_retry_waits_double_and_are_capped(self) -> None:
        llm, s, _ = make_llm({"primary": [ProviderError("rate limited", 429)], "secondary": "ok"})
        recorded: list[float] = []
        with mock.patch("asyncio.sleep", no_sleep(recorded)):
            run_first_success(llm, s, ["primary", "secondary"])
        self.assertEqual(recorded, [1.0, 2.0])  # exponential: 1 s, 2 s

        llm, s, _ = make_llm({"primary": [ProviderError("rate limited", 429, retry_after=99.0)], "secondary": "ok"})
        recorded.clear()
        with mock.patch("asyncio.sleep", no_sleep(recorded)):
            run_first_success(llm, s, ["primary", "secondary"])
        self.assertEqual(recorded, [30.0, 30.0])  # capped at 30 s even when Retry-After says more


class EverythingOut(unittest.TestCase):
    def test_all_models_down_gateway_down_raises_clear_llm_error(self) -> None:
        busy = ProviderError("rate limited", 429)
        llm, s, _ = make_llm({m: [busy] for m in MODELS})
        with mock.patch("asyncio.sleep", no_sleep()), \
             self.assertRaises(LLMError) as ctx:
            run_first_success(llm, s, list(MODELS))
        self.assertIn("Google Gemini", str(ctx.exception))  # which provider
        self.assertIn("tertiary", str(ctx.exception))       # which model was last tried
        self.assertIn("rate limited", str(ctx.exception))   # the real reason
        self.assertEqual(llm._told, {})  # no switch was announced: the reply simply failed

    def test_gateway_up_answers_via_gateway_and_tells_the_user(self) -> None:
        llm, s, notices = make_llm({m: [ProviderError("overloaded", 503)] for m in MODELS})

        async def gw_call(_p, model):
            s.seen.append(f"gateway:{model}")
            return f"gateway says hi ({model})"

        async def backup_pair():
            return (object(), "gw-model")

        llm.backup = backup_pair  # type: ignore[method-assign]
        with mock.patch("asyncio.sleep", no_sleep()):
            out = run_first_success(llm, s, list(MODELS), backup_call=gw_call, on_notice=notices.append)
        self.assertEqual(out, "gateway says hi (gw-model)")
        self.assertTrue(any("local gateway" in n for n in notices))

    def test_gateway_unreachable_is_started_and_reported(self) -> None:
        busy = ProviderError("overloaded", 503)
        llm, s, _ = make_llm({m: [busy] for m in MODELS})
        llm.__dict__.pop("backup", None)  # use the real backup(): it checks the (mocked) gateway
        llm.settings = type("S", (), {"provider_cfg": staticmethod(lambda pid=None: {"base_url": "http://127.0.0.1:20128/v1"}),
                                       "api_key": staticmethod(lambda pid=None: "")})()

        async def gw_call(_p, model):
            return "should not happen"

        with mock.patch("asyncio.sleep", no_sleep()), \
             mock.patch.object(gateway, "reachable", new=mock.AsyncMock(return_value=False)) as reach, \
             mock.patch.object(gateway, "installed", return_value="/omniroute") as inst, \
             mock.patch.object(gateway, "start_soon") as started:
            with self.assertRaises(LLMError):
                run_first_success(llm, s, list(MODELS), backup_call=gw_call)
        reach.assert_awaited()
        inst.assert_called()
        started.assert_called_once()


class SwitchNotice(unittest.TestCase):
    def test_two_switches_within_an_hour_notify_once(self) -> None:
        llm, _, _ = make_llm({})
        said: list[str] = []
        for _ in range(2):
            llm._switched(said.append, "primary", "secondary")
        self.assertEqual(len(said), 1)
        self.assertIn("secondary", said[0])


if __name__ == "__main__":
    unittest.main()
