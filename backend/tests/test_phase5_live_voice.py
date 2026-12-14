"""Phase 5 tests: 20+ turn Gemini Live stability, resumption, decoupling from offline/briefing, interruptions, and permissions."""
from __future__ import annotations

import asyncio
import base64
import json
import sys
import tempfile
import time
import types as pytypes
import unittest
from pathlib import Path
from unittest import mock

import httpx
from fastapi import FastAPI

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

from google.genai import types  # noqa: E402

from jarvis_backend import api as api_mod  # noqa: E402
from jarvis_backend import live  # noqa: E402
from jarvis_backend.agents import Agents  # noqa: E402
from jarvis_backend.apps import Apps  # noqa: E402
from jarvis_backend.automations import Automations  # noqa: E402
from jarvis_backend.backup import Backup  # noqa: E402
from jarvis_backend.bridge import AgentBridge, AgentError  # noqa: E402
from jarvis_backend.calendars import Calendar  # noqa: E402
from jarvis_backend.connectors import Connectors  # noqa: E402
from jarvis_backend.db import DB  # noqa: E402
from jarvis_backend.heartbeat import Heartbeat  # noqa: E402
from jarvis_backend.llm import LLM  # noqa: E402
from jarvis_backend.memory import MemoryStore  # noqa: E402
from jarvis_backend.monitor import Monitor  # noqa: E402
from jarvis_backend.plugins import Plugins  # noqa: E402
from jarvis_backend.reminders import Reminders  # noqa: E402
from jarvis_backend.settings import SettingsStore  # noqa: E402
from jarvis_backend.skills import Skills  # noqa: E402
from jarvis_backend.tasks import Tasks  # noqa: E402
from jarvis_backend.workflows import Workflows  # noqa: E402


def _make_backend_app(td: str, bridge: AgentBridge | None = None):
    db = DB(Path(td) / "jarvis.db")
    try:
        settings = SettingsStore(Path(td) / "settings.dat")
        llm = LLM(settings)
        if bridge is None:
            bridge = AgentBridge()
        mem = MemoryStore(db, llm)
        rem = Reminders(db, bridge)
        busy = lambda: False  # noqa: E731
        svc = api_mod.Services(
            settings=settings,
            llm=llm,
            db=db,
            memory=mem,
            bridge=bridge,
            reminders=rem,
            monitor=Monitor(bridge, settings),
            tasks=Tasks(db),
            skills=Skills(db),
            connectors=Connectors(settings),
            automations=Automations(db),
            calendar=Calendar(db, settings, bridge),
            heartbeat=Heartbeat(settings, db, away=lambda: False, busy=busy),
        )
        svc.plugins = Plugins(db, svc.skills, settings)
        svc.apps = Apps(settings)
        svc.agents = Agents(db, busy=busy)
        svc.workflows = Workflows(db, llm)
        svc.backup = Backup(
            settings=settings, db=db, memory=svc.memory, skills=svc.skills,
            automations=svc.automations, calendar=svc.calendar, plugins=svc.plugins,
        )
        app = FastAPI()
        app.include_router(api_mod.build_router(svc, lambda: None))
        return app, svc
    except Exception:
        db.close()
        raise


def _content(**kw) -> types.LiveServerMessage:
    return types.LiveServerMessage(server_content=types.LiveServerContent(**kw))


def _audio_msg(nbytes: int = 4800) -> types.LiveServerMessage:
    return _content(
        model_turn=types.Content(
            parts=[types.Part(inline_data=types.Blob(data=b"\x01\x02" * (nbytes // 2), mime_type="audio/pcm;rate=24000"))]
        )
    )


class _ActionSession:
    def __init__(self, steps: list) -> None:
        self.steps = steps
        self.sent_audio: list[bytes] = []
        self.texts: list[str] = []
        self.tool_responses: list = []

    async def send_realtime_input(self, audio=None, text=None) -> None:
        if audio is not None:
            self.sent_audio.append(audio.data)
        if text:
            self.texts.append(text)

    async def send_tool_response(self, function_responses=None, **_) -> None:
        self.tool_responses.append(function_responses)

    async def receive(self):
        for step in self.steps:
            if callable(step):
                await step()
                continue
            await asyncio.sleep(0.002)
            if isinstance(step, Exception):
                raise step
            yield step
        await asyncio.sleep(3600)


class _ConnectPool:
    def __init__(self, sessions: list[_ActionSession]) -> None:
        self.sessions = list(sessions)
        self.configs: list = []

    def __call__(self, model, config):
        self.configs.append(config)
        session = self.sessions.pop(0)

        class CM:
            async def __aenter__(self_inner):
                return session

            async def __aexit__(self_inner, *a):
                return None

        return CM()


class MultiTurnAndRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_22_consecutive_turns_with_tools_and_gap_survive_without_slowline(self) -> None:
        turns = 22
        tool_turns = {4, 9, 15, 20}
        steps: list = []
        for i in range(1, turns + 1):
            steps.append(_content(input_transcription=types.Transcription(text=f"turn {i} request")))
            if i in tool_turns:
                steps.append(types.LiveServerMessage(
                    tool_call=types.LiveServerToolCall(
                        function_calls=[types.FunctionCall(id=f"c{i}", name="get_time", args={})]
                    )
                ))
            steps.append(_content(output_transcription=types.Transcription(text=f"reply {i}.")))
            steps.append(_audio_msg(4800))
            if i == 12:
                # Gap > 1.5s between bursts in one reply resets SlowLine window rather than accumulating stall time.
                steps.append(lambda: asyncio.sleep(1.55))
                steps.append(_audio_msg(2400))
            steps.append(_content(turn_complete=True))

        session = _ActionSession(steps)
        connect = _ConnectPool([session])
        client = pytypes.SimpleNamespace(
            aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=connect)),
            models=pytypes.SimpleNamespace(list=lambda: []),
        )
        events, saved, slow_calls, tool_calls = [], [], [], []
        mic_payload = base64.b64encode(b"\x00" * 640).decode()

        async def push(_):
            return None

        async def call(*a, **k):
            return {"mic": True}

        async def run_tool(name: str, args: dict):
            tool_calls.append(name)
            return {"ok": True, "result": {"time": "10:00"}}

        v = live.LiveVoice(
            api_key=lambda: "k",
            push_agent=push,
            call_agent=call,
            emit=events.append,
            system_prompt=lambda: "Base prompt.",
            tools=[{"name": "get_time", "description": "Get time", "parameters": {"type": "object", "properties": {}}}],
            run_tool=run_tool,
            save_turn=lambda c, u, r, label=None: (saved.append((u, r)) or "conv-22"),
            on_slow=lambda *a: slow_calls.append(a),
        )
        with mock.patch("google.genai.Client", return_value=client), \
                mock.patch.object(live, "IDLE_S", 0.5), \
                mock.patch.object(live, "SLOW_CHECK_S", 0.2):
            await v.start("button")
            for _ in range(5):
                v.feed(mic_payload)
                await asyncio.sleep(0.01)
            await asyncio.wait_for(v._task, 15)

        self.assertEqual(v.turns, turns)
        self.assertEqual(len(saved), turns)
        self.assertEqual(tool_calls, ["get_time"] * len(tool_turns))
        self.assertEqual(len(session.tool_responses), len(tool_turns))
        self.assertEqual(slow_calls, [])
        self.assertGreater(len(session.sent_audio), 0)
        names = [e["event"] for e in events]
        self.assertNotIn("error", names)
        self.assertIn("live_idle", names)
        self.assertEqual(names[-1], "live_end")

    async def test_slow_tool_call_does_not_trigger_stall_or_idle_timeout(self) -> None:
        session = _ActionSession([
            _content(input_transcription=types.Transcription(text="check hardware")),
            _content(output_transcription=types.Transcription(text="Checking ")),
            types.LiveServerMessage(
                tool_call=types.LiveServerToolCall(
                    function_calls=[types.FunctionCall(id="c1", name="slow_tool", args={})]
                )
            ),
            _content(output_transcription=types.Transcription(text="done.")),
            _content(turn_complete=True),
        ])
        connect = _ConnectPool([session])
        client = pytypes.SimpleNamespace(
            aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=connect)),
            models=pytypes.SimpleNamespace(list=lambda: []),
        )
        events, saved = [], []

        async def push(_):
            return None

        async def call(*a, **k):
            return {}

        async def run_tool(_name: str, _args: dict):
            await asyncio.sleep(0.35)  # exceeds both patched STALL_S (0.15s) and IDLE_S (0.2s)
            return {"ok": True}

        v = live.LiveVoice(
            api_key=lambda: "k",
            push_agent=push,
            call_agent=call,
            emit=events.append,
            system_prompt=lambda: "",
            tools=[{"name": "slow_tool", "description": "Slow", "parameters": {"type": "object", "properties": {}}}],
            run_tool=run_tool,
            save_turn=lambda c, u, r, label=None: (saved.append(r) or "conv-tool"),
        )
        with mock.patch("google.genai.Client", return_value=client), \
                mock.patch.object(live, "STALL_S", 0.15), \
                mock.patch.object(live, "IDLE_S", 0.25):
            await v.start("button")
            await asyncio.wait_for(v._task, 10)

        self.assertEqual(v.turns, 1)
        self.assertEqual(saved, ["Checking done."])
        self.assertEqual(len(session.tool_responses), 1)
        self.assertNotIn("error", [e["event"] for e in events])

    async def test_go_away_and_7_transient_drops_across_20_turns_recover_cleanly(self) -> None:
        # RECONNECTS is 5, so surviving 1 proactive go_away + 7 transient drops separated by healthy turns
        # proves healthy turns reset the transient reconnect counter and resumption handles carry across.
        sessions: list[_ActionSession] = []
        turn_idx = 0
        for seg in range(9):
            steps: list = [
                types.LiveServerMessage(
                    session_resumption_update=types.LiveServerSessionResumptionUpdate(new_handle=f"h-{seg}", resumable=True)
                )
            ]
            batch = 3 if seg < 7 else 2
            for _ in range(batch):
                turn_idx += 1
                steps.extend([
                    _content(input_transcription=types.Transcription(text=f"u{turn_idx}")),
                    _content(output_transcription=types.Transcription(text=f"a{turn_idx}")),
                    _content(turn_complete=True),
                ])
            if seg == 0:
                steps.append(types.LiveServerMessage(go_away=types.LiveServerGoAway(time_left="10s")))
            elif seg < 8:
                steps.append(RuntimeError("1006 transient drop"))
            sessions.append(_ActionSession(steps))

        connect = _ConnectPool(sessions)
        client = pytypes.SimpleNamespace(
            aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=connect)),
            models=pytypes.SimpleNamespace(list=lambda: []),
        )
        events, saved, slow_calls = [], [], []

        async def push(_):
            return None

        async def call(*a, **k):
            return {}

        v = live.LiveVoice(
            api_key=lambda: "k",
            push_agent=push,
            call_agent=call,
            emit=events.append,
            system_prompt=lambda: "",
            tools=[],
            run_tool=None,
            save_turn=lambda c, u, r, label=None: (saved.append((u, r)) or "conv-resumed"),
            on_slow=lambda *a: slow_calls.append(a),
        )
        with mock.patch("google.genai.Client", return_value=client), mock.patch.object(live, "IDLE_S", 0.3):
            await v.start("button")
            await asyncio.wait_for(v._task, 15)

        self.assertGreaterEqual(v.turns, 23)
        self.assertEqual(len(saved), v.turns)
        self.assertEqual(slow_calls, [])
        self.assertEqual(connect.configs[1].session_resumption.handle, "h-0")
        self.assertEqual(connect.configs[8].session_resumption.handle, "h-7")
        names = [e["event"] for e in events]
        self.assertNotIn("error", names)
        self.assertEqual(names[-1], "live_end")

    async def test_spoken_stop_and_cancel_barge_flush_immediately(self) -> None:
        for phrase in ("stop", "cancel please"):
            session = _ActionSession([
                _audio_msg(9600),
                _content(output_transcription=types.Transcription(text="Long answer part one.")),
                _content(input_transcription=types.Transcription(text=phrase)),
                _audio_msg(4800),  # must be suppressed once _barged is set
                _content(turn_complete=True),
            ])
            connect = _ConnectPool([session])
            client = pytypes.SimpleNamespace(
                aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=connect)),
                models=pytypes.SimpleNamespace(list=lambda: []),
            )
            pushed, events, interrupts = [], [], []

            async def push(msg):
                pushed.append(msg)

            async def call(*a, **k):
                return {}

            v = live.LiveVoice(
                api_key=lambda: "k",
                push_agent=push,
                call_agent=call,
                emit=events.append,
                system_prompt=lambda: "",
                tools=[],
                run_tool=None,
                save_turn=lambda c, u, r, label=None: "conv-int",
                on_interrupt=lambda: interrupts.append(True),
            )
            with mock.patch("google.genai.Client", return_value=client), mock.patch.object(live, "IDLE_S", 0.25):
                await v.start("button")
                await asyncio.wait_for(v._task, 5)

            self.assertGreaterEqual(len(interrupts), 1, phrase)
            self.assertIn({"type": "speaker_flush"}, pushed, phrase)
            self.assertIn("interrupted", [e["event"] for e in events], phrase)
            speaker_pushes = [m for m in pushed if m.get("type") == "speaker"]
            self.assertEqual(len(speaker_pushes), 1, phrase)


class OfflineDecouplingBriefingAndPermissionsTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_local_deps_never_lock_out_live_or_switch_agent_local(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app, svc = _make_backend_app(td)
            calls: list[tuple[str, dict]] = []

            async def fake_call(action: str, args: dict | None = None, timeout: float = 20.0):
                calls.append((action, dict(args or {})))
                if action == "voice_status":
                    return {
                        "enabled": True, "mode": "live", "piper_ready": False,
                        "stt_ready": False, "offline_ready": False,
                        "piper": False, "whisper": False, "missing": ["piper", "whisper"],
                    }
                return {"ok": True}

            svc.bridge.call = fake_call  # type: ignore[assignment]
            svc.settings.update_profile({"voice_mode": "live", "voice_enabled": True})
            svc.live.on_slow("too slow", "open spotify", False, "button")
            await asyncio.sleep(0.05)

            self.assertEqual(svc.offline_voice_until, 0.0)
            self.assertEqual(svc.voice_mode(), "live")
            self.assertFalse(any(a == "voice_set" and c.get("mode") == "local" for a, c in calls))
            ev_names = [e["event"] for e in svc.bridge.voice_events]
            self.assertIn("idle", ev_names)
            svc.db.close()

    async def test_manual_voice_listen_clears_stale_offline_cooldown_and_flushes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app, svc = _make_backend_app(td)
            pushed: list[dict] = []
            calls: list[tuple[str, dict]] = []

            async def fake_push(msg: dict):
                pushed.append(msg)

            async def fake_call(action: str, args: dict | None = None, timeout: float = 20.0):
                calls.append((action, dict(args or {})))
                return {"ok": True}

            svc.bridge.push = fake_push  # type: ignore[assignment]
            svc.bridge.call = fake_call  # type: ignore[assignment]
            svc.settings.update_profile({"voice_mode": "live", "voice_enabled": True})
            svc.offline_voice_until = time.time() + 120.0
            svc.live.start = mock.AsyncMock(return_value={"live": True})  # type: ignore[assignment]

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                r = await client.post("/api/voice/listen")
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json(), {"live": True})

            self.assertEqual(svc.offline_voice_until, 0.0)
            self.assertIn({"type": "speaker_flush"}, pushed)
            self.assertTrue(any(a == "stop_speaking" for a, _ in calls))
            self.assertTrue(any(a == "voice_set" and c.get("mode") == "live" for a, c in calls))
            svc.live.start.assert_awaited_once_with("button")
            svc.db.close()

    async def test_briefing_without_piper_or_with_speak_error_never_sticks_speaking_or_locks_live(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app, svc = _make_backend_app(td)
            svc.settings.set_api_key("gemini", "")

            async def fake_call_no_piper(action: str, args: dict | None = None, timeout: float = 20.0):
                if action == "voice_status":
                    return {"piper_ready": False, "stt_ready": False, "offline_ready": False, "piper": False, "missing": ["piper"]}
                raise AgentError("not installed")

            svc.bridge.call = fake_call_no_piper  # type: ignore[assignment]
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                r1 = await client.post("/api/briefing?force=true")
                self.assertEqual(r1.status_code, 200)
                self.assertEqual(r1.json()["mode"], "text")

            events_after_no_piper = [e["event"] for e in svc.bridge.voice_events]
            self.assertNotIn("briefing", events_after_no_piper)
            self.assertEqual(svc.offline_voice_until, 0.0)

            async def fake_call_speak_fails(action: str, args: dict | None = None, timeout: float = 20.0):
                if action == "voice_status":
                    return {"piper_ready": True, "piper": True, "missing": []}
                if action == "speak":
                    raise AgentError("audio device busy")
                return {}

            svc.bridge.call = fake_call_speak_fails  # type: ignore[assignment]
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                r2 = await client.post("/api/briefing?force=true")
                self.assertEqual(r2.status_code, 200)
                self.assertEqual(r2.json()["mode"], "text")

            events_after_err = [e["event"] for e in svc.bridge.voice_events]
            self.assertEqual(events_after_err[-2:], ["briefing", "idle"])

            # Briefing SlowLine never locks out user mic.
            svc.live.on_slow("slow briefing", "", False, "briefing")
            await asyncio.sleep(0.02)
            self.assertEqual(svc.offline_voice_until, 0.0)
            svc.db.close()

    async def test_voice_stop_and_emergency_stop_flush_audio_and_emit_idle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app, svc = _make_backend_app(td)
            pushed: list[dict] = []

            async def fake_push(msg: dict):
                pushed.append(msg)

            async def fake_call(action: str, args: dict | None = None, timeout: float = 20.0):
                return {"stopped": True}

            svc.bridge.push = fake_push  # type: ignore[assignment]
            svc.bridge.call = fake_call  # type: ignore[assignment]
            svc.live.stop = mock.AsyncMock()  # type: ignore[assignment]
            with mock.patch.object(type(svc.live), "active", new_callable=mock.PropertyMock, return_value=True):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                    r_stop = await client.post("/api/voice/stop")
                    self.assertEqual(r_stop.status_code, 200)
                    r_em = await client.post("/api/emergency-stop")
                    self.assertEqual(r_em.status_code, 200)

            self.assertGreaterEqual(svc.live.stop.await_count, 2)
            self.assertGreaterEqual(pushed.count({"type": "speaker_flush"}), 2)
            names = [e["event"] for e in svc.bridge.voice_events]
            self.assertIn("idle", names)
            self.assertIn("emergency_stop", names)
            svc.db.close()

    async def test_live_tool_call_enforces_permissions_and_clears_pending_on_interrupt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app, svc = _make_backend_app(td)
            try:
                called: list[tuple[str, dict]] = []

                async def fake_call(action: str, args: dict | None = None, timeout: float = 20.0):
                    called.append((action, dict(args or {})))
                    return {"ok": True}

                svc.bridge.call = fake_call  # type: ignore[assignment]
                # Erase command triggers locked HIGH capability `erase_data` (always `ask`).
                res1 = await svc.live.run_tool("run_command", {"command": "Remove-Item C:\\tmp\\demo"})
                self.assertFalse(res1["ok"])
                self.assertTrue(res1.get("needs_confirmation"))
                self.assertEqual(called, [])

                # Saying "stop" / interrupt clears voice_pending, so a later "yes" will not execute the cancelled ask.
                svc.live.on_interrupt()
                svc.live.turns += 1
                svc.live.heard = "yes go ahead"
                res2 = await svc.live.run_tool("run_command", {"command": "Remove-Item C:\\tmp\\demo"})
                self.assertFalse(res2["ok"])
                self.assertTrue(res2.get("needs_confirmation"))
                self.assertEqual(called, [])
            finally:
                svc.db.close()


class Phase9LiveBargeAndAudioSettingsTests(unittest.IsolatedAsyncioTestCase):
    async def test_mid_reply_barge_cancels_captions_and_preserves_session_for_next_turn(self) -> None:
        barged_ready = asyncio.Event()
        proceed_after_barge = asyncio.Event()

        async def wait_barge():
            barged_ready.set()
            await asyncio.wait_for(proceed_after_barge.wait(), 5)

        session = _ActionSession([
            _content(input_transcription=types.Transcription(text="tell me a story")),
            _audio_msg(48000),  # 1.0s queued output delays caption until barge cancels it
            _content(output_transcription=types.Transcription(text="Here is a very long story")),
            wait_barge,
            _content(turn_complete=True),
            _content(input_transcription=types.Transcription(text="what is two plus two")),
            _content(output_transcription=types.Transcription(text="Four.")),
            _content(turn_complete=True),
        ])
        connect = _ConnectPool([session])
        client = pytypes.SimpleNamespace(
            aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=connect)),
            models=pytypes.SimpleNamespace(list=lambda: []),
        )
        events, pushed, saved = [], [], []

        async def push(msg: dict):
            pushed.append(msg)

        async def call(*_a, **_k):
            return {}

        v = live.LiveVoice(
            api_key=lambda: "k",
            push_agent=push,
            call_agent=call,
            emit=events.append,
            system_prompt=lambda: "",
            tools=[],
            run_tool=None,
            save_turn=lambda c, u, r, label=None: (saved.append((u, r)) or "conv-barge"),
        )
        with mock.patch("google.genai.Client", return_value=client), \
                mock.patch.object(live, "IDLE_S", 0.25):
            await v.start("button")
            await asyncio.wait_for(barged_ready.wait(), 5)
            await v.barge()
            # Ensure scheduled caption timer was dropped and never emitted
            await asyncio.sleep(0.05)
            self.assertNotIn("jarvis_text", [e["event"] for e in events])
            proceed_after_barge.set()
            await asyncio.wait_for(v._task, 10)
            # Also confirm calling stop() then starting a fresh session resets _barged
            await v.stop()
            self.assertTrue(v._barged)

        self.assertIn({"type": "speaker_flush"}, pushed)
        names = [e["event"] for e in events]
        self.assertIn("interrupted", names)
        self.assertIn("live_idle", names)
        self.assertEqual(v.turns, 2)
        self.assertEqual(saved[0], ("tell me a story", "Here is a very long story ..."))
        self.assertEqual(saved[1], ("what is two plus two", "Four."))
        self.assertNotIn("error", names)

    async def test_audio_settings_persist_and_voice_devices_endpoint_sync(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app, svc = _make_backend_app(td)
            try:
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                    r_dev = await client.get("/api/voice/devices")
                    self.assertEqual(r_dev.status_code, 200)
                    self.assertEqual(r_dev.json(), {"inputs": [], "outputs": [], "input": "", "output": ""})

                    called: list[tuple[str, dict]] = []

                    async def fake_call(action: str, args: dict | None = None, timeout: float = 20.0):
                        called.append((action, dict(args or {})))
                        if action == "audio_devices":
                            return {"inputs": ["Studio Mic"], "outputs": ["Headphones"], "input": "Studio Mic", "output": "Headphones"}
                        return {"ok": True}

                    svc.bridge.call = fake_call  # type: ignore[assignment]
                    svc.bridge.attach(object(), {})  # type: ignore[arg-type] - simulate active agent socket
                    r_put = await client.put("/api/settings", json={
                        "voice_barge_in": False,
                        "audio_input_device": "Studio Mic",
                        "audio_output_device": "Headphones",
                    })
                    self.assertEqual(r_put.status_code, 200)
                    body = r_put.json()
                    self.assertFalse(body["voice_barge_in"])
                    self.assertEqual(body["audio_input_device"], "Studio Mic")
                    self.assertEqual(body["audio_output_device"], "Headphones")
                    self.assertIn(("audio_config", {
                        "barge_in": False,
                        "input_device": "Studio Mic",
                        "output_device": "Headphones",
                    }), called)

                    r_dev2 = await client.get("/api/voice/devices")
                    self.assertEqual(r_dev2.status_code, 200)
                    self.assertEqual(r_dev2.json()["inputs"], ["Studio Mic"])
                    self.assertEqual(r_dev2.json()["outputs"], ["Headphones"])
            finally:
                svc.db.close()


class Phase10TurnSyncAndTraceTests(unittest.IsolatedAsyncioTestCase):
    async def test_config_enables_context_window_compression_with_fallback(self) -> None:
        async def noop(*_a, **_k):
            return {}

        v = live.LiveVoice(
            api_key=lambda: "k",
            push_agent=noop,
            call_agent=noop,
            emit=lambda _e: None,
            system_prompt=lambda: "",
            tools=[],
            run_tool=None,
            save_turn=lambda *_a: "conv",
        )
        cfg = v._config(types, voice=True, resume=False, steady=True)
        self.assertIsNotNone(cfg.context_window_compression)
        self.assertIsNotNone(cfg.context_window_compression.sliding_window)

    async def test_sleep_ask_flow_nonblocking_topic_switch_and_expiry(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            from jarvis_common import voice_trace

            voice_trace.close_trace_handlers()
            app, svc = _make_backend_app(td)
            try:
                executed: list[str] = []

                async def fake_call(action: str, args: dict | None = None, timeout: float = 20.0):
                    executed.append(action)
                    return {"sleeping": True}

                svc.bridge.call = fake_call  # type: ignore[assignment]
                # Turn 0: user says "make the system sleep" -> `ask` without blocking, emits voice_confirm
                svc.live.turns = 0
                svc.live.heard = "make the system sleep"
                r1 = await svc.live.run_tool("sleep_pc", {})
                self.assertFalse(r1["ok"])
                self.assertTrue(r1.get("needs_confirmation"))
                self.assertEqual(executed, [])
                self.assertTrue(any(e.get("event") == "voice_confirm" for e in svc.bridge.voice_events))

                # Suppose user declines out loud on next turn
                svc.live.turns = 1
                svc.live.heard = "no cancel"
                r_cancel = await svc.live.run_tool("sleep_pc", {})
                self.assertFalse(r_cancel["ok"])
                self.assertTrue(r_cancel.get("cancelled"))
                self.assertEqual(executed, [])

                # Ask again on Turn 1, then move on for 3 unrelated turns ("hello", etc.) -> expires automatically
                svc.live.heard = "make the system sleep"
                r2 = await svc.live.run_tool("sleep_pc", {})
                self.assertTrue(r2.get("needs_confirmation"))
                svc.live.turns = 4  # 3 turns later: old pending sleep ask must be expired
                svc.live.heard = "yes okay"
                r_expired = await svc.live.run_tool("sleep_pc", {})
                self.assertTrue(r_expired.get("needs_confirmation"))
                self.assertEqual(executed, [])

                # Confirm right on Turn 5 -> runs once
                svc.live.turns = 5
                svc.live.heard = "yes do it"
                r_ok = await svc.live.run_tool("sleep_pc", {})
                self.assertTrue(r_ok["ok"])
                self.assertEqual(executed, ["sleep_pc"])

                # Verify merged trace via /api/voice/trace and resolve_log_paths("voice_trace")
                voice_trace.trace_event("agent", "mic_speech_start", turn_id=1, data={"mic_rms": 1200.0})
                from jarvis_common import logs

                paths = logs.resolve_log_paths("voice_trace")
                self.assertEqual(len(paths), 2)
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                    tr = await client.get("/api/voice/trace?n=50")
                    self.assertEqual(tr.status_code, 200)
                    evs = tr.json()["events"]
                    stages = [e["stage"] for e in evs]
                    self.assertIn("permission_wait_start", stages)
                    self.assertIn("permission_wait_end", stages)
                    self.assertIn("mic_speech_start", stages)
                    self.assertIn("backend", [e["component"] for e in evs])
                    self.assertIn("agent", [e["component"] for e in evs])
            finally:
                voice_trace.close_trace_handlers()
                svc.db.close()

    async def test_barge_cancels_slow_tool_and_discards_stale_response_then_answers_hello(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            from jarvis_common import voice_trace

            voice_trace.close_trace_handlers()
            tool_started = asyncio.Event()
            release_tool = asyncio.Event()

            async def release_wait():
                await asyncio.wait_for(tool_started.wait(), 5)
                # While slow tool is blocked, barge fires immediately without deadlock!
                await v.barge()
                release_tool.set()

            session = _ActionSession([
                _content(input_transcription=types.Transcription(text="make the system sleep")),
                types.LiveServerMessage(
                    tool_call=types.LiveServerToolCall(
                        function_calls=[types.FunctionCall(id="t1", name="slow_tool", args={})]
                    )
                ),
                release_wait,
                # Subsequent turn ("hello") still gets matched and answered promptly
                _content(input_transcription=types.Transcription(text="hello")),
                _content(output_transcription=types.Transcription(text="Hello sir, how can I help?")),
                _content(turn_complete=True),
            ])
            connect = _ConnectPool([session])
            client = pytypes.SimpleNamespace(
                aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=connect)),
                models=pytypes.SimpleNamespace(list=lambda: []),
            )
            events, saved = [], []

            async def push(_m):
                return None

            async def call(*_a, **_k):
                return {}

            async def slow_tool(_name: str, _args: dict):
                tool_started.set()
                await asyncio.wait_for(release_tool.wait(), 5)
                return {"ok": True}

            v = live.LiveVoice(
                api_key=lambda: "k",
                push_agent=push,
                call_agent=call,
                emit=events.append,
                system_prompt=lambda: "",
                tools=[{"name": "slow_tool", "description": "Slow", "parameters": {"type": "object", "properties": {}}}],
                run_tool=slow_tool,
                save_turn=lambda c, u, r, label=None: (saved.append((u, r)) or "conv-sync"),
            )
            try:
                with mock.patch("google.genai.Client", return_value=client), mock.patch.object(live, "IDLE_S", 0.25):
                    await v.start("button")
                    await asyncio.wait_for(v._task, 10)
                # Superseded slow tool response was discarded, never sent late into turn 2!
                self.assertEqual(session.tool_responses, [])
                self.assertTrue(any("Hello sir, how can I help?" in r for _u, r in saved))
                trace_evs = voice_trace.read_voice_trace(100)
                self.assertIn("stale_event_discarded", [e["stage"] for e in trace_evs])
            finally:
                voice_trace.close_trace_handlers()


class Phase105ReconnectAndSendTests(unittest.IsolatedAsyncioTestCase):
    async def test_per_turn_receive_break_on_tool_turn_stays_connected_and_delivers_answer(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            from jarvis_common import voice_trace

            voice_trace.close_trace_handlers()
            # Mimics real google-genai AsyncSession.receive(): yields Turn 1 up to turn_complete and exits iterator;
            # second receive() call on SAME connection delivers Turn 2 spoken response cleanly.
            turns_batches = [
                [
                    _content(input_transcription=types.Transcription(text="What are you up to?")),
                    types.LiveServerMessage(
                        tool_call=types.LiveServerToolCall(
                            function_calls=[types.FunctionCall(id="c1", name="calendar_events", args={})]
                        )
                    ),
                    _content(turn_complete=True),
                ],
                [
                    _content(output_transcription=types.Transcription(text="Just checking your calendar, sir.")),
                    _audio_msg(9600),
                    _content(turn_complete=True),
                ],
            ]

            class PerTurnSession:
                def __init__(self) -> None:
                    self.sent_audio: list[bytes] = []
                    self.tool_responses: list = []

                async def send_realtime_input(self, audio=None, text=None) -> None:
                    if audio is not None:
                        self.sent_audio.append(audio.data)

                async def send_tool_response(self, function_responses=None, **_) -> None:
                    self.tool_responses.append(function_responses)

                async def receive(self):
                    if turns_batches:
                        for item in turns_batches.pop(0):
                            await asyncio.sleep(0.005)
                            yield item
                        return
                    await asyncio.sleep(3600)

            session = PerTurnSession()
            connect = _ConnectPool([session])
            client = pytypes.SimpleNamespace(
                aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=connect)),
                models=pytypes.SimpleNamespace(list=lambda: []),
            )
            events, saved, call_args = [], [], []

            async def push(_m):
                return None

            async def call(action: str, args: dict | None = None, **_k):
                call_args.append((action, dict(args or {})))
                return {}

            v = live.LiveVoice(
                api_key=lambda: "k",
                push_agent=push,
                call_agent=call,
                emit=events.append,
                system_prompt=lambda: "",
                tools=[{"name": "calendar_events", "description": "Calendar", "parameters": {"type": "object", "properties": {}}}],
                run_tool=lambda _n, _a: asyncio.sleep(0.01, result={"ok": True, "events": []}),
                save_turn=lambda c, u, r, label=None: (saved.append((u, r)) or "conv-perturn"),
            )
            try:
                with mock.patch("google.genai.Client", return_value=client), mock.patch.object(live, "IDLE_S", 0.35):
                    await v.start("button")
                    await asyncio.wait_for(v._task, 10)
                # Zero premature reconnects on the same open session!
                self.assertEqual(len(connect.configs), 1)
                self.assertEqual(len(session.tool_responses), 1)
                self.assertTrue(any("Just checking your calendar, sir." in r for _u, r in saved))
                ev_names = [e["event"] for e in events]
                self.assertIn("live_tool", ev_names)
                self.assertIn("live_thinking", ev_names)
                self.assertIn("live_idle", ev_names)
                mic_on_call = next(a for act, a in call_args if act == "live_mic" and a.get("on") is True)
                self.assertTrue(bool(mic_on_call.get("session_id")))
                trace_stages = [e["stage"] for e in voice_trace.read_voice_trace(100)]
                self.assertNotIn("live_session_reconnect", trace_stages)
            finally:
                voice_trace.close_trace_handlers()

    async def test_send_coalescing_and_timeout_recovery(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            from jarvis_common import voice_trace

            voice_trace.close_trace_handlers()
            sent_packets: list[bytes] = []
            send_calls = 0

            class StallThenRecoverSession:
                def __init__(self, should_stall: bool) -> None:
                    self.should_stall = should_stall
                    self.tool_responses: list = []

                async def send_realtime_input(self, audio=None, text=None) -> None:
                    nonlocal send_calls
                    if audio is not None:
                        send_calls += 1
                        if self.should_stall:
                            await asyncio.sleep(5.0)
                        sent_packets.append(audio.data)

                async def send_tool_response(self, **_k) -> None:
                    return None

                async def receive(self):
                    if self.should_stall:
                        await asyncio.sleep(5.0)
                    yield _content(output_transcription=types.Transcription(text="Recovered."))
                    yield _content(turn_complete=True)
                    await asyncio.sleep(3600)

            s1 = StallThenRecoverSession(should_stall=True)
            s2 = StallThenRecoverSession(should_stall=False)
            connect = _ConnectPool([s1, s2])
            client = pytypes.SimpleNamespace(
                aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=connect)),
                models=pytypes.SimpleNamespace(list=lambda: []),
            )
            events, saved = [], []

            async def push(_m):
                return None

            async def call(*_a, **_k):
                return {}

            v = live.LiveVoice(
                api_key=lambda: "k",
                push_agent=push,
                call_agent=call,
                emit=events.append,
                system_prompt=lambda: "",
                tools=[],
                run_tool=None,
                save_turn=lambda c, u, r, label=None: (saved.append(r) or "conv-coalesce"),
            )
            orig_wait_for = asyncio.wait_for

            async def fast_wait_for(coro, timeout):
                # Shorten only send_realtime_input 3.0s timeout during test so suite finishes quickly
                return await orig_wait_for(coro, 0.15 if timeout == 3.0 else timeout)

            try:
                with mock.patch("google.genai.Client", return_value=client), \
                        mock.patch.object(live, "IDLE_S", 0.3), \
                        mock.patch("jarvis_backend.live.asyncio.wait_for", side_effect=fast_wait_for):
                    await v.start("button")
                    # Feed three 20 ms chunks immediately so they coalesce, stalling on first connection then recovering
                    b64 = base64.b64encode(b"\x01\x00" * 320).decode()
                    for _ in range(3):
                        v.feed(b64)
                    await asyncio.sleep(0.25)
                    for _ in range(3):
                        v.feed(b64)
                    await asyncio.wait_for(v._task, 10)
                self.assertEqual(len(connect.configs), 2)
                self.assertIn("Recovered.", saved)
                self.assertTrue(any(len(p) >= 1280 for p in sent_packets), f"expected coalesced packets, got {[len(p) for p in sent_packets]}")
                stages = [e["stage"] for e in voice_trace.read_voice_trace(100)]
                self.assertIn("send_stalled", stages)
            finally:
                voice_trace.close_trace_handlers()


