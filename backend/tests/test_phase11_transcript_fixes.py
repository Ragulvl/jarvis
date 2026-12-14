"""Phase 11 regression tests: Live tool grounding, anti-double-greeting, close_tab wiring, and pre-roll preservation."""
from __future__ import annotations

import asyncio
import base64
import sys
import tempfile
import types as pytypes
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import httpx

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

from google.genai import types  # noqa: E402
from jarvis_common import voice_trace  # noqa: E402

from jarvis_backend import api as api_mod  # noqa: E402
from jarvis_backend import briefing, live, permissions, tools  # noqa: E402
from test_phase5_live_voice import _ActionSession, _ConnectPool, _audio_msg, _content, _make_backend_app  # noqa: E402


class LiveToolGroundingTests(unittest.IsolatedAsyncioTestCase):
    def test_blocks_hallucinated_tools_on_garbled_or_unrelated_transcripts(self) -> None:
        r1 = live.check_live_tool_grounding("open_url", {"url": "https://www.hottopic.com"}, "13")
        self.assertIsNotNone(r1)
        self.assertTrue(r1["blocked"])
        self.assertEqual(r1["reason"], "numeric_or_unintelligible_fragment")

        r2 = live.check_live_tool_grounding("open_settings", {"page": "task manager"}, "Lou")
        self.assertIsNotNone(r2)
        self.assertTrue(r2["blocked"])
        self.assertEqual(r2["reason"], "ambiguous_short_fragment")

        r3 = live.check_live_tool_grounding("close_app", {"name": "chrome"}, "plus this")
        self.assertIsNotNone(r3)
        self.assertTrue(r3["blocked"])
        self.assertEqual(r3["reason"], "ungrounded_target")

        self.assertIsNone(live.check_live_tool_grounding("open_settings", {"page": "task manager"}, "open task manager"))
        self.assertIsNone(live.check_live_tool_grounding("open_app", {"name": "taskmgr"}, "open task manager"))
        self.assertIsNone(live.check_live_tool_grounding("open_url", {"url": "https://www.youtube.com"}, "open youtube"))
        self.assertIsNone(live.check_live_tool_grounding("close_tab", {"browser": "chrome"}, "close this tab"))

    async def test_live_tool_gate_blocks_13_and_lou_and_traces_and_allows_clear_commands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            voice_trace.close_trace_handlers()
            app, svc = _make_backend_app(td)
            try:
                called: list[tuple[str, dict]] = []

                async def fake_call(action: str, args: dict | None = None, timeout: float = 20.0):
                    called.append((action, dict(args or {})))
                    return {"ok": True}

                svc.bridge.call = fake_call  # type: ignore[assignment]

                # Simulate garbled "13" attempting to open Hot Topic
                svc.live.fsm.note_user_transcript("13")
                svc.live.heard = "13"
                res_13 = await svc.live.run_tool("open_url", {"url": "https://www.hottopic.com"})
                self.assertTrue(res_13.get("blocked"))
                self.assertEqual(called, [])

                # Simulate garbled "Lou" attempting to open Task Manager
                svc.live.fsm.note_user_transcript("Lou")
                svc.live.heard = "Lou"
                res_lou = await svc.live.run_tool("open_settings", {"page": "task manager"})
                self.assertTrue(res_lou.get("blocked"))
                self.assertEqual(called, [])

                # Valid utterance executes cleanly
                svc.live.fsm.note_user_transcript("open task manager")
                svc.live.heard = "open task manager"
                res_ok = await svc.live.run_tool("open_settings", {"page": "task manager"})
                self.assertTrue(res_ok.get("ok"))
                self.assertEqual(called, [("open_settings", {"page": "task manager"})])

                # Check trace recorded tool_blocked_unclear_transcript
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                    tr = await client.get("/api/voice/trace?n=50")
                    stages = [e["stage"] for e in tr.json()["events"]]
                    self.assertIn("tool_blocked_unclear_transcript", stages)
            finally:
                svc.db.close()

    def test_close_tab_permission_tier_matches_close_windows(self) -> None:
        self.assertEqual(permissions.capability(tools.BY_NAME["close_tab"], {}), "close_windows")
        self.assertEqual(permissions.RISK_TIER["close_windows"], "MEDIUM")


class SingleGreetingAndBargePreRollTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_briefing_posts_deliver_only_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app, svc = _make_backend_app(td)
            try:
                svc.settings.update_profile({"startup_briefing": True, "voice_enabled": True})

                async def fake_call(action: str, _args=None, timeout: float = 20.0):
                    if action == "system_status":
                        await asyncio.sleep(0.03)
                        return {"cpu_percent": 10.0, "cpu_cores": 8, "process_count": 100, "memory": {"used_percent": 40.0}}
                    if action == "voice_status":
                        return {"piper": False, "missing": ["piper"]}
                    return {}

                svc.bridge.call = fake_call  # type: ignore[assignment]
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                    r1, r2 = await asyncio.gather(
                        client.post("/api/briefing"),
                        client.post("/api/briefing"),
                    )
                d1, d2 = r1.json(), r2.json()
                started_flags = sorted([bool(d1.get("started")), bool(d2.get("started"))])
                self.assertEqual(started_flags, [False, True])
                already = [d for d in (d1, d2) if not d.get("started")][0]
                self.assertTrue(already.get("already_delivered"))
                self.assertTrue(svc.briefing_delivered)
                self.assertTrue(svc.live.fsm.greeted_session)
                self.assertIn("already delivered in this launch", svc.live.build_system_instruction())
            finally:
                svc.db.close()

    async def test_barge_preserves_preroll_frames_and_reconnect_does_not_repeat_greeting(self) -> None:
        s1 = _ActionSession([
            _content(output_transcription=types.Transcription(text="Good evening, sir.")),
            _audio_msg(4800),
            RuntimeError("transient drop"),
        ])
        s2 = _ActionSession([
            _content(turn_complete=True),
        ])
        connect = _ConnectPool([s1, s2])
        client = pytypes.SimpleNamespace(
            aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=connect)),
            models=pytypes.SimpleNamespace(list=lambda: []),
        )
        saved: list[tuple] = []
        v = live.LiveVoice(
            api_key=lambda: "AIza-test-key",
            push_agent=lambda *_a: asyncio.sleep(0),
            call_agent=lambda *_a, **_k: asyncio.sleep(0, result={}),
            emit=lambda _e: None,
            system_prompt=lambda: "System",
            tools=[],
            run_tool=lambda *_a: asyncio.sleep(0, result={}),
            save_turn=lambda cid, u, r, lbl=None: saved.append((cid, u, r, lbl)) or "c1",
        )
        # Seed pre-roll PCM into mic queue before barge: barge() must NOT discard onset frames.
        v.fsm.reset("s-test")
        v._task = asyncio.create_task(asyncio.sleep(0.01))
        preroll = base64.b64encode(b"\x10\x00" * 320).decode()
        await v._task
        v._task = asyncio.current_task()  # mark active for unit barge check
        v.feed(preroll)
        await v.barge(source="agent_barge_in")
        self.assertEqual(v._mic.qsize(), 1)
        v._task = None

        with mock.patch.object(live.LiveVoice, "_build_client", return_value=client):
            await v.start("briefing", opening="Greet user once.", label="Start-up briefing", wait=True)
            await asyncio.sleep(0.32)
            await v.stop()
            await asyncio.wait_for(v._task, timeout=2.0)

        self.assertTrue(v.fsm.greeted_session)
        self.assertTrue(any("Good evening, sir" in row[2] for row in saved))
        # Reconnect must NEVER send a spontaneous prompt asking Gemini to speak/greet again
        self.assertEqual(s2.texts, [])
        self.assertIn("already delivered in this launch", v.build_system_instruction())

    async def test_barge_drops_late_captions_and_clears_barged_on_reconnect(self) -> None:
        async def delayed_reconnect_steps(v_ref: list[live.LiveVoice]):
            await asyncio.sleep(0.01)
            await v_ref[0].barge(source="agent_barge_in")

        v_box: list[live.LiveVoice] = []
        s1 = _ActionSession([
            _content(output_transcription=types.Transcription(text="Good morning, sir.")),
            _audio_msg(4800),
            lambda: delayed_reconnect_steps(v_box),
            _content(output_transcription=types.Transcription(text="late muted caption")),
            _audio_msg(4800),
            RuntimeError("transient drop"),
        ])
        s2 = _ActionSession([
            _content(output_transcription=types.Transcription(text="Next turn audio works.")),
            _audio_msg(4800),
            _content(turn_complete=True),
        ])
        connect = _ConnectPool([s1, s2])
        client = pytypes.SimpleNamespace(
            aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=connect)),
            models=pytypes.SimpleNamespace(list=lambda: []),
        )
        events: list[dict] = []
        pushed: list[dict] = []

        async def push(msg):
            pushed.append(msg)

        v = live.LiveVoice(
            api_key=lambda: "AIza-test-key",
            push_agent=push,
            call_agent=lambda *_a, **_k: asyncio.sleep(0, result={}),
            emit=lambda e: events.append(e),
            system_prompt=lambda: "System",
            tools=[],
            run_tool=lambda *_a: asyncio.sleep(0, result={}),
            save_turn=lambda *_a: "c1",
        )
        v_box.append(v)
        with mock.patch.object(live.LiveVoice, "_build_client", return_value=client):
            await v.start("mic", wait=True)
            deadline = asyncio.get_running_loop().time() + 2.0
            while not any(m.get("type") == "speaker" and m.get("gen") == 2 for m in pushed):
                if asyncio.get_running_loop().time() >= deadline:
                    break
                await asyncio.sleep(0.02)
            await v.stop()
            await asyncio.wait_for(v._task, timeout=2.0)

        captions = [e.get("text", "") for e in events if e.get("event") == "jarvis_text"]
        self.assertFalse(any("late muted caption" in c for c in captions))
        flushes = [m for m in pushed if m.get("type") == "speaker_flush"]
        self.assertTrue(flushes)
        # Reconnect turn audio (epoch 2) MUST be pushed to speaker, never silenced by sticky barged=True
        speaker_gens = {m.get("gen") for m in pushed if m.get("type") == "speaker"}
        self.assertIn(2, speaker_gens)

    def test_briefing_never_labels_webview2_or_headless_edge_as_microsoft_edge(self) -> None:
        status = {
            "cpu_percent": 18.0,
            "cpu_cores": 8,
            "process_count": 210,
            "memory": {"used_percent": 55.0, "used_gb": 8.8, "total_gb": 16.0},
            "open_apps": [{"name": "chrome", "memory_mb": 400}],
            "top_cpu": [{"name": "msedgewebview2.exe", "cpu_percent": 14.2}, {"name": "msedge", "cpu_percent": 5.1}],
            "top_memory": [{"name": "msedgewebview2", "memory_mb": 520}],
            "flags": [],
        }
        report = briefing.facts(status, [], [], None, None, datetime(2026, 12, 13, 9, 0))
        self.assertNotIn("Microsoft Edge", report)
        # Background WebView2 / headless msedge helpers must never be surfaced as Edge or JARVIS UI memory bloat
        self.assertNotIn("JARVIS UI", report)
        self.assertNotIn("msedge", report.lower())
        self.assertIn("chrome", report)


if __name__ == "__main__":
    unittest.main()
