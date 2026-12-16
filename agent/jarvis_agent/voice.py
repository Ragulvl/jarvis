"""Voice: wake word, listening, transcription and speech, all on this PC.

- Waking: only when the user says its name. "Hey JARVIS" is caught instantly by openWakeWord's neural
  models (see wakeword.py); besides that, speech is cut out of the microphone stream (SpeechGate) and
  transcribed here, and JARVIS wakes only if the name is in it ("Jarvis, open Spotify", "what's the time,
  Jarvis?"). Background talk, the TV and greetings without the name are ignored. With a voiceprint
  enrolled (speaker.py), the speaker must also be the user.
- Listening: the default microphone at 16 kHz until about a second of silence.
- Transcription: whisper.cpp with the base English model.
- Speech: Piper with a British male voice, kept loaded and spoken sentence by sentence (speech.py);
  saying the wake word while JARVIS talks stops it.

The programs and models live in <data>/voice, unpacked from <data>/voice/downloads on first use."""
from __future__ import annotations

import array
import io
import logging
import math
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.request
import wave
import zipfile
from pathlib import Path
from typing import Any, Callable

from . import speech, wakeword, win

log = logging.getLogger("jarvis.voice")

RATE = 16000
MAX_UTTERANCE_S = 15.0
NO_SPEECH_S = 5.0  # give up if nothing is said this long after the wake word
END_SILENCE_S = 0.75  # a pause this long ends the request (was 1 s: every reply started later)
GATE_ONSET_S = 0.24  # this much continuous sound starts an utterance
GATE_PREROLL_S = 0.5
GATE_END_S = 0.7
GATE_MAX_S = 8.0
GATE_MIN_LEVEL = 110.0  # laptop mic arrays can be very quiet

FILES = {
    "whisper_zip": "whisper-bin-x64.zip",
    "whisper_model": "ggml-base.en-q5_1.bin",
    "piper_zip": "piper_windows_amd64.zip",
    "voice_model": "en_GB-alan-medium.onnx",
    "voice_config": "en_GB-alan-medium.onnx.json",
    "wake_mel": "melspectrogram.onnx",
    "wake_embedding": "embedding_model.onnx",
    "wake_model": "hey_jarvis_v0.1.onnx",
}
# A download still in progress already exists as a file; only a complete one counts.
MIN_BYTES = {"whisper_zip": 8_000_000, "whisper_model": 59_000_000, "piper_zip": 22_000_000, "voice_model": 63_000_000, "voice_config": 4_000,
             "wake_mel": 1_000_000, "wake_embedding": 1_000_000, "wake_model": 1_000_000}

# Hindi (Settings > Language): a multilingual Whisper model (the small one hears Hindi far better than base) and any
# Piper hi_IN voice. Without them JARVIS keeps listening and speaking with the English models.
HINDI_WHISPER = ("ggml-small-q5_1.bin", "ggml-base-q5_1.bin")
HINDI_VOICE = "hi_IN-*-medium.onnx"
LANGUAGES = ("en", "hi")
LANGUAGE = "en"


def set_language(language: str | None) -> None:
    global LANGUAGE
    if language in LANGUAGES:
        LANGUAGE = language


def hindi_files(dl: Path) -> dict[str, str | None]:
    whisper = next((str(dl / f) for f in HINDI_WHISPER if (dl / f).is_file() and (dl / f).stat().st_size > 50_000_000), None)
    voice = next((str(p) for p in sorted(dl.glob(HINDI_VOICE)) if p.with_name(p.name + ".json").is_file()), None)
    return {"whisper_model": whisper, "voice_model": voice}


def _short_mic_error(exc: Exception) -> str:
    msg = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
    return (msg or type(exc).__name__)[:180]


