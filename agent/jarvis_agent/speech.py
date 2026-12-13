"""Offline speech output, and the voice levels that drive the arc reactor.

Speech: Piper stays loaded (its --output_dir mode reads one sentence per line and writes one WAV each), so
only the first sentence pays for loading. Text is split into sentences; the next one is synthesized while
the current one plays, and say(..., queue=True) lets a reply be spoken sentence by sentence as it streams
in. Playback goes through sounddevice in small blocks, so stop() is immediate.

Levels: whatever JARVIS says, and what the user says while it listens, is measured every 50 ms and sent to
the UI in batches of five (four events a second), so the core can pulse with the actual voice."""
from __future__ import annotations

import array
import logging
import math
import queue
import re
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any, Callable

from . import win

log = logging.getLogger("jarvis.speech")

STEP_S = 0.05  # one level value per 50 ms
BATCH = 5  # values per event: four events a second

_INPUT_DEVICE = ""
_OUTPUT_DEVICE = ""
_HOSTAPI_ORDER = {
    "Windows WASAPI": 0,
    "Windows DirectSound": 1,
    "MME": 2,
}


def pcm_rms(pcm: bytes) -> float:
    """Compute RMS amplitude of 16-bit signed mono PCM samples cleanly in pure stdlib."""
    samples = array.array("h", pcm)
    if not samples:
        return 0.0
    return math.sqrt(sum(x * x for x in samples) / len(samples))


def set_devices(input_name: str = "", output_name: str = "") -> None:
    """Set preferred PortAudio device names (empty string uses OS default WASAPI shared device)."""
    global _INPUT_DEVICE, _OUTPUT_DEVICE
    _INPUT_DEVICE = str(input_name or "").strip()
    _OUTPUT_DEVICE = str(output_name or "").strip()


def _hostapi_info(sd: Any) -> dict[int, dict[str, Any]]:
    try:
        apis = list(sd.query_hostapis())
    except Exception:  # noqa: BLE001 - fake/mock sounddevice in tests may omit query_hostapis
        return {}
    out: dict[int, dict[str, Any]] = {}
    for i, a in enumerate(apis):
        name = str(a.get("name", "")).strip()
        out[i] = {
            "name": name,
            "rank": _HOSTAPI_ORDER.get(name, 99),
            "default_input": a.get("default_input_device", -1),
            "default_output": a.get("default_output_device", -1),
        }
    return out


def _same_device_name(existing_low: str, candidate_low: str) -> bool:
    """Match exact names or 31-character MME-truncated duplicates of a full WASAPI device name."""
    if existing_low == candidate_low:
        return True
    shorter, longer = (candidate_low, existing_low) if len(candidate_low) <= len(existing_low) else (existing_low, candidate_low)
    return len(shorter) >= 24 and longer.startswith(shorter)


def _enumerate_kind(sd: Any, kind: str) -> list[dict[str, Any]]:
    """Return deduplicated audio devices ranked by Windows WASAPI -> DirectSound -> MME (excluding WDM-KS)."""
    apis = _hostapi_info(sd)
    chan_key = "max_input_channels" if kind == "input" else "max_output_channels"
    def_key = "default_input" if kind == "input" else "default_output"
    try:
        devs = list(sd.query_devices())
    except Exception:  # noqa: BLE001
        return []

    raw: list[dict[str, Any]] = []
    for i, d in enumerate(devs):
        if int(d.get(chan_key, 0) or 0) <= 0:
            continue
        name = str(d.get("name", "")).strip()
        low_n = name.lower()
        if not name or low_n.startswith("microsoft sound mapper") or low_n in ("primary sound capture driver", "primary sound driver"):
            continue
        ha_idx = int(d.get("hostapi", 0) or 0)
        ha = apis.get(ha_idx, {"name": "default", "rank": 0, def_key: -1})
        raw.append({
            "index": i,
            "name": name,
            "host_api": ha["name"],
            "rank": ha["rank"],
            "is_default": ha.get(def_key) == i,
            "default_samplerate": float(d.get("default_samplerate") or 48000.0),
            "channels": int(d.get(chan_key) or 1),
            "is_wasapi": ha["name"] == "Windows WASAPI",
        })

    # Prefer WASAPI / DirectSound / MME; only fall back to WDM-KS if nothing else exists at all.
    preferred = [r for r in raw if r["rank"] < 99]
    pool = preferred if preferred else raw
    pool.sort(key=lambda r: (r["rank"], 0 if r["is_default"] else 1, r["index"]))

    deduped: list[dict[str, Any]] = []
    seen_lows: list[str] = []
    for entry in pool:
        low = entry["name"].lower().strip()
        if any(_same_device_name(s, low) for s in seen_lows):
            continue
        seen_lows.append(low)
        deduped.append(entry)
    return deduped


