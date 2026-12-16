"""Stage 2 (v0.2.0) agent tests: lean ONNX wake-word readiness, atomic downloads, threshold clamping, and Live handoff."""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

from jarvis_agent import actions, speech, voice, wakeword  # noqa: E402


class _FakeORT:
    class SessionOptions:
        intra_op_num_threads = 1
        inter_op_num_threads = 1

    class InferenceSession:
        def __init__(self, path: str, sess_options=None, providers=None) -> None:
            self.path = path
            self.sess_options = sess_options
            self.providers = list(providers or [])

        def get_inputs(self):
            return [types.SimpleNamespace(name="input")]


def _seed_wake_models(root: Path, size: int = 1_050_000) -> Path:
    dl = root / "voice" / "downloads"
    dl.mkdir(parents=True, exist_ok=True)
    payload = b"\x00" * size
    for name in wakeword.MODELS:
        (dl / name).write_bytes(payload)
    return dl


class TestV020WakeWordAgent(unittest.TestCase):
    def tearDown(self) -> None:
        try:
            voice.instance().set_enabled(False)
        except Exception:
            pass
        voice._VOICE = None
        voice._WAKE_DOWNLOAD_STATE["downloading"] = False
        voice._WAKE_DOWNLOAD_STATE["error"] = None

    def test_threshold_clamping_and_wakeword_init(self) -> None:
        self.assertEqual(wakeword.MIN_THRESHOLD, 0.20)
        self.assertEqual(wakeword.THRESHOLD, 0.35)
        self.assertEqual(wakeword.clamp_threshold(0.05), 0.20)
        self.assertEqual(wakeword.clamp_threshold(0.22), 0.22)
        self.assertEqual(wakeword.clamp_threshold(1.5), wakeword.MAX_THRESHOLD)
        self.assertEqual(wakeword.clamp_threshold("invalid"), 0.35)
        self.assertEqual(wakeword.clamp_threshold(True), 0.35)
        self.assertEqual(wakeword.clamp_threshold(0.35), 0.35)

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(sys.modules, {"onnxruntime": _FakeORT}):
            dl = _seed_wake_models(Path(td))
            w_low = wakeword.WakeWord(dl, threshold=0.05)
            w_high = wakeword.WakeWord(dl, threshold=0.99)
            w_mid = wakeword.WakeWord(dl, threshold=0.65)
            self.assertEqual(w_low.threshold, 0.20)
            self.assertEqual(w_high.threshold, wakeword.MAX_THRESHOLD)
            self.assertEqual(w_mid.threshold, 0.65)

    def test_live_mode_decoupled_from_offline_asr_and_piper(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            _seed_wake_models(Path(td))
            events: list[dict] = []
            voice.attach(events.append)
            v = voice.instance()

            prep = voice.prepare_wake()
            self.assertTrue(prep["models_installed"])
            self.assertTrue(prep["ready"])
            self.assertEqual(prep["missing"], [])

            with (
                mock.patch("jarvis_agent.asr.recognizer", side_effect=AssertionError("offline ASR must not load in live mode")),
                mock.patch.object(v.speaker, "setup", side_effect=AssertionError("offline Piper setup must not run in live mode")),
                mock.patch.object(voice, "prepare", side_effect=AssertionError("full offline prepare must not run in live wake mode")),
                mock.patch.object(voice.Voice, "_wake_loop", lambda self, stop: stop.wait(0.05)),
            ):
                res = v.set_enabled(True, mode="live", threshold=0.35)
                try:
                    self.assertTrue(res["enabled"])
                    self.assertEqual(res["threshold"], 0.35)
                    st = v.wake_status()
                    self.assertTrue(st["ready"])
                    self.assertTrue(st["models_installed"])
                    self.assertEqual(st["missing"], [])
                    self.assertEqual(st["threshold"], 0.35)
                finally:
                    v.set_enabled(False)

    def test_download_wake_models_atomic_and_rejects_truncated(self) -> None:
        class _FakeResp:
            def __init__(self, data: bytes) -> None:
                self._data = data
                self._pos = 0

            def read(self, n: int = 65536) -> bytes:
                chunk = self._data[self._pos : self._pos + n]
                self._pos += len(chunk)
                return chunk

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        # Valid download: writes atomically via .tmp and leaves only the 3 .onnx files
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            events: list[dict] = []
            voice.attach(events.append)
            dl = Path(td) / "voice" / "downloads"

            def fake_urlopen(req, timeout=60.0):
                return _FakeResp(b"O" * 1_050_000)

            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                res = actions.voice_download_wake_models({})

            self.assertTrue(res["models_installed"])
            self.assertTrue(res["ready"])
            self.assertEqual(res["missing"], [])
            self.assertIsNone(res["error"])
            self.assertFalse(res["downloading"])
            for name in wakeword.MODELS:
                self.assertTrue((dl / name).is_file())
                self.assertEqual((dl / name).stat().st_size, 1_050_000)
                self.assertFalse((dl / f"{name}.tmp").exists())

        # Truncated payload: cleans up .tmp and reports failure without saving partial .onnx
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            events = []
            voice.attach(events.append)
            dl = Path(td) / "voice" / "downloads"

            with mock.patch("urllib.request.urlopen", return_value=_FakeResp(b"too-short")):
                res = actions.voice_download_wake_models({})

            self.assertFalse(res["models_installed"])
            self.assertFalse(res["ready"])
            self.assertTrue(res["error"])
            self.assertFalse(res["downloading"])
            self.assertEqual(list(dl.glob("*")), [])

    def test_wake_loop_releases_raw_input_stream_for_live_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            _seed_wake_models(Path(td))
            events: list[dict] = []
            voice.attach(events.append)
            v = voice.instance()

            lock = threading.Lock()
            counts = {"opens": 0, "closes": 0}
            opened_ev = threading.Event()
            closed_ev = threading.Event()
            reopened_ev = threading.Event()
            silent_pcm = b"\x00" * (wakeword.CHUNK * 2)

            class _FakeStream:
                def __init__(self, **_kw) -> None:
                    self._closed = False

                def __enter__(self):
                    with lock:
                        counts["opens"] += 1
                        n = counts["opens"]
                    opened_ev.set()
                    if n >= 2:
                        reopened_ev.set()
                    return self

                def __exit__(self, *a):
                    with lock:
                        counts["closes"] += 1
                    self._closed = True
                    closed_ev.set()
                    return False

                def read(self, n: int):
                    # Keep frame cadence short in tests while yielding CPU
                    threading.Event().wait(0.01)
                    return silent_pcm, False

            class _FakeDetector:
                def __init__(self, folder: Path, threshold: float = 0.5) -> None:
                    self.threshold = threshold
                    self.resets = 0

                def reset(self) -> None:
                    self.resets += 1

                def heard(self, chunk: bytes):
                    return None

            fake_sd = types.SimpleNamespace(RawInputStream=_FakeStream)
            with (
                mock.patch.dict(sys.modules, {"sounddevice": fake_sd}),
                mock.patch.object(speech, "resolve_device", return_value=None),
                mock.patch.object(wakeword, "WakeWord", _FakeDetector),
                mock.patch.object(voice, "prepare_wake", return_value={
                    "ready": True,
                    "models_installed": True,
                    "missing": [],
                    "onnxruntime": True,
                    "downloading": False,
                    "error": None,
                    "bytes_total": 100,
                    "downloads_dir": str(Path(td) / "voice" / "downloads"),
                }),
            ):
                v.set_enabled(True, mode="live", threshold=0.50)
                try:
                    self.assertTrue(opened_ev.wait(timeout=2.0), "Wake loop did not open RawInputStream")

                    # Live call starts -> agent must close RawInputStream cleanly
                    st_on = actions.voice_live_state({"active": True})
                    self.assertTrue(st_on["live_active"])
                    self.assertTrue(v.wake_status()["live_active"])
                    self.assertTrue(closed_ev.wait(timeout=2.0), "Wake loop did not close RawInputStream during Live session")

                    # Live call ends -> cooldown applies briefly, then RawInputStream reopens cleanly
                    st_off = actions.voice_live_state({"active": False})
                    self.assertFalse(st_off["live_active"])
                    self.assertTrue(reopened_ev.wait(timeout=2.5), "Wake loop did not reopen RawInputStream after Live cooldown")
                finally:
                    wake_thread = v._wake
                    v.set_enabled(False)
                    if wake_thread is not None:
                        wake_thread.join(timeout=2.0)
                    self.assertGreaterEqual(counts["closes"], counts["opens"])

    def test_to_16k_mono_pcm_resampling_and_channel_mixing(self) -> None:
        import numpy as np

        raw_16k = (np.arange(1280, dtype=np.int16) * 10).tobytes()
        self.assertEqual(voice._to_16k_mono_pcm(raw_16k, 16000, 1), raw_16k)

        # 80 ms at 48 kHz (3840 mono samples) -> box-averaged to 1280 samples (2560 bytes)
        mono_48k = np.repeat(np.full(1280, 1200, dtype=np.int16), 3)
        out_48k = voice._to_16k_mono_pcm(mono_48k.tobytes(), 48000, 1)
        self.assertEqual(len(out_48k), wakeword.CHUNK * 2)
        arr_48k = np.frombuffer(out_48k, dtype=np.int16)
        self.assertTrue(np.all(arr_48k == 1200))

        # 80 ms at 44.1 kHz stereo (3528 frames * 2 ch) -> averaged to mono and interpolated to 1280 samples
        left = np.full(3528, 1000, dtype=np.int16)
        right = np.full(3528, 3000, dtype=np.int16)
        stereo_44k = np.column_stack([left, right]).reshape(-1).astype(np.int16).tobytes()
        out_44k = voice._to_16k_mono_pcm(stereo_44k, 44100, 2)
        self.assertEqual(len(out_44k), wakeword.CHUNK * 2)
        arr_44k = np.frombuffer(out_44k, dtype=np.int16)
        self.assertTrue(np.all(arr_44k == 2000))

    def test_wake_loop_falls_back_from_16k_invalid_rate_to_48k_and_44100_stereo(self) -> None:
        import numpy as np

        class _PortAudioError(RuntimeError):
            pass

        scenarios = [
            (
                "48k_mono",
                {"default_samplerate": 48000.0, "max_input_channels": 2},
                lambda sr, ch: sr == 48000 and ch == 1,
                48000,
                1,
                3840,
            ),
            (
                "44100_stereo",
                {"default_samplerate": 48000.0, "max_input_channels": 2},
                lambda sr, ch: sr == 44100 and ch == 2,
                44100,
                2,
                3528,
            ),
        ]

        for label, dev_info, accept_fn, exp_rate, exp_ch, exp_block in scenarios:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
                _seed_wake_models(Path(td))
                events: list[dict] = []
                voice.attach(events.append)
                v = voice.instance()

                seen_attempts: list[tuple[int, int, int]] = []
                heard_chunks: list[bytes] = []
                heard_ev = threading.Event()
                native_pcm = np.full(exp_block * exp_ch, 500, dtype=np.int16).tobytes()

                class _FakeStream:
                    def __init__(self, *, samplerate: int, channels: int, blocksize: int, **_kw) -> None:
                        seen_attempts.append((samplerate, channels, blocksize))
                        if not accept_fn(samplerate, channels):
                            raise _PortAudioError("Error opening RawInputStream: Invalid sample rate [PaErrorCode -9997]")

                    def __enter__(self):
                        return self

                    def __exit__(self, *a):
                        return False

                    def read(self, n: int):
                        threading.Event().wait(0.01)
                        return native_pcm[: n * exp_ch * 2], False

                class _FakeDetector:
                    def __init__(self, folder: Path, threshold: float = 0.5) -> None:
                        self.threshold = threshold

                    def reset(self) -> None:
                        return None

                    def heard(self, chunk: bytes):
                        heard_chunks.append(chunk)
                        if len(heard_chunks) >= 2:
                            heard_ev.set()
                        return None

                fake_sd = types.SimpleNamespace(
                    RawInputStream=_FakeStream,
                    PortAudioError=_PortAudioError,
                    query_devices=lambda dev, kind=None: dev_info,
                )
                with (
                    mock.patch.dict(sys.modules, {"sounddevice": fake_sd}),
                    mock.patch.object(speech, "resolve_device", return_value=None),
                    mock.patch.object(wakeword, "WakeWord", _FakeDetector),
                    mock.patch.object(voice, "prepare_wake", return_value={
                        "ready": True,
                        "models_installed": True,
                        "missing": [],
                        "onnxruntime": True,
                        "downloading": False,
                        "error": None,
                        "bytes_total": 100,
                        "downloads_dir": str(Path(td) / "voice" / "downloads"),
                    }),
                    self.assertLogs("jarvis.voice", level="INFO") as logs,
                ):
                    v.set_enabled(True, mode="live", threshold=0.50)
                    try:
                        self.assertTrue(heard_ev.wait(timeout=2.0), f"Did not receive resampled chunks for {label}")
                        self.assertEqual(seen_attempts[0], (16000, 1, wakeword.CHUNK))
                        self.assertIn((exp_rate, exp_ch, exp_block), seen_attempts)
                        self.assertTrue(all(len(c) == wakeword.CHUNK * 2 for c in heard_chunks))
                        st = v.wake_status()
                        self.assertTrue(st["mic_open"])
                        self.assertEqual(st["mic_error"], "")
                        joined_logs = "\n".join(logs.output)
                        self.assertIn(f"rate={exp_rate} -> 16000, channels={exp_ch}", joined_logs)
                    finally:
                        wake_thread = v._wake
                        v.set_enabled(False)
                        if wake_thread is not None:
                            wake_thread.join(timeout=2.0)

    def test_wake_status_exposes_and_clears_mic_error_when_stream_open_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            _seed_wake_models(Path(td))
            events: list[dict] = []
            voice.attach(events.append)
            v = voice.instance()

            class _FakeStreamFail:
                def __init__(self, **_kw) -> None:
                    raise RuntimeError("Error opening RawInputStream: Device unavailable [PaErrorCode -9985]")

            class _FakeDetector:
                def __init__(self, folder: Path, threshold: float = 0.5) -> None:
                    self.threshold = threshold

                def reset(self) -> None:
                    return None

                def heard(self, chunk: bytes):
                    return None

            fake_sd = types.SimpleNamespace(
                RawInputStream=_FakeStreamFail,
                query_devices=lambda dev, kind=None: {"default_samplerate": 48000.0, "max_input_channels": 2},
            )
            with (
                mock.patch.dict(sys.modules, {"sounddevice": fake_sd}),
                mock.patch.object(speech, "resolve_device", return_value=None),
                mock.patch.object(wakeword, "WakeWord", _FakeDetector),
                mock.patch.object(voice, "prepare_wake", return_value={
                    "ready": True,
                    "models_installed": True,
                    "missing": [],
                    "onnxruntime": True,
                    "downloading": False,
                    "error": None,
                    "bytes_total": 100,
                    "downloads_dir": str(Path(td) / "voice" / "downloads"),
                }),
            ):
                v.set_enabled(True, mode="live", threshold=0.50)
                try:
                    deadline = time.monotonic() + 2.0
                    st = v.wake_status()
                    while not st.get("mic_error") and time.monotonic() < deadline:
                        time.sleep(0.02)
                        st = v.wake_status()
                    self.assertFalse(st["mic_open"])
                    self.assertIn("Device unavailable", st["mic_error"])

                    vs = actions.voice_status({})
                    self.assertFalse(vs["mic_open"])
                    self.assertIn("Device unavailable", vs["mic_error"])

                    # Live takeover clears mic_error while paused for call
                    actions.voice_live_state({"active": True})
                    st_live = v.wake_status()
                    self.assertFalse(st_live["mic_open"])
                    self.assertEqual(st_live["mic_error"], "")
                finally:
                    wake_thread = v._wake
                    v.set_enabled(False)
                    if wake_thread is not None:
                        wake_thread.join(timeout=2.0)
                    st_off = v.wake_status()
                    self.assertFalse(st_off["mic_open"])
                    self.assertEqual(st_off["mic_error"], "")

    def test_wake_loop_logs_throttled_near_miss_scores(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            _seed_wake_models(Path(td))
            events: list[dict] = []
            voice.attach(events.append)
            v = voice.instance()

            silent_pcm = b"\x00" * (wakeword.CHUNK * 2)
            chunks_seen = {"n": 0}
            ready_ev = threading.Event()

            class _FakeStream:
                def __init__(self, **_kw) -> None:
                    return None

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self, n: int):
                    threading.Event().wait(0.01)
                    return silent_pcm, False

            class _NearMissDetector:
                def __init__(self, folder: Path, threshold: float = 0.35) -> None:
                    self.threshold = threshold
                    self.last_score = 0.0

                def reset(self) -> None:
                    self.last_score = 0.0

                def heard(self, chunk: bytes):
                    chunks_seen["n"] += 1
                    # Emit 4 near-miss frames (0.24 < 0.35) cleanly inside 3s throttle window
                    self.last_score = 0.24
                    if chunks_seen["n"] >= 4:
                        ready_ev.set()
                    return None

            fake_sd = types.SimpleNamespace(RawInputStream=_FakeStream)
            with (
                mock.patch.dict(sys.modules, {"sounddevice": fake_sd}),
                mock.patch.object(speech, "resolve_device", return_value=None),
                mock.patch.object(wakeword, "WakeWord", _NearMissDetector),
                mock.patch.object(voice, "prepare_wake", return_value={
                    "ready": True,
                    "models_installed": True,
                    "missing": [],
                    "onnxruntime": True,
                    "downloading": False,
                    "error": None,
                    "bytes_total": 100,
                    "downloads_dir": str(Path(td) / "voice" / "downloads"),
                }),
                self.assertLogs("jarvis.voice", level="INFO") as logs,
            ):
                v.set_enabled(True, mode="live", threshold=0.35)
                try:
                    self.assertTrue(ready_ev.wait(timeout=2.0), "Detector did not process enough chunks")
                finally:
                    wake_thread = v._wake
                    v.set_enabled(False)
                    if wake_thread is not None:
                        wake_thread.join(timeout=2.0)

            near_miss_lines = [ln for ln in logs.output if "wake near-miss score=0.24 (threshold=0.35)" in ln]
            self.assertEqual(len(near_miss_lines), 1, f"Expected throttled single near-miss log, saw {near_miss_lines}")

    def test_wake_audio_conditioner_agc_highpass_and_silence_guard(self) -> None:
        import numpy as np

        cond = voice._WakeAudioConditioner()
        # 1. Near-silence with large DC offset must have DC removed and never be amplified
        t = np.arange(wakeword.CHUNK, dtype=np.float64) / voice.RATE
        quiet_dc = (1400.0 + 50.0 * np.sin(2 * np.pi * 600.0 * t)).astype(np.int16).tobytes()
        for _ in range(3):
            out_q = cond.process(quiet_dc)
        arr_q = np.frombuffer(out_q, dtype=np.int16).astype(np.float64)
        self.assertLess(abs(float(np.mean(arr_q))), 80.0)
        self.assertLess(float(np.sqrt(np.mean(arr_q * arr_q))), 120.0)
        self.assertEqual(cond._gain, 1.0)

        # 2. Quiet speech (>= 180 RMS) should boost cleanly toward ~2800 target RMS within bounds
        speech_chunk = (500.0 * np.sin(2 * np.pi * 450.0 * t)).astype(np.int16).tobytes()
        in_rms = voice._rms(speech_chunk)
        self.assertGreater(in_rms, 180.0)
        out_s = speech_chunk
        for _ in range(6):
            out_s = cond.process(speech_chunk)
        out_rms = voice._rms(out_s)
        self.assertGreater(out_rms, in_rms * 2.5)
        self.assertLessEqual(out_rms, 3600.0)
        self.assertGreater(cond._gain, 1.5)
        self.assertLessEqual(cond._gain, 6.0)

        # 3. Trailing near-silence must never be amplified even right after active speech gain
        after_silence = cond.process((40.0 * np.sin(2 * np.pi * 600.0 * t)).astype(np.int16).tobytes())
        self.assertLess(voice._rms(after_silence), 80.0)

        cond.reset()
        self.assertEqual(cond._gain, 1.0)
        self.assertEqual(cond._rms_env, 0.0)

    def test_personal_wake_verifier_roundtrip_and_corrupt_fallback(self) -> None:
        import numpy as np

        rng = np.random.default_rng(7)
        base_dir = rng.normal(size=(16, 96)).astype(np.float32)
        templates = [base_dir + 0.05 * rng.normal(size=(16, 96)).astype(np.float32) for _ in range(4)]
        neg = rng.normal(size=(16, 96)).astype(np.float32)
        neg = neg - (np.sum(neg * base_dir) / np.sum(base_dir * base_dir)) * base_dir

        verifier = wakeword.PersonalWakeVerifier(templates, negatives=[neg])
        self.assertEqual(verifier.sample_count, 4)

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "voice" / "wake_verifier.npz"
            verifier.save(p)
            self.assertTrue(p.is_file())
            self.assertFalse(p.with_name(f"{p.stem}.tmp.npz").exists())

            loaded = wakeword.PersonalWakeVerifier.load(p)
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded.sample_count, 4)
            self.assertGreaterEqual(loaded.score(base_dir), 0.90)
            self.assertLess(loaded.score(neg), 0.20)
            self.assertLess(loaded.score(rng.normal(size=(16, 96)).astype(np.float32)), 0.30)
            self.assertEqual(loaded.score(np.zeros((16, 96), dtype=np.float32)), 0.0)

            p.write_bytes(b"corrupt-npz-header")
            self.assertIsNone(wakeword.PersonalWakeVerifier.load(p))

    def test_two_stage_cascade_feed_and_extract_embeddings(self) -> None:
        import numpy as np

        rng = np.random.default_rng(42)
        user_emb = rng.normal(size=96).astype(np.float32)
        user_emb /= np.linalg.norm(user_emb)
        noise_emb = rng.normal(size=96).astype(np.float32)
        noise_emb -= float(np.dot(noise_emb, user_emb)) * user_emb
        noise_emb /= np.linalg.norm(noise_emb)

        active_emb = {"vec": user_emb}
        active_s1 = {"val": 0.18}

        class _MelSess:
            def get_inputs(self):
                return [types.SimpleNamespace(name="mel_in")]

            def run(self, _out, _feed):
                return [np.zeros((1, 1, 76, 32), dtype=np.float32)]

        class _EmbSess:
            def get_inputs(self):
                return [types.SimpleNamespace(name="emb_in")]

            def run(self, _out, _feed):
                return [active_emb["vec"][None, None, None, :]]

        class _WakeSess:
            def get_inputs(self):
                return [types.SimpleNamespace(name="wake_in")]

            def run(self, _out, _feed):
                return [np.array([[active_s1["val"]]], dtype=np.float32)]

        class _CascadeORT:
            class SessionOptions:
                intra_op_num_threads = 1
                inter_op_num_threads = 1

            @staticmethod
            def InferenceSession(path: str, sess_options=None, providers=None):
                name = Path(path).name
                if "melspectrogram" in name:
                    return _MelSess()
                if "embedding" in name:
                    return _EmbSess()
                return _WakeSess()

        user_window = np.tile(user_emb, (16, 1))
        verifier = wakeword.PersonalWakeVerifier([user_window for _ in range(3)])
        silent_chunk = b"\x00" * (wakeword.CHUNK * 2)

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(sys.modules, {"onnxruntime": _CascadeORT}):
            dl = _seed_wake_models(Path(td))
            det = wakeword.WakeWord(dl, threshold=0.25, verifier=verifier)

            # extract_embeddings returns (16, 96) window without altering live state
            clip = (np.ones(wakeword.CHUNK * 22, dtype=np.int16) * 400).tobytes()
            ext = det.extract_embeddings(clip)
            self.assertEqual(ext.shape, (16, 96))
            self.assertEqual(len(det.embeddings), 0)

            # Warm 15 frames
            for _ in range(15):
                self.assertIsNone(det.feed(silent_chunk))

            # Frame 16: low Stage 1 (0.18) + matching personal embedding -> triggers cascade wake!
            active_emb["vec"] = user_emb
            active_s1["val"] = 0.18
            hit = det.feed(silent_chunk)
            self.assertIsNotNone(hit)
            self.assertAlmostEqual(hit, 0.18, places=4)
            self.assertGreaterEqual(det.last_verifier_score, 0.90)

            det.reset()
            active_emb["vec"] = noise_emb
            active_s1["val"] = 0.18
            for _ in range(15):
                self.assertIsNone(det.feed(silent_chunk))

            # Frame 16: low Stage 1 (0.18) + orthogonal/noise embedding -> rejected by Stage 2!
            self.assertIsNone(det.feed(silent_chunk))
            self.assertAlmostEqual(det.last_stage1_score, 0.18, places=4)
            self.assertLess(det.last_verifier_score, 0.58)

            # Below stage1_gate (0.10): Stage 2 is skipped completely (last_verifier_score == 0.0)
            active_emb["vec"] = user_emb
            active_s1["val"] = 0.10
            self.assertIsNone(det.feed(silent_chunk))
            self.assertEqual(det.last_verifier_score, 0.0)

    def test_enrollment_actions_record_finish_clear_and_status(self) -> None:
        import numpy as np

        t = np.arange(wakeword.CHUNK, dtype=np.float64) / voice.RATE
        loud_pcm = (900.0 * np.sin(2 * np.pi * 450.0 * t)).astype(np.int16).tobytes()
        quiet_pcm = (20.0 * np.sin(2 * np.pi * 450.0 * t)).astype(np.int16).tobytes()
        stream_mode = {"loud": False}

        class _FakeEnrollStream:
            def __init__(self, **_kw) -> None:
                return None

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, _n: int):
                return (loud_pcm if stream_mode["loud"] else quiet_pcm), False

        fake_sd = types.SimpleNamespace(
            RawInputStream=_FakeEnrollStream,
            query_devices=lambda *_a: {"default_samplerate": 16000.0, "max_input_channels": 1},
        )
        fake_det = mock.Mock()
        fake_det.verifier = None
        fake_det.extract_embeddings.side_effect = lambda _pcm: np.ones((16, 96), dtype=np.float32)
        fake_det.last_extract_score = 0.29

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            _seed_wake_models(Path(td))
            voice.attach([].append)
            v = voice.instance()
            v._detector = fake_det

            with (
                mock.patch.dict(sys.modules, {"sounddevice": fake_sd}),
                mock.patch.object(speech, "resolve_device", return_value=None),
                mock.patch.object(voice, "prepare_wake", return_value={
                    "ready": True, "models_installed": True, "missing": [], "downloading": False, "error": None,
                }),
            ):
                too_quiet = actions.voice_wake_enroll_sample({"duration_s": 1.5})
                self.assertFalse(too_quiet["ok"])
                self.assertEqual(too_quiet["count"], 0)
                self.assertIn("Too quiet", too_quiet["error"])

                too_early = actions.voice_wake_enroll_finish({})
                self.assertFalse(too_early["ok"])

                stream_mode["loud"] = True
                for expected_idx in range(1, 6):
                    s = actions.voice_wake_enroll_sample({"duration_s": 1.5})
                    self.assertTrue(s["ok"])
                    self.assertEqual(s["count"], expected_idx)
                    self.assertEqual(s["target"], 5)
                    self.assertAlmostEqual(s["stage1_score"], 0.29, places=3)
                    self.assertGreater(s["rms"], 180.0)

                mid_st = actions.voice_status({})
                self.assertEqual(mid_st["pending_samples"], 5)
                self.assertFalse(mid_st["verifier_enrolled"])

                fin = actions.voice_wake_enroll_finish({})
                self.assertTrue(fin["ok"])
                self.assertTrue(fin["enrolled"])
                self.assertTrue(fin["verifier_enrolled"])
                self.assertEqual(fin["verifier_samples"], 5)
                self.assertEqual(fin["pending_samples"], 0)
                self.assertTrue(wakeword.verifier_path().is_file())
                fake_det.set_verifier.assert_called()

                clr = actions.voice_wake_enroll_clear({})
                self.assertTrue(clr["ok"])
                self.assertFalse(clr["verifier_enrolled"])
                self.assertEqual(clr["verifier_samples"], 0)
                self.assertFalse(wakeword.verifier_path().exists())


if __name__ == "__main__":
    unittest.main()
