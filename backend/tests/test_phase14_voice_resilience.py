"""Phase 14 tests: decoupled local audio plane, upstream hot-swap resilience, and non-blocking audio pump."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import types as pytypes
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

from google.genai import types  # noqa: E402
from jarvis_common import voice_trace  # noqa: E402
from jarvis_backend import live  # noqa: E402
from jarvis_backend.main import create_app  # noqa: E402


def _content(**kw) -> types.LiveServerMessage:
    return types.LiveServerMessage(server_content=types.LiveServerContent(**kw))


def _audio_msg(nbytes: int) -> types.LiveServerMessage:
    return types.LiveServerMessage(
        server_content=types.LiveServerContent(
            model_turn=types.Content(
                parts=[types.Part(inline_data=types.Blob(data=b"\x10\x00" * (nbytes // 2), mime_type="audio/pcm;rate=24000"))]
            )
        )
    )


class _ScriptSession:
    def __init__(self, script: list, *, on_audio=None, hold_after_script: float = 3600.0) -> None:
        self.script = list(script)
        self.on_audio = on_audio
        self.hold_after_script = hold_after_script
        self.audio_pkts: list[bytes] = []
        self.tool_responses: list = []

    async def send_realtime_input(self, audio=None, text=None) -> None:
        if audio and getattr(audio, "data", None):
            self.audio_pkts.append(audio.data)
            if self.on_audio:
                self.on_audio(audio.data)

    async def send_tool_response(self, **kw) -> None:
        self.tool_responses.append(kw)

    async def receive(self):
        for item in self.script:
            await asyncio.sleep(0.01)
            if isinstance(item, BaseException):
                raise item
            yield item
        await asyncio.sleep(self.hold_after_script)


class _Pool:
    def __init__(self, sessions: list[_ScriptSession]) -> None:
        self.sessions = list(sessions)
        self.configs: list = []

    def __call__(self, model, config):
        self.configs.append(config)
        sess = self.sessions.pop(0)

        class _CM:
            async def __aenter__(self_inner):
                return sess

            async def __aexit__(self_inner, *a):
                return None

        return _CM()


class Phase14VoiceResilienceTests(unittest.IsolatedAsyncioTestCase):
    async def test_upstream_hot_swap_preserves_local_audio_and_resets_generation(self) -> None:
        ws_json: list[dict] = []
        ws_bytes: list[tuple[int, int]] = []

        class _FakeWebWs:
            async def send_json(self, msg: dict) -> None:
                ws_json.append(dict(msg))

            async def send_bytes(self, data: bytes) -> None:
                epoch = int.from_bytes(data[:4], "little")
                ws_bytes.append((epoch, len(data) - 8))

        sessions = [
            _ScriptSession([
                types.LiveServerMessage(session_resumption_update=types.LiveServerSessionResumptionUpdate(new_handle="h1", resumable=True)),
                _content(input_transcription=types.Transcription(text="hello")),
                _audio_msg(4800),
                _content(output_transcription=types.Transcription(text="hi there")),
                _content(turn_complete=True),
                RuntimeError("1006 abnormal drop"),
            ]),
            _ScriptSession([
                _audio_msg(4800),
                _content(output_transcription=types.Transcription(text="back after 1011")),
                _content(turn_complete=True),
                RuntimeError("1011 keepalive timeout"),
            ]),
            _ScriptSession([
                _content(input_transcription=types.Transcription(text="still here")),
                _audio_msg(9600),
                _content(output_transcription=types.Transcription(text="yes sir, crystal clear")),
                _content(turn_complete=True),
            ]),
        ]
        pool = _Pool(sessions)
        client = pytypes.SimpleNamespace(
            aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=pool)),
            models=pytypes.SimpleNamespace(list=lambda: []),
        )
        orig_wait_for = asyncio.wait_for

        async def fast_backoff(coro, timeout=None, **kw):
            if timeout in (1.0, 2.0, 4.0):
                timeout = 0.01
            return await orig_wait_for(coro, timeout=timeout, **kw)

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            voice_trace.close_trace_handlers()
            try:
                v = live.LiveVoice(
                    api_key=lambda: "AIzaPhase14HotSwap",
                    push_agent=lambda *_a: asyncio.sleep(0),
                    call_agent=lambda *_a, **_k: asyncio.sleep(0, result={}),
                    emit=lambda _e: None,
                    system_prompt=lambda: "Prompt",
                    tools=[],
                    run_tool=None,
                    save_turn=lambda *_a: "conv-14",
                )
                with (
                    mock.patch("google.genai.Client", return_value=client),
                    mock.patch.object(live, "IDLE_S", 0.25),
                    mock.patch.object(live.asyncio, "wait_for", side_effect=fast_backoff),
                ):
                    await v.start("button", wait=True)
                    await v.attach_web_audio(_FakeWebWs(), {"aec_route": "webrtc_loopback", "sample_rate": 48000})
                    await asyncio.wait_for(v._task, 10)

                # Local audio WS must NOT receive "stop" during upstream reconnects — only once on final shutdown
                stops = [m for m in ws_json if m.get("type") == "stop"]
                self.assertEqual(len(stops), 1)
                self.assertEqual(stops[0].get("reason"), "session_end")

                reconn_syncs = [m for m in ws_json if m.get("type") == "sync" and m.get("reason") == "reconnected"]
                self.assertEqual(len(reconn_syncs), 2)
                self.assertTrue(all(m.get("authoritative") is True and m.get("reset") is False for m in reconn_syncs))
                final_gen = reconn_syncs[-1]["generation"]
                self.assertIn((final_gen, 9600), ws_bytes)

                traces = voice_trace.read_voice_trace(200)
                summaries = [t for t in traces if t["stage"] == "voice_drop_summary"]
                self.assertEqual(len(summaries), 2)
                self.assertEqual([s["data"]["close_code"] for s in summaries], [1006, 1011])
                self.assertEqual([s["data"]["layer"] for s in summaries], ["upstream_gemini", "upstream_gemini"])
            finally:
                voice_trace.close_trace_handlers()

    async def test_consecutive_failures_reset_after_healthy_turns_and_trip_at_5(self) -> None:
        # Part A: 4 spaced disconnects separated by healthy turns stay alive cleanly
        spaced_sessions: list[_ScriptSession] = []
        for idx in range(5):
            msgs = [
                _content(input_transcription=types.Transcription(text=f"turn {idx}")),
                _audio_msg(4800),
                _content(output_transcription=types.Transcription(text=f"reply {idx}")),
                _content(turn_complete=True),
            ]
            if idx < 4:
                msgs.append(RuntimeError(f"1006 spaced drop {idx}"))
            spaced_sessions.append(_ScriptSession(msgs))
        pool_a = _Pool(spaced_sessions)
        client_a = pytypes.SimpleNamespace(
            aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=pool_a)),
            models=pytypes.SimpleNamespace(list=lambda: []),
        )
        events_a: list[dict] = []
        orig_wait_for = asyncio.wait_for

        async def fast_backoff(coro, timeout=None, **kw):
            if timeout in (1.0, 2.0, 4.0):
                timeout = 0.01
            return await orig_wait_for(coro, timeout=timeout, **kw)

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            voice_trace.close_trace_handlers()
            try:
                v = live.LiveVoice(
                    api_key=lambda: "AIzaPhase14Spaced",
                    push_agent=lambda *_a: asyncio.sleep(0),
                    call_agent=lambda *_a, **_k: asyncio.sleep(0, result={}),
                    emit=events_a.append,
                    system_prompt=lambda: "Prompt",
                    tools=[],
                    run_tool=None,
                    save_turn=lambda *_a: "conv-spaced",
                )
                with (
                    mock.patch("google.genai.Client", return_value=client_a),
                    mock.patch.object(live, "IDLE_S", 0.25),
                    mock.patch.object(live.asyncio, "wait_for", side_effect=fast_backoff),
                ):
                    await v.start("button", wait=True)
                    await asyncio.wait_for(v._task, 10)
                self.assertEqual(v.turns, 5)
                self.assertNotIn("error", [e["event"] for e in events_a])

                # Part B: 5 consecutive back-to-back drops with 0 healthy turns trips hard breaker at 5
                consecutive_sessions = [_ScriptSession([RuntimeError("1006 back-to-back")]) for _ in range(6)]
                pool_b = _Pool(consecutive_sessions)
                client_b = pytypes.SimpleNamespace(
                    aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=pool_b)),
                    models=pytypes.SimpleNamespace(list=lambda: []),
                )
                events_b: list[dict] = []
                v2 = live.LiveVoice(
                    api_key=lambda: "AIzaPhase14Consec",
                    push_agent=lambda *_a: asyncio.sleep(0),
                    call_agent=lambda *_a, **_k: asyncio.sleep(0, result={}),
                    emit=events_b.append,
                    system_prompt=lambda: "Prompt",
                    tools=[],
                    run_tool=None,
                    save_turn=lambda *_a: "conv-consec",
                )
                with (
                    mock.patch("google.genai.Client", return_value=client_b),
                    mock.patch.object(live.asyncio, "wait_for", side_effect=fast_backoff),
                ):
                    await v2.start("button", wait=True)
                    await asyncio.wait_for(v2._task, 10)
                self.assertEqual(len(pool_b.configs), 6)  # 1 initial + 5 reconnect attempts
                self.assertEqual([e["event"] for e in events_b if e["event"] in ("error", "live_end")][-2:], ["error", "live_end"])
                traces = voice_trace.read_voice_trace(100)
                exhaust = [t for t in traces if t["stage"] == "voice_drop_summary" and t["data"].get("reason") == "reconnect_budget_exhausted"]
                self.assertTrue(exhaust)
            finally:
                voice_trace.close_trace_handlers()

    async def test_go_away_rollover_during_silence_and_compression_config(self) -> None:
        v = live.LiveVoice(
            api_key=lambda: "AIzaPhase14Comp",
            push_agent=lambda *_a: asyncio.sleep(0),
            call_agent=lambda *_a, **_k: asyncio.sleep(0, result={}),
            emit=lambda _e: None,
            system_prompt=lambda: "Prompt",
            tools=[],
            run_tool=None,
            save_turn=lambda *_a: "conv",
        )
        cfg_on = v._config(types, True, resume=False, steady=True, compression=True)
        self.assertIsNotNone(cfg_on.context_window_compression)
        self.assertIsNotNone(cfg_on.context_window_compression.sliding_window)
        cfg_off = v._config(types, True, resume=False, steady=True, compression=False)
        self.assertIsNone(cfg_off.context_window_compression)

        # go_away arrives during silent wait after turn completes; rolls over seamlessly with resumption handle
        sessions = [
            _ScriptSession([
                types.LiveServerMessage(session_resumption_update=types.LiveServerSessionResumptionUpdate(new_handle="h-go", resumable=True)),
                _content(input_transcription=types.Transcription(text="hello")),
                _content(output_transcription=types.Transcription(text="hi")),
                _content(turn_complete=True),
                types.LiveServerMessage(go_away=types.LiveServerGoAway(time_left="40s")),
            ]),
            _ScriptSession([
                _content(input_transcription=types.Transcription(text="still open")),
                _content(output_transcription=types.Transcription(text="always ready")),
                _content(turn_complete=True),
            ]),
        ]
        pool = _Pool(sessions)
        client = pytypes.SimpleNamespace(
            aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=pool)),
            models=pytypes.SimpleNamespace(list=lambda: []),
        )
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            voice_trace.close_trace_handlers()
            try:
                with mock.patch("google.genai.Client", return_value=client), mock.patch.object(live, "IDLE_S", 0.25):
                    await v.start("button", wait=True)
                    await asyncio.wait_for(v._task, 10)
                self.assertEqual(v.turns, 2)
                self.assertEqual(pool.configs[1].session_resumption.handle, "h-go")
            finally:
                voice_trace.close_trace_handlers()

    async def test_quiet_pause_over_60s_stays_alive(self) -> None:
        import time as _real_time

        self.assertGreaterEqual(live.IDLE_S, 120.0)
        delta = {"sec": 0.0}
        real_mono = _real_time.monotonic
        sess = _ScriptSession([_content(turn_complete=True)])
        pool = _Pool([sess])
        client = pytypes.SimpleNamespace(
            aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=pool)),
            models=pytypes.SimpleNamespace(list=lambda: []),
        )
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            voice_trace.close_trace_handlers()
            try:
                v = live.LiveVoice(
                    api_key=lambda: "AIzaPhase14Quiet",
                    push_agent=lambda *_a: asyncio.sleep(0),
                    call_agent=lambda *_a, **_k: asyncio.sleep(0, result={}),
                    emit=lambda _e: None,
                    system_prompt=lambda: "Prompt",
                    tools=[],
                    run_tool=None,
                    save_turn=lambda *_a: "conv-quiet",
                )
                with (
                    mock.patch("google.genai.Client", return_value=client),
                    mock.patch.object(live.time, "monotonic", side_effect=lambda: real_mono() + delta["sec"]),
                ):
                    await v.start("button", wait=True)
                    await asyncio.sleep(0.08)
                    # Advance simulated wall-monotonic clock by >60s of silence (< 120s default IDLE_S) -> watch() stays alive
                    delta["sec"] = 70.0
                    await asyncio.sleep(0.5)
                    self.assertTrue(v.active)
                    await v.stop()
                    await asyncio.wait_for(v._task, 5)
            finally:
                voice_trace.close_trace_handlers()

    async def test_drop_oldest_mic_queue_and_nonblocking_tools(self) -> None:
        tool_started = asyncio.Event()
        release_tool = asyncio.Event()
        rx_audio: list[bytes] = []

        async def slow_tool(name: str, args: dict):
            tool_started.set()
            await release_tool.wait()
            return {"ok": True}

        sess = _ScriptSession([
            types.LiveServerMessage(tool_call=types.LiveServerToolCall(function_calls=[types.FunctionCall(id="c1", name="system_status", args={})])),
            _content(output_transcription=types.Transcription(text="All good.")),
            _content(turn_complete=True),
        ], on_audio=rx_audio.append)
        pool = _Pool([sess])
        client = pytypes.SimpleNamespace(
            aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=pool)),
            models=pytypes.SimpleNamespace(list=lambda: []),
        )

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            voice_trace.close_trace_handlers()
            try:
                v = live.LiveVoice(
                    api_key=lambda: "AIzaPhase14Queue",
                    push_agent=lambda *_a: asyncio.sleep(0),
                    call_agent=lambda *_a, **_k: asyncio.sleep(0, result={}),
                    emit=lambda _e: None,
                    system_prompt=lambda: "Prompt",
                    tools=[],
                    run_tool=slow_tool,
                    save_turn=lambda *_a: "conv-q",
                )
                # Drop-oldest unit check on _mic queue (maxsize == 25)
                self.assertEqual(v._mic.maxsize, 25)
                v._task = asyncio.create_task(asyncio.sleep(10))
                for i in range(40):
                    v.feed_pcm(i.to_bytes(2, "little") * 320)
                self.assertEqual(v._mic.qsize(), 25)
                items = [v._mic.get_nowait()[:2] for _ in range(25)]
                self.assertEqual([int.from_bytes(x, "little") for x in items], list(range(15, 40)))
                v._task.cancel()
                try:
                    await v._task
                except asyncio.CancelledError:
                    pass
                v._task = None

                # Verify mic frames stream upstream even while slow_tool is blocked
                with mock.patch("google.genai.Client", return_value=client):
                    await v.start("button", wait=True)
                    await asyncio.wait_for(tool_started.wait(), 2.0)
                    v.feed_pcm(b"\x55\x00" * 320)
                    for _ in range(20):
                        if rx_audio:
                            break
                        await asyncio.sleep(0.02)
                    self.assertTrue(rx_audio, "Mic audio must keep flowing while tool runs asynchronously")
                    release_tool.set()
                    await asyncio.sleep(0.08)
                    await v.stop()
                    await asyncio.wait_for(v._task, 5)
            finally:
                voice_trace.close_trace_handlers()

    def test_ws_voice_audio_ping_pong_and_detach_summary(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            app = create_app(port=0, token="phase14-ws-tok")
            svc = app.state.services
            auth = {"Authorization": "Bearer phase14-ws-tok"}
            svc.live.active  # ensure live initialized
            svc.live._started_mono = 1.0
            svc.live._task = mock.MagicMock()
            svc.live._task.done.return_value = False
            svc.live._stop.clear()
            try:
                with TestClient(app) as http:
                    with http.websocket_connect("/ws/voice-audio", headers=auth) as ws:
                        ws.send_json({"type": "ready", "aec_route": "webrtc_loopback", "sample_rate": 48000})
                        sync_msg = ws.receive_json()
                        self.assertEqual(sync_msg["type"], "sync")
                        ws.send_json({"type": "ping", "ts": 987.5})
                        pong_msg = ws.receive_json()
                        self.assertEqual(pong_msg, {"type": "pong", "ts": 987.5})
                        ws.send_json({"type": "metrics", "aec_route": "webrtc_loopback", "ctx_state": "running", "rx_audio_bytes": 4800, "samples_played": 2400})
                        ws.send_json({"type": "aec_route", "aec_route": "ctx_destination_fallback", "reason": "playback_stalled_failover"})
                        ws.send_json({"type": "ping", "ts": 999.0})
                        self.assertEqual(ws.receive_json()["ts"], 999.0)
                        self.assertEqual(svc.live._web_meta.get("aec_route"), "ctx_destination_fallback")
                traces = voice_trace.read_voice_trace(100)
                detach_summaries = [t for t in traces if t["stage"] == "voice_drop_summary" and t["data"].get("layer") == "local_web_audio"]
                self.assertTrue(detach_summaries)
                self.assertTrue(any(t["stage"] == "web_audio_aec_route" and t["data"].get("aec_route") == "ctx_destination_fallback" for t in traces))
            finally:
                svc.live._task = None
                svc.db.close()
                voice_trace.close_trace_handlers()


def _rms_frame(rms: int, tag: int = 0) -> bytes:
    """Return a 20 ms (640 B) 16 kHz mono int16 PCM frame with exact given RMS amplitude."""
    import struct

    amp = int(rms)
    samples = []
    for i in range(320):
        # Flip sign deterministically; optionally vary a single pair minimally when tagging pre-roll order.
        v = amp if (i % 2 == 0) else -amp
        if i < 2 and tag:
            v = v + tag if v >= 0 else v - tag
        samples.append(max(-32767, min(32767, v)))
    return struct.pack("<320h", *samples)


class AdaptiveMicGateTests(unittest.TestCase):
    def test_sustained_room_fan_noise_stays_digital_zero(self) -> None:
        gate = live.AdaptiveMicGate()
        t = 100.0
        for idx in range(3000):  # 60 seconds @ 20 ms/frame
            noise_rms = 50 + (idx % 71)  # 50..120 RMS room/fan noise
            out, events = gate.process(_rms_frame(noise_rms), speaking=False, aec_route="webrtc_loopback", now=t)
            t += 0.02
            self.assertEqual(len(out), 640)
            self.assertFalse(any(out), f"Expected digital zero on noise frame {idx} (rms={noise_rms})")
            self.assertEqual(events, [])
        self.assertEqual(gate.open_count, 0)
        self.assertFalse(gate.is_open)

    def test_single_20ms_click_is_rejected(self) -> None:
        gate = live.AdaptiveMicGate()
        t = 200.0
        for _ in range(10):
            out, events = gate.process(_rms_frame(70), speaking=False, now=t)
            t += 0.02
            self.assertFalse(any(out))
            self.assertEqual(events, [])
        # Single 20 ms 600 RMS transient click (less than 40 ms / 2-frame debounce)
        click_out, click_events = gate.process(_rms_frame(600), speaking=False, now=t)
        t += 0.02
        self.assertFalse(any(click_out))
        self.assertEqual(click_events, [])
        for _ in range(10):
            out, events = gate.process(_rms_frame(70), speaking=False, now=t)
            t += 0.02
            self.assertFalse(any(out))
            self.assertEqual(events, [])
        self.assertEqual(gate.open_count, 0)

    def test_speech_opens_gate_flushes_160ms_preroll_and_holds_300ms_pause(self) -> None:
        gate = live.AdaptiveMicGate()
        t = 300.0
        preroll = [_rms_frame(60, tag=i + 1) for i in range(10)]
        for frame in preroll:
            out, events = gate.process(frame, speaking=False, now=t)
            t += 0.02
            self.assertFalse(any(out))
            self.assertEqual(events, [])

        s0 = _rms_frame(470, tag=50)
        s1 = _rms_frame(470, tag=51)
        out0, ev0 = gate.process(s0, speaking=False, now=t)
        t += 0.02
        self.assertFalse(any(out0))
        self.assertEqual(ev0, [])

        # Second 450+ RMS frame meets 40 ms debounce -> opens and flushes 160 ms (8-frame) pre-roll in order + s0 + s1
        out1, ev1 = gate.process(s1, speaking=False, now=t)
        t += 0.02
        self.assertTrue(gate.is_open)
        self.assertEqual(gate.open_count, 1)
        self.assertEqual([e[0] for e in ev1], ["mic_gate_open"])
        expected = b"".join(preroll[-8:] + [s0, s1])
        self.assertEqual(len(out1), 10 * 640)
        self.assertEqual(out1, expected)

        # Hold across a 300 ms quiet pause (15 frames < 800 ms hangover)
        for _ in range(15):
            pause_frame = _rms_frame(65)
            out_p, ev_p = gate.process(pause_frame, speaking=False, now=t)
            t += 0.02
            self.assertTrue(gate.is_open)
            self.assertEqual(out_p, pause_frame)
            self.assertEqual(ev_p, [])

        # Resume speech, then go silent > 800 ms so gate closes cleanly
        _, ev_res = gate.process(_rms_frame(470), speaking=False, now=t)
        t += 0.02
        self.assertEqual(ev_res, [])
        closed_ev: list[str] = []
        for _ in range(45):  # 900 ms
            out_q, ev_q = gate.process(_rms_frame(60), speaking=False, now=t)
            t += 0.02
            for st, _ in ev_q:
                closed_ev.append(st)
            if not gate.is_open:
                self.assertFalse(any(out_q))
        self.assertFalse(gate.is_open)
        self.assertEqual(closed_ev, ["mic_gate_close"])

    def test_speaking_mode_echo_gating_vs_webrtc_barge_in(self) -> None:
        gate = live.AdaptiveMicGate()
        t = 400.0
        # 1) Residual echo (150-300 RMS) during SPEAKING on webrtc_loopback stays digital zero
        for idx in range(25):
            echo = _rms_frame(150 + (idx % 3) * 75)  # 150, 225, 300 RMS
            out, events = gate.process(echo, speaking=True, aec_route="webrtc_loopback", now=t)
            t += 0.02
            self.assertFalse(any(out))
            self.assertEqual(events, [])
        self.assertEqual(gate.open_count, 0)

        # 2) Strong user barge-in (>= 500 RMS for >= 80 ms / 4 frames) on webrtc_loopback opens gate
        barge_opened = False
        for i in range(4):
            out, events = gate.process(_rms_frame(550, tag=10 + i), speaking=True, aec_route="webrtc_loopback", now=t)
            t += 0.02
            if events:
                self.assertEqual(events[0][0], "mic_gate_open")
                barge_opened = True
            if i < 3:
                self.assertFalse(any(out))
        self.assertTrue(barge_opened)
        self.assertTrue(gate.is_open)

        # 3) Degraded route (ctx_destination_fallback) during SPEAKING strictly forces digital zero even on high RMS
        closed_on_degrade: list[str] = []
        for rms_val in (900, 1200, 1600, 2000, 1500):
            out, events = gate.process(_rms_frame(rms_val), speaking=True, aec_route="ctx_destination_fallback", now=t)
            t += 0.02
            self.assertFalse(any(out))
            closed_on_degrade.extend(st for st, _ in events)
        self.assertFalse(gate.is_open)
        self.assertEqual(closed_on_degrade, ["mic_gate_close"])

    def test_live_instruction_forbids_apology_loops(self) -> None:
        prompt = live.format_live_instruction("Base prompt", language="en")
        self.assertIn("Never loop apologies", prompt)
        self.assertIn("stay completely silent", prompt)


if __name__ == "__main__":
    unittest.main(verbosity=2)