class _WakeAudioConditioner:
    """Stateful pure-NumPy 16 kHz audio conditioner (80 Hz high-pass + bounded speech AGC)."""

    def __init__(
        self,
        *,
        cutoff_hz: float = 80.0,
        sample_rate: int = RATE,
        noise_floor: float = 180.0,
        target_rms: float = 2800.0,
        max_gain: float = 6.0,
    ) -> None:
        import numpy as np

        self.np = np
        dt = 1.0 / float(sample_rate)
        rc = 1.0 / (2.0 * math.pi * float(cutoff_hz))
        self.alpha = rc / (rc + dt)
        self.noise_floor = float(noise_floor)
        self.target_rms = float(target_rms)
        self.max_gain = float(max_gain)
        # Precompute block-vectorized powers so 1-pole HPF runs without Python loops or numerical drift.
        self._block = 320
        idx = np.arange(self._block, dtype=np.float64)
        self._pow = np.power(self.alpha, idx)
        self._inv_pow = np.power(self.alpha, -idx)
        self.reset()

    def reset(self) -> None:
        self._prev_x = 0.0
        self._prev_y = 0.0
        self._rms_env = 0.0
        self._gain = 1.0

    def _highpass(self, x: Any) -> Any:
        np = self.np
        n = x.size
        out = np.empty(n, dtype=np.float64)
        px = self._prev_x
        py = self._prev_y
        a = self.alpha
        for start in range(0, n, self._block):
            blk = x[start : start + self._block]
            m = blk.size
            d = a * np.diff(blk, prepend=px)
            s = np.cumsum(d * self._inv_pow[:m])
            y = a * self._pow[:m] * py + self._pow[:m] * s
            out[start : start + m] = y
            px = float(blk[-1])
            py = float(y[-1])
        self._prev_x = px
        self._prev_y = py
        return out

    def process(self, raw: bytes) -> bytes:
        if not raw:
            return b""
        np = self.np
        samples = np.frombuffer(raw, dtype=np.int16)
        if samples.size == 0:
            return raw
        hp = self._highpass(samples.astype(np.float64))
        rms = float(np.sqrt(np.mean(hp * hp)))
        if rms >= self.noise_floor:
            if self._rms_env <= 0.0:
                self._rms_env = rms
            else:
                env_alpha = 0.35 if rms > self._rms_env else 0.15
                self._rms_env = env_alpha * rms + (1.0 - env_alpha) * self._rms_env
            desired = min(self.max_gain, max(1.0, self.target_rms / max(self._rms_env, 1.0)))
            gain_alpha = 0.50 if desired > self._gain else 0.25
            self._gain = min(self.max_gain, max(1.0, gain_alpha * desired + (1.0 - gain_alpha) * self._gain))
            gain = self._gain
        else:
            self._rms_env *= 0.85
            # Never amplify near-silence below the noise floor.
            self._gain = max(1.0, 1.0 + 0.5 * (self._gain - 1.0))
            gain = 1.0

        scaled = hp * gain
        over = np.abs(scaled) > 28000.0
        if np.any(over):
            # Preserve linearity below 28k and apply soft shoulder saturation into [-32767, 32767].
            scaled = np.where(
                over,
                np.sign(scaled) * (28000.0 + 4767.0 * np.tanh((np.abs(scaled) - 28000.0) / 4767.0)),
                scaled,
            )
        return np.clip(np.rint(scaled), -32767, 32767).astype(np.int16).tobytes()


def _to_16k_mono_pcm(raw: bytes, native_rate: int, channels: int) -> bytes:
    """Convert raw PCM16 frames from native mic rate/channels to 16 kHz mono int16 bytes."""
    ch = max(1, int(channels or 1))
    rate = max(1, int(native_rate or RATE))
    if rate == RATE and ch == 1:
        return raw
    import numpy as np

    samples = np.frombuffer(raw, dtype=np.int16)
    if samples.size == 0:
        return b""
    if ch > 1:
        usable = (samples.size // ch) * ch
        if usable == 0:
            return b""
        mono = samples[:usable].reshape(-1, ch).astype(np.float32).mean(axis=1)
    else:
        mono = samples.astype(np.float32)

    if rate == RATE:
        resampled = mono
    elif rate > RATE and rate % RATE == 0:
        ratio = rate // RATE
        out_frames = mono.size // ratio
        if out_frames <= 0:
            return b""
        resampled = mono[: out_frames * ratio].reshape(out_frames, ratio).mean(axis=1)
    else:
        out_frames = max(1, int(round(mono.size * RATE / float(rate))))
        src_x = np.arange(mono.size, dtype=np.float64)
        dst_x = np.arange(out_frames, dtype=np.float64) * (float(mono.size) / float(out_frames))
        resampled = np.interp(dst_x, src_x, mono)

    return np.clip(np.rint(resampled), -32768, 32767).astype(np.int16).tobytes()


def _open_wake_stream(sd: Any, device: Any) -> tuple[Any, int, int, int]:
    """Open RawInputStream at 16 kHz mono, falling back to device native rate/channels."""
    try:
        stream = sd.RawInputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=wakeword.CHUNK, device=device)
        return stream, RATE, 1, wakeword.CHUNK
    except Exception as first_err:  # noqa: BLE001 - inspect device capabilities and retry
        def_sr = 0
        max_ch = 2
        try:
            info = sd.query_devices(device, "input")
            if isinstance(info, dict):
                def_sr = int(round(float(info.get("default_samplerate") or 0)))
                raw_ch = int(info.get("max_input_channels") or 0)
                if raw_ch >= 1:
                    max_ch = raw_ch
        except Exception:  # noqa: BLE001 - device query optional
            pass

        rates: list[int] = []
        if def_sr >= 8000 and def_sr != RATE:
            rates.append(def_sr)
        for fallback_rate in (48000, 44100):
            if fallback_rate not in rates:
                rates.append(fallback_rate)

        ch_candidates = [1]
        if max_ch >= 2:
            ch_candidates.append(min(2, max_ch))

        last_err: Exception = first_err
        # Try mono across native/fallback rates first, then stereo if mono is rejected.
        for ch in ch_candidates:
            rate_list = ([RATE] + rates) if ch > 1 else rates
            for rate in rate_list:
                blocksize = max(1, int(round(rate * 0.08)))
                try:
                    stream = sd.RawInputStream(samplerate=rate, channels=ch, dtype="int16", blocksize=blocksize, device=device)
                    return stream, rate, ch, blocksize
                except Exception as err:  # noqa: BLE001
                    last_err = err
        raise last_err


def voice_dir() -> Path:
    from jarvis_common.paths import data_dir

    return data_dir() / "voice"


_WAKE_DOWNLOAD_LOCK = threading.Lock()
_WAKE_DOWNLOAD_STATE: dict[str, Any] = {"downloading": False, "error": None}