def resolve_device_info(name: str, kind: str) -> dict[str, Any]:
    """Resolve explicit device name or host default, preferring Windows WASAPI shared mode."""
    wanted = str(name or "").strip().lower()
    fallback = {
        "index": None,
        "name": name or "default",
        "host_api": "default",
        "default_samplerate": 16000.0 if kind == "input" else 24000.0,
        "channels": 1,
        "is_wasapi": False,
    }
    try:
        import sounddevice as sd
    except Exception:  # noqa: BLE001
        return fallback

    entries = _enumerate_kind(sd, kind)
    if not entries:
        return fallback
    if not wanted:
        # Pick highest-ranked host API's default (e.g., Windows WASAPI default device)
        picked = next((e for e in entries if e["is_default"] and e["is_wasapi"]), None)
        if picked is None:
            picked = next((e for e in entries if e["is_default"]), entries[0])
        return picked

    exact = next((e for e in entries if e["name"].lower() == wanted), None)
    if exact is not None:
        return exact
    pref = next((e for e in entries if _same_device_name(e["name"].lower(), wanted) or wanted in e["name"].lower()), None)
    if pref is not None:
        return pref
    # Saved device (e.g. unplugged Bluetooth headset) is not connected: fall back to active WASAPI default.
    picked = next((e for e in entries if e["is_default"] and e["is_wasapi"]), None)
    if picked is None:
        picked = next((e for e in entries if e["is_default"]), entries[0])
    log.info("saved audio %s device %r not connected; using %s (%s)", kind, name, picked["name"], picked["host_api"])
    return picked


def resolve_device(name: str, kind: str) -> int | None:
    """Resolve a user-chosen audio device name to its WASAPI-preferred sounddevice index, or None for default."""
    return resolve_device_info(name, kind).get("index")


def list_devices() -> dict[str, Any]:
    """Enumerate deduplicated available audio input/output devices preferring Windows WASAPI."""
    inputs: list[str] = []
    outputs: list[str] = []
    try:
        import sounddevice as sd

        inputs = [e["name"] for e in _enumerate_kind(sd, "input")]
        outputs = [e["name"] for e in _enumerate_kind(sd, "output")]
    except Exception:  # noqa: BLE001
        pass
    return {"inputs": inputs, "outputs": outputs, "input": _INPUT_DEVICE, "output": _OUTPUT_DEVICE}


def _wasapi_shared_extra(sd: Any, is_wasapi: bool, auto_convert: bool = True) -> Any:
    if not is_wasapi or not hasattr(sd, "WasapiSettings"):
        return None
    try:
        return sd.WasapiSettings(exclusive=False, auto_convert=auto_convert)
    except TypeError:
        try:
            return sd.WasapiSettings(exclusive=False)
        except Exception:  # noqa: BLE001
            return None


