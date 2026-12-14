"""Live voice: a connection Google drops mid-reply is reopened and the conversation carries on."""
from __future__ import annotations

import asyncio
import sys
import types as pytypes
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

from google.genai import types  # noqa: E402

from jarvis_backend import live  # noqa: E402


def content(**kw) -> types.LiveServerMessage:
    return types.LiveServerMessage(server_content=types.LiveServerContent(**kw))


class FakeSession:
    def __init__(self, script: list, fail: Exception | None) -> None:
        self.script, self.fail, self.texts = script, fail, []

    async def send_realtime_input(self, audio=None, text=None) -> None:
        if text:
            self.texts.append(text)

    async def send_tool_response(self, **_) -> None:
        pass

    async def receive(self):
        for m in self.script:
            await asyncio.sleep(0.01)
            yield m
        if self.fail:
            raise self.fail
        await asyncio.sleep(3600)


class FakeConnect:
    def __init__(self, sessions: list[FakeSession]) -> None:
        self.sessions, self.configs = sessions, []

    def __call__(self, model, config):
        self.configs.append(config)
        session = self.sessions.pop(0)

        class CM:
            async def __aenter__(self_inner):
                return session

            async def __aexit__(self_inner, *a):
                return None

        return CM()


class Reconnect(unittest.IsolatedAsyncioTestCase):
    async def test_drop_mid_reply_reconnects_and_finishes(self) -> None:
        first = FakeSession([
            types.LiveServerMessage(session_resumption_update=types.LiveServerSessionResumptionUpdate(new_handle="h1", resumable=True)),
            content(output_transcription=types.Transcription(text="Good evening, sir. The system")),
        ], fail=RuntimeError("1006 None. abnormal closure"))
        second = FakeSession([
            content(output_transcription=types.Transcription(text=" is healthy.")),
            content(turn_complete=True),
        ], fail=None)
        connect = FakeConnect([first, second])
        client = pytypes.SimpleNamespace(aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=connect)),
                                         models=pytypes.SimpleNamespace(list=lambda: []))
        events, saved = [], []

        async def push(_):
            pass

        async def call(*a, **k):
            return {}

        v = live.LiveVoice(api_key=lambda: "k", push_agent=push, call_agent=call, emit=events.append,
                           system_prompt=lambda: "", tools=[], run_tool=None,
                           save_turn=lambda c, u, r, label=None: saved.append(r) or "conv")
        with mock.patch("google.genai.Client", return_value=client), mock.patch.object(live, "IDLE_S", 2.0):
            await v.start("button")
            await asyncio.wait_for(v._task, 10)

        self.assertEqual(saved, ["Good evening, sir. The system ...", "is healthy."])
        self.assertEqual(connect.configs[1].session_resumption.handle, "h1")  # resumed, not a fresh conversation
        self.assertIn("Finish what you were saying", second.texts[0])
        names = [e["event"] for e in events]
        self.assertEqual(names.count("live_connecting"), 2)
        self.assertNotIn("error", names)

    async def test_stall_mid_reply_reconnects_without_waiting_for_google(self) -> None:
        stalled = FakeSession([content(output_transcription=types.Transcription(text="Your memory is"))], fail=None)  # then silence
        second = FakeSession([content(turn_complete=True)], fail=None)
        connect = FakeConnect([stalled, second])
        client = pytypes.SimpleNamespace(aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=connect)),
                                         models=pytypes.SimpleNamespace(list=lambda: []))

        async def noop(*a, **k):
            return {}

        saved = []
        v = live.LiveVoice(api_key=lambda: "k", push_agent=noop, call_agent=noop, emit=lambda e: None,
                           system_prompt=lambda: "", tools=[], run_tool=None,
                           save_turn=lambda c, u, r, label=None: saved.append(r) or "conv")
        with mock.patch("google.genai.Client", return_value=client), mock.patch.object(live, "IDLE_S", 2.0), \
                mock.patch.object(live, "STALL_S", 1.0):
            await v.start("button")
            await asyncio.wait_for(v._task, 10)
        self.assertEqual(len(connect.configs), 2)
        self.assertEqual(saved, ["Your memory is ..."])