def prepare_wake() -> dict[str, Any]:
    """Check readiness strictly for local ONNX wake-word detection (no Whisper/Piper/Parakeet)."""
    dl = voice_dir() / "downloads"
    missing_models: list[str] = []
    present_bytes = 0
    for name, (_url, min_bytes) in wakeword.MODEL_SPECS.items():
        path = dl / name
        if not path.is_file():
            missing_models.append(name)
            continue
        try:
            size = path.stat().st_size
        except OSError:
            missing_models.append(name)
            continue
        if size < min_bytes:
            missing_models.append(name)
        else:
            present_bytes += size

    runtime_missing: list[str] = []
    for mod in ("numpy", "onnxruntime", "sounddevice"):
        try:
            __import__(mod)
        except ImportError:
            runtime_missing.append(mod)

    missing = list(missing_models)
    if runtime_missing:
        missing.append(" + ".join(runtime_missing) + f" (pip install {' '.join(runtime_missing)})")
    return {
        "ready": not missing_models and not runtime_missing,
        "models_installed": not missing_models,
        "missing": missing,
        "downloading": bool(_WAKE_DOWNLOAD_STATE.get("downloading")),
        "error": _WAKE_DOWNLOAD_STATE.get("error"),
        "bytes_total": present_bytes,
        "downloads_dir": str(dl),
    }


def download_wake_models(timeout: float = 60.0) -> dict[str, Any]:
    """Download the 3 OpenWakeWord v0.5.1 .onnx files atomically into <data>/voice/downloads."""
    with _WAKE_DOWNLOAD_LOCK:
        dl = voice_dir() / "downloads"
        dl.mkdir(parents=True, exist_ok=True)
        _WAKE_DOWNLOAD_STATE["downloading"] = True
        _WAKE_DOWNLOAD_STATE["error"] = None
        try:
            for name, (url, min_bytes) in wakeword.MODEL_SPECS.items():
                dest = dl / name
                try:
                    if dest.is_file() and dest.stat().st_size >= min_bytes:
                        continue
                except OSError:
                    pass
                tmp = dl / f"{name}.tmp"
                req = urllib.request.Request(url, headers={"User-Agent": "JARVIS-Desktop/0.2.0"})
                try:
                    written = 0
                    with urllib.request.urlopen(req, timeout=timeout) as resp, tmp.open("wb") as out:
                        while True:
                            chunk = resp.read(65536)
                            if not chunk:
                                break
                            out.write(chunk)
                            written += len(chunk)
                    if written < min_bytes:
                        raise ValueError(f"{name} download too small ({written} bytes < {min_bytes} required)")
                    os.replace(tmp, dest)
                finally:
                    try:
                        if tmp.exists():
                            tmp.unlink()
                    except OSError:
                        pass
        except Exception as e:  # noqa: BLE001 - report clean error without killing agent
            _WAKE_DOWNLOAD_STATE["error"] = str(e)
            log.warning("wake model download failed: %s", e)
        finally:
            _WAKE_DOWNLOAD_STATE["downloading"] = False
    return prepare_wake()


def _unzip(src: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    with zipfile.ZipFile(src) as z:
        for m in z.infolist():
            target = (dest / m.filename).resolve()
            if not str(target).startswith(str(root)):
                raise ValueError(f"unsafe path in {src.name}: {m.filename}")
        z.extractall(dest)


def _find(root: Path, *names: str) -> Path | None:
    for name in names:
        hit = next(root.rglob(name), None) if root.exists() else None
        if hit:
            return hit
    return None


def prepare() -> dict[str, Any]:
    """Unpack what has been downloaded; report what is still missing."""
    vd = voice_dir()
    dl = vd / "downloads"
    missing = [f for k, f in FILES.items() if not (dl / f).is_file() or (dl / f).stat().st_size < MIN_BYTES[k]]
    whisper_dir, piper_dir = vd / "whisper", vd / "piper"
    try:
        if not _find(whisper_dir, "whisper-cli.exe", "main.exe") and FILES["whisper_zip"] not in missing:
            _unzip(dl / FILES["whisper_zip"], whisper_dir)
        if not _find(piper_dir, "piper.exe") and FILES["piper_zip"] not in missing:
            _unzip(dl / FILES["piper_zip"], piper_dir)
    except (zipfile.BadZipFile, ValueError) as e:
        return {"ready": False, "missing": missing, "error": f"A download is damaged or incomplete: {e}"}
    try:
        import numpy  # noqa: F401
        import onnxruntime  # noqa: F401
    except ImportError:
        missing.append("numpy + onnxruntime (pip install numpy onnxruntime)")
    whisper = _find(whisper_dir, "whisper-cli.exe", "main.exe")
    piper = _find(piper_dir, "piper.exe")
    setup = {
        "ready": not missing and bool(whisper and piper),
        "missing": missing,
        "whisper": str(whisper) if whisper else None,
        "piper": str(piper) if piper else None,
        "whisper_model": str(dl / FILES["whisper_model"]),
        "voice_model": str(dl / FILES["voice_model"]),
        "language": LANGUAGE,
    }
    if LANGUAGE == "hi":
        hi = hindi_files(dl)
        setup["hindi_missing"] = [n for n, k in (("a multilingual Whisper model (ggml-small-q5_1.bin)", "whisper_model"),
                                                   ("a Hindi Piper voice (hi_IN-...-medium.onnx and its .json)", "voice_model")) if not hi[k]]
        setup.update({k: v for k, v in hi.items() if v})
        setup["hears_hindi"] = bool(hi["whisper_model"])
    return setup


def _rms(chunk: bytes) -> float:
    a = array.array("h", chunk)
    return math.sqrt(sum(x * x for x in a) / len(a)) if a else 0.0


def record_utterance(stop: threading.Event, on_audio: Callable[[bytes], None] | None = None) -> bytes | None:
    """Record from the default microphone until the speaker pauses. None if nothing was said."""
    import sounddevice as sd

    frames: list[bytes] = []
    block = int(RATE * 0.05)
    noise: list[float] = []
    spoken = False
    loud_for = 0.0  # speech must last a moment: a door or a bird is not a request
    quiet_for = 0.0
    started = time.monotonic()
    with sd.RawInputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=block) as stream:
        while not stop.is_set():
            data, _ = stream.read(block)
            data = bytes(data)
            if on_audio:
                on_audio(data)
            level = _rms(data)
            elapsed = time.monotonic() - started
            if elapsed < 0.3:
                noise.append(level)  # the room's background level, to judge what counts as speech
                continue
            threshold = max(110.0, (sum(noise) / max(1, len(noise))) * 2.5)  # laptop mic arrays can be very quiet
            frames.append(data)
            if level > threshold:
                loud_for += 0.05
                quiet_for = 0.0
                if loud_for >= 0.3:
                    spoken = True
            else:
                quiet_for += 0.05
            if spoken and quiet_for >= END_SILENCE_S:
                break
            if not spoken and elapsed >= NO_SPEECH_S:
                return None
            if elapsed >= MAX_UTTERANCE_S:
                break
    return b"".join(frames) if spoken else None


