"""Tests for JARVIS v0.1.4 voice polish: stand-down resilience, 2-word grounding, and go_away playback drain."""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import types as pytypes
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "common")]

from google.genai import types  # noqa: E402

from jarvis_backend import live  # noqa: E402
from jarvis_common import voice_trace  # noqa: E402


def _content(**kw) -> types.LiveServerMessage:
    return types.LiveServerMessage(server_content=types.LiveServerContent(**kw))


def _audio_msg(nbytes: int = 4800) -> types.LiveServerMessage:
    return _content(
        model_turn=types.Content(
            parts=[types.Part(inline_data=types.Blob(data=b"\x01\x02" * (nbytes // 2), mime_type="audio/pcm;rate=24000"))]
        )
    )


class _ScriptSession:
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


class _Pool:
    def __init__(self, sessions: list[_ScriptSession]) -> None:
        self._sessions = list(sessions)
        self.configs: list = []

    def __call__(self, model, config):
        self.configs.append(config)
        sess = self._sessions.pop(0)

        class _CM:
            async def __aenter__(self_inner):
                return sess

            async def __aexit__(self_inner, *_a):
                return None

        return _CM()


class StandDownPolishTests(unittest.IsolatedAsyncioTestCase):
    def test_polite_stand_down_replies_and_phrases_match_without_false_positives(self) -> None:
        bye_positives = [
            "Can you be silent?",
            "Could you please stand by, Jarvis?",
            "End call. Thank you.",
            "Be silent for a bit, thanks.",
            "Stand by until I call you.",
            "Nothing for now. Thanks, sir.",
        ]
        for phrase in bye_positives:
            with self.subTest(bye_phrase=phrase):
                self.assertIsNotNone(live._BYE.search(phrase), f"Expected _BYE to match: {phrase!r}")

        fallback_positives = [
            (
                "Porno one thing can you be silent?",
                "Certainly, sir. I shall remain silent until you need me next. Just say the word.",
            ),
            (
                "be side",
                "Understood, sir. I shall remain silently standing by until you require my assistance. Simply say the word.",
            ),
            (
                "Okay, stop.",
                "Very well, sir. I shall remain silent until you summon me again.",
            ),
            (
                "No nothing.",
                "Understood, sir. I shall remain silent until you have need of me, naturally. Simply say the word.",
            ),
            (
                "in call",
                "Standing by, sir. Let me know if you need anything.",
            ),
            (
                "night now",
                "Going to sleep now. Have a good evening, sir.",
            ),
        ]
        for user, reply in fallback_positives:
            with self.subTest(user=user, reply=reply):
                self.assertTrue(live._should_stand_down(user, reply), f"Expected stand-down on {(user, reply)!r}")

        negatives = [
            (
                "CPU check",
                "Your CPU is at twenty five percent. Standing by.",
            ),
            (
                "What are you doing?",
                "I am currently monitoring your Downloads folder and running background checks, standing by in case any files fail or finish installing.",
            ),
            (
                "Tell me something",
                "I finished reviewing the system logs and updated your calendar with the meeting details for tomorrow morning, standing by for your next command.",
            ),
            (
                "Tell me about emergency crews and ambulances right now please",
                "Standing by.",
            ),
        ]
        for user, reply in negatives:
            with self.subTest(neg_user=user, neg_reply=reply):
                self.assertFalse(live._should_stand_down(user, reply), f"False stand-down on {(user, reply)!r}")

    async def test_live_voice_closes_with_goodbye_on_wordier_stand_down_reply(self) -> None:
        events: list[dict] = []
        sess = _ScriptSession([
            _content(input_transcription=types.Transcription(text="Porno one thing can you be silent?")),
            _content(
                output_transcription=types.Transcription(
                    text="Certainly, sir. I shall remain silent until you need me next. Just say the word."
                )
            ),
            _content(turn_complete=True),
        ])
        pool = _Pool([sess])
        client = pytypes.SimpleNamespace(
            aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=pool)),
            models=pytypes.SimpleNamespace(list=lambda: []),
        )
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            voice_trace.close_trace_handlers()
            try:
                v = live.LiveVoice(
                    api_key=lambda: "AIzaV014StandDown",
                    push_agent=lambda *_a: asyncio.sleep(0),
                    call_agent=lambda *_a, **_k: asyncio.sleep(0, result={}),
                    emit=events.append,
                    system_prompt=lambda: "Base",
                    tools=[],
                    run_tool=None,
                    save_turn=lambda *_a: "conv-v014-bye",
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


class TwoWordGroundingTests(unittest.TestCase):
    def test_blocks_non_actionable_two_word_fragments_across_side_effect_tools(self) -> None:
        non_location_tools = (
            ("sleep_pc", {}),
            ("lock_screen", {}),
            ("power", {"action": "sleep"}),
            ("run_command", {"command": "whoami"}),
            ("window_control", {"action": "close"}),
            ("kill_process", {"pid": 1234}),
            ("open_app", {"name": "notepad"}),
            ("close_tab", {"browser": "chrome"}),
            ("delete_path", {"path": "C:/temp/test.txt"}),
            ("send_email", {"to": "user@example.com"}),
            ("whatsapp_send", {"to": "friend", "text": "hi"}),
            ("calendar_add", {"title": "meeting"}),
        )
        for fragment in ("in call", "be sailed", "plus one"):
            for tool_name, args in (("my_location", {}), ("open_url", {"url": "https://example.com"}), *non_location_tools):
                with self.subTest(fragment=fragment, tool=tool_name):
                    blk = live.check_live_tool_grounding(tool_name, args, fragment)
                    self.assertIsNotNone(blk, f"Expected {fragment!r} to be blocked for {tool_name}")
                    self.assertTrue(blk["blocked"])

        for tool_name, args in non_location_tools:
            with self.subTest(fragment="new here", tool=tool_name):
                blk = live.check_live_tool_grounding(tool_name, args, "new here")
                self.assertIsNotNone(blk, f"Expected 'new here' to be blocked for {tool_name}")
                self.assertTrue(blk["blocked"])

    def test_allows_clear_two_word_action_and_location_commands(self) -> None:
        allowed = [
            ("open_url", {"url": "https://www.youtube.com"}, "open youtube"),
            ("open_app", {"name": "notepad"}, "open notepad"),
            ("close_tab", {"browser": "chrome"}, "close tab"),
            ("sleep_pc", {}, "sleep pc"),
            ("lock_screen", {}, "lock screen"),
            ("window_control", {"action": "minimize", "target": "chrome"}, "minimize chrome"),
            ("window_control", {"action": "focus"}, "switch back"),
            ("maps_search", {"query": "coffee"}, "coffee nearby"),
            ("my_location", {}, "weather here"),
            ("web_search", {"query": "cpu temp"}, "cpu temp"),
        ]
        for tool_name, args, utterance in allowed:
            with self.subTest(tool=tool_name, utterance=utterance):
                self.assertIsNone(live.check_live_tool_grounding(tool_name, args, utterance))


class GoAwayPlaybackDrainTests(unittest.IsolatedAsyncioTestCase):
    async def test_go_away_waits_for_playing_until_before_reconnecting(self) -> None:
        # 72,000 B of 24 kHz 16-bit mono PCM = 1.5s active playback window.
        events: list[dict] = []
        sess1 = _ScriptSession([
            types.LiveServerMessage(session_resumption_update=types.LiveServerSessionResumptionUpdate(new_handle="h-drain", resumable=True)),
            _audio_msg(72000),
            _content(output_transcription=types.Transcription(text="Finishing this sentence cleanly.")),
            types.LiveServerMessage(go_away=types.LiveServerGoAway(time_left="40s")),
            _content(turn_complete=True),
        ])
        sess2 = _ScriptSession([
            _content(input_transcription=types.Transcription(text="still there")),
            _content(output_transcription=types.Transcription(text="Yes, sir.")),
            _content(turn_complete=True),
        ])
        pool = _Pool([sess1, sess2])
        client = pytypes.SimpleNamespace(
            aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=pool)),
            models=pytypes.SimpleNamespace(list=lambda: []),
        )
        v = live.LiveVoice(
            api_key=lambda: "AIzaV014GoAway",
            push_agent=lambda *_a: asyncio.sleep(0),
            call_agent=lambda *_a, **_k: asyncio.sleep(0, result={}),
            emit=events.append,
            system_prompt=lambda: "Prompt",
            tools=[],
            run_tool=None,
            save_turn=lambda *_a: "conv-drain",
        )
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            voice_trace.close_trace_handlers()
            try:
                with mock.patch("google.genai.Client", return_value=client), mock.patch.object(live, "IDLE_S", 0.35):
                    await v.start("button", wait=True)
                    # While the 1.5s audio buffer is still playing, go_away must NOT trigger a premature reconnect.
                    await asyncio.sleep(0.45)
                    early_reconnects = [e for e in events if e.get("event") == "live_connecting" and e.get("origin") == "reconnect"]
                    self.assertEqual(early_reconnects, [])
                    # After playing_until elapses, stall() refreshes cleanly with the saved resumption handle.
                    await asyncio.wait_for(v._task, 10)
                traces = voice_trace.read_voice_trace(100)
                reconns = [t for t in traces if t["stage"] == "live_session_reconnect"]
                self.assertEqual(len(reconns), 1)
                self.assertEqual(reconns[0]["data"]["reason"], "refresh")
                self.assertTrue(reconns[0]["data"]["handle_present"])
                self.assertEqual(pool.configs[1].session_resumption.handle, "h-drain")
                self.assertEqual(v.turns, 2)
                self.assertTrue(any(e.get("event") == "live_connecting" and e.get("origin") == "reconnect" for e in events))
            finally:
                voice_trace.close_trace_handlers()


if __name__ == "__main__":
    unittest.main()