def audio(n: int) -> types.LiveServerMessage:
    return content(model_turn=types.Content(parts=[types.Part(inline_data=types.Blob(data=bytes(n), mime_type="audio/pcm"))]))


class SlowLine(unittest.IsolatedAsyncioTestCase):
    async def run_reply(self, chunk: int, count: int = 60, ratio: float = live.SLOW_RATIO) -> tuple[list, int]:
        """A reply whose audio arrives in chunk-byte pieces every ~10 ms; returns on_slow calls and connections made."""
        script = [content(input_transcription=types.Transcription(text="what's the weather")),
                  *[audio(chunk) for _ in range(count)], content(turn_complete=True)]
        connect = FakeConnect([FakeSession(script, fail=None), FakeSession([], fail=None)])
        client = pytypes.SimpleNamespace(aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=connect)),
                                         models=pytypes.SimpleNamespace(list=lambda: []))

        async def noop(*a, **k):
            return {}

        calls = []
        v = live.LiveVoice(api_key=lambda: "k", push_agent=noop, call_agent=noop, emit=lambda e: None,
                           system_prompt=lambda: "", tools=[], run_tool=None, save_turn=lambda c, u, r, label=None: "conv",
                           on_slow=lambda *a: calls.append(a))
        with mock.patch("google.genai.Client", return_value=client), mock.patch.object(live, "IDLE_S", 2.0), \
                mock.patch.object(live, "SLOW_CHECK_S", 0.2), mock.patch.object(live, "SLOW_RATIO", ratio):
            await v.start("button")
            await asyncio.wait_for(v._task, 10)
        return calls, len(connect.configs)

    async def test_audio_slower_than_real_time_hands_over_to_offline(self) -> None:
        calls, connections = await self.run_reply(100)  # ~10 KB/s, playing needs 48
        self.assertEqual(len(calls), 1)
        reason, user, acted, origin = calls[0]
        self.assertEqual((user, acted, origin), ("what's the weather", False, "button"))
        self.assertIn("KB/s", reason)
        self.assertEqual(connections, 1)  # no point reconnecting on the same slow line

    async def test_a_fast_line_stays_live(self) -> None:
        # A quarter second of audio per message. The threshold is lowered so that a test machine busy enough to
        # delay each message by a whole second still counts as fast; the slow test above uses the real one.
        calls, _ = await self.run_reply(12000, 20, ratio=0.05)
        self.assertEqual(calls, [])