class SpeechGate:
    """Cuts utterances out of a continuous 16 kHz stream fed in chunks. Tracks the room's noise floor,
    starts on GATE_ONSET_S of sound above it (keeping GATE_PREROLL_S before, so the first word is whole)
    and ends after GATE_END_S of quiet or GATE_MAX_S. feed() returns the utterance when one ends."""

    def __init__(self) -> None:
        self.floor = 60.0
        self.reset()

    def reset(self) -> None:
        self.pre: list[bytes] = []
        self.frames: list[bytes] = []
        self.loud = self.quiet = 0.0
        self.active = False

    def threshold(self) -> float:
        return max(GATE_MIN_LEVEL, self.floor * 2.5)

    def feed(self, chunk: bytes, level: float | None = None) -> bytes | None:
        level = _rms(chunk) if level is None else level
        secs = len(chunk) / 2 / RATE
        loud = level > self.threshold()
        if not self.active:
            if loud:
                self.loud += secs
            else:
                self.floor += (level - self.floor) * 0.05  # follow the room, slowly
                self.loud = 0.0
            self.pre.append(chunk)
            while len(self.pre) * secs > GATE_PREROLL_S + GATE_ONSET_S:
                self.pre.pop(0)
            if self.loud >= GATE_ONSET_S:
                self.active, self.frames, self.pre, self.quiet = True, self.pre, [], 0.0
            return None
        self.frames.append(chunk)
        self.quiet = 0.0 if loud else self.quiet + secs
        if self.quiet >= GATE_END_S or len(self.frames) * secs >= GATE_MAX_S:
            pcm = b"".join(self.frames)
            self.reset()
            return pcm
        return None


_NAME = re.compile(r"\b(jarvis|jarvys|jervis|jarvas|jarves|javis)\b|जार्विस|जारविस|जार्वेस", re.I)
def addressed(text: str) -> bool:
    """Was this speech meant for JARVIS? Only if it names JARVIS: anything else is someone else's conversation."""
    return bool(_NAME.search(text))


def asr_ready() -> bool:
    from . import asr

    return asr.recognizer() is not None


def normalise(pcm: bytes, target_peak: int = 20000) -> bytes:
    """Bring quiet speech up to a healthy level (at most 30x) so Whisper hears it clearly."""
    a = array.array("h", pcm)
    peak = max((abs(x) for x in a), default=0)
    if not peak or peak >= target_peak:
        return pcm
    gain = min(30.0, target_peak / peak)
    return array.array("h", (max(-32768, min(32767, int(x * gain))) for x in a)).tobytes()


def to_wav(pcm: bytes) -> bytes:
    pcm = normalise(pcm)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return buf.getvalue()


def clean_transcript(text: str, strip_name: bool = True) -> str:
    """Drop Whisper's descriptions of non-speech, e.g. "(birds chirping)", "[Music]", "*sigh*"."""
    text = re.sub(r"\([^)]*\)|\[[^\]]*\]|\*[^*]*\*", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" .,-")
    if strip_name:
        text = re.sub(r"^(hey|ok|okay|हे|ओके)?\s*(jarvis\b|जार्विस|जारविस)[\s,.!?।-]*", "", text, flags=re.I)  # the name is not part of the request
    return text if re.search(r"[A-Za-z\u0900-\u097F]{2,}", text) else ""