class ArchitectureFSMAndSettingsTests(unittest.IsolatedAsyncioTestCase):
    async def test_voice_session_fsm_transitions_epoch_fencing_and_interrupt_source(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            from jarvis_common import voice_trace

            voice_trace.close_trace_handlers()
            barge_gate = asyncio.Event()
            proceed = asyncio.Event()

            async def pause_mid_reply():
                barge_gate.set()
                await asyncio.wait_for(proceed.wait(), 5)

            session = _ActionSession([
                _content(input_transcription=types.Transcription(text="Check system")),
                types.LiveServerMessage(
                    tool_call=types.LiveServerToolCall(
                        function_calls=[types.FunctionCall(id="tc1", name="ask_tool", args={})]
                    )
                ),
                _content(turn_complete=True),
                _audio_msg(48000),  # queue 1.0s playback first so caption delays until barge cancels it
                _content(output_transcription=types.Transcription(text="Confirming action now.")),
                pause_mid_reply,
                _content(turn_complete=True),
            ])
            connect = _ConnectPool([session])
            client = pytypes.SimpleNamespace(
                aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=connect)),
                models=pytypes.SimpleNamespace(list=lambda: []),
            )
            events, pushed = [], []

            async def push(m: dict):
                pushed.append(m)

            async def call(*_a, **_k):
                return {}

            async def ask_tool(_n: str, _a: dict):
                return {"ok": False, "needs_confirmation": True, "error": "Ask user"}

            v = live.LiveVoice(
                api_key=lambda: "k",
                push_agent=push,
                call_agent=call,
                emit=events.append,
                system_prompt=lambda: "",
                tools=[{"name": "ask_tool", "description": "Ask", "parameters": {"type": "object", "properties": {}}}],
                run_tool=ask_tool,
                save_turn=lambda c, u, r, label=None: "conv-fsm",
            )
            try:
                with mock.patch("google.genai.Client", return_value=client), mock.patch.object(live, "IDLE_S", 0.25):
                    await v.start("button")
                    await asyncio.wait_for(barge_gate.wait(), 5)
                    pre_epoch = v.fsm.epoch
                    await v.barge(source="spoken_stop_word")
                    self.assertGreater(v.fsm.epoch, pre_epoch)
                    self.assertEqual(v.fsm.last_interrupt_source, "spoken_stop_word")
                    await asyncio.sleep(0.04)
                    # Caption scheduled on old epoch must have been discarded cleanly
                    self.assertNotIn("jarvis_text", [e["event"] for e in events])
                    proceed.set()
                    await asyncio.wait_for(v._task, 10)

                fsm_states = [e.get("fsm_state") for e in events if e.get("fsm_state")]
                for expected in ("CONNECTING", "LISTENING", "WORKING", "AWAITING_CONFIRMATION", "SPEAKING", "FLUSHING", "IDLE"):
                    self.assertIn(expected, fsm_states)
                interrupted_ev = next(e for e in events if e.get("event") == "interrupted")
                self.assertEqual(interrupted_ev.get("interrupt_source"), "spoken_stop_word")
                speaker_msgs = [p for p in pushed if p.get("type") == "speaker"]
                self.assertTrue(all("epoch" in p and p["epoch"] == p["gen"] for p in speaker_msgs))
                trace_evs = voice_trace.read_voice_trace(200)
                stages = [e["stage"] for e in trace_evs]
                self.assertIn("fsm_transition", stages)
                self.assertEqual(v.fsm.state, live.VoiceState.IDLE)
            finally:
                voice_trace.close_trace_handlers()

    async def test_barge_in_mode_persists_syncs_and_maps_voice_barge_in(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app, svc = _make_backend_app(td)
            try:
                called: list[tuple[str, dict]] = []

                async def fake_call(action: str, args: dict | None = None, timeout: float = 20.0):
                    called.append((action, dict(args or {})))
                    return {"ok": True}

                svc.bridge.call = fake_call  # type: ignore[assignment]
                svc.bridge.attach(object(), {})  # type: ignore[arg-type]
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                    r1 = await client.put("/api/settings", json={"barge_in_mode": "conservative"})
                    self.assertEqual(r1.status_code, 200)
                    b1 = r1.json()
                    self.assertEqual(b1["barge_in_mode"], "conservative")
                    self.assertTrue(b1["voice_barge_in"])
                    self.assertEqual(called[-1][0], "audio_config")
                    self.assertEqual(called[-1][1]["barge_in_mode"], "conservative")

                    r2 = await client.put("/api/settings", json={"barge_in_mode": "manual"})
                    self.assertEqual(r2.status_code, 200)
                    self.assertEqual(r2.json()["barge_in_mode"], "manual")
                    self.assertFalse(r2.json()["voice_barge_in"])

                    r3 = await client.put("/api/settings", json={"voice_barge_in": True})
                    self.assertEqual(r3.status_code, 200)
                    self.assertEqual(r3.json()["barge_in_mode"], "auto")
                    self.assertTrue(r3.json()["voice_barge_in"])
            finally:
                svc.db.close()


class GatewayIsolationAndEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_gateway_provider_with_antigravity_uses_direct_google_live_endpoint(self) -> None:
        import os
        from google import genai as real_genai

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ,
            {
                "GOOGLE_GEMINI_BASE_URL": "http://127.0.0.1:20128/v1",
                "GOOGLE_GENAI_API_VERSION": "v1",
                "GOOGLE_GENAI_USE_VERTEXAI": "true",
            },
        ):
            app, svc = _make_backend_app(td)
            try:
                svc.settings.set_provider("gateway")
                svc.settings.set_provider_cfg(
                    "gateway",
                    base_url="http://127.0.0.1:20128/v1",
                    chat_model="antigravity-preview-05-2026",
                )
                svc.settings.set_api_key("gemini", "AIzaDirectGeminiLiveKey123")

                captured_uris: list[str] = []
                captured_models: list[str] = []
                session = _ActionSession([_content(turn_complete=True)])

                def fake_connect(model, config):
                    captured_models.append(model)

                    class CM:
                        async def __aenter__(self_inner):
                            return session

                        async def __aexit__(self_inner, *a):
                            return None

                    return CM()

                import inspect as _inspect

                real_client_cls = real_genai.Client

                def client_factory(*, api_key, vertexai=None, http_options=None):
                    real_client = real_client_cls(api_key=api_key, vertexai=vertexai, http_options=http_options)
                    ac = real_client.aio._api_client
                    sig = _inspect.signature(ac._websocket_base_url)
                    ws_base = ac._websocket_base_url(ac._http_options) if sig.parameters else ac._websocket_base_url()
                    ver = ac._http_options.api_version
                    captured_uris.append(
                        f"{ws_base}/ws/google.ai.generativelanguage.{ver}.GenerativeService.BidiGenerateContent"
                    )
                    return pytypes.SimpleNamespace(
                        aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=fake_connect)),
                        models=pytypes.SimpleNamespace(list=lambda: []),
                    )

                async def fake_push(_msg: dict):
                    return None

                async def fake_call(action: str, args: dict | None = None, timeout: float = 20.0):
                    return {"ok": True}

                svc.bridge.push = fake_push  # type: ignore[assignment]
                svc.bridge.call = fake_call  # type: ignore[assignment]
                svc.live.push_agent = fake_push
                svc.live.call_agent = fake_call
                with mock.patch("google.genai.Client", side_effect=client_factory), mock.patch.object(live, "IDLE_S", 0.2):
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                        r = await client.post("/api/voice/listen")
                        self.assertEqual(r.status_code, 200)
                    await asyncio.wait_for(svc.live._task, 10)

                self.assertNotIn("error", [e.get("event") for e in svc.bridge.voice_events])

                self.assertEqual(
                    captured_uris,
                    ["wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"],
                )
                self.assertEqual(captured_models[0], live.MODELS[0])
                self.assertNotIn("antigravity-preview-05-2026", captured_models)
                self.assertNotIn("127.0.0.1:20128", captured_uris[0])
            finally:
                svc.db.close()

    async def test_gateway_or_kiro_without_gemini_key_returns_actionable_error_without_ws_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app, svc = _make_backend_app(td)
            try:
                async def fake_push(_msg: dict):
                    return None

                async def fake_call(action: str, args: dict | None = None, timeout: float = 20.0):
                    return {"ok": True}

                svc.bridge.push = fake_push  # type: ignore[assignment]
                svc.bridge.call = fake_call  # type: ignore[assignment]
                svc.live.push_agent = fake_push
                svc.live.call_agent = fake_call
                transport = httpx.ASGITransport(app=app)
                for pid, chat_model in (("gateway", "antigravity-preview-05-2026"), ("kiro", "")):
                    svc.settings.set_provider(pid)
                    svc.settings.set_provider_cfg(pid, chat_model=chat_model)
                    svc.settings.set_api_key("gemini", "")
                    with mock.patch("google.genai.Client") as ctor:
                        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                            r = await client.post("/api/voice/listen")
                    self.assertEqual(r.status_code, 400)
                    self.assertIn("Live voice requires a Gemini API key in Settings -> AI & models", r.json()["detail"])
                    ctor.assert_not_called()
            finally:
                svc.db.close()