class Continuity(unittest.IsolatedAsyncioTestCase):
    async def run_session(self, script, label=None, recent="conv-earlier", during=None):
        session = FakeSession(script, fail=None)
        connect = FakeConnect([session])
        client = pytypes.SimpleNamespace(aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=connect)),
                                         models=pytypes.SimpleNamespace(list=lambda: []))
        pushed, saved, asked = [], [], []

        async def push(m):
            pushed.append(m["type"])

        async def call(*a, **k):
            return {}

        def recent_conversation(age):
            asked.append(age)
            return recent

        v = live.LiveVoice(api_key=lambda: "k", push_agent=push, call_agent=call, emit=lambda e: None,
                           system_prompt=lambda: "", tools=[], run_tool=None,
                           save_turn=lambda c, u, r, label=None: saved.append((c, u, r)) or (c or "conv-new"),
                           recent_conversation=recent_conversation)
        with mock.patch("google.genai.Client", return_value=client), mock.patch.object(live, "IDLE_S", 2.0):
            await v.start("wake", label=label)
            if during:
                await during(v)
            await asyncio.wait_for(v._task, 10)
        return v, saved, pushed, connect

    async def test_a_new_session_continues_the_recent_conversation(self) -> None:
        v, saved, _, connect = await self.run_session([
            content(input_transcription=types.Transcription(text="And tomorrow?")),
            content(output_transcription=types.Transcription(text="Rain, sir.")),
            content(turn_complete=True),
        ])
        self.assertEqual(saved, [("conv-earlier", "And tomorrow?", "Rain, sir.")])
        self.assertEqual(v.conversation_id, "conv-earlier")
        cfg = connect.configs[0]
        self.assertEqual(cfg.realtime_input_config.activity_handling, types.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS)

    async def test_the_briefing_starts_its_own(self) -> None:
        _, saved, _, _ = await self.run_session([content(output_transcription=types.Transcription(text="Good evening.")),
                                                 content(turn_complete=True)], label="Start-up briefing")
        self.assertEqual(saved[0][0], None)

    async def test_hey_jarvis_drops_the_rest_of_the_reply(self) -> None:
        audio = types.LiveServerMessage(server_content=types.LiveServerContent(
            model_turn=types.Content(parts=[types.Part(inline_data=types.Blob(data=b"\0" * 480, mime_type="audio/pcm"))])))

        async def barge_early(v):
            await asyncio.sleep(0.005)
            await v.barge()

        _, saved, pushed, _ = await self.run_session(
            [content(output_transcription=types.Transcription(text="Let me explain at length"))] + [audio] * 5 + [content(turn_complete=True)],
            during=barge_early)
        self.assertNotIn("speaker", pushed)
        self.assertIn("speaker_flush", pushed)
        self.assertEqual(saved[0][2], "Let me explain at length ...")