def transcribe(wav: bytes, setup: dict[str, Any], strip_name: bool = True) -> str:
    """NVIDIA Parakeet when its model is unpacked (asr.py), otherwise Whisper."""
    from . import asr

    hindi = setup.get("hears_hindi")
    model = None if hindi else asr.recognizer()  # Parakeet only knows English
    if model is not None:
        return clean_transcript(model.transcribe(wav[44:]), strip_name)  # the WAV header is 44 bytes
    fd, path = tempfile.mkstemp(prefix="jarvis-voice-", suffix=".wav")
    os.close(fd)
    try:
        Path(path).write_bytes(wav)
        threads = str(max(2, (os.cpu_count() or 4) // 2))
        # Whisper always encodes a 30 s window; a short clip only needs the part it fills (3x faster).
        secs = max(0.0, (len(wav) - 44) / 2 / RATE)
        ctx = str(min(1500, max(256, int(secs / 30 * 1500) + 128)))
        r = subprocess.run([setup["whisper"], "-m", setup["whisper_model"], "-f", path, "-l", "hi" if hindi else "en", "-nt", "-np", "-t", threads, "-ac", ctx],
                           capture_output=True, text=True, timeout=90, creationflags=win.CREATE_NO_WINDOW | win.ABOVE_NORMAL_PRIORITY_CLASS)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout).strip().splitlines()[-1] if (r.stderr or r.stdout).strip() else f"whisper exited {r.returncode}")
        return clean_transcript(" ".join(line.strip() for line in r.stdout.splitlines() if line.strip()), strip_name)
    finally:
        Path(path).unlink(missing_ok=True)