class SessionStabilityParityAndStopTests(unittest.IsolatedAsyncioTestCase):
    async def test_reconnect_caps_at_5_drops_stale_handle_and_stop_cancels_backoff_fast(self) -> None:
        self.assertEqual(live.RECONNECTS, 5)
        sessions = [
            _ActionSession([types.LiveServerMessage(session_resumption_update=types.LiveServerSessionResumptionUpdate(new_handle="h-stale", resumable=True)), _audio_msg(4800), _content(turn_complete=True), RuntimeError("Google stopped sending mid-reply")]),
            _ActionSession([types.LiveServerMessage(session_resumption_update=types.LiveServerSessionResumptionUpdate(new_handle="h-drop2", resumable=True)), RuntimeError("drop2")]),
            _ActionSession([RuntimeError("drop3")]),
            _ActionSession([RuntimeError("drop4")]),
            _ActionSession([RuntimeError("drop5")]),
            _ActionSession([RuntimeError("drop6")]),
        ]
        connect = _ConnectPool(sessions)
        client = pytypes.SimpleNamespace(
            aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=connect)),
            models=pytypes.SimpleNamespace(list=lambda: []),
        )
        events: list[dict] = []
        v = live.LiveVoice(
            api_key=lambda: "k",
            push_agent=lambda *_a: asyncio.sleep(0),
            call_agent=lambda *_a, **_k: asyncio.sleep(0, result={}),
            emit=events.append,
            system_prompt=lambda: "",
            tools=[],
            run_tool=None,
            save_turn=lambda *_a: "conv-cap",
        )
        # Override internal sleep scale indirectly by letting stop() abort backoff fast in part 2,
        # and here assert reconnects cap at 3 and drop stale handle after completed turn drop1.
        orig_wait_for = asyncio.wait_for

        async def fast_backoff(coro, timeout=None, **kw):
            # Speed up 1s/2s/4s reconnect backoff only for the cap assertion loop
            if timeout in (1.0, 2.0, 4.0):
                timeout = 0.02
            return await orig_wait_for(coro, timeout=timeout, **kw)

        with mock.patch("google.genai.Client", return_value=client), mock.patch.object(live.asyncio, "wait_for", side_effect=fast_backoff):
            await v.start("button", wait=True)
            await asyncio.wait_for(v._task, 5)

        self.assertEqual(len(connect.configs), 6)  # initial + 5 bounded consecutive reconnect attempts
        # After drop1 on a completed turn with audio, stale resumption handle must NOT be sent
        sr = connect.configs[1].session_resumption
        self.assertIsNone(sr.handle if sr is not None else None)
        self.assertEqual([e.get("event") for e in events if e.get("event") in ("error", "live_end")][-2:], ["error", "live_end"])

        # Part 2: stop() cancels an active 4s reconnect backoff sleep immediately (< 0.35s)
        slow_connect = _ConnectPool([_ActionSession([RuntimeError("drop-fast")]), _ActionSession([])])
        slow_client = pytypes.SimpleNamespace(
            aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=slow_connect)),
            models=pytypes.SimpleNamespace(list=lambda: []),
        )
        v2 = live.LiveVoice(
            api_key=lambda: "k",
            push_agent=lambda *_a: asyncio.sleep(0),
            call_agent=lambda *_a, **_k: asyncio.sleep(0, result={}),
            emit=lambda _e: None,
            system_prompt=lambda: "",
            tools=[],
            run_tool=None,
            save_turn=lambda *_a: "conv-fast-stop",
        )
        with mock.patch("google.genai.Client", return_value=slow_client):
            await v2.start("button", wait=True)
            await asyncio.sleep(0.05)  # now inside 1.0s reconnect backoff sleep
            t0 = time.monotonic()
            await v2.stop()
            await asyncio.wait_for(v2._task, 1.0)
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.35)
        self.assertEqual(len(slow_connect.configs), 1)

    async def test_played_reply_without_turn_complete_recovers_with_captions_and_zero_replay(self) -> None:
        session = _ActionSession([
            _content(input_transcription=types.Transcription(text="why did you access my location")),
            _content(output_transcription=types.Transcription(text="I checked your location for weather context.")),
            _audio_msg(9600),
            # Missing turn_complete -> must recover cleanly to LISTENING with 1 connection (no 3x replay!)
        ])
        connect = _ConnectPool([session])
        client = pytypes.SimpleNamespace(
            aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=connect)),
            models=pytypes.SimpleNamespace(list=lambda: []),
        )
        events, saved, pushed = [], [], []

        async def push(m):
            pushed.append(m)

        v = live.LiveVoice(
            api_key=lambda: "k",
            push_agent=push,
            call_agent=lambda *_a, **_k: asyncio.sleep(0, result={}),
            emit=events.append,
            system_prompt=lambda: "",
            tools=[],
            run_tool=None,
            save_turn=lambda _c, u, r, _l=None: saved.append((u, r)) or "conv-rec",
        )
        with mock.patch("google.genai.Client", return_value=client), mock.patch.object(live, "STALL_S", 0.25), mock.patch.object(live, "IDLE_S", 1.2):
            await v.start("button", wait=True)
            await asyncio.wait_for(v._task, 5)

        self.assertEqual(len(connect.configs), 1)
        self.assertTrue(any(m.get("type") == "speaker" for m in pushed))
        self.assertTrue(any(e.get("event") == "jarvis_text" and "location" in e.get("text", "") for e in events))
        self.assertEqual(len(saved), 1)

    async def test_unprompted_hello_blocks_my_location_while_weather_allows_it_and_barge_endpoint(self) -> None:
        self.assertIsNotNone(live.check_live_tool_grounding("my_location", {}, "Hello."))
        self.assertIsNone(live.check_live_tool_grounding("my_location", {}, "what is the weather near me"))
        self.assertIsNone(live.check_live_tool_grounding("maps_search", {"query": "coffee"}, "coffee shops nearby"))

        with tempfile.TemporaryDirectory() as td:
            app, svc = _make_backend_app(td)
            try:
                svc.live.barge = mock.AsyncMock()  # type: ignore[method-assign]
                svc.live._task = asyncio.create_task(asyncio.sleep(1.0))
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                    rb = await client.post("/api/voice/barge")
                self.assertEqual(rb.status_code, 200)
                self.assertTrue(rb.json()["barged"])
                svc.live.barge.assert_awaited_once_with(source="ui_interrupt")
                svc.live._task.cancel()
                await asyncio.gather(svc.live._task, return_exceptions=True)
            finally:
                svc.db.close()

    async def test_barge_syncs_speaker_flush_gen_and_subsequent_turn_audio_always_plays(self) -> None:
        class _TwoTurnBargeSession:
            def __init__(self, barge_ev: asyncio.Event, trigger_next_ev: asyncio.Event) -> None:
                self.barge_ev = barge_ev
                self.trigger_next_ev = trigger_next_ev
                self.sent_audio = []

            async def send_realtime_input(self, **kwargs) -> None:
                if kwargs.get("audio"):
                    self.sent_audio.append(kwargs["audio"])

            async def send_client_content(self, **_kwargs) -> None:
                pass

            async def send_tool_response(self, **_kwargs) -> None:
                pass

            async def receive(self):
                # Turn 1 starts speaking
                yield _audio_msg(4800)
                yield _content(output_transcription=types.Transcription(text="Assuming you mean"))
                # Wait until barge fires, then keep dripping stale Turn 1 audio + turn_complete
                await asyncio.wait_for(self.barge_ev.wait(), timeout=2.0)
                yield _audio_msg(4800)
                yield _content(output_transcription=types.Transcription(text="the executables"), turn_complete=True)
                # Next turn begins cleanly after turn_complete
                await asyncio.wait_for(self.trigger_next_ev.wait(), timeout=2.0)
                yield _content(input_transcription=types.Transcription(text="next question"))
                yield _audio_msg(4800)
                yield _content(output_transcription=types.Transcription(text="Here is the next answer."), turn_complete=True)
                await asyncio.sleep(5.0)

        barge_ev = asyncio.Event()
        next_ev = asyncio.Event()
        sess = _TwoTurnBargeSession(barge_ev, next_ev)
        connect = _ConnectPool([sess])
        client = pytypes.SimpleNamespace(
            aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=connect)),
            models=pytypes.SimpleNamespace(list=lambda: []),
        )
        events, pushed = [], []

        async def push(m):
            pushed.append(m)

        v = live.LiveVoice(
            api_key=lambda: "k",
            push_agent=push,
            call_agent=lambda *_a, **_k: asyncio.sleep(0, result={}),
            emit=events.append,
            system_prompt=lambda: "",
            tools=[],
            run_tool=None,
            save_turn=lambda _c, _u, _r, _l=None: "conv-barge",
        )
        with mock.patch("google.genai.Client", return_value=client), mock.patch.object(live, "IDLE_S", 1.2):
            await v.start("button", wait=True)
            for _ in range(40):
                if any(m.get("type") == "speaker" for m in pushed):
                    break
                await asyncio.sleep(0.02)
            await v.barge(source="agent_barge_in")
            barge_ev.set()
            await asyncio.sleep(0.1)
            next_ev.set()
            for _ in range(50):
                if any(m.get("type") == "speaker" and (m.get("gen") or 0) >= 1 for m in pushed):
                    break
                await asyncio.sleep(0.02)
            # After Turn 2 starts/completes cleanly, fsm.barged must be False before explicit stop()
            for _ in range(40):
                if not v.fsm.barged and any(e.get("event") == "jarvis_text" and "next answer" in e.get("text", "") for e in events):
                    break
                await asyncio.sleep(0.02)
            self.assertFalse(v.fsm.barged)
            await v.stop()
            await asyncio.wait_for(v._task, 3)

        self.assertIn({"type": "speaker_flush"}, pushed)
        syncs = [m for m in pushed if m.get("type") == "speaker_sync"]
        self.assertTrue(syncs)
        self.assertEqual(syncs[0].get("gen"), 1)
        next_speakers = [m for m in pushed if m.get("type") == "speaker" and m.get("gen") == 1]
        self.assertTrue(next_speakers)

    async def test_live_config_passes_english_transcription_codes_and_falls_back_gracefully(self) -> None:
        v = live.LiveVoice(
            api_key=lambda: "k",
            push_agent=lambda *_a: asyncio.sleep(0),
            call_agent=lambda *_a, **_k: asyncio.sleep(0, result={}),
            emit=lambda _e: None,
            system_prompt=lambda: "You are JARVIS.",
            tools=[],
            run_tool=None,
            save_turn=lambda _c, _u, _r, _l=None: "conv",
            language=lambda: "en",
        )
        cfg = v._config(types, voice=True, resume=False, steady=True, compression=True)
        self.assertEqual(getattr(cfg.input_audio_transcription, "language_codes", None), ["en-IN", "en-US"])
        self.assertEqual(getattr(cfg.speech_config, "language_code", None), "en-GB")
        self.assertIn("non-English script", cfg.system_instruction)

        # Simulate server rejecting language_codes / speech language_code on first attempts and succeeding on plain fallback
        seen_configs = []

        class _RejectLangConnect:
            def __call__(self, model, config):
                seen_configs.append(config)

                class CM:
                    async def __aenter__(self_inner):
                        if getattr(config.input_audio_transcription, "language_codes", None):
                            raise RuntimeError("1007 Invalid argument: language_codes unsupported")
                        return _ActionSession([_content(turn_complete=True)])

                    async def __aexit__(self_inner, *a):
                        return None

                return CM()

        client = pytypes.SimpleNamespace(
            aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=_RejectLangConnect())),
            models=pytypes.SimpleNamespace(list=lambda: []),
        )
        cm, _sess, used_model = await v._connect(client, types, ["gemini-3.1-flash-live-preview"])
        await cm.__aexit__(None, None, None)
        self.assertEqual(used_model, "gemini-3.1-flash-live-preview")
        self.assertGreaterEqual(len(seen_configs), 3)
        self.assertEqual(getattr(seen_configs[-1].input_audio_transcription, "language_codes", None), None)

    async def test_live_config_enables_start_of_activity_interrupts_and_falls_back_on_reject(self) -> None:
        v = live.LiveVoice(
            api_key=lambda: "k",
            push_agent=lambda *_a: asyncio.sleep(0),
            call_agent=lambda *_a, **_k: asyncio.sleep(0, result={}),
            emit=lambda _e: None,
            system_prompt=lambda: "You are JARVIS.",
            tools=[],
            run_tool=None,
            save_turn=lambda _c, _u, _r, _l=None: "conv",
            barge_in_mode=lambda: "auto",
        )
        cfg = v._config(types, voice=True, resume=False, steady=True, compression=True)
        self.assertEqual(cfg.realtime_input_config.activity_handling, types.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS)
        self.assertIsNotNone(cfg.realtime_input_config.automatic_activity_detection)

        v_manual = live.LiveVoice(
            api_key=lambda: "k",
            push_agent=lambda *_a: asyncio.sleep(0),
            call_agent=lambda *_a, **_k: asyncio.sleep(0, result={}),
            emit=lambda _e: None,
            system_prompt=lambda: "",
            tools=[],
            run_tool=None,
            save_turn=lambda _c, _u, _r, _l=None: "conv",
            barge_in_mode=lambda: "manual",
        )
        cfg_m = v_manual._config(types, voice=True, resume=False, steady=True, compression=True)
        self.assertEqual(cfg_m.realtime_input_config.activity_handling, types.ActivityHandling.NO_INTERRUPTION)

        seen_configs = []

        class _RejectStartInterruptConnect:
            def __call__(self, model, config):
                seen_configs.append(config)

                class CM:
                    async def __aenter__(self_inner):
                        rt = getattr(config, "realtime_input_config", None)
                        if rt and getattr(rt, "activity_handling", None) == types.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS:
                            raise RuntimeError("1007 START_OF_ACTIVITY_INTERRUPTS unsupported")
                        return _ActionSession([_content(turn_complete=True)])

                    async def __aexit__(self_inner, *a):
                        return None

                return CM()

        client = pytypes.SimpleNamespace(
            aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=_RejectStartInterruptConnect())),
            models=pytypes.SimpleNamespace(list=lambda: []),
        )
        cm, _sess, used_model = await v._connect(client, types, ["gemini-3.1-flash-live-preview"])
        await cm.__aexit__(None, None, None)
        self.assertEqual(used_model, "gemini-3.1-flash-live-preview")
        self.assertGreaterEqual(len(seen_configs), 2)
        self.assertIsNone(seen_configs[-1].realtime_input_config)


