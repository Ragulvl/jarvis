"""Voice: download readiness, the wake word on real (synthesized) speech, and audio helpers."""
from __future__ import annotations

import array
import base64
import os
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

from jarvis_agent import actions, live_audio, speech, voice  # noqa: E402


def say_to_wav(text: str, path: str) -> None:
    ps = ("Add-Type -AssemblyName System.Speech; $s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
          "$f = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, "
          f"[System.Speech.AudioFormat.AudioChannel]::Mono); $s.SetOutputToWaveFile('{path}', $f); $s.Speak('{text}'); $s.Dispose()")
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True, capture_output=True, timeout=60)


def best_wake_score(wav: str) -> float:
    """Run a WAV through the wake detector in 80 ms chunks, with a little silence either side."""
    from jarvis_agent.wakeword import CHUNK, WakeWord

    det = WakeWord(voice.voice_dir() / "downloads")
    with wave.open(wav) as w:
        pcm = w.readframes(w.getnframes())
    pcm = bytes(32000) + pcm + bytes(32000)  # a second of silence either side
    best = 0.0
    for i in range(0, len(pcm) - CHUNK * 2, CHUNK * 2):
        best = max(best, det.process(pcm[i:i + CHUNK * 2]))
    return best


def wake_ready() -> bool:
    try:
        import numpy  # noqa: F401
        import onnxruntime  # noqa: F401
    except ImportError:
        return False
    return all((voice.voice_dir() / "downloads" / f).is_file() for f in ("melspectrogram.onnx", "embedding_model.onnx", "hey_jarvis_v0.1.onnx"))


class ReadinessTests(unittest.TestCase):
    def test_partial_download_is_not_ready(self) -> None:
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": d}):
            dl = Path(d) / "voice" / "downloads"
            dl.mkdir(parents=True)
            (dl / voice.FILES["whisper_model"]).write_bytes(b"x" * 1000)  # still downloading
            state = voice.prepare()
            self.assertFalse(state["ready"])
            self.assertIn(voice.FILES["whisper_model"], state["missing"])
            self.assertIn(voice.FILES["piper_zip"], state["missing"])


class TranscriptTests(unittest.TestCase):
    def test_non_speech_and_the_name_are_dropped(self) -> None:
        cases = {"(birds chirping)": "", "[Music]": "", " [BLANK_AUDIO] ": "", "*sigh* What time is it?": "What time is it?",
                 "Open (inaudible) the downloads folder.": "Open the downloads folder", "Hey Jarvis, play some music.": "play some music",
                 "Jarvis.": "", "Jarvis, what's the weather?": "what's the weather?"}
        for raw, want in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(voice.clean_transcript(raw), want)


class AudioTests(unittest.TestCase):
    def test_rms_and_wav(self) -> None:
        loud = array.array("h", [1000, -1000] * 400).tobytes()
        self.assertAlmostEqual(voice._rms(loud), 1000.0)
        self.assertEqual(voice._rms(b""), 0.0)
        with wave.open(__import__("io").BytesIO(voice.to_wav(loud))) as w:
            self.assertEqual((w.getframerate(), w.getnchannels(), w.getnframes()), (16000, 1, 800))


@unittest.skipUnless(sys.platform == "win32" and wake_ready(), "needs Windows speech, numpy, onnxruntime and the wake models")
class WakeWordTests(unittest.TestCase):
    def test_hey_jarvis_wakes_and_other_speech_does_not(self) -> None:
        from jarvis_agent.wakeword import THRESHOLD

        with tempfile.TemporaryDirectory() as d:
            for text, expect in [("Hey Jarvis", True), ("Hey Jarvis, what time is it?", True),
                                 ("What is the weather like in Mumbai today", False), ("Please open the downloads folder for me", False)]:
                with self.subTest(text=text):
                    wav = os.path.join(d, "t.wav")
                    say_to_wav(text, wav)
                    score = best_wake_score(wav)
                    self.assertEqual(score >= THRESHOLD, expect, f"{text}: best score {score:.3f}")