class Voice:
    """Owns the wake listener, listening/transcribing and speech. `emit` sends events to the backend."""

    def __init__(self, emit: Callable[[dict[str, Any]], None]) -> None:
        self.emit = emit
        self.enabled = False
        self.mode = "live"  # live: the backend runs a Gemini Live session; local: Whisper + Piper here
        self.live_busy: Callable[[], bool] = lambda: False
        self.live_talking: Callable[[], bool] = lambda: False  # JARVIS's live reply is coming out of the speakers
        self.on_barge: Callable[[], None] = lambda: None  # stop that reply now
        self._wake: threading.Thread | None = None
        self._wake_stop = threading.Event()
        self._busy = threading.Lock()
        self._stop_listening = threading.Event()
        self.levels = speech.Levels(emit)
        self.speaker = speech.Speaker(emit, self.levels)
        self.any_speech = True  # in local mode, also wake on "Jarvis" anywhere in a sentence
        self._hearing = threading.Lock()  # one transcription at a time
        self._quiet_until = 0.0
        self.threshold: float = wakeword.THRESHOLD
        self._detector: wakeword.WakeWord | None = None
        self._detector_lock = threading.Lock()
        self._wake_conditioner = _WakeAudioConditioner()
        self._wake_enroll_lock = threading.RLock()
        self._pending_wake_samples: list[Any] = []
        self._ext_live_active = False
        self._live_state_changed = threading.Event()
        self._resume_wake_at = 0.0
        self.mic_open: bool = False
        self.mic_error: str = ""

    def _verifier_info(self) -> tuple[bool, int]:
        det = self._detector
        if det is not None:
            v = getattr(det, "verifier", None)
            if v is not None:
                return True, int(getattr(v, "sample_count", 0))
        v = wakeword.PersonalWakeVerifier.load(wakeword.verifier_path())
        if v is not None:
            return True, v.sample_count
        return False, 0

    def _is_live_busy(self) -> bool:
        return bool(self._ext_live_active or self.live_busy())

    def set_live_active(self, active: bool) -> dict[str, Any]:
        """Update whether Gemini Live owns the microphone; releases PortAudio while active."""
        was = self._ext_live_active
        self._ext_live_active = bool(active)
        if was and not self._ext_live_active:
            self._resume_wake_at = time.monotonic() + 0.8
        elif self._ext_live_active:
            self._resume_wake_at = 0.0
            self.mic_open = False
            self.mic_error = ""
        self._live_state_changed.set()
        return {"live_active": self._ext_live_active}

    def wake_status(self) -> dict[str, Any]:
        st = prepare_wake()
        with self._wake_enroll_lock:
            pending = len(self._pending_wake_samples)
        enrolled, v_samples = self._verifier_info()
        return {
            **st,
            "enabled": self.enabled,
            "mode": self.mode,
            "threshold": self.threshold,
            "live_active": self._is_live_busy(),
            "mic_open": bool(self.mic_open),
            "mic_error": str(self.mic_error or ""),
            "verifier_enrolled": enrolled,
            "verifier_samples": v_samples,
            "pending_samples": pending,
        }

    # ----- wake word -----

    def set_enabled(
        self,
        enabled: bool,
        mode: str | None = None,
        language: str | None = None,
        threshold: float | int | None = None,
    ) -> dict[str, Any]:
        set_language(language)
        if mode in ("live", "local"):
            self.mode = mode
        if threshold is not None:
            self.threshold = wakeword.clamp_threshold(threshold)
            if self._detector is not None:
                self._detector.threshold = self.threshold

        if self.mode == "live":
            setup = prepare_wake()
        else:
            setup = prepare()

        if enabled and not setup["ready"]:
            self.enabled = False
            self.mic_open = False
            self.mic_error = ""
            if self._wake is not None:
                self._wake_stop.set()
                self._live_state_changed.set()
                self._wake = None
            return {"enabled": False, **setup}
        self.enabled = bool(enabled)
        if not self.enabled:
            self.mic_open = False
            self.mic_error = ""
        if self.enabled and self.mode == "local":
            from . import asr

            threading.Thread(target=asr.recognizer, daemon=True).start()  # load Parakeet now, not on the first request
            if setup.get("piper"):  # typed replies are spoken too, in local mode
                self.speaker.setup(setup["piper"], setup["voice_model"])  # load Piper now, not on the first reply
        if self.enabled and (self._wake is None or not self._wake.is_alive()):
            self._wake_stop = threading.Event()
            self._live_state_changed.clear()
            self._wake = threading.Thread(target=self._wake_loop, args=(self._wake_stop,), daemon=True)
            self._wake.start()
        if not self.enabled and self._wake is not None:
            self._wake_stop.set()  # the loop closes the microphone within 80 ms
            self._live_state_changed.set()
            self._wake = None
        return {
            "enabled": self.enabled,
            "threshold": self.threshold,
            "live_active": self._is_live_busy(),
            "mic_open": bool(self.mic_open),
            "mic_error": str(self.mic_error or ""),
            **setup,
        }

    def record_wake_sample(self, duration_s: float = 2.2) -> dict[str, Any]:
        """Pause live wake loop if running, record one wake utterance, extract embeddings, and buffer it."""
        import sounddevice as sd

        setup = prepare_wake()
        if not setup.get("ready"):
            missing = ", ".join(setup.get("missing") or []) or "wake models missing"
            raise RuntimeError(f"Wake word models are not ready: {missing}")

        dur = max(1.3, min(4.0, float(duration_s or 2.2)))
        with self._wake_enroll_lock:
            if not self._busy.acquire(blocking=False):
                raise RuntimeError("Microphone capture is busy; try again in a moment.")
            try:
                self._live_state_changed.set()
                deadline = time.monotonic() + 1.5
                while self.mic_open and time.monotonic() < deadline:
                    time.sleep(0.02)

                in_dev = speech.resolve_device(speech._INPUT_DEVICE, "input")
                cond = _WakeAudioConditioner()
                pieces: list[bytes] = []
                stream, native_rate, channels, read_frames = _open_wake_stream(sd, in_dev)
                chunk_s = max(0.01, float(read_frames) / float(native_rate))
                steps = max(1, int(math.ceil(dur / chunk_s)))
                with stream as mic:
                    for _ in range(steps):
                        data, _ = mic.read(read_frames)
                        mono_16k = _to_16k_mono_pcm(bytes(data), native_rate, channels)
                        if mono_16k:
                            pieces.append(cond.process(mono_16k))
                pcm = b"".join(pieces)
            finally:
                self._resume_wake_at = time.monotonic() + 0.3
                self._busy.release()
                self._live_state_changed.set()

            rms = _rms(pcm)
            if rms < 180.0:
                return {
                    "ok": False,
                    "error": "Too quiet — please say 'Hey JARVIS' naturally closer to the mic.",
                    "count": len(self._pending_wake_samples),
                    "target": 5,
                    "stage1_score": 0.0,
                    "rms": round(rms, 1),
                }

            with self._detector_lock:
                det = self._detector or wakeword.WakeWord(voice_dir() / "downloads", threshold=self.threshold)
                window = det.extract_embeddings(pcm)
                s1_score = float(getattr(det, "last_extract_score", 0.0))

            self._pending_wake_samples.append(window)
            if len(self._pending_wake_samples) > 5:
                self._pending_wake_samples = self._pending_wake_samples[-5:]
            return {
                "ok": True,
                "count": len(self._pending_wake_samples),
                "target": 5,
                "stage1_score": round(s1_score, 3),
                "rms": round(rms, 1),
            }

    def finish_wake_enrollment(self) -> dict[str, Any]:
        """Save pending wake embeddings to wake_verifier.npz and hot-reload the active detector."""
        with self._wake_enroll_lock:
            count = len(self._pending_wake_samples)
            if count < 3:
                return {
                    "ok": False,
                    "error": f"Record at least 3 wake samples before finishing (have {count}).",
                    "count": count,
                    "target": 5,
                    **self.wake_status(),
                }
            verifier = wakeword.PersonalWakeVerifier(self._pending_wake_samples)
            verifier.save(wakeword.verifier_path())
            with self._detector_lock:
                if self._detector is not None:
                    self._detector.set_verifier(verifier)
            self._pending_wake_samples.clear()
            return {
                "ok": True,
                "enrolled": True,
                "samples": verifier.sample_count,
                **self.wake_status(),
            }

    def clear_wake_enrollment(self) -> dict[str, Any]:
        """Remove saved PersonalWakeVerifier templates and unload from active detector."""
        with self._wake_enroll_lock:
            self._pending_wake_samples.clear()
            try:
                wakeword.verifier_path().unlink(missing_ok=True)
            except OSError:
                pass
            with self._detector_lock:
                if self._detector is not None:
                    self._detector.set_verifier(None)
            return {
                "ok": True,
                "enrolled": False,
                "samples": 0,
                **self.wake_status(),
            }

    def _wake_loop(self, stop: threading.Event) -> None:
        import sounddevice as sd

        from .wakeword import PersonalWakeVerifier, WakeWord

        try:
            verifier = PersonalWakeVerifier.load(wakeword.verifier_path())
            detector = WakeWord(voice_dir() / "downloads", threshold=self.threshold)
            if verifier is not None and hasattr(detector, "set_verifier"):
                detector.set_verifier(verifier)
            self._detector = detector
        except Exception as e:  # noqa: BLE001
            log.exception("wake word models could not load")
            self.mic_open = False
            self.mic_error = _short_mic_error(e)
            self.emit({"event": "error", "message": f"Wake word could not start: {e}"})
            return
        gate = SpeechGate()
        conditioner = self._wake_conditioner
        recent: list[bytes] = []  # the last ~1.6 s, to check who said "Hey JARVIS"
        logged_native_cfg: tuple[int, int, Any] | None = None
        last_near_miss_at = 0.0
        log.info("listening for JARVIS (wake word%s, threshold=%.2f)", " and any speech" if (self.mode == "local" and self.any_speech) else "", self.threshold)
        try:
            while not stop.is_set():
                # Release PortAudio completely while WebView2 Live or local capture owns the mic.
                while not stop.is_set() and (
                    self._is_live_busy()
                    or self._busy.locked()
                    or time.monotonic() < self._resume_wake_at
                ):
                    self.mic_open = False
                    if self._is_live_busy():
                        self.mic_error = ""
                    with self._detector_lock:
                        detector.reset()
                    conditioner.reset()
                    gate.reset()
                    recent.clear()
                    self._live_state_changed.clear()
                    if self._is_live_busy() or self._busy.locked():
                        wait_s = 0.25
                    else:
                        rem = self._resume_wake_at - time.monotonic()
                        wait_s = min(0.25, max(0.02, rem))
                    self._live_state_changed.wait(timeout=wait_s)
                if stop.is_set():
                    break
                in_dev = speech.resolve_device(speech._INPUT_DEVICE, "input")
                try:
                    stream, native_rate, channels, read_frames = _open_wake_stream(sd, in_dev)
                    if (native_rate != RATE or channels != 1) and logged_native_cfg != (native_rate, channels, in_dev):
                        log.info("wake mic opened at resampled rate=%d -> %d, channels=%d", native_rate, RATE, channels)
                        logged_native_cfg = (native_rate, channels, in_dev)
                    with stream as mic:
                        conditioner.reset()
                        self.mic_open = True
                        self.mic_error = ""
                        try:
                            while not stop.is_set():
                                if self._is_live_busy() or self._busy.locked():
                                    with self._detector_lock:
                                        detector.reset()
                                    gate.reset()
                                    break
                                data, _ = mic.read(read_frames)
                                mono = _to_16k_mono_pcm(bytes(data), native_rate, channels)
                                if not mono:
                                    continue
                                chunk = conditioner.process(mono)
                                now = time.monotonic()
                                if self._is_live_busy() or self._busy.locked() or now < self._quiet_until:
                                    with self._detector_lock:
                                        detector.reset()
                                    gate.reset()
                                    if self._is_live_busy() or self._busy.locked():
                                        break
                                    continue
                                recent = (recent + [chunk])[-20:]
                                with self._detector_lock:
                                    detector.threshold = self.threshold
                                    detect_fn = getattr(detector, "feed", None) or detector.heard
                                    score = detect_fn(chunk)
                                    raw_score = float(getattr(detector, "last_score", 0.0) or 0.0) if score is None else score
                                    v_score = float(getattr(detector, "last_verifier_score", 0.0) or 0.0)
                                if score is None and 0.15 <= raw_score and (raw_score < self.threshold or v_score > 0.0) and (now - last_near_miss_at) >= 3.0:
                                    last_near_miss_at = now
                                    if v_score > 0.0:
                                        log.info("wake near-miss score=%.2f verifier=%.2f (threshold=%.2f)", raw_score, v_score, self.threshold)
                                    else:
                                        log.info("wake near-miss score=%.2f (threshold=%.2f)", raw_score, self.threshold)
                                if score is not None and not self._is_user(b"".join(recent)):
                                    log.info("wake word heard (%.2f) in someone else's voice; ignored", score)
                                    score = None
                                if score is not None:
                                    log.info("wake word heard (%.2f)", score)
                                    with self._detector_lock:
                                        detector.reset()
                                    gate.reset()
                                    recent.clear()
                                    self._quiet_until = now + 3.0
                                    self.on_wake(score)
                                    if self.mode == "live":
                                        # Drop PortAudio immediately so WebView2 WebRTC AEC3 opens uncontested.
                                        self._resume_wake_at = now + 2.0
                                        break
                                    continue
                                if self.mode == "live" or not self.any_speech or self._hearing.locked():
                                    continue
                                pcm = gate.feed(chunk)
                                if pcm:
                                    threading.Thread(target=self._consider, args=(pcm,), daemon=True).start()
                        finally:
                            self.mic_open = False
                except Exception as e:  # noqa: BLE001 - device unplugged or busy: try again shortly
                    self.mic_open = False
                    if self.enabled and not self._is_live_busy() and not stop.is_set():
                        self.mic_error = _short_mic_error(e)
                    else:
                        self.mic_error = ""
                    log.warning("microphone unavailable (%s); retrying in 3s", e)
                    stop.wait(3)
        finally:
            self.mic_open = False
            if not self.enabled or self._is_live_busy():
                self.mic_error = ""
            with self._detector_lock:
                self._detector = None

    def _consider(self, pcm: bytes) -> None:
        """Transcribe an overheard utterance and wake if it was meant for JARVIS."""
        if not self._hearing.acquire(blocking=False):
            return
        try:
            setup = prepare()
            if not setup.get("whisper") and not asr_ready() or setup.get("hears_hindi") and not setup.get("whisper"):
                return  # without a speech recognizer only "Hey JARVIS" wakes it
            raw = transcribe(to_wav(pcm), setup, strip_name=False)
            if not raw or not addressed(raw):
                if raw:
                    log.info("overheard speech without the name; ignored (%d words)", len(raw.split()))
                return
            if not self._is_user(pcm):
                log.info("JARVIS was named, but not in the user's voice; ignored")
                return
            if self._busy.locked() or self.live_busy():
                return
            log.info("woken by speech naming JARVIS")
            self._quiet_until = time.monotonic() + 3.0
            if self.mode == "live":
                self.emit({"event": "wake", "text": raw})  # the backend opens a live session that answers it
                return
            request = clean_transcript(raw)
            if len(request.split()) >= 2:
                self.stop_speaking()
                self.emit({"event": "transcript", "text": request})
            else:
                self.on_wake(1.0)  # just the name or a greeting: listen for the request
        except Exception:  # noqa: BLE001 - never kill the listener
            log.exception("could not consider overheard speech")
        finally:
            self._hearing.release()

    @staticmethod
    def _is_user(pcm: bytes) -> bool:
        """With a voiceprint enrolled, only the user's voice may wake JARVIS. Without one, anyone can."""
        from . import speaker

        v = speaker.verifier()
        if v is None or not v.enrolled:
            return True
        try:
            return v.is_user(pcm)
        except Exception:  # noqa: BLE001 - too short to judge, or a model hiccup: not proven to be the user
            return False

    def enroll(self, seconds: float = 15.0) -> dict[str, Any]:
        """Record the user reading aloud and make their voiceprint. Wakes are paused meanwhile."""
        import sounddevice as sd

        from . import speaker

        v = speaker.verifier()
        if v is None:
            raise RuntimeError(f"The speaker model ({speaker.MODEL}) is not in the voice downloads folder.")
        seconds = max(9.0, min(float(seconds), 30.0))
        self._quiet_until = time.monotonic() + seconds + 2
        self.emit({"event": "enrolling", "seconds": seconds})
        frames = []
        in_dev = speech.resolve_device(speech._INPUT_DEVICE, "input")
        with sd.RawInputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=1600, device=in_dev) as mic:
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                data, _ = mic.read(1600)
                frames.append(bytes(data))
        try:
            return v.enroll(b"".join(frames))
        finally:
            self._quiet_until = time.monotonic() + 1

    def on_wake(self, confidence: float = 1.0, by_voice: bool = True) -> None:
        """by_voice: woken by speech (check the request is the user's too); False for the mic button."""
        if self.mode == "live":
            self.emit({"event": "wake", "confidence": confidence})  # the backend opens a live session
            return
        self.stop_speaking()
        if not self._busy.acquire(blocking=False):
            return  # already listening
        threading.Thread(target=self._listen, args=(confidence, by_voice), daemon=True).start()

    def _listen(self, confidence: float, by_voice: bool = True) -> None:
        try:
            setup = prepare()
            win_beep()
            self.emit({"event": "listening", "confidence": confidence})
            self._stop_listening.clear()
            pcm = record_utterance(self._stop_listening, lambda d: self.levels.feed("user", d, RATE))
            if not pcm:
                self.emit({"event": "idle", "reason": "no speech heard"})
                return
            if by_voice and not self._is_user(pcm):
                log.info("the request after the wake word was not in the user's voice; ignored")
                self.emit({"event": "idle", "reason": "that wasn't your voice"})
                return
            self.emit({"event": "transcribing"})
            text = transcribe(to_wav(pcm), setup)
            if text:
                self.emit({"event": "transcript", "text": text})
            else:
                self.emit({"event": "idle", "reason": "could not make out any words"})
        except Exception as e:  # noqa: BLE001 - report, never kill the agent
            log.exception("voice capture failed")
            self.emit({"event": "error", "message": f"Voice input failed: {e}"})
        finally:
            self._busy.release()

    # ----- speech -----

    def speak(self, text: str, queue_after: bool = False) -> dict[str, Any]:
        """Say text with Piper, sentence by sentence; queue_after adds to what is already being said."""
        setup = prepare()
        if not (setup.get("piper") and Path(setup.get("voice_model", "")).is_file()):
            return {"spoken": False, **setup}
        self.speaker.setup(setup["piper"], setup["voice_model"])
        return {"spoken": True, "sentences": self.speaker.say(text, queue_after)}

    def stop_speaking(self) -> None:
        self.speaker.stop()
        try:
            self.on_barge()
        except Exception:  # noqa: BLE001
            pass


_VOICE: Voice | None = None


def attach(emit: Callable[[dict[str, Any]], None]) -> None:
    global _VOICE
    _VOICE = Voice(emit)


def instance() -> Voice:
    if _VOICE is None:
        raise RuntimeError("voice is not initialised")
    return _VOICE


def win_beep() -> None:
    """A soft two-tone cue that JARVIS is listening."""
    try:
        import winsound

        winsound.Beep(880, 70)
        winsound.Beep(1320, 90)
    except RuntimeError:
        pass
