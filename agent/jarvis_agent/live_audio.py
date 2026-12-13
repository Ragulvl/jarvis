"""Audio for live voice sessions: the microphone streamed to the backend, and the reply played as it arrives.

Mic: 16 kHz 16-bit mono in 20 ms frames. While JARVIS is talking the upstream gate holds silence until local
echo-aware barge-in confirms user speech (then flushes speaker output and forwards the 300 ms pre-roll).
Speaker: Gemini's 24 kHz 16-bit mono, queued and written to the default output device. Each reply is buffered PRIME_S before it starts, and again if the network falls behind, so a slow
line gives a brief pause instead of choppy audio. flush() drops whatever has not been played yet, so an
interruption is instant."""
from __future__ import annotations

import base64
from collections import deque
import logging
import os
import queue
import threading
import time
import wave
from typing import Any, Callable

from jarvis_common import paths as common_paths, voice_trace

from . import speech, win
from .audio_dsp import (
    FRAME_BYTES,
    FRAME_MS,
    FRAME_SAMPLES,
    REVERB_TAIL_S,
    SPEAKER_RATE as DSP_SPEAKER_RATE,
    AudioDSP,
    StreamResampler,
    float_to_pcm,
    normalize_barge_mode,
    pcm_to_float,
    rms_float,
)

log = logging.getLogger("jarvis.live_audio")

MIC_RATE = 16000
MIC_FRAME_MS = FRAME_MS
MIC_FRAME = FRAME_SAMPLES  # 20 ms at 16 kHz (320 samples = 640 B)
SPEAKER_RATE = DSP_SPEAKER_RATE
BYTES_PER_S = SPEAKER_RATE * 2
PRIME_S = 0.08  # low-latency 80 ms priming buffer (~4 chunks) before speaker playback starts
PRIME_WAIT_S = 0.14