def tone(seconds: float, amp: int) -> bytes:
    n = int(voice.RATE * seconds)
    return array.array("h", (amp if (i // 20) % 2 else -amp for i in range(n))).tobytes()


class WakeOnSpeech(unittest.TestCase):
    def test_gate_cuts_one_utterance_with_preroll(self) -> None:
        gate = voice.SpeechGate()
        stream = tone(1.0, 20) + tone(0.24, 400) + tone(1.0, 2000) + tone(1.0, 20)
        out = []
        for i in range(0, len(stream), 2560):  # 80 ms chunks, like the wake loop
            pcm = gate.feed(stream[i:i + 2560])
            if pcm:
                out.append(pcm)
        self.assertEqual(len(out), 1)
        secs = len(out[0]) / 2 / voice.RATE
        self.assertGreater(secs, 1.6)  # pre-roll + speech + the closing pause
        self.assertLess(secs, 2.7)

    def test_gate_ignores_clicks(self) -> None:
        gate = voice.SpeechGate()
        stream = tone(1.0, 20) + tone(0.08, 3000) + tone(2.0, 20)
        self.assertFalse(any(gate.feed(stream[i:i + 2560]) for i in range(0, len(stream), 2560)))

    def test_only_the_name_wakes_it(self) -> None:
        for text in ("Jarvis", "Jarvis, open Spotify", "What's the time, Jarvis?", "Hey Jervis play music"):
            self.assertTrue(voice.addressed(text), text)
        for text in ("Hello.", "hey there", "Good morning", "what's the weather like", "open YouTube", "um", "Travis is here"):
            self.assertFalse(voice.addressed(text), text)  # someone else's conversation, the TV, a greeting without the name


class Hindi(unittest.TestCase):
    def tearDown(self) -> None:
        voice.set_language("en")

    def test_hindi_speech_is_kept_and_the_name_heard(self) -> None:
        self.assertEqual(voice.clean_transcript("जार्विस, गाना चलाओ।"), "गाना चलाओ।")
        self.assertTrue(voice.addressed("जार्विस मेरा कैलेंडर बताओ"))
        self.assertEqual(voice.clean_transcript("(संगीत)"), "")

    def test_sentences_end_at_the_danda(self) -> None:
        from jarvis_agent import speech

        self.assertEqual(len(speech.sentences("आज आपके कैलेंडर में तीन मीटिंग हैं। पहली दस बजे है, दूसरी दोपहर में।")), 2)

    def test_hindi_files_are_found_or_named(self) -> None:
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": d}):
            dl = Path(d) / "voice" / "downloads"
            dl.mkdir(parents=True)
            voice.set_language("hi")
            setup = voice.prepare()
            self.assertEqual(len(setup["hindi_missing"]), 2)
            self.assertFalse(setup["hears_hindi"])
            (dl / "hi_IN-pratham-medium.onnx").write_bytes(b"x")
            (dl / "hi_IN-pratham-medium.onnx.json").write_text("{}")
            with open(dl / "ggml-small-q5_1.bin", "wb") as f:
                f.truncate(60_000_000)
            setup = voice.prepare()
            self.assertEqual(setup["hindi_missing"], [])
            self.assertTrue(setup["hears_hindi"])
            self.assertTrue(setup["voice_model"].endswith("hi_IN-pratham-medium.onnx"))
            voice.set_language("en")
            self.assertTrue(voice.prepare()["voice_model"].endswith("en_GB-alan-medium.onnx"))


class LiveAudioAndVoiceDecouplingTests(unittest.TestCase):
    def test_live_audio_bounded_play_queue_and_flush(self) -> None:
        la = live_audio.LiveAudio(send=lambda _m: None)
        with mock.patch.object(la, "_play_loop", return_value=None):
            payload = base64.b64encode(b"\x01\x02" * 160).decode()
            for _ in range(425):
                la.play(payload)
            self.assertEqual(la._play.qsize(), 400)
            gen_before = la._generation
            la.flush()
            self.assertEqual(la._play.qsize(), 0)
            self.assertEqual(la._playing_until, 0.0)
            self.assertEqual(la._generation, gen_before + 1)

    def test_live_audio_flush_aborts_portaudio_output_immediately(self) -> None:
        import threading

        la = live_audio.LiveAudio(send=lambda _m: None)
        wrote = threading.Event()
        aborted = threading.Event()

        class FakeOut:
            def __init__(self) -> None:
                self.writes = 0

            def write(self, data: bytes) -> None:
                self.writes += 1
                wrote.set()
                import time as _t
                _t.sleep(0.02)

            def abort(self) -> None:
                aborted.set()

            def close(self) -> None:
                pass

        with mock.patch.dict(sys.modules, {"sounddevice": mock.MagicMock()}), \
                mock.patch.object(speech, "open_output", side_effect=lambda *_a, **_k: FakeOut()), \
                mock.patch.object(live_audio, "PRIME_S", 0.01), \
                mock.patch.object(live_audio, "PRIME_WAIT_S", 0.01):
            # 0.5 seconds of 24 kHz 16-bit PCM triggers chunked ~20 ms writes
            la.play(base64.b64encode(b"\x05\x00" * 12000).decode())
            self.assertTrue(wrote.wait(timeout=2.0))
            la.flush()
            self.assertTrue(aborted.wait(timeout=2.0))
            # Clear queue cleanly and let idle timeout or mock close exit? Notice wait_speaker exits after 5s unless skipped;
            # daemon thread is cleaned cleanly on interpreter exit, nothing leaked or hung.

    def test_live_mic_starts_cleanly_when_onnxruntime_missing(self) -> None:
        import time as _t

        sent: list[dict] = []
        la = live_audio.LiveAudio(send=sent.append)
        fake_frame = b"\x00" * (live_audio.MIC_FRAME * 2)

        class FakeRawInput:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, _n: int):
                _t.sleep(0.005)
                return fake_frame, False

        fake_sd = mock.MagicMock(RawInputStream=mock.MagicMock(return_value=FakeRawInput()))
        with mock.patch.dict(sys.modules, {"sounddevice": fake_sd}), \
                mock.patch("jarvis_agent.speaker.verifier", side_effect=ImportError("No module named 'onnxruntime'")):
            la.set_mic(True)
            deadline = _t.monotonic() + 2.0
            while _t.monotonic() < deadline and not any(m.get("type") == "mic" for m in sent):
                _t.sleep(0.01)
            la.set_mic(False)

        self.assertFalse(la.mic_on)
        self.assertTrue(any(m.get("type") == "mic" for m in sent))
        self.assertFalse(any(m.get("event") == "error" for m in sent))

    def test_voice_status_decouples_piper_stt_and_offline_ready(self) -> None:
        v = voice.Voice(emit=lambda _m: None)
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": d}), \
                mock.patch("jarvis_agent.voice.instance", return_value=v), \
                mock.patch("jarvis_agent.asr.status", return_value={"asr_ready": False}):
            st = actions.voice_status({})
            self.assertFalse(st["piper_ready"])
            self.assertFalse(st["stt_ready"])
            self.assertFalse(st["offline_ready"])
            self.assertEqual(st["mode"], "live")

    def test_voice_stop_speaking_invokes_live_barge(self) -> None:
        v = voice.Voice(emit=lambda _m: None)
        barged: list[bool] = []
        v.on_barge = lambda: barged.append(True)
        v.stop_speaking()
        self.assertEqual(barged, [True])


class EchoAwareBargeInTests(unittest.TestCase):
    def test_speaker_echo_below_threshold_does_not_trigger_barge_and_gates_mic(self) -> None:
        import time as _t

        la = live_audio.LiveAudio(send=lambda _m: None)
        la._playing_until = _t.monotonic() + 2.0
        la._out_rms = 1800.0  # thresh = max(950, 1800*0.45 + 420) = 1230
        la._out_rms_at = _t.monotonic()
        echo_chunk = tone(0.04, 600)
        for _ in range(8):
            self.assertFalse(la.detect_barge(echo_chunk))
        self.assertEqual(la.gate(echo_chunk), bytes(len(echo_chunk)))
        self.assertTrue(la.talking)

    def test_sustained_user_speech_triggers_barge_flushes_and_streams_preroll(self) -> None:
        import time as _t

        sent: list[dict] = []
        la = live_audio.LiveAudio(send=sent.append)
        la._playing_until = _t.monotonic() + 2.0
        la._out_rms = 900.0
        la._out_rms_at = _t.monotonic()
        la._play.put_nowait(b"\x01\x00" * 600)
        loud = tone(0.04, 2200)
        idx = 0

        class FakeRawInput:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, _n: int):
                nonlocal idx
                idx += 1
                _t.sleep(0.005)
                return loud, False

        fake_sd = mock.MagicMock(RawInputStream=mock.MagicMock(return_value=FakeRawInput()))
        with mock.patch.dict(sys.modules, {"sounddevice": fake_sd}), \
                mock.patch("jarvis_agent.speaker.verifier", side_effect=ImportError("no onnx")):
            la.set_mic(True)
            deadline = _t.monotonic() + 2.0
            while _t.monotonic() < deadline and not any(m.get("event") == "barge" for m in sent):
                _t.sleep(0.01)
            # Capture one more frame after barge is emitted
            _t.sleep(0.03)
            la.set_mic(False)

        self.assertIn({"type": "voice", "event": "barge"}, sent)
        self.assertEqual(la._play.qsize(), 0)
        self.assertEqual(la._playing_until, 0.0)
        mic_frames = [base64.b64decode(m["pcm"]) for m in sent if m.get("type") == "mic"]
        self.assertTrue(any(any(f) for f in mic_frames), "expected non-zero speech PCM forwarded immediately on barge")

    def test_barge_in_disabled_ignores_loud_speech(self) -> None:
        import time as _t

        la = live_audio.LiveAudio(send=lambda _m: None)
        la.barge_in = False
        la._playing_until = _t.monotonic() + 2.0
        loud = tone(0.04, 3000)
        for _ in range(6):
            self.assertFalse(la.detect_barge(loud))

    def test_audio_devices_and_audio_config_actions(self) -> None:
        fake_devs = [
            {"name": "USB Mic", "max_input_channels": 1, "max_output_channels": 0},
            {"name": "USB Mic", "max_input_channels": 1, "max_output_channels": 0},
            {"name": "Desk Speakers", "max_input_channels": 0, "max_output_channels": 2},
        ]
        prev_live = actions._LIVE
        try:
            speech.set_devices("", "")
            with mock.patch.dict(sys.modules, {"sounddevice": mock.MagicMock(query_devices=lambda: fake_devs)}):
                listed = actions.audio_devices({})
                self.assertEqual(listed["inputs"], ["USB Mic"])
                self.assertEqual(listed["outputs"], ["Desk Speakers"])
            v = voice.Voice(emit=lambda _m: None)
            with mock.patch("jarvis_agent.voice.instance", return_value=v):
                la = actions.attach_live(lambda _m: None)
                cfg = actions.audio_config({"barge_in": False, "input_device": "USB Mic", "output_device": "Desk Speakers"})
                self.assertFalse(cfg["barge_in"])
                self.assertFalse(la.barge_in)
                self.assertEqual(cfg["input_device"], "USB Mic")
                self.assertEqual(cfg["output_device"], "Desk Speakers")
                with mock.patch("jarvis_agent.asr.status", return_value={"asr_ready": False}):
                    st = actions.voice_status({})
                self.assertFalse(st["barge_in"])
                self.assertEqual(st["input_device"], "USB Mic")
                self.assertEqual(st["output_device"], "Desk Speakers")
        finally:
            speech.set_devices("", "")
            actions._LIVE = prev_live


class WasapiAndTraceTests(unittest.TestCase):
    def test_wasapi_device_preference_and_deduplication(self) -> None:
        hostapis = [
            {"name": "MME", "default_input_device": 0, "default_output_device": 2},
            {"name": "Windows DirectSound", "default_input_device": 3, "default_output_device": 4},
            {"name": "Windows WASAPI", "default_input_device": 5, "default_output_device": 6},
            {"name": "Windows WDM-KS", "default_input_device": 7, "default_output_device": 8},
        ]
        devs = [
            {"name": "Microsoft Sound Mapper - Input", "hostapi": 0, "max_input_channels": 2, "max_output_channels": 0, "default_samplerate": 44100.0},
            {"name": "Microphone Array (Intel® Smart ", "hostapi": 0, "max_input_channels": 4, "max_output_channels": 0, "default_samplerate": 44100.0},
            {"name": "Speaker (Realtek(R) Audio)", "hostapi": 0, "max_input_channels": 0, "max_output_channels": 2, "default_samplerate": 44100.0},
            {"name": "Microphone Array (Intel® Smart ", "hostapi": 1, "max_input_channels": 2, "max_output_channels": 0, "default_samplerate": 44100.0},
            {"name": "Speaker (Realtek(R) Audio)", "hostapi": 1, "max_input_channels": 0, "max_output_channels": 2, "default_samplerate": 44100.0},
            {"name": "Microphone Array (Intel® Smart Sound Technology for Digital Microphones)", "hostapi": 2, "max_input_channels": 2, "max_output_channels": 0, "default_samplerate": 48000.0},
            {"name": "Speaker (Realtek(R) Audio)", "hostapi": 2, "max_input_channels": 0, "max_output_channels": 2, "default_samplerate": 48000.0},
            {"name": "Raw WDM Mic", "hostapi": 3, "max_input_channels": 2, "max_output_channels": 0, "default_samplerate": 48000.0},
            {"name": "Raw WDM Speaker", "hostapi": 3, "max_input_channels": 0, "max_output_channels": 2, "default_samplerate": 48000.0},
        ]
        fake_sd = mock.MagicMock(query_hostapis=lambda: hostapis, query_devices=lambda: devs)
        with mock.patch.dict(sys.modules, {"sounddevice": fake_sd}):
            listed = speech.list_devices()
            self.assertEqual(listed["inputs"], ["Microphone Array (Intel® Smart Sound Technology for Digital Microphones)"])
            self.assertEqual(listed["outputs"], ["Speaker (Realtek(R) Audio)"])
            info_in = speech.resolve_device_info("", "input")
            self.assertEqual(info_in["index"], 5)
            self.assertEqual(info_in["host_api"], "Windows WASAPI")
            # Saved truncated MME name still upgrades seamlessly to WASAPI [5]
            upgraded = speech.resolve_device_info("Microphone Array (Intel® Smart ", "input")
            self.assertEqual(upgraded["index"], 5)

    def test_20ms_frame_constant_and_agent_voice_trace_scrubs_secrets(self) -> None:
        from jarvis_common import voice_trace

        self.assertEqual(live_audio.MIC_FRAME, 320)
        self.assertEqual(live_audio.MIC_FRAME_MS, 20)
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": d}):
            voice_trace.close_trace_handlers()
            try:
                voice_trace.trace_event(
                    "agent",
                    "aec_barge_in",
                    turn_id=2,
                    data={"mic_rms": 2100.0, "pcm": b"\x01\x02" * 500, "token": "AIzaSyFakeSecretKey1234567890123"},
                    secrets=("AIzaSyFakeSecretKey1234567890123",),
                )
                p = voice_trace.trace_path("agent")
                self.assertTrue(p.is_file())
                raw = p.read_text(encoding="utf-8")
                self.assertIn("aec_barge_in", raw)
                self.assertNotIn("AIzaSyFakeSecretKey1234567890123", raw)
                self.assertIn("<redacted:", raw)
            finally:
                voice_trace.close_trace_handlers()

    def test_set_mic_idempotent_session_id_trace_and_play_ref_timing(self) -> None:
        import time as _t
        from jarvis_common import voice_trace

        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": d}):
            voice_trace.close_trace_handlers()
            sent: list[dict] = []
            la = live_audio.LiveAudio(send=sent.append)
            fake_frame = b"\x00" * (live_audio.MIC_FRAME * 2)
            opens = 0

            class FakeRawInput:
                def __enter__(self):
                    nonlocal opens
                    opens += 1
                    return self

                def __exit__(self, *a):
                    return False

                def read(self, _n: int):
                    _t.sleep(0.005)
                    return fake_frame, False

            fake_sd = mock.MagicMock(RawInputStream=mock.MagicMock(return_value=FakeRawInput()))
            with mock.patch.dict(sys.modules, {"sounddevice": fake_sd}), \
                    mock.patch("jarvis_agent.speaker.verifier", side_effect=ImportError("no onnx")), \
                    mock.patch.object(la, "_play_loop", return_value=None):
                la.set_mic(True, session_id="sess-105")
                deadline = _t.monotonic() + 2.0
                while _t.monotonic() < deadline and opens == 0:
                    _t.sleep(0.01)
                # Second set_mic(True) call must be idempotent (zero duplicate mic_stream_open)
                la.set_mic(True, session_id="sess-105")
                _t.sleep(0.05)
                # Enqueueing speaker audio before out.write() must NOT feed AEC ref early
                la.play(base64.b64encode(b"\x01\x02" * 480).decode(), gen=1, turn_id=2)
                self.assertEqual(la.dsp.ref.total_written, 0)
                la.set_mic(False)

            self.assertEqual(opens, 1)
            events = voice_trace.read_voice_trace(50)
            mic_opens = [e for e in events if e["stage"] == "mic_stream_open"]
            self.assertEqual(len(mic_opens), 1)
            self.assertEqual(mic_opens[0]["session_id"], "sess-105")
            voice_trace.close_trace_handlers()

    def test_300ms_preroll_immediate_abort_and_barge_in_mode_action(self) -> None:
        import numpy as np
        import time as _t
        from jarvis_common import voice_trace

        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": d}):
            voice_trace.close_trace_handlers()
            try:
                sent: list[dict] = []
                la = live_audio.LiveAudio(send=sent.append)
                aborted = 0

                class FakeOut:
                    def write(self, _b: bytes) -> None:
                        return None

                    def abort(self) -> None:
                        nonlocal aborted
                        aborted += 1

                    def close(self) -> None:
                        return None

                la._active_out = FakeOut()
                # Pre-seed active non-zero 24 kHz speaker ref (headphone regime) + playing state
                t24 = np.arange(4800, dtype=np.float32) / 24000.0
                ref_24 = (4000.0 * np.sin(2.0 * np.pi * 320.0 * t24)).astype(np.int16).tobytes()
                la.dsp.push_speaker_24k(ref_24, duration_s=1.0)
                la._playing_until = _t.monotonic() + 2.0
                la.set_barge_mode("sensitive")

                loud = tone(0.02, 2200)
                idx = 0

                class FakeRawInput:
                    def __enter__(self):
                        return self

                    def __exit__(self, *a):
                        return False

                    def read(self, _n: int):
                        nonlocal idx
                        idx += 1
                        _t.sleep(0.004)
                        return (b"\x00" * 640 if idx <= 3 else loud), False

                fake_sd = mock.MagicMock(RawInputStream=mock.MagicMock(return_value=FakeRawInput()))
                with mock.patch.dict(sys.modules, {"sounddevice": fake_sd}), \
                        mock.patch("jarvis_agent.speaker.verifier", side_effect=ImportError("no onnx")), \
                        mock.patch.object(la, "_play_loop", return_value=None):
                    la.set_mic(True, session_id="sess-arch")
                    deadline = _t.monotonic() + 2.0
                    while _t.monotonic() < deadline and not any(m.get("event") == "barge" for m in sent):
                        _t.sleep(0.01)
                    _t.sleep(0.03)
                    la.set_mic(False)

                self.assertGreaterEqual(aborted, 1)
                self.assertIn({"type": "voice", "event": "barge"}, sent)
                self.assertEqual(la.last_barge_telemetry.get("barge_in_mode"), "sensitive")
                self.assertFalse(la.last_barge_telemetry.get("upstream_muted"))
                mic_frames = [base64.b64decode(m["pcm"]) for m in sent if m.get("type") == "mic"]
                non_zero_count = sum(1 for f in mic_frames if any(f))
                self.assertGreaterEqual(non_zero_count, 5)
                prev_live = actions._LIVE
                try:
                    actions._LIVE = la
                    cfg = actions.audio_config({"barge_in_mode": "conservative"})
                    self.assertEqual(cfg["barge_in_mode"], "conservative")
                    self.assertTrue(cfg["barge_in"])
                    cfg_man = actions.audio_config({"barge_in_mode": "manual"})
                    self.assertEqual(cfg_man["barge_in_mode"], "manual")
                    self.assertFalse(cfg_man["barge_in"])
                finally:
                    actions._LIVE = prev_live
            finally:
                voice_trace.close_trace_handlers()


if __name__ == "__main__":
    unittest.main(verbosity=2)