class EndpointAndFallback(unittest.IsolatedAsyncioTestCase):
    async def test_missing_gemini_key_fails_fast_without_connecting(self) -> None:
        async def noop(*_a, **_k):
            return {}

        v = live.LiveVoice(
            api_key=lambda: "   ",
            push_agent=noop,
            call_agent=noop,
            emit=lambda _e: None,
            system_prompt=lambda: "",
            tools=[],
            run_tool=None,
            save_turn=lambda *_a: "conv",
        )
        with mock.patch("google.genai.Client") as client_ctor:
            with self.assertRaises(live.LiveError) as ctx:
                await v.start("button")
        self.assertIn("Live voice requires a Gemini API key", str(ctx.exception))
        client_ctor.assert_not_called()

    async def test_models_list_excludes_non_live_chat_models(self) -> None:
        async def noop(*_a, **_k):
            return {}

        fake_client = pytypes.SimpleNamespace(
            models=pytypes.SimpleNamespace(
                list=lambda: [
                    pytypes.SimpleNamespace(name="models/antigravity-preview-05-2026", supported_actions=["generateContent"]),
                    pytypes.SimpleNamespace(name="models/gemini-2.5-flash", supported_actions=["generateContent"]),
                    pytypes.SimpleNamespace(
                        name="models/gemini-2.5-flash-native-audio-latest",
                        supported_actions=["bidiGenerateContent"],
                    ),
                    pytypes.SimpleNamespace(
                        name="models/gemini-3.9-native-audio-live-new",
                        supported_actions=["bidiGenerateContent"],
                    ),
                ]
            )
        )
        v = live.LiveVoice(
            api_key=lambda: "AIzaDummySecretKey1234",
            push_agent=noop,
            call_agent=noop,
            emit=lambda _e: None,
            system_prompt=lambda: "",
            tools=[],
            run_tool=None,
            save_turn=lambda *_a: "conv",
        )
        chosen = v._models(fake_client)
        self.assertEqual(
            chosen,
            ["gemini-2.5-flash-native-audio-latest", "gemini-3.9-native-audio-live-new"],
        )
        self.assertNotIn("antigravity-preview-05-2026", chosen)
        self.assertNotIn("gemini-2.5-flash", chosen)

    async def test_retired_404_model_falls_back_cleanly_to_next_live_model(self) -> None:
        attempts: list[str] = []
        second = FakeSession([content(turn_complete=True)], fail=None)

        def connect(model, config):
            attempts.append(model)
            if model == live.MODELS[0]:
                raise RuntimeError("server rejected WebSocket connection: HTTP 404")

            class CM:
                async def __aenter__(self_inner):
                    return second

                async def __aexit__(self_inner, *a):
                    return None

            return CM()

        client = pytypes.SimpleNamespace(
            aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=connect)),
            models=pytypes.SimpleNamespace(list=lambda: []),
        )
        events: list[dict] = []

        async def noop(*_a, **_k):
            return {}

        v = live.LiveVoice(
            api_key=lambda: "AIzaSecretValueNotLogged",
            push_agent=noop,
            call_agent=noop,
            emit=events.append,
            system_prompt=lambda: "",
            tools=[],
            run_tool=None,
            save_turn=lambda *_a: "conv",
        )
        with mock.patch("google.genai.Client", return_value=client) as ctor, mock.patch.object(live, "IDLE_S", 0.2):
            await v.start("button", wait=True)
            await asyncio.wait_for(v._task, 10)

        # 404 skips redundant config combos on the retired model (only 1 attempt before moving to model #2)
        self.assertEqual(attempts, [live.MODELS[0], live.MODELS[1]])
        start_ev = next(e for e in events if e["event"] == "live_start")
        self.assertEqual(start_ev["model"], live.MODELS[1])
        kwargs = ctor.call_args.kwargs
        self.assertFalse(kwargs["vertexai"])
        self.assertEqual(kwargs["http_options"].base_url, live.GOOGLE_LIVE_BASE_URL)
        self.assertEqual(kwargs["http_options"].api_version, "v1beta")

    async def test_v1beta_404_falls_back_to_v1alpha_and_scrubs_secrets(self) -> None:
        import os
        import tempfile

        created: list[tuple[str, str]] = []
        ok_session = FakeSession([content(turn_complete=True)], fail=None)

        def make_client(*, api_key, vertexai=None, http_options=None):
            ver = http_options.api_version if http_options else "unset"
            created.append((ver, http_options.base_url if http_options else ""))

            def connect(model, config):
                if ver == "v1beta":
                    raise RuntimeError(f"server rejected WebSocket connection: HTTP 404 ?key={api_key}")

                class CM:
                    async def __aenter__(self_inner):
                        return ok_session

                    async def __aexit__(self_inner, *a):
                        return None

                return CM()

            return pytypes.SimpleNamespace(
                aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=connect)),
                models=pytypes.SimpleNamespace(list=lambda: []),
            )

        async def noop(*_a, **_k):
            return {}

        secret = "AIzaSuperSecretKey9988"
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            from jarvis_common import voice_trace

            voice_trace.close_trace_handlers()
            try:
                v = live.LiveVoice(
                    api_key=lambda: secret,
                    push_agent=noop,
                    call_agent=noop,
                    emit=lambda _e: None,
                    system_prompt=lambda: "",
                    tools=[],
                    run_tool=None,
                    save_turn=lambda *_a: "conv",
                )
                with mock.patch("google.genai.Client", side_effect=make_client), mock.patch.object(live, "IDLE_S", 0.2):
                    await v.start("button", wait=True)
                    await asyncio.wait_for(v._task, 10)

                self.assertEqual([ver for ver, _ in created], ["v1beta", "v1alpha"])
                self.assertTrue(all(base == live.GOOGLE_LIVE_BASE_URL for _, base in created))
                traces = voice_trace.read_voice_trace(100)
                fail_traces = [t for t in traces if t["stage"] == "live_connect_failed"]
                start_traces = [t for t in traces if t["stage"] == "live_session_start"]
                self.assertTrue(fail_traces)
                self.assertEqual(fail_traces[0]["data"]["api_version"], "v1beta")
                self.assertIn("model", fail_traces[0]["data"])
                self.assertEqual(start_traces[0]["data"]["api_version"], "v1alpha")
                raw_dump = str(traces)
                self.assertNotIn(secret, raw_dump)
            finally:
                voice_trace.close_trace_handlers()

    async def test_web_audio_debug_wav_and_attach_metadata(self) -> None:
        import os
        import tempfile
        import wave

        captured_audio: list[bytes] = []

        class _CapSession:
            async def send_realtime_input(self, audio=None, text=None) -> None:
                if audio and getattr(audio, "data", None):
                    captured_audio.append(audio.data)

            async def send_tool_response(self, **_) -> None:
                pass

            async def receive(self):
                await asyncio.sleep(0.25)
                if False:
                    yield None

        def make_client(**_kw):
            def connect(model, config):
                class CM:
                    async def __aenter__(self_inner):
                        return _CapSession()

                    async def __aexit__(self_inner, *a):
                        return None

                return CM()

            return pytypes.SimpleNamespace(
                aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=connect)),
                models=pytypes.SimpleNamespace(list=lambda: []),
            )

        async def noop(*_a, **_k):
            return {}

        class _FakeWs:
            def __init__(self) -> None:
                self.sent: list[dict] = []

            async def send_json(self, msg: dict) -> None:
                self.sent.append(msg)

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ, {"JARVIS_DATA_DIR": td, "JARVIS_VOICE_DEBUG_WAV": "1"}
        ):
            from jarvis_common import paths as common_paths, voice_trace

            voice_trace.close_trace_handlers()
            try:
                v = live.LiveVoice(
                    api_key=lambda: "AIzaDummyKey",
                    push_agent=noop,
                    call_agent=noop,
                    emit=lambda _e: None,
                    system_prompt=lambda: "",
                    tools=[],
                    run_tool=None,
                    save_turn=lambda *_a: "conv",
                )
                with mock.patch("google.genai.Client", side_effect=make_client), mock.patch.object(live, "IDLE_S", 0.4):
                    await v.start("button", wait=True)
                    ws = _FakeWs()
                    await v.attach_web_audio(
                        ws,
                        {
                            "aec_route": "webrtc_loopback",
                            "sample_rate": 48000,
                            "track_sample_rate": 48000,
                            "track_channel_count": 1,
                            "device_label": "Default - Microphone Array (Intel SST)",
                            "echo_cancellation": True,
                            "noise_suppression": False,
                            "auto_gain_control": False,
                        },
                    )
                    frame = b"\x01\x02" * 320  # 640 bytes = 20 ms at 16 kHz int16
                    for _ in range(4):
                        v.feed_pcm(frame)
                    await asyncio.sleep(0.15)
                    await v.stop()
                    await asyncio.wait_for(v._task, 10)

                wav_path = common_paths.logs_dir() / "debug_gemini_rx_16k.wav"
                self.assertTrue(wav_path.exists())
                with wave.open(str(wav_path), "rb") as wf:
                    self.assertEqual(wf.getnchannels(), 1)
                    self.assertEqual(wf.getsampwidth(), 2)
                    self.assertEqual(wf.getframerate(), 16000)
                    data = wf.readframes(wf.getnframes())
                self.assertEqual(data, b"".join(captured_audio))
                self.assertEqual(len(data), 4 * 640)

                traces = voice_trace.read_voice_trace(100)
                att = [t for t in traces if t["stage"] == "web_audio_attached"]
                self.assertTrue(att)
                self.assertEqual(att[0]["data"]["track_sample_rate"], 48000)
                self.assertEqual(att[0]["data"]["channel_count"], 1)
                self.assertFalse(att[0]["data"]["noise_suppression"])
                self.assertFalse(att[0]["data"]["auto_gain_control"])
            finally:
                voice_trace.close_trace_handlers()


if __name__ == "__main__":
    unittest.main()
