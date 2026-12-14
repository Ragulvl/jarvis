"""Tests for JARVIS v0.1.3 voice hygiene: configurable idle timeout and expanded _BYE / _INTERRUPT phrases."""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time as _real_time
import types as pytypes
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "common")]

from fastapi.testclient import TestClient  # noqa: E402
from google.genai import types  # noqa: E402

from jarvis_backend import live  # noqa: E402
from jarvis_backend.main import create_app  # noqa: E402
from jarvis_backend.settings import LIVE_IDLE_TIMEOUT_DEFAULT, SettingsStore  # noqa: E402
from jarvis_common import voice_trace  # noqa: E402

TOKEN = "test-v013-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _content(**kw) -> types.LiveServerMessage:
    return types.LiveServerMessage(server_content=types.LiveServerContent(**kw))


class _QuietSession:
    def __init__(self, script: list[types.LiveServerMessage]) -> None:
        self._script = list(script)

    async def send_realtime_input(self, **_kw) -> None:
        pass

    async def send_tool_response(self, **_kw) -> None:
        pass

    async def receive(self):
        for msg in self._script:
            await asyncio.sleep(0.01)
            yield msg
        await asyncio.sleep(3600)


class _QuietPool:
    def __init__(self, sess: _QuietSession) -> None:
        self._sess = sess

    def __call__(self, model, config):
        sess = self._sess

        class _CM:
            async def __aenter__(self_inner):
                return sess

            async def __aexit__(self_inner, *_a):
                return None

        return _CM()


class SpokenStandDownAndInterruptTests(unittest.TestCase):
    def test_bye_matches_stand_down_phrases_at_turn_end(self) -> None:
        positives = [
            "end call",
            "End call.",
            "End call!",
            "Jarvis, end call please",
            "hang up",
            "Please hang up now.",
            "go to sleep",
            "Okay Jarvis, go to sleep.",
            "stand by",
            "standby",
            "Please stand by, Jarvis.",
            "be silent",
            "Stay silent",
            "nothing for now",
            "No, nothing for now.",
            "There's nothing for now.",
            "that's it for now",
            "that's all",
            "goodbye",
            "good night",
            "bye jarvis",
            "stop listening",
            "thank you, that's it",
        ]
        for phrase in positives:
            with self.subTest(phrase=phrase):
                self.assertIsNotNone(live._BYE.search(phrase), f"Expected _BYE to match: {phrase!r}")

    def test_bye_rejects_mid_sentence_mentions_and_questions(self) -> None:
        negatives = [
            "Don't let the PC go to sleep while downloading",
            "Before we end call notifications in Teams, check Chrome",
            "When will Windows go to sleep?",
            "Can you tell me how to hang up a call?",
            "Put my laptop on standby mode later",
            "Wait until my phone leaves standby",
            "Why did you stay silent earlier?",
            "Check if there's nothing for now in Downloads",
            "Stand by the desk and open Notepad",
        ]
        for sentence in negatives:
            with self.subTest(sentence=sentence):
                self.assertIsNone(live._BYE.search(sentence), f"Unexpected _BYE match on: {sentence!r}")

    def test_interrupt_matches_be_silent_and_silence(self) -> None:
        positives = [
            "be silent",
            "jarvis be silent",
            "Jarvis, be silent please",
            "silence",
            "jarvis silence",
            "Okay, wait. Be silent now.",
            "stop",
            "be quiet",
        ]
        for phrase in positives:
            with self.subTest(phrase=phrase):
                self.assertTrue(live._matches_interrupt(phrase), f"Expected interrupt match: {phrase!r}")

        negatives = [
            "Tell me about silence in space",
            "Search for sound of silence",
            "How do I be silent in meetings?",
        ]
        for phrase in negatives:
            with self.subTest(phrase=phrase):
                self.assertFalse(live._matches_interrupt(phrase), f"Unexpected interrupt match: {phrase!r}")

    def test_reply_stand_down_fallback_handles_misheard_asr_without_long_false_positives(self) -> None:
        self.assertTrue(live._should_stand_down("Be sailed.", "I shall be, sir. Standing by."))
        self.assertTrue(live._should_stand_down("in call", "Ending the call now, sir."))
        self.assertTrue(live._should_stand_down("be side", "Understood, sir. Silent until you need me."))
        self.assertFalse(
            live._should_stand_down(
                "What are you doing?",
                "I am currently monitoring your Downloads folder and running background checks, standing by in case any files fail or finish installing.",
            )
        )
        self.assertFalse(
            live._should_stand_down(
                "Tell me about emergency crews and ambulances right now please",
                "Standing by.",
            )
        )
        self.assertFalse(live._should_stand_down("", "Standing by."))

    def test_format_live_instruction_includes_active_voice_call_rule(self) -> None:
        prompt = live.format_live_instruction("Base", "en")
        self.assertIn("active live voice session (call)", prompt)
        self.assertIn("never say you are not connected to a call", prompt)


class LiveIdleTimeoutSettingsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls._env = mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": cls._tmp.name})
        cls._env.start()
        os.environ.pop("JARVIS_PARENT_PID", None)
        cls.app = create_app(port=0, token=TOKEN)
        cls.client = TestClient(cls.app).__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.client.__exit__(None, None, None)
        finally:
            voice_trace.close_trace_handlers()
            cls._env.stop()
            cls._tmp.cleanup()

    def test_idle_timeout_defaults_clamps_and_persists(self) -> None:
        r_init = self.client.get("/api/settings", headers=AUTH)
        self.assertEqual(r_init.status_code, 200, r_init.text)
        self.assertEqual(r_init.json()["live_idle_timeout_s"], 120)

        r_patch = self.client.patch("/api/settings", headers=AUTH, json={"live_idle_timeout_s": 300})
        self.assertEqual(r_patch.status_code, 200, r_patch.text)
        self.assertEqual(r_patch.json()["live_idle_timeout_s"], 300)

        # Clamps below 30 -> 30 and above 1800 -> 1800
        r_low = self.client.patch("/api/settings", headers=AUTH, json={"live_idle_timeout_s": 10})
        self.assertEqual(r_low.status_code, 200, r_low.text)
        self.assertEqual(r_low.json()["live_idle_timeout_s"], 30)

        r_high = self.client.put("/api/settings", headers=AUTH, json={"live_idle_timeout_s": 5000})
        self.assertEqual(r_high.status_code, 200, r_high.text)
        self.assertEqual(r_high.json()["live_idle_timeout_s"], 1800)

        # Re-loading SettingsStore from disk reads persisted clamped value
        reloaded = SettingsStore(Path(self._tmp.name) / "settings.dat")
        self.assertEqual(reloaded.get("live_idle_timeout_s"), 1800)
        self.assertEqual(reloaded.public()["live_idle_timeout_s"], 1800)

        # Restore default
        r_reset = self.client.put("/api/settings", headers=AUTH, json={"live_idle_timeout_s": LIVE_IDLE_TIMEOUT_DEFAULT})
        self.assertEqual(r_reset.status_code, 200, r_reset.text)
        self.assertEqual(r_reset.json()["live_idle_timeout_s"], 120)


class LiveIdleTimeoutBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_voice_respects_configured_idle_timeout_and_closes_quiet(self) -> None:
        self.assertEqual(live.IDLE_S, 120.0)
        delta = {"sec": 0.0}
        real_mono = _real_time.monotonic
        timeout_cfg = {"val": 45}
        events: list[dict] = []
        sess = _QuietSession([_content(turn_complete=True)])
        pool = _QuietPool(sess)
        client = pytypes.SimpleNamespace(
            aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=pool)),
            models=pytypes.SimpleNamespace(list=lambda: []),
        )
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            voice_trace.close_trace_handlers()
            try:
                v = live.LiveVoice(
                    api_key=lambda: "AIzaIdleTest",
                    push_agent=lambda *_a: asyncio.sleep(0),
                    call_agent=lambda *_a, **_k: asyncio.sleep(0, result={}),
                    emit=events.append,
                    system_prompt=lambda: "Base",
                    tools=[],
                    run_tool=None,
                    save_turn=lambda *_a: "conv-idle",
                    idle_timeout_s=lambda: timeout_cfg["val"],
                )
                with (
                    mock.patch("google.genai.Client", return_value=client),
                    mock.patch.object(live.time, "monotonic", side_effect=lambda: real_mono() + delta["sec"]),
                ):
                    await v.start("button", wait=True)
                    await asyncio.sleep(0.08)
                    delta["sec"] = 40.0  # < 45s -> still alive
                    await asyncio.sleep(0.5)
                    self.assertTrue(v.active)
                    delta["sec"] = 47.0  # > 45s -> closes cleanly as quiet
                    await asyncio.wait_for(v._task, 5)
                traces = voice_trace.read_voice_trace(50)
                ends = [t for t in traces if t["stage"] == "live_session_end"]
                self.assertTrue(ends)
                self.assertEqual(ends[-1]["data"]["reason"], "quiet")
                self.assertIn("live_end", [e["event"] for e in events])
            finally:
                voice_trace.close_trace_handlers()

    async def test_live_voice_closes_cleanly_on_misheard_bye_when_reply_signs_off(self) -> None:
        events: list[dict] = []
        sess = _QuietSession([
            _content(input_transcription=types.Transcription(text="Be sailed.")),
            _content(output_transcription=types.Transcription(text="I shall be, sir. Standing by.")),
            _content(turn_complete=True),
        ])
        pool = _QuietPool(sess)
        client = pytypes.SimpleNamespace(
            aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=pool)),
            models=pytypes.SimpleNamespace(list=lambda: []),
        )
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            voice_trace.close_trace_handlers()
            try:
                v = live.LiveVoice(
                    api_key=lambda: "AIzaStandDownTest",
                    push_agent=lambda *_a: asyncio.sleep(0),
                    call_agent=lambda *_a, **_k: asyncio.sleep(0, result={}),
                    emit=events.append,
                    system_prompt=lambda: "Base",
                    tools=[],
                    run_tool=None,
                    save_turn=lambda *_a: "conv-standdown",
                )
                with mock.patch("google.genai.Client", return_value=client):
                    await v.start("button", wait=True)
                    await asyncio.wait_for(v._task, 5)
                traces = voice_trace.read_voice_trace(50)
                ends = [t for t in traces if t["stage"] == "live_session_end"]
                self.assertTrue(ends)
                self.assertEqual(ends[-1]["data"]["reason"], "goodbye")
                self.assertIn("live_end", [e["event"] for e in events])
            finally:
                voice_trace.close_trace_handlers()


if __name__ == "__main__":
    unittest.main()