class Levels:
    """Turns audio into 0..1 loudness values and sends them in small batches."""

    def __init__(self, emit: Callable[[dict[str, Any]], None]) -> None:
        self.emit = emit
        self._lock = threading.Lock()
        self._pending: dict[str, list[float]] = {}
        self._rest: dict[str, bytes] = {}
        self._floor: dict[str, float] = {}  # background noise per source, so silence reads as 0
        self._silent: dict[str, bool] = {}

    def feed(self, who: str, pcm: bytes, rate: int) -> None:
        """who: 'jarvis' (its voice) or 'user' (the microphone while listening)."""
        step = int(rate * STEP_S) * 2
        ref = 9000.0 if who == "jarvis" else 2200.0  # laptop mics are quiet: scale the user's voice up
        with self._lock:
            data = self._rest.get(who, b"") + pcm
            out = self._pending.setdefault(who, [])
            i = 0
            while i + step <= len(data):
                a = array.array("h", data[i:i + step])
                rms = math.sqrt(sum(x * x for x in a) / len(a))
                floor = self._floor.get(who, rms)
                # follow the noise floor down quickly and up slowly: speech rises far above it
                floor = floor + (rms - floor) * (0.3 if rms < floor else 0.003)
                self._floor[who] = floor
                above = max(0.0, rms - floor * 1.8)
                out.append(round(min(1.0, (above / ref) ** 0.6), 2))
                i += step
            self._rest[who] = data[i:]
            while len(out) >= BATCH:
                batch, out[:] = out[:BATCH], out[BATCH:]
                quiet = max(batch) < 0.03
                if quiet and self._silent.get(who):
                    continue  # nothing to show, and the UI already knows it went quiet
                self._silent[who] = quiet
                self.emit({"event": "levels", "who": who, "v": batch})


def sentences(text: str) -> list[str]:
    """Split into sentences, keeping very short ones with the next so the voice doesn't stutter."""
    parts = [p.strip() for p in re.split(r"(?<=[.!?…।])\s+|\n+", text) if p.strip()]  # । ends a Hindi sentence
    out: list[str] = []
    for p in parts:
        if out and len(out[-1]) < 25:
            out[-1] = f"{out[-1]} {p}"
        else:
            out.append(p)
    return out