class Phase12WebAudioFullDuplexTests(unittest.TestCase):
    def test_full_duplex_web_audio_ws_streams_continuous_pcm_and_flushes_on_server_interrupt(self) -> None:
        from starlette.testclient import TestClient
        from jarvis_common import voice_trace
        from jarvis_backend.main import create_app

        sent_to_gemini: list[bytes] = []
        saved_turns: list[tuple[str, str]] = []

        class _FullDuplexSession:
            async def send_realtime_input(self, audio=None, text=None) -> None:
                if audio and getattr(audio, "data", None):
                    sent_to_gemini.append(audio.data)

            async def send_tool_response(self, **_) -> None:
                return None

            async def receive(self):
                # Turn 1: Start greeting audio so FSM enters SPEAKING while mic streams continuously.
                yield _audio_msg(4800)
                yield _content(output_transcription=types.Transcription(text="Good afternoon, sir. Checking systems"))
                await asyncio.sleep(0.15)
                # Server VAD hears "Hello, Jarvis. Am I audible?" mid-reply -> emits server_content.interrupted
                yield _content(interrupted=True)
                yield _content(input_transcription=types.Transcription(text="Hello, Jarvis. Am I audible?"))
                yield _audio_msg(2400)
                yield _content(output_transcription=types.Transcription(text="Yes, loud and clear, sir."))
                yield _content(turn_complete=True)
                await asyncio.sleep(3600)

        with tempfile.TemporaryDirectory() as td, mock.patch.dict("os.environ", {"JARVIS_DATA_DIR": td}):
            try:
                app = create_app(port=8765, token="test-web-audio-tok")
                svc = app.state.services
                svc.settings.set_api_key("gemini", "AIzaDirectWebAudioTestKey")

                sess = _FullDuplexSession()

                class _CM:
                    async def __aenter__(self):
                        return sess

                    async def __aexit__(self, *a):
                        return None

                client = pytypes.SimpleNamespace(
                    aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=lambda model, config: _CM())),
                    models=pytypes.SimpleNamespace(list=lambda: []),
                )
                svc.live.save_turn = lambda _c, u, r, _l=None: (saved_turns.append((u, r)) or "conv-web-duplex")

                with mock.patch("google.genai.Client", return_value=client):
                    with TestClient(app) as http:
                        auth = {"Authorization": "Bearer test-web-audio-tok"}
                        res = http.post("/api/voice/audio-ticket", headers=auth)
                        self.assertEqual(res.status_code, 200)
                        ticket = res.json()["ticket"]

                        with http.websocket_connect("/ws/voice-audio", subprotocols=["jarvis-audio", ticket]) as ws:
                            ws.send_json({
                                "type": "ready",
                                "aec_route": "webrtc_loopback",
                                "sample_rate": 48000,
                                "echo_cancellation": True,
                            })
                            sync_msg = ws.receive_json()
                            self.assertEqual(sync_msg.get("type"), "sync")

                            # Launch Live session over HTTP on TestClient's event loop
                            start_res = http.post("/api/voice/listen", headers=auth)
                            self.assertEqual(start_res.status_code, 200)

                            # Stream non-zero 16 kHz PCM continuously while Turn 1 speaks + interrupts
                            pcm_chunk = b"\x2a\x03" * 320  # 640 B (non-zero 20 ms human speech frame)
                            received_msgs: list[Any] = []
                            ws.send_json({"type": "metrics", "aec_route": "webrtc_loopback", "speaking": True, "mic_rms": 180.5})

                            deadline = time.monotonic() + 5.0
                            saw_flush = False
                            saw_epoch1_audio = False
                            while time.monotonic() < deadline and not (saw_flush and saw_epoch1_audio):
                                ws.send_bytes(pcm_chunk)
                                raw = ws.receive()
                                if "text" in raw and raw["text"]:
                                    msg = json.loads(raw["text"])
                                    received_msgs.append(msg)
                                    if msg.get("type") == "flush" and (msg.get("epoch") or 0) >= 1:
                                        saw_flush = True
                                elif "bytes" in raw and raw["bytes"]:
                                    b = raw["bytes"]
                                    received_msgs.append(("bytes", len(b)))
                                    if len(b) > 8:
                                        ep = int.from_bytes(b[:4], "little")
                                        if ep >= 1:
                                            saw_epoch1_audio = True

                            self.assertTrue(saw_flush, f"Expected immediate flush frame, got {received_msgs}")
                            self.assertTrue(saw_epoch1_audio, f"Expected epoch >= 1 binary PCM frame, got {received_msgs}")

                            # Let Turn 2 complete save_turn cleanly, then assert barged cleared BEFORE stopping
                            for _ in range(30):
                                if any("Yes, loud and clear, sir." in r for _u, r in saved_turns):
                                    break
                                time.sleep(0.05)

                            self.assertFalse(svc.live.fsm.barged)
                            stop_res = http.post("/api/voice/stop", headers=auth)
                            self.assertEqual(stop_res.status_code, 200)
            finally:
                voice_trace.close_trace_handlers()

        # Upstream audio was never masked with zeros while SPEAKING / opening
        self.assertTrue(any(any(chunk) for chunk in sent_to_gemini), "Continuous AEC3 PCM must reach Gemini without mute gate")
        self.assertTrue(
            any("Hello, Jarvis. Am I audible?" in u and "Yes, loud and clear, sir." in r for u, r in saved_turns),
            f"Expected post-interrupt reply saved cleanly, got {saved_turns}",
        )

    def test_no_unprompted_system_status_on_filler_and_explicit_ram_query_succeeds(self) -> None:
        from jarvis_common import voice_trace

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                app, svc = _make_backend_app(td)
                called: list[str] = []

                async def fake_call(action: str, _args=None, timeout: float = 20.0):
                    called.append(action)
                    if action == "system_status":
                        return {"ok": True, "memory": {"used_percent": 83.4}, "cpu_percent": 22.0, "flags": []}
                    if action == "voice_status":
                        return {"piper": False, "missing": ["piper"]}
                    return {}

                svc.bridge.call = fake_call  # type: ignore[assignment]
                svc.bridge.attach(mock.Mock(), {"version": "test"})  # mark bridge connected
                svc.settings.update_profile({"proactive_alerts": True, "voice_enabled": True, "startup_briefing": True})
                try:
                    # 1. Startup briefing suppresses follow-up RAM monitor warnings and instructs Gemini not to repeat metrics
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                        res = await client.post("/api/briefing")
                        self.assertEqual(res.status_code, 200)
                    instr = svc.live.build_system_instruction()
                    self.assertIn("Never call system_status or volunteer CPU, RAM/memory", instr)

                    # Monitor threshold checks across 89% -> 83% while Live active inject nothing and raise no alerts
                    for i in range(8):
                        self.assertEqual(svc.monitor.evaluate({"ram_percent": 89.0}, now=100 + i * 30), [])
                    self.assertEqual(svc.monitor.evaluate({"ram_percent": 83.0}, now=400), [])

                    # 2. Filler utterances like "Okay." or "Ah, okay, okay, okay, okay." must block unprompted system_status
                    called.clear()
                    for phrase in ("Okay.", "Ah, okay, okay, okay, okay.", "Nothing.", ""):
                        svc.live.fsm.note_user_transcript(phrase)
                        svc.live.heard = phrase
                        blk = await svc.live.run_tool("system_status", {})
                        self.assertTrue(blk.get("blocked"), f"Expected block for {phrase!r}, got {blk}")
                        self.assertEqual(blk.get("reason"), "ungrounded_system_status")
                    self.assertEqual(called, [])

                    # 3. Explicit user question "What is my RAM usage?" still succeeds cleanly
                    svc.live.fsm.note_user_transcript("What is my RAM usage?")
                    svc.live.heard = "What is my RAM usage?"
                    ok_res = await svc.live.run_tool("system_status", {})
                    self.assertTrue(ok_res.get("ok"), f"Expected explicit RAM query to run, got {ok_res}")
                    self.assertEqual(called, ["system_status"])
                finally:
                    svc.bridge.detach(svc.bridge.ws)  # type: ignore[arg-type]
                    svc.db.close()
                    voice_trace.close_trace_handlers()

        asyncio.run(_run())

    def test_restart_after_end_call_resets_epoch_and_preserves_playback(self) -> None:
        from starlette.testclient import TestClient
        from jarvis_common import voice_trace
        from jarvis_backend.main import create_app

        session_num = 0
        saved_turns: list[tuple[str, str]] = []

        class _SessionOne:
            async def send_realtime_input(self, audio=None, text=None) -> None:
                return None

            async def send_tool_response(self, **_) -> None:
                return None

            async def receive(self):
                yield _audio_msg(4800)
                yield _content(output_transcription=types.Transcription(text="Session one greeting."))
                await asyncio.sleep(3600)

        class _SessionTwo:
            async def send_realtime_input(self, audio=None, text=None) -> None:
                return None

            async def send_tool_response(self, **_) -> None:
                return None

            async def receive(self):
                yield _content(input_transcription=types.Transcription(text="What is my RAM usage?"))
                yield _audio_msg(4800)
                yield _content(output_transcription=types.Transcription(text="Your RAM usage is 85%, sir."))
                yield _content(turn_complete=True)
                await asyncio.sleep(3600)

        def _connect(model: str, config: object):
            nonlocal session_num
            session_num += 1
            sess = _SessionOne() if session_num == 1 else _SessionTwo()

            class _CM:
                async def __aenter__(self):
                    return sess

                async def __aexit__(self, *a):
                    return None

            return _CM()

        with tempfile.TemporaryDirectory() as td, mock.patch.dict("os.environ", {"JARVIS_DATA_DIR": td}):
            try:
                app = create_app(port=8765, token="test-web-restart-tok")
                svc = app.state.services
                svc.settings.set_api_key("gemini", "AIzaDirectWebRestartKey")
                svc.live.save_turn = lambda _c, u, r, _l=None: (saved_turns.append((u, r)) or "conv-web-restart")

                client = pytypes.SimpleNamespace(
                    aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=_connect)),
                    models=pytypes.SimpleNamespace(list=lambda: []),
                )

                with mock.patch("google.genai.Client", return_value=client):
                    with TestClient(app) as http:
                        auth = {"Authorization": "Bearer test-web-restart-tok"}

                        # Session 1: start -> barge (bumps epoch >= 1) -> End Call (stop)
                        t1 = http.post("/api/voice/audio-ticket", headers=auth).json()["ticket"]
                        with http.websocket_connect("/ws/voice-audio", subprotocols=["jarvis-audio", t1]) as ws1:
                            ws1.send_json({"type": "ready", "aec_route": "webrtc_loopback", "sample_rate": 48000})
                            _ = ws1.receive_json()
                            self.assertEqual(http.post("/api/voice/listen", headers=auth).status_code, 200)
                            deadline = time.monotonic() + 3.0
                            while time.monotonic() < deadline and svc.live.turns == 0:
                                raw = ws1.receive()
                                if "bytes" in raw and raw["bytes"]:
                                    break
                            self.assertEqual(http.post("/api/voice/barge", headers=auth).status_code, 200)
                            self.assertEqual(http.post("/api/voice/stop", headers=auth).status_code, 200)
                            for _ in range(40):
                                if not svc.live.active:
                                    break
                                time.sleep(0.025)
                        self.assertGreaterEqual(svc.live.fsm.epoch, 1)

                        # Session 2: attach WebView2 audio BEFORE /api/voice/listen starts Session 2
                        # (matches live logs where WS attach precedes live.start() by milliseconds).
                        t2 = http.post("/api/voice/audio-ticket", headers=auth).json()["ticket"]
                        with http.websocket_connect("/ws/voice-audio", subprotocols=["jarvis-audio", t2]) as ws2:
                            ws2.send_json({"type": "ready", "aec_route": "webrtc_loopback", "sample_rate": 48000})
                            attach_sync = ws2.receive_json()
                            self.assertEqual(attach_sync.get("type"), "sync")
                            self.assertEqual(attach_sync.get("epoch"), 0)
                            self.assertTrue(attach_sync.get("reset"), f"Pre-start attach must reset worklet minEpoch: {attach_sync}")

                            self.assertEqual(http.post("/api/voice/listen", headers=auth).status_code, 200)
                            saw_ready_reset_sync = False
                            saw_epoch0_audio = False
                            saw_unexpected_stop = False
                            deadline = time.monotonic() + 5.0
                            while time.monotonic() < deadline and not (saw_ready_reset_sync and saw_epoch0_audio):
                                ws2.send_bytes(b"\x10\x02" * 320)
                                raw = ws2.receive()
                                if "text" in raw and raw["text"]:
                                    msg = json.loads(raw["text"])
                                    if msg.get("type") == "sync" and msg.get("reason") == "session_ready":
                                        saw_ready_reset_sync = (msg.get("epoch") == 0 and bool(msg.get("reset")))
                                    elif msg.get("type") == "stop":
                                        saw_unexpected_stop = True
                                elif "bytes" in raw and raw["bytes"]:
                                    b = raw["bytes"]
                                    if len(b) > 8 and int.from_bytes(b[:4], "little") == 0:
                                        saw_epoch0_audio = True

                            self.assertFalse(saw_unexpected_stop, "Previous session cleanup must never stop Session 2 WS")
                            self.assertTrue(saw_ready_reset_sync, "Session 2 ready sync must reset minEpoch to 0")
                            self.assertTrue(saw_epoch0_audio, "Session 2 outbound PCM must arrive at epoch=0")
                            ws2.send_json({
                                "type": "metrics",
                                "aec_route": "webrtc_loopback",
                                "speaking": False,
                                "mic_rms": 90.0,
                                "ctx_state": "running",
                                "sink_paused": False,
                                "ice_state": "connected",
                                "rx_audio_bytes": 4800,
                                "dropped_audio_packets": 0,
                            })
                            ws2.send_json({"type": "sink_error", "reason": "ice_disconnected", "aec_route": "audio_element_fallback"})
                            self.assertEqual(http.post("/api/voice/stop", headers=auth).status_code, 200)

                trace_path = Path(td) / "logs" / "backend-voice-trace.jsonl"
                lines = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertTrue(any(e.get("stage") == "web_audio_sink_error" for e in lines))
                self.assertTrue(
                    any(e.get("stage") == "web_audio_metrics" and e.get("data", {}).get("rx_audio_bytes") == 4800 for e in lines),
                )
            finally:
                voice_trace.close_trace_handlers()

    def test_speaker_sink_missing_logs_trace_and_emits_audio_warning(self) -> None:
        from jarvis_common import voice_trace

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td, mock.patch.dict("os.environ", {"JARVIS_DATA_DIR": td}):
                try:
                    emitted: list[dict] = []
                    pushed_agent: list[dict] = []

                    class _Sess:
                        async def send_realtime_input(self, **_kw) -> None:
                            return None

                        async def send_tool_response(self, **_kw) -> None:
                            return None

                        async def receive(self):
                            yield _audio_msg(4800)
                            yield _audio_msg(4800)
                            yield _content(output_transcription=types.Transcription(text="Your RAM usage is 85%."))
                            yield _content(turn_complete=True)
                            await asyncio.sleep(3600)

                    class _CM:
                        async def __aenter__(self):
                            return _Sess()

                        async def __aexit__(self, *a):
                            return None

                    client = pytypes.SimpleNamespace(
                        aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=lambda model, config: _CM())),
                        models=pytypes.SimpleNamespace(list=lambda: []),
                    )

                    async def _push(msg: dict) -> None:
                        pushed_agent.append(msg)

                    async def _call(_action: str, _args=None, timeout: float = 10.0):
                        return {"ok": True}

                    lv = live.LiveVoice(
                        api_key=lambda: "AIzaSinkMissingTest",
                        push_agent=_push,
                        call_agent=_call,
                        emit=emitted.append,
                        system_prompt=lambda: "Prompt",
                        tools=[],
                        run_tool=lambda *_a, **_kw: asyncio.sleep(0, result={}),
                        save_turn=lambda _c, _u, _r, _l=None: "conv-missing",
                        has_agent_sink=lambda: False,
                    )
                    with mock.patch("google.genai.Client", return_value=client):
                        await lv.start("mic", wait=True)
                        for _ in range(40):
                            if lv.turns >= 1:
                                break
                            await asyncio.sleep(0.025)
                        await lv.stop()
                        if lv._task:
                            await lv._task

                    self.assertEqual([m for m in pushed_agent if m.get("type") == "speaker"], [])
                    warnings = [e for e in emitted if e.get("event") == "audio_warning"]
                    self.assertEqual(len(warnings), 1, f"Expected single audio_warning for missing sink turn, got {warnings}")
                    trace_path = Path(td) / "logs" / "backend-voice-trace.jsonl"
                    events = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines() if line.strip()]
                    missing_traces = [e for e in events if e.get("stage") == "speaker_sink_missing"]
                    self.assertEqual(len(missing_traces), 1, f"Expected single speaker_sink_missing trace, got {missing_traces}")
                finally:
                    voice_trace.close_trace_handlers()

        asyncio.run(_run())

    def test_startup_briefing_burst_and_mid_attach_sync_order(self) -> None:
        from jarvis_common import voice_trace

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td, mock.patch.dict("os.environ", {"JARVIS_DATA_DIR": td}):
                try:
                    sent_ws_frames: list[tuple[str, object]] = []
                    pushed_agent: list[dict] = []
                    live_mic_calls: list[dict] = []
                    ready_to_stream = asyncio.Event()

                    class _FakeWS:
                        async def send_json(self, data: dict) -> None:
                            sent_ws_frames.append(("json", dict(data)))

                        async def send_bytes(self, data: bytes) -> None:
                            sent_ws_frames.append(("bytes", len(data) - 8))

                    class _BurstSession:
                        async def send_realtime_input(self, **_kw) -> None:
                            return None

                        async def send_tool_response(self, **_kw) -> None:
                            return None

                        async def receive(self):
                            # Wait until fake WS attaches mid-handshake, then burst 16s (768,000 B) fast.
                            await ready_to_stream.wait()
                            # Tiny 2-byte first chunk just like live Gemini trace + 16 x 48,000 B burst
                            yield _audio_msg(2)
                            for _ in range(16):
                                yield _audio_msg(48000)
                            yield _content(output_transcription=types.Transcription(text="Good morning, sir. All 16 seconds delivered."))
                            yield _content(turn_complete=True)
                            await asyncio.sleep(3600)

                    class _CM:
                        async def __aenter__(self):
                            return _BurstSession()

                        async def __aexit__(self, *a):
                            return None

                    client = pytypes.SimpleNamespace(
                        aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=lambda model, config: _CM())),
                        models=pytypes.SimpleNamespace(list=lambda: []),
                    )

                    async def _push(msg: dict) -> None:
                        pushed_agent.append(msg)

                    async def _call(action: str, args=None, timeout: float = 10.0):
                        if action == "live_mic":
                            live_mic_calls.append(dict(args or {}))
                            if args and args.get("on") is False:
                                # Simulate 200ms agent round-trip while Turn 1 burst begins
                                ready_to_stream.set()
                                await asyncio.sleep(0.2)
                        return {"ok": True}

                    lv = live.LiveVoice(
                        api_key=lambda: "AIzaBriefingBurstTest",
                        push_agent=_push,
                        call_agent=_call,
                        emit=lambda _e: None,
                        system_prompt=lambda: "Prompt",
                        tools=[],
                        run_tool=lambda *_a, **_kw: asyncio.sleep(0, result={}),
                        save_turn=lambda _c, _u, _r, _l=None: "conv-burst",
                        has_agent_sink=lambda: True,
                    )
                    with mock.patch("google.genai.Client", return_value=client):
                        await lv.start("briefing", opening="Deliver briefing.", label="Start-up briefing", wait=True)
                        fake_ws = _FakeWS()
                        await lv.attach_web_audio(fake_ws, {"aec_route": "webrtc_loopback", "sample_rate": 48000})
                        for _ in range(80):
                            if lv.turns >= 1:
                                break
                            await asyncio.sleep(0.025)
                        await lv.stop()
                        if lv._task:
                            await lv._task

                    # 1. First message sent on attached WS MUST be attach sync BEFORE any PCM bytes,
                    #    and MUST have reset=False because run_active is already true!
                    self.assertGreater(len(sent_ws_frames), 2)
                    first_kind, first_payload = sent_ws_frames[0]
                    self.assertEqual(first_kind, "json")
                    assert isinstance(first_payload, dict)
                    self.assertEqual(first_payload.get("type"), "sync")
                    self.assertFalse(first_payload.get("reset"), f"Active-session attach must NOT wipe Turn 1 buffer: {first_payload}")

                    # No sync with reset=True ever arrived after outbound PCM started
                    seen_audio = False
                    total_pcm_bytes = 0
                    for kind, payload in sent_ws_frames:
                        if kind == "bytes":
                            seen_audio = True
                            total_pcm_bytes += int(payload)  # type: ignore[arg-type]
                        elif kind == "json" and isinstance(payload, dict) and payload.get("type") == "sync" and seen_audio:
                            self.assertFalse(payload.get("reset"), f"Post-audio sync must never reset queue: {payload}")

                    # All 2 + 16 * 48,000 = 768,002 bytes delivered over WS without losing a chunk to agent fallback
                    self.assertEqual(total_pcm_bytes, 768002)
                finally:
                    voice_trace.close_trace_handlers()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main(verbosity=2)