class VoiceGate:
    """Lets only the user's own speech through to the live conversation. Each burst of speech is held
    back (silence is sent meanwhile) until there is JUDGE_S of it, or it ends; then it is checked against
    the voiceprint. The user's speech is sent on at once and the rest of that burst streams live; anyone
    else's (another person, the TV) is dropped until they stop."""

    JUDGE_S = 1.2
    ONSET_S = 0.16
    END_S = 0.6
    PREROLL = 12  # frames (240 ms at 20 ms) kept from before onset, so the first syllable is never lost

    def __init__(self, verifier: Any) -> None:
        import array
        import math

        self.v = verifier
        self._rms = lambda c: math.sqrt(sum(x * x for x in array.array("h", c)) / max(1, len(c) // 2))
        self.floor = 60.0
        self.state = "idle"  # idle -> judging -> pass | drop -> idle
        self.held: list[bytes] = []
        self.loud = self.quiet = 0.0

    def feed(self, frame: bytes) -> list[bytes]:
        secs = len(frame) / 2 / MIC_RATE
        silent = bytes(len(frame))
        level = self._rms(frame)
        loud = level > max(110.0, self.floor * 2.5)
        self.quiet = 0.0 if loud else self.quiet + secs
        if self.state == "idle":
            if not loud:
                self.floor += (level - self.floor) * 0.05
            self.loud = self.loud + secs if loud else 0.0
            self.held = (self.held + [frame])[-self.PREROLL:]
            if self.loud >= self.ONSET_S:
                self.state = "judging"
            return [silent]
        if self.state == "judging":
            self.held.append(frame)
            ended = self.quiet >= self.END_S
            if len(self.held) * secs < self.JUDGE_S and not ended:
                return [silent]
            try:
                mine = self.v.is_user(b"".join(self.held))
            except Exception:  # noqa: BLE001 - too short or a model hiccup: not proven to be the user
                mine = False
            held, self.held = self.held, []
            if ended:
                self.state = "idle"
                return held if mine else [silent]
            self.state = "pass" if mine else "drop"
            return held if mine else [silent]
        # pass or drop, until the speaker pauses
        out = [frame] if self.state == "pass" else [silent]
        if self.quiet >= self.END_S:
            self.state, self.loud, self.held = "idle", 0.0, []
        return out


class LiveAudio:
    BARGE_MIN_RMS = 950.0
    BARGE_ECHO_RATIO = 0.45
    BARGE_MARGIN_RMS = 420.0
    BARGE_CONSECUTIVE = 4  # unit-test fallback path: 4 frames
    BARGE_COOLDOWN_S = 0.6

    def __init__(self, send: Callable[[dict[str, Any]], None], levels: Any = None) -> None:
        self.send = send
        self.levels = levels  # speech.Levels: drives the arc reactor with both voices
        self.barge_in: bool = True
        self.barge_in_mode: str = "auto"
        self.dsp = AudioDSP()
        self._mic_lock = threading.Lock()
        self._mic_stop: threading.Event | None = None
        self._mic_thread: threading.Thread | None = None
        self._play: queue.Queue[Any] = queue.Queue(maxsize=400)
        self._speaker: threading.Thread | None = None
        self._out_lock = threading.Lock()
        self._active_out: Any = None
        self._generation = 0
        self._min_backend_gen = 0
        self._cur_turn_id = 0
        self._session_id: str = ""
        self._need_reopen: bool = False
        self._playing_until = 0.0  # when the audio written so far finishes coming out of the speakers
        self._out_rms = 0.0
        self._out_rms_at = 0.0
        self._barge_frames = 0
        self._barge_until = 0.0
        self._preroll: list[bytes] = []
        self._first_spk_logged_gen = -1
        self.last_barge_telemetry: dict[str, Any] = {}
        self._debug_ring: deque[bytes] = deque(maxlen=500)  # ~10 s at 20 ms, only filled when JARVIS_VOICE_DEBUG_WAV=1
        self._stream_meta: dict[str, Any] = {
            "host_api": "idle",
            "device": "default",
            "native_sr": MIC_RATE,
            "target_sr": MIC_RATE,
            "frame_ms": MIC_FRAME_MS,
            "is_wasapi": False,
        }

    def diagnostics(self) -> dict[str, Any]:
        return {
            "host_api": self._stream_meta.get("host_api", "idle"),
            "device": self._stream_meta.get("device", "default"),
            "input_samplerate": int(self._stream_meta.get("native_sr") or MIC_RATE),
            "frame_ms": int(self._stream_meta.get("frame_ms") or MIC_FRAME_MS),
            "aec_active": bool(self.mic_on and self.barge_in and self.barge_in_mode != "manual"),
            "barge_in_mode": normalize_barge_mode(self.barge_in_mode, barge_enabled=self.barge_in),
            "reverb_tail_s": REVERB_TAIL_S,
            "session_id": self._session_id,
        }

    def _write_debug_wav(self) -> None:
        if os.environ.get("JARVIS_VOICE_DEBUG_WAV") != "1" or not self._debug_ring:
            return
        try:
            dest = common_paths.logs_dir() / "debug_mic_out.wav"
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(".tmp")
            with wave.open(str(tmp), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(MIC_RATE)
                wf.writeframes(b"".join(self._debug_ring))
            os.replace(tmp, dest)
        except Exception:  # noqa: BLE001 - diagnostic helper must never affect live voice
            pass

    def _trace(self, stage: str, **data: Any) -> None:
        voice_trace.trace_event(
            "agent",
            stage,
            session_id=self._session_id,
            turn_id=self._cur_turn_id,
            data=data,
        )

    @property
    def mic_on(self) -> bool:
        return self._mic_stop is not None and not self._mic_stop.is_set()

    @property
    def talking(self) -> bool:
        return time.monotonic() < self._playing_until + REVERB_TAIL_S

    def set_barge_mode(self, mode: str | None = None, *, enabled: bool | None = None) -> str:
        eff_enabled = self.barge_in if enabled is None else bool(enabled)
        resolved = normalize_barge_mode(mode if mode is not None else self.barge_in_mode, barge_enabled=eff_enabled)
        self.barge_in_mode = resolved
        self.barge_in = resolved != "manual"
        return resolved

    # ----- microphone -----

    def _ensure_speaker(self) -> None:
        if self._speaker is None or not self._speaker.is_alive():
            self._speaker = threading.Thread(target=self._play_loop, daemon=True)
            self._speaker.start()

    def set_mic(self, on: bool, session_id: str = "", epoch: int | None = None) -> None:
        with self._mic_lock:
            if session_id:
                if session_id != self._session_id:
                    self._min_backend_gen = 0
                    self._cur_turn_id = 0
                self._session_id = session_id
            if epoch is not None:
                self._min_backend_gen = max(0, int(epoch))
            if on:
                if self.mic_on:
                    return  # idempotent: keep the already-open healthy WASAPI stream running
                self._debug_ring.clear()
                try:
                    import sounddevice as _sd  # noqa: F401
                except ImportError as e:
                    raise RuntimeError(
                        f"Microphone capture is unavailable: {e}. "
                        "Run: pip install sounddevice"
                    ) from e
                self._mic_stop = threading.Event()
                self._mic_thread = threading.Thread(target=self._stream_mic, args=(self._mic_stop,), daemon=True)
                self._mic_thread.start()
                self._ensure_speaker()  # pre-warm WASAPI output stream during active Live session
            elif self._mic_stop is not None:
                self._mic_stop.set()
                self._mic_stop = None
                t = self._mic_thread
                self._mic_thread = None
                if t is not None and t.is_alive():
                    t.join(timeout=0.35)
                self._write_debug_wav()
                self.flush()

    def gate(self, chunk: bytes) -> bytes:
        """Gate speaker bleed while JARVIS talks (unless user barge-in has just released playback)."""
        return bytes(len(chunk)) if self.talking else chunk

    def detect_barge(self, chunk: bytes, now: float | None = None) -> bool:
        """Return True when sustained user speech exceeds echo-compensated playback RMS while JARVIS talks."""
        from .speech import pcm_rms

        if not self.barge_in or self.barge_in_mode == "manual" or not self.talking:
            self._barge_frames = 0
            self._preroll.clear()
            return False
        t = time.monotonic() if now is None else now
        ref_out = self._out_rms if (t - self._out_rms_at) < 0.35 else 0.0
        thresh = max(self.BARGE_MIN_RMS, ref_out * self.BARGE_ECHO_RATIO + self.BARGE_MARGIN_RMS)
        mic_rms = pcm_rms(chunk)
        self._preroll = (self._preroll + [chunk])[-15:]  # 300 ms pre-roll ring buffer
        if mic_rms >= thresh:
            self._barge_frames += 1
        else:
            self._barge_frames = 0
        if self._barge_frames >= self.BARGE_CONSECUTIVE and t >= self._barge_until:
            self._barge_frames = 0
            self._barge_until = t + self.BARGE_COOLDOWN_S
            return True
        return False

    def _stream_mic(self, stop: threading.Event) -> None:
        try:
            import sounddevice as _sd  # noqa: F401
        except ImportError as e:
            log.error("sounddevice not installed — microphone unavailable: %s", e)
            if self._mic_stop is stop:
                self._mic_stop = None
            self.send({"type": "voice", "event": "error",
                       "message": f"Microphone unavailable: {e}. Run: pip install sounddevice"})
            return

        voices = None
        try:
            from . import speaker

            v = speaker.verifier()
            voices = VoiceGate(v) if v and v.enrolled else None  # optional voiceprint; never blocks Live mic
        except Exception:  # noqa: BLE001 - missing onnxruntime/numpy must never disable Live mic capture
            voices = None
        if stop.is_set():
            return
        try:
            mic, meta = speech.open_input_stream(MIC_RATE, MIC_FRAME_MS)
            self._stream_meta = meta
            self._trace(
                "mic_stream_open",
                host_api=meta["host_api"],
                device=meta["device"],
                native_sr=meta["native_sr"],
                channels=meta.get("channels", 1),
                auto_convert=meta.get("auto_convert", False),
                target_sr=MIC_RATE,
                frame_ms=MIC_FRAME_MS,
                aec_enabled=self.barge_in and self.barge_in_mode != "manual",
                barge_in_mode=normalize_barge_mode(self.barge_in_mode, barge_enabled=self.barge_in),
            )
            resampler = StreamResampler(int(meta["native_sr"]), int(meta["channels"]), MIC_RATE)
            pending = resampler.process_bytes(b"")  # empty float32 array
            blocksize = int(meta["blocksize"])
            in_speech = False
            barge_preroll: list[bytes] = []
            debug_wav = os.environ.get("JARVIS_VOICE_DEBUG_WAV") == "1"
            with mic:
                while not stop.is_set():
                    data, _ = mic.read(blocksize)
                    if stop.is_set():
                        break
                    raw_native = bytes(data)
                    samples_16k = resampler.process_bytes(raw_native)
                    if samples_16k.size == 0:
                        continue
                    pending = samples_16k if pending.size == 0 else __import__("numpy").concatenate([pending, samples_16k])
                    while pending.size >= MIC_FRAME:
                        frame_f = pending[:MIC_FRAME]
                        pending = pending[MIC_FRAME:]
                        frames: list[bytes]
                        eff_mode = normalize_barge_mode(self.barge_in_mode, barge_enabled=self.barge_in)
                        _, ref_active, _, _ = self.dsp.ref.state_snapshot(now=None)
                        echo_now = self.talking or ref_active
                        if self.dsp.ref.total_written > 0:
                            dsp_res = self.dsp.process_mic_samples(
                                frame_f,
                                talking_hint=self.talking,
                                barge_enabled=(eff_mode != "manual"),
                                barge_mode=eff_mode,
                            )
                            barge_preroll = (barge_preroll + [dsp_res.pcm if not dsp_res.upstream_muted else float_to_pcm(frame_f)])[-15:]  # 300 ms pre-roll
                            if dsp_res.barge_trigger:
                                t0 = time.monotonic()
                                self.flush(reason="aec_barge_in")
                                flush_ms = round((time.monotonic() - t0) * 1000.0, 2)
                                telemetry = {
                                    "mic_rms": round(dsp_res.raw_rms, 1),
                                    "ref_rms": round(dsp_res.ref_rms, 1),
                                    "ref_env_rms": round(dsp_res.ref_env_rms, 1),
                                    "residual_rms": round(dsp_res.residual_rms, 1),
                                    "correlation": dsp_res.correlation,
                                    "coupling_ratio": dsp_res.coupling_ratio,
                                    "echo_ceiling": round(dsp_res.echo_ceiling, 1),
                                    "barge_in_mode": eff_mode,
                                    "upstream_muted": False,
                                    "regime": dsp_res.regime,
                                    "speech_frames": len(barge_preroll),
                                    "flush_ms": flush_ms,
                                }
                                self.last_barge_telemetry = telemetry
                                self._trace("aec_barge_in", **telemetry)
                                self.send({"type": "voice", "event": "barge"})
                                frames = list(barge_preroll)
                                barge_preroll.clear()
                            else:
                                frames = [dsp_res.pcm]
                            gate_state = dsp_res.gate_state
                            cur_rms = dsp_res.raw_rms
                            ref_rms = dsp_res.ref_env_rms or dsp_res.ref_rms
                            res_rms = dsp_res.residual_rms
                        elif not echo_now:
                            # Zero-Chop LISTENING invariant: continuous clean 16 kHz PCM with zero local VAD gating.
                            cond = self.dsp.hpf.process(frame_f)
                            frames = [float_to_pcm(cond)]
                            gate_state = "passthrough"
                            cur_rms = rms_float(cond)
                            ref_rms = 0.0
                            res_rms = cur_rms
                        else:
                            # Direct unit-test / early playback fallback before DSP ref writes start
                            raw = float_to_pcm(frame_f)
                            if eff_mode != "manual" and self.detect_barge(raw):
                                preroll = list(self._preroll)
                                t0 = time.monotonic()
                                self.flush(reason="rms_barge_in")
                                telemetry = {
                                    "mic_rms": round(rms_float(pcm_to_float(raw)), 1),
                                    "ref_rms": round(self._out_rms, 1),
                                    "ref_env_rms": round(self._out_rms, 1),
                                    "residual_rms": round(rms_float(pcm_to_float(raw)), 1),
                                    "correlation": 0.0,
                                    "coupling_ratio": 0.0,
                                    "echo_ceiling": round(self.BARGE_MIN_RMS, 1),
                                    "barge_in_mode": eff_mode,
                                    "upstream_muted": False,
                                    "regime": "headphones" if eff_mode == "sensitive" else eff_mode,
                                    "speech_frames": len(preroll),
                                    "flush_ms": round((time.monotonic() - t0) * 1000.0, 2),
                                }
                                self.last_barge_telemetry = telemetry
                                self._trace("aec_barge_in", **telemetry)
                                self.send({"type": "voice", "event": "barge"})
                                frames = preroll[:-1] + [raw] if preroll else [raw]
                                gate_state = "double_talk"
                            else:
                                frames = [self.gate(raw)]
                                gate_state = "echo_suppressed"
                            cur_rms = rms_float(frame_f)
                            ref_rms = self._out_rms if self.talking else 0.0
                            res_rms = cur_rms

                        speaking_now = (not self.talking or gate_state == "double_talk") and cur_rms >= 260.0 and any(frames[0])
                        if speaking_now and not in_speech:
                            in_speech = True
                            self._trace(
                                "mic_speech_start",
                                mic_rms=round(cur_rms, 1),
                                ref_rms=round(ref_rms, 1),
                                residual_rms=round(res_rms, 1),
                                gate_state=gate_state,
                                queued_ms=round(self._play.qsize() * 20.0, 1),
                            )
                        elif not speaking_now and in_speech:
                            in_speech = False
                            self._trace(
                                "mic_speech_end",
                                mic_rms=round(cur_rms, 1),
                                ref_rms=round(ref_rms, 1),
                                residual_rms=round(res_rms, 1),
                                gate_state=gate_state,
                                queued_ms=round(self._play.qsize() * 20.0, 1),
                            )

                        if self.levels is not None and not self.talking:
                            self.levels.feed("user", frames[0], MIC_RATE)
                        if voices is not None:
                            out_frames: list[bytes] = []
                            for f in frames:
                                out_frames.extend(voices.feed(f))
                            frames = out_frames
                        for f in frames:
                            if debug_wav:
                                self._debug_ring.append(f)
                            self.send({"type": "mic", "pcm": base64.b64encode(f).decode()})
        except Exception as e:  # noqa: BLE001
            log.exception("live microphone failed")
            if self._mic_stop is stop:
                self._mic_stop = None
            self.send({"type": "voice", "event": "error", "message": f"Microphone failed: {e}"})

    # ----- speaker -----

    def play(self, b64: str, gen: int | None = None, turn_id: int | None = None) -> None:
        if not b64:
            return
        if gen is not None and int(gen) < self._min_backend_gen:
            log.warning("dropping stale speaker chunk (gen=%s < min_gen=%s)", gen, self._min_backend_gen)
            self._trace("speaker_chunk_dropped", reason="stale_speaker_chunk", chunk_gen=int(gen), min_gen=self._min_backend_gen)
            return
        if turn_id is not None:
            self._cur_turn_id = int(turn_id)
        raw = base64.b64decode(b64)
        item = (raw, int(gen) if gen is not None else -1)
        try:
            self._play.put_nowait(item)
        except queue.Full:
            try:
                self._play.get_nowait()  # bounded backpressure: drop oldest frame if queue saturated
                log.warning("speaker queue overflow: dropped oldest frame (depth=%s)", self._play.qsize())
                self._trace("speaker_chunk_dropped", reason="speaker_queue_overflow", dropped_count=1, play_queue_depth=self._play.qsize())
            except queue.Empty:
                pass
            try:
                self._play.put_nowait(item)
            except queue.Full:
                self._trace("speaker_chunk_dropped", reason="speaker_queue_full_drop", dropped_count=1, play_queue_depth=self._play.qsize())
                return
        if self._speaker is None or not self._speaker.is_alive():
            self._ensure_speaker()

    def sync_gen(self, min_gen: int | None = None, turn_id: int | None = None) -> None:
        """Synchronize minimum accepted backend reply generation cleanly with backend FSM epoch."""
        if min_gen is not None:
            self._min_backend_gen = max(0, int(min_gen))
        if turn_id is not None:
            self._cur_turn_id = max(self._cur_turn_id, int(turn_id))

    def flush(self, reason: str = "flush", min_gen: int | None = None) -> None:
        """The user interrupted: forget everything not yet played and decay echo ref cleanly."""
        self._generation += 1
        if min_gen is not None:
            self._min_backend_gen = max(self._min_backend_gen, int(min_gen))
        qdepth = self._play.qsize()
        had_audio = qdepth > 0 or self.talking
        self._playing_until = 0.0
        self._out_rms = 0.0
        self._out_rms_at = 0.0
        self._barge_frames = 0
        self._preroll.clear()
        self.dsp.flush_speaker()
        with self._out_lock:
            active_out = self._active_out
            should_abort = active_out is not None and reason != "flush" and not self._need_reopen
            if active_out is not None and reason != "flush":
                self._need_reopen = True
        if should_abort and active_out is not None:
            try:
                active_out.abort()
            except Exception as e:  # noqa: BLE001
                log.warning("speaker abort error: %s", e)
        while True:
            try:
                self._play.get_nowait()
            except queue.Empty:
                break
        if had_audio or reason != "flush":
            self._trace("speaker_flush", play_queue_depth=qdepth, reason=reason, min_gen=self._min_backend_gen)

    @staticmethod
    def _unpack_play_item(item: Any) -> tuple[bytes, int]:
        if isinstance(item, tuple):
            return item[0], int(item[1])
        return item, -1

    def _prime(self, first: Any, gen: int | None = None) -> bytes:
        """Collect PRIME_S of audio (or whatever arrives within PRIME_WAIT_S) before playing starts."""
        if gen is None:
            gen = self._generation
        first_raw, _ = self._unpack_play_item(first)
        buf = [first_raw]
        size = len(first_raw)
        deadline = time.monotonic() + PRIME_WAIT_S
        while size < PRIME_S * BYTES_PER_S:
            if gen != self._generation:
                return b""
            try:
                more = self._play.get(timeout=max(0.0, min(0.05, deadline - time.monotonic())))
            except queue.Empty:
                if time.monotonic() >= deadline:
                    break
                continue
            if more is None:
                return b""
            more_raw, b_gen = self._unpack_play_item(more)
            if b_gen >= 0 and b_gen < self._min_backend_gen:
                continue
            buf.append(more_raw)
            size += len(more_raw)
        return b"" if gen != self._generation else b"".join(buf)

    def _play_loop(self) -> None:
        import sounddevice as sd

        from .speech import open_output

        win.boost_thread()
        out = None

        def _open_out_safe(prev: Any = None) -> Any:
            if prev is not None:
                try:
                    prev.close()
                except Exception:  # noqa: BLE001
                    pass
            try:
                if hasattr(speech, "resolve_device_info"):
                    out_info = speech.resolve_device_info(getattr(speech, "_OUTPUT_DEVICE", ""), "output")
                    self.dsp.set_output_device(str(out_info.get("name") or ""))
            except Exception:  # noqa: BLE001
                pass
            for attempt in range(2):
                try:
                    stream = open_output(SPEAKER_RATE)
                    with self._out_lock:
                        self._active_out = stream
                        self._need_reopen = False
                    return stream
                except Exception as e:  # noqa: BLE001
                    log.warning("speaker open error (attempt=%s): %s", attempt + 1, e)
                    self._trace("speaker_stream_error", error=str(e)[:200], recovering=(attempt == 0))
                    with self._out_lock:
                        self._active_out = None
                    if attempt == 0:
                        time.sleep(0.15)
            return None

        try:
            out = _open_out_safe()
            primed = False
            while True:
                try:
                    raw_item = self._play.get(timeout=0.05 if primed else (0.15 if self.mic_on else 5.0))
                except queue.Empty:
                    if not primed:
                        if self.mic_on:
                            continue  # keep pre-warmed WASAPI output stream open during active Live session
                        return  # session closed or idle: release the device
                    if time.monotonic() < self._playing_until - 0.05:
                        continue  # still playing what was written; more may come
                    self._trace("speaker_turn_drain", play_queue_depth=0, buffered_ms=0.0, reason="queue_empty")
                    primed = False  # ran dry (reply over, or the network is behind): buffer again
                    continue
                if raw_item is None:
                    if not self.mic_on:
                        return
                    continue
                chunk_raw, b_gen = self._unpack_play_item(raw_item)
                if b_gen >= 0 and b_gen < self._min_backend_gen:
                    self._trace("speaker_chunk_dropped", reason="stale_queued_chunk", chunk_gen=b_gen, min_gen=self._min_backend_gen)
                    continue
                if out is None or self._need_reopen:
                    out = _open_out_safe(out)
                    primed = False
                    if out is None:
                        continue
                gen = self._generation
                if not primed:
                    chunk = self._prime(chunk_raw, gen)
                    if not chunk:
                        continue
                    primed = True
                    if gen != self._first_spk_logged_gen:
                        self._first_spk_logged_gen = gen
                        self._trace("speaker_first_chunk", play_queue_depth=self._play.qsize(), buffered_ms=round(len(chunk) / BYTES_PER_S * 1000.0, 1))
                else:
                    chunk = chunk_raw
                # write in small ~20 ms pieces and abort PortAudio output immediately if flushed
                step = SPEAKER_RATE // 50 * 2
                for i in range(0, len(chunk), step):
                    if gen != self._generation or self._need_reopen:
                        try:
                            if out is not None:
                                out.abort()
                        except Exception:  # noqa: BLE001
                            pass
                        out = _open_out_safe(out)
                        primed = False
                        break
                    piece = chunk[i:i + step]
                    rms = speech.pcm_rms(piece)
                    self._out_rms = max(self._out_rms * 0.7, rms)
                    self._out_rms_at = time.monotonic()
                    if self.levels is not None:
                        self.levels.feed("jarvis", piece, SPEAKER_RATE)
                    try:
                        if out is None or self._need_reopen or getattr(out, "stopped", False):
                            out = _open_out_safe(out)
                        if out is None:
                            primed = False
                            break
                        out.write(piece)
                    except (sd.PortAudioError, OSError) as e:  # the device vanished or aborted: reopen cleanly
                        log.warning("sound device changed while speaking (%s); reopening", e)
                        self._trace("speaker_stream_error", error=str(e)[:200], recovering=True)
                        time.sleep(0.15)
                        out = _open_out_safe(out)
                        if out is None:
                            primed = False
                            break
                        try:
                            out.write(piece)
                        except (sd.PortAudioError, OSError) as e2:
                            log.warning("speaker retry write failed (%s); resetting stream", e2)
                            self._trace("speaker_stream_error", error=str(e2)[:200], recovering=False)
                            try:
                                out.close()
                            except Exception:  # noqa: BLE001
                                pass
                            out = None
                            with self._out_lock:
                                self._active_out = None
                            primed = False
                            break
                    # Feed far-end reference right as out.write() submits audio to PortAudio (not at queue enqueue)
                    self.dsp.push_speaker_24k(piece, duration_s=len(piece) / BYTES_PER_S)
                    now = time.monotonic()
                    self._playing_until = max(self._playing_until, now) + len(piece) / BYTES_PER_S
        except Exception as e:  # noqa: BLE001
            log.exception("live speaker failed")
            self._trace("speaker_stream_error", error=str(e)[:200], recovering=False)
        finally:
            self._playing_until = 0.0
            with self._out_lock:
                self._active_out = None
            if out is not None:
                try:
                    out.close()
                except Exception:  # noqa: BLE001
                    pass