class Piper:
    """One long-running piper.exe: a line of text in, the path of its WAV out."""

    def __init__(self, exe: str, model: str) -> None:
        self.exe, self.model = exe, model
        self.dir = Path(tempfile.mkdtemp(prefix="jarvis-tts-"))
        self.proc: subprocess.Popen | None = None
        self.lock = threading.Lock()

    def _start(self) -> subprocess.Popen:
        if self.proc is None or self.proc.poll() is not None:
            self.proc = subprocess.Popen(
                [self.exe, "--model", self.model, "--output_dir", str(self.dir), "--sentence_silence", "0.1"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                cwd=str(Path(self.exe).parent), creationflags=win.CREATE_NO_WINDOW | win.ABOVE_NORMAL_PRIORITY_CLASS)
        return self.proc

    def synth(self, text: str) -> Path:
        line = re.sub(r"\s+", " ", text).strip()
        with self.lock:
            for attempt in range(2):
                p = self._start()
                try:
                    p.stdin.write(line + "\n")
                    p.stdin.flush()
                    out = p.stdout.readline().strip()
                except (OSError, ValueError):
                    out = ""
                if out and Path(out).is_file():
                    return Path(out)
                self.close()  # crashed or stuck: start a fresh one and try once more
        raise RuntimeError("Piper did not produce speech.")

    def warm(self) -> None:
        try:
            self.synth("Ready.").unlink(missing_ok=True)
        except Exception:  # noqa: BLE001 - the first real sentence will report it
            pass

    def close(self) -> None:
        if self.proc is not None:
            try:
                self.proc.kill()
            except OSError:
                pass
        self.proc = None


def open_output(rate: int) -> Any:
    """A started shared-mode output stream on configured WASAPI device or best host fallback."""
    import sounddevice as sd

    info = resolve_device_info(_OUTPUT_DEVICE, "output")
    dev = info.get("index")
    is_wasapi = bool(info.get("is_wasapi"))
    extra = _wasapi_shared_extra(sd, is_wasapi, auto_convert=True)
    latency = "low" if is_wasapi else "high"
    attempts: list[dict[str, Any]] = [
        {"samplerate": rate, "channels": 1, "dtype": "int16", "latency": latency, "device": dev,
         **({"extra_settings": extra} if extra is not None else {})},
        {"samplerate": rate, "channels": 1, "dtype": "int16", "latency": "high", "device": dev},
    ]
    if dev is not None:
        attempts.append({"samplerate": rate, "channels": 1, "dtype": "int16", "latency": "high", "device": None})
    last_err: Exception | None = None
    for kw in attempts:
        try:
            out = sd.RawOutputStream(**kw)
            out.start()
            return out
        except Exception as e:  # noqa: BLE001
            last_err = e
    raise last_err if last_err is not None else RuntimeError("Could not open audio output stream.")


def open_input_stream(target_rate: int = 16000, frame_ms: int = 20, preferred_name: str = "") -> tuple[Any, dict[str, Any]]:
    """Open shared-mode WASAPI input stream, preferring native device rate + clean FIR resampling over noisy OS SRC."""
    import sounddevice as sd

    info = resolve_device_info(preferred_name or _INPUT_DEVICE, "input")
    dev = info.get("index")
    is_wasapi = bool(info.get("is_wasapi"))
    native_sr = int(round(float(info.get("default_samplerate") or target_rate)))
    max_ch = max(1, int(info.get("channels") or 1))
    extra_native = _wasapi_shared_extra(sd, is_wasapi, auto_convert=False)
    extra_auto = _wasapi_shared_extra(sd, is_wasapi, auto_convert=True)
    latency = "low" if is_wasapi else "high"

    target_block = max(160, int(target_rate * frame_ms // 1000))
    native_block = max(160, int(native_sr * frame_ms // 1000))
    configs: list[tuple[int, int, int, Any, str, int | None, bool]] = []
    if is_wasapi and native_sr != target_rate:
        # Native hardware rate with auto_convert=False avoids Windows WASAPI 16 kHz SRC boost/noise on Intel SST arrays.
        configs.append((native_sr, 1, native_block, extra_native, latency, dev, False))
        if max_ch >= 2:
            configs.append((native_sr, min(2, max_ch), native_block, extra_native, latency, dev, False))
        configs.append((target_rate, 1, target_block, extra_auto, latency, dev, True))
    else:
        configs.append((target_rate, 1, target_block, extra_auto, latency, dev, bool(extra_auto)))
        if native_sr != target_rate or extra_auto is not None:
            configs.append((native_sr, 1, native_block, None, latency, dev, False))
            if max_ch >= 2:
                configs.append((native_sr, min(2, max_ch), native_block, None, latency, dev, False))
    if dev is not None:
        configs.append((target_rate, 1, target_block, None, "high", None, False))

    last_err: Exception | None = None
    for sr, ch, bs, ext, lat, d_idx, auto_conv in configs:
        kw: dict[str, Any] = {
            "samplerate": sr,
            "channels": ch,
            "dtype": "int16",
            "blocksize": bs,
            "latency": lat,
            "device": d_idx,
        }
        if ext is not None:
            kw["extra_settings"] = ext
        try:
            stream = sd.RawInputStream(**kw)
            meta = {
                "host_api": info.get("host_api", "default"),
                "device": info.get("name", "default"),
                "device_index": d_idx,
                "native_sr": sr,
                "channels": ch,
                "blocksize": bs,
                "target_sr": target_rate,
                "frame_ms": frame_ms,
                "is_wasapi": is_wasapi,
                "auto_convert": auto_conv,
            }
            return stream, meta
        except TypeError:
            # Test fakes/mocks without WasapiSettings/latency extra args
            stream = sd.RawInputStream(samplerate=target_rate, channels=1, dtype="int16", blocksize=target_block, device=d_idx)
            return stream, {
                "host_api": info.get("host_api", "default"),
                "device": info.get("name", "default"),
                "device_index": d_idx,
                "native_sr": target_rate,
                "channels": 1,
                "blocksize": target_block,
                "target_sr": target_rate,
                "frame_ms": frame_ms,
                "is_wasapi": is_wasapi,
                "auto_convert": False,
            }
        except Exception as e:  # noqa: BLE001
            last_err = e
    raise last_err if last_err is not None else RuntimeError("Could not open audio input stream.")


def _close(stream: Any) -> None:
    if stream is not None:
        try:
            stream.close()
        except Exception:  # noqa: BLE001 - the device may already be gone
            pass
    return None


class Speaker:
    """Sentence-by-sentence speech: synthesize ahead, play in order, stop at once."""

    def __init__(self, emit: Callable[[dict[str, Any]], None], levels: Levels) -> None:
        self.emit, self.levels = emit, levels
        self.piper: Piper | None = None
        self._text: queue.Queue[tuple[int, str]] = queue.Queue()
        self._audio: queue.Queue[tuple[int, Path | None, str]] = queue.Queue()  # (generation, audio, the sentence it says)
        self._gen = 0
        self._busy = False
        self._threads: list[threading.Thread] = []

    @property
    def speaking(self) -> bool:
        return self._busy

    def setup(self, exe: str, model: str) -> None:
        if self.piper is None or (self.piper.exe, self.piper.model) != (exe, model):
            if self.piper:
                self.piper.close()
            self.piper = Piper(exe, model)
            threading.Thread(target=self.piper.warm, daemon=True).start()
        if not self._threads:
            self._threads = [threading.Thread(target=self._synth_loop, daemon=True), threading.Thread(target=self._play_loop, daemon=True)]
            for t in self._threads:
                t.start()

    def say(self, text: str, queue_after: bool = False) -> int:
        """Speak text; with queue_after it follows what is already being said (a reply streaming in)."""
        if not queue_after:
            self.stop(quiet=True)
        parts = sentences(text)
        for s in parts:
            self._text.put((self._gen, s))
        return len(parts)

    def stop(self, quiet: bool = False) -> None:
        was = self._busy
        self._gen += 1
        for q in (self._text, self._audio):
            while True:
                try:
                    item = q.get_nowait()
                except queue.Empty:
                    break
                if q is self._audio and item[1]:
                    item[1].unlink(missing_ok=True)
        if was and not quiet:
            self.emit({"event": "idle", "reason": "interrupted"})

    def _synth_loop(self) -> None:
        while True:
            gen, text = self._text.get()
            if gen != self._gen or self.piper is None:
                continue
            try:
                self._audio.put((gen, self.piper.synth(text), text))
            except Exception as e:  # noqa: BLE001
                log.exception("speech synthesis failed")
                self.emit({"event": "error", "message": f"Could not speak: {e}"})
                self._audio.put((gen, None, text))

    def _play_loop(self) -> None:
        """One output stream stays open for a whole reply, with a generous buffer, so sentences run on without
        gaps and a busy CPU (a heavy app, the window's animation) cannot starve the speakers mid-word."""
        import sounddevice as sd

        win.boost_thread()
        out: Any = None
        out_rate = 0
        while True:
            try:
                gen, path, said = self._audio.get(timeout=2.0 if out is not None else None)
            except queue.Empty:
                out = _close(out)  # nothing more to say: release the device
                continue
            if path is None or gen != self._gen:
                if path:
                    path.unlink(missing_ok=True)
                continue
            try:
                with wave.open(str(path), "rb") as w:
                    rate, pcm = w.getframerate(), w.readframes(w.getnframes())
                if not self._busy:
                    self._busy = True
                    self.emit({"event": "speaking"})
                # the caption reveals this sentence word by word over exactly the time its audio takes to play
                self.emit({"event": "saying", "text": said, "duration_s": round(len(pcm) / 2 / rate, 2)})
                if out is None or rate != out_rate:
                    _close(out)
                    out, out_rate = open_output(rate), rate
                block = int(rate * STEP_S) * 2
                underruns = reopened = 0
                i = 0
                while i < len(pcm):
                    if gen != self._gen:
                        out.abort()  # stopped: drop what is still buffered, now
                        out = _close(out)
                        break
                    piece = pcm[i:i + block]
                    try:
                        underruns += bool(out.write(piece))
                    except sd.PortAudioError as e:
                        if reopened >= 2:
                            raise
                        reopened += 1  # the device vanished mid-sentence: pick up wherever Windows sends sound now
                        log.warning("sound device changed while speaking (%s); reopening", e)
                        _close(out)
                        time.sleep(0.4)
                        out = open_output(rate)
                        continue
                    self.levels.feed("jarvis", piece, rate)
                    i += block
                if underruns:
                    log.warning("speech ran dry %d times in one sentence (the CPU is very busy)", underruns)
            except Exception:  # noqa: BLE001
                log.exception("speech playback failed")
                out = _close(out)
            finally:
                path.unlink(missing_ok=True)
            if self._text.empty() and self._audio.empty():
                time.sleep(0.35)  # a streamed reply may still be sending its next sentence
                if self._text.empty() and self._audio.empty() and self._busy:
                    self._busy = False
                    if gen == self._gen:
                        self.emit({"event": "idle", "reason": "spoken"})
