"""Pure-NumPy 20 ms speech conditioning, resampling, and delay-aware NLMS echo cancellation + DTD."""
from __future__ import annotations

import math
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

import numpy as np

TARGET_RATE = 16000
SPEAKER_RATE = 24000
FRAME_MS = 20
FRAME_SAMPLES = 320  # 20 ms at 16 kHz
FRAME_BYTES = FRAME_SAMPLES * 2  # 16-bit mono PCM = 640 B
REF_HISTORY_SAMPLES = 8000  # 500 ms at 16 kHz
REVERB_TAIL_S = 0.38  # hold zero-leak gate through post-playback acoustic reverb tail (~380 ms)
ENVELOPE_WINDOW_S = 0.40  # 400 ms rolling far-end RMS peak envelope
ONSET_CALIBRATION_FRAMES = 15  # 15 * 20 ms = 300 ms onset coupling calibration window
BARGE_IN_MODES = ("auto", "sensitive", "conservative", "manual")


def normalize_barge_mode(mode: Any, *, barge_enabled: bool = True) -> str:
    if not barge_enabled:
        return "manual"
    val = str(mode or "auto").strip().lower()
    return val if val in BARGE_IN_MODES else "auto"


def _blackman_lowpass(taps: int, cutoff_cycles: float) -> np.ndarray:
    """Design a symmetric Blackman-windowed sinc low-pass FIR kernel with unity DC gain."""
    n = np.arange(taps, dtype=np.float64) - (taps - 1) / 2.0
    h = 2.0 * cutoff_cycles * np.sinc(2.0 * cutoff_cycles * n)
    h *= np.blackman(taps)
    h /= np.sum(h)
    return h.astype(np.float32)


_LP_48_TO_16 = _blackman_lowpass(21, 0.145)  # < 7.0 kHz at 48 kHz
_LP_24_TO_16 = _blackman_lowpass(31, 0.145)  # 48 kHz intermediate rate for 2:3 rational resampling
_HPF_COEFFS: tuple[float, float, float, float, float] | None = None


def _butter_hpf_coeffs(fc: float = 80.0, fs: float = float(TARGET_RATE)) -> tuple[float, float, float, float, float]:
    global _HPF_COEFFS
    if _HPF_COEFFS is not None and fc == 80.0 and fs == float(TARGET_RATE):
        return _HPF_COEFFS
    w0 = 2.0 * math.pi * fc / fs
    cos_w0 = math.cos(w0)
    alpha = math.sin(w0) / math.sqrt(2.0)  # Q = 1/sqrt(2) Butterworth
    a0 = 1.0 + alpha
    b0 = ((1.0 + cos_w0) / 2.0) / a0
    b1 = (-(1.0 + cos_w0)) / a0
    b2 = b0
    a1 = (-2.0 * cos_w0) / a0
    a2 = (1.0 - alpha) / a0
    res = (b0, b1, b2, a1, a2)
    if fc == 80.0 and fs == float(TARGET_RATE):
        _HPF_COEFFS = res
    return res


def pcm_to_float(pcm: bytes) -> np.ndarray:
    """Convert signed 16-bit little-endian PCM bytes to float32 array in [-32768, 32767]."""
    if not pcm:
        return np.empty(0, dtype=np.float32)
    n = len(pcm) - (len(pcm) % 2)
    return np.frombuffer(pcm[:n], dtype="<i2").astype(np.float32)


def float_to_pcm(samples: np.ndarray) -> bytes:
    """Convert float32 samples with soft saturation limiter back to int16 PCM bytes."""
    if samples.size == 0:
        return b""
    limited = soft_limit(samples)
    clipped = np.clip(np.rint(limited), -32768.0, 32767.0).astype("<i2")
    return clipped.tobytes()


def soft_limit(samples: np.ndarray, knee: float = 29500.0, ceiling: float = 32767.0) -> np.ndarray:
    """Pass normal speech untouched while smoothly limiting hot peaks near full scale."""
    if samples.size == 0:
        return samples
    peak = float(np.max(np.abs(samples)))
    if peak <= knee:
        return samples
    out = samples.astype(np.float32, copy=True)
    mask = np.abs(out) > knee
    headroom = ceiling - knee
    excess = np.abs(out[mask]) - knee
    out[mask] = np.sign(out[mask]) * (knee + headroom * np.tanh(excess / headroom))
    return out


def rms_float(samples: np.ndarray) -> float:
    if samples.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(samples, dtype=np.float64))))


class HighPass80Hz:
    """Stateful 2nd-order Butterworth 80 Hz high-pass filter eliminating DC bias and desk rumble."""

    def __init__(self, cutoff_hz: float = 80.0, sample_rate: float = float(TARGET_RATE)) -> None:
        self.b0, self.b1, self.b2, self.a1, self.a2 = _butter_hpf_coeffs(cutoff_hz, sample_rate)
        self.z1 = 0.0
        self.z2 = 0.0

    def reset(self) -> None:
        self.z1 = 0.0
        self.z2 = 0.0

    def process(self, x: np.ndarray) -> np.ndarray:
        if x.size == 0:
            return x
        b0, b1, b2, a1, a2 = self.b0, self.b1, self.b2, self.a1, self.a2
        z1, z2 = self.z1, self.z2
        out = np.empty_like(x, dtype=np.float32)
        for i in range(x.size):
            xi = float(x[i])
            yi = b0 * xi + z1
            z1 = b1 * xi - a1 * yi + z2
            z2 = b2 * xi - a2 * yi
            out[i] = yi
        self.z1, self.z2 = z1, z2
        return out


class Downsampler24To16:
    """Stateful exact 3:2 anti-aliased rational downsampler (24 kHz speaker -> 16 kHz AEC reference)."""

    def __init__(self) -> None:
        # 16 even-index taps / 15 odd-index taps around symmetric 31-tap 48 kHz LPF; keeping raw 24 kHz tail
        self._buf = np.empty(0, dtype=np.float32)
        self._kernel = _LP_24_TO_16 * 2.0  # compensate zero-insertion gain of x2 upsampling
        self._half = (self._kernel.size - 1) // 2  # 15 taps at 48 kHz -> <= 8 input 24 kHz samples lookback

    def reset(self) -> None:
        self._buf = np.empty(0, dtype=np.float32)

    def process(self, pcm_24k: bytes | np.ndarray) -> np.ndarray:
        x = pcm_to_float(pcm_24k) if isinstance(pcm_24k, (bytes, bytearray, memoryview)) else np.asarray(pcm_24k, dtype=np.float32)
        if x.size == 0:
            return np.empty(0, dtype=np.float32)
        combined = np.concatenate([self._buf, x]) if self._buf.size else x
        n_groups = combined.size // 3
        need = n_groups * 3
        if n_groups == 0:
            self._buf = combined
            return np.empty(0, dtype=np.float32)
        # Simple direct polyphase convolution over combined[:need] with 8-sample zero/prev edge
        prev_pad = 8
        work = np.concatenate([np.zeros(prev_pad, dtype=np.float32), combined[:need], np.zeros(prev_pad, dtype=np.float32)])
        up = np.zeros(work.size * 2, dtype=np.float32)
        up[0::2] = work
        filt = np.convolve(up, self._kernel, mode="same")
        start_48 = prev_pad * 2
        stop_48 = start_48 + need * 2
        out = filt[start_48:stop_48:3].astype(np.float32)
        self._buf = combined[need:].copy()
        return out


class StreamResampler:
    """Anti-aliased input capture resampler converting native device rate/channels -> 16 kHz mono."""

    def __init__(self, src_rate: int, src_channels: int = 1, dst_rate: int = TARGET_RATE) -> None:
        self.src_rate = int(src_rate)
        self.src_channels = max(1, int(src_channels))
        self.dst_rate = int(dst_rate)
        self._tail = np.empty(0, dtype=np.float32)
        self._fir_hist = np.empty(0, dtype=np.float32)
        self._phase = 0.0

    def process_bytes(self, pcm: bytes) -> np.ndarray:
        raw = pcm_to_float(pcm)
        if raw.size == 0:
            return np.empty(0, dtype=np.float32)
        if self.src_channels > 1:
            n_frames = raw.size // self.src_channels
            raw = raw[:n_frames * self.src_channels].reshape(n_frames, self.src_channels).mean(axis=1).astype(np.float32)
        if self.src_rate == self.dst_rate:
            return raw
        if self.src_rate == 48000 and self.dst_rate == 16000:
            data = np.concatenate([self._tail, raw]) if self._tail.size else raw
            usable = (data.size // 3) * 3
            if usable == 0:
                self._tail = data
                return np.empty(0, dtype=np.float32)
            # Phase-continuous Blackman anti-alias FIR decimation using rolling left history (no 20 ms seam clicks).
            head_len = _LP_48_TO_16.size - 1
            hist = self._fir_hist if self._fir_hist.size == head_len else np.repeat(data[0], head_len).astype(np.float32)
            buf = np.concatenate([hist, data[:usable]])
            self._fir_hist = buf[-head_len:].copy()
            filt = np.convolve(buf, _LP_48_TO_16, mode="valid")
            self._tail = data[usable:].copy()
            return filt[::3].astype(np.float32)
        # General rate fallback (e.g. 44100 -> 16000) via smoothed linear interpolation
        ratio = self.src_rate / float(self.dst_rate)
        data = np.concatenate([self._tail, raw]) if self._tail.size else raw
        if data.size < 2:
            self._tail = data
            return np.empty(0, dtype=np.float32)
        n_out = int(math.floor((data.size - 1 - self._phase) / ratio)) + 1
        if n_out <= 0:
            self._tail = data
            return np.empty(0, dtype=np.float32)
        positions = self._phase + np.arange(n_out, dtype=np.float64) * ratio
        idx = np.floor(positions).astype(np.int64)
        frac = (positions - idx).astype(np.float32)
        out = data[idx] * (1.0 - frac) + data[idx + 1] * frac
        consumed = int(idx[-1]) + 1
        self._phase = float(positions[-1] + ratio - consumed)
        self._tail = data[consumed:].copy()
        return out.astype(np.float32)


class ReferenceRingBuffer:
    """Thread-safe 16 kHz far-end playback reference buffer (~500 ms history + 400 ms rolling envelope)."""

    def __init__(self, capacity: int = REF_HISTORY_SAMPLES) -> None:
        self.capacity = int(capacity)
        self._buf = np.zeros(self.capacity, dtype=np.float32)
        self._env: deque[tuple[float, float]] = deque()
        self._lock = threading.Lock()
        self.total_written = 0
        self.tail_until = 0.0
        self.turn_started_at = 0.0

    def write(self, samples_16k: np.ndarray, duration_s: float = 0.0, now: float | None = None) -> None:
        if samples_16k.size == 0:
            return
        n = samples_16k.size
        t_now = time.monotonic() if now is None else float(now)
        chunk_rms = rms_float(samples_16k)
        with self._lock:
            if t_now >= (self.tail_until + REVERB_TAIL_S) or self.turn_started_at == 0.0:
                self.turn_started_at = t_now
            if n >= self.capacity:
                self._buf[:] = samples_16k[-self.capacity:]
            else:
                self._buf[:-n] = self._buf[n:]
                self._buf[-n:] = samples_16k
            self.total_written += n
            dur = duration_s if duration_s > 0.0 else (n / float(TARGET_RATE))
            self.tail_until = max(self.tail_until, t_now) + dur
            self._env.append((t_now, chunk_rms))
            cutoff = t_now - ENVELOPE_WINDOW_S
            while self._env and self._env[0][0] < cutoff:
                self._env.popleft()

    def state_snapshot(self, tail_samples: int = 0, now: float | None = None) -> tuple[np.ndarray, bool, float, float]:
        """Return contiguous ref tail, active flag, 400 ms peak envelope RMS, and playback turn elapsed seconds."""
        t_now = time.monotonic() if now is None else float(now)
        with self._lock:
            active = t_now < (self.tail_until + REVERB_TAIL_S) and self.total_written > 0
            cutoff = t_now - ENVELOPE_WINDOW_S
            while self._env and self._env[0][0] < cutoff:
                self._env.popleft()
            env_peak = max((r for _, r in self._env), default=0.0) if active else 0.0
            elapsed = max(0.0, t_now - self.turn_started_at) if active and self.turn_started_at > 0.0 else 0.0
            view = self._buf[-tail_samples:] if 0 < tail_samples < self.capacity else self._buf
            return view.copy(), active, env_peak, elapsed

    def snapshot(self, tail_samples: int = 0) -> tuple[np.ndarray, bool]:
        """Return contiguous copy of buffered far-end audio tail and active echo state."""
        view, active, _, _ = self.state_snapshot(tail_samples=tail_samples)
        return view, active

    def clear_on_flush(self) -> None:
        with self._lock:
            # Immediate zero-out on confirmed flush so post-barge pre-roll & live speech flow at once.
            self._buf.fill(0.0)
            self._env.clear()
            self.tail_until = 0.0
            self.turn_started_at = 0.0


@dataclass
class FrameDSPResult:
    pcm: bytes
    raw_rms: float
    ref_rms: float
    residual_rms: float
    correlation: float
    barge_trigger: bool
    gate_state: str  # "passthrough" | "echo_suppressed" | "double_talk"
    ref_env_rms: float = 0.0
    coupling_ratio: float = 0.0
    echo_ceiling: float = 0.0
    upstream_muted: bool = False
    regime: str = "idle"


class EchoCancellerNLMS:
    """Delay-estimating frequency-domain sub-block NLMS acoustic echo canceller + Double-Talk Detector."""

    FFT_N = 512
    SUBBLOCK = 160  # 10 ms sub-block -> 2 updates per 20 ms frame
    TAPS = FFT_N - SUBBLOCK  # 352 taps (22 ms dense echo tail aligned around bulk delay)
    MAX_BULK_DELAY = 3840  # up to 240 ms acoustic + PortAudio buffering delay
    BARGE_MIN_RESIDUAL = 850.0
    BARGE_MIN_MIC = 850.0
    BARGE_REF_SLOPE = 0.35
    BARGE_MARGIN = 280.0
    BARGE_CONSEC_FRAMES = 6  # 6 * 20 ms = 120 ms sustained double-talk

    def __init__(self, mu: float = 0.85) -> None:
        self.mu = float(mu)
        bins = self.FFT_N // 2 + 1
        self._W = np.zeros(bins, dtype=np.complex64)
        self._P = np.zeros(bins, dtype=np.float32)
        self._p_init = False
        self._pad_e = np.zeros(self.FFT_N, dtype=np.float32)
        self._bulk_delay = 0
        self._delay_conf = 0.0
        self._delay_tick = 0
        self._barge_streak = 0
        self._last_barge_at = -10.0
        self._recent_ref_peak = 0.0
        self._env_hist: deque[tuple[float, float]] = deque()
        self._learned_leak = 0.0  # legacy alias synced to calibrated speaker-to-mic RMS coupling
        self._leak_samples = 0
        self._turn_frames = 0
        self._last_echo_at = -10.0
        self._calibrated_coupling = 0.0
        self._onset_speaker_detected = False
        self._linear_locked = False
        self._linear_streak = 0
        self._prev_env_rms = 0.0
        self._prev_inst_ref = 0.0
        self._surge_hold = 0
        self._output_hint = "auto"  # "speakers" | "headphones" | "auto"
        self._session_speaker_detected = False
        self._session_speaker_coupling = 0.0
        self._session_speaker_confirm_frames = 0

    def set_output_hint(self, hint: str) -> None:
        norm = str(hint or "auto").strip().lower()
        if norm not in ("speakers", "headphones", "auto"):
            norm = "auto"
        if norm == "headphones" and self._output_hint != "headphones":
            self._session_speaker_detected = False
            self._session_speaker_coupling = 0.0
            self._session_speaker_confirm_frames = 0
        self._output_hint = norm

    def reset_turn(self) -> None:
        self._barge_streak = 0
        self._recent_ref_peak = 0.0
        self._env_hist.clear()
        self._turn_frames = 0
        self._last_echo_at = -10.0
        self._leak_samples = 0
        self._linear_locked = False
        self._linear_streak = 0
        self._prev_env_rms = 0.0
        self._prev_inst_ref = 0.0
        self._surge_hold = 0
        if (self._output_hint == "speakers" or self._session_speaker_detected) and self._output_hint != "headphones":
            self._onset_speaker_detected = True
            seeded = self._session_speaker_coupling if self._session_speaker_coupling > 0.0 else 0.85
            self._calibrated_coupling = max(0.85, seeded)
            self._learned_leak = self._calibrated_coupling
        else:
            self._onset_speaker_detected = False
            self._calibrated_coupling = 0.0
            self._learned_leak = 0.0

    def reset(self) -> None:
        self._W.fill(0)
        self._P.fill(0.0)
        self._p_init = False
        self._bulk_delay = 0
        self._delay_conf = 0.0
        self._delay_tick = 0
        self._session_speaker_detected = False
        self._session_speaker_coupling = 0.0
        self._session_speaker_confirm_frames = 0
        self.reset_turn()

    def _estimate_bulk_delay(self, mic: np.ndarray, ref_ring: np.ndarray) -> tuple[int, float]:
        """Fast 4x-decimated FFT cross-correlation finding bulk speaker-to-mic lag inside ring."""
        n = mic.size
        mic_d = mic[::4]
        look_samples = min(ref_ring.size, self.MAX_BULK_DELAY + n + self.TAPS)
        tail = ref_ring[-look_samples:]
        ref_d = tail[::4]
        if mic_d.size < 16 or ref_d.size <= mic_d.size + 4:
            return self._bulk_delay, 0.0
        m_norm = float(np.linalg.norm(mic_d))
        if m_norm < 50.0 * math.sqrt(mic_d.size):
            return self._bulk_delay, 0.0
        fft_len = 1 << int(math.ceil(math.log2(ref_d.size + mic_d.size)))
        m_rev = mic_d[::-1]
        corr_full = np.fft.irfft(np.fft.rfft(ref_d, n=fft_len) * np.fft.rfft(m_rev, n=fft_len), n=fft_len)
        valid_count = ref_d.size - mic_d.size + 1
        scores = corr_full[mic_d.size - 1: mic_d.size - 1 + valid_count]
        sq = np.square(ref_d, dtype=np.float64)
        cs = np.concatenate([[0.0], np.cumsum(sq)])
        window_energy = np.maximum(0.0, cs[mic_d.size:mic_d.size + valid_count] - cs[:valid_count])
        min_energy = (50.0 ** 2) * mic_d.size
        r_norms = np.sqrt(np.maximum(min_energy, window_energy))
        norm_corr = np.where(window_energy >= min_energy, scores / (m_norm * r_norms), 0.0)
        best_idx = int(np.argmax(norm_corr))
        best_c = float(min(1.0, max(0.0, float(norm_corr[best_idx]))))
        est_delay = max(0, min(self.MAX_BULK_DELAY, (tail.size - n) - best_idx * 4 - 48))
        return est_delay, best_c

    def process(
        self,
        mic: np.ndarray,
        ref_ring: np.ndarray,
        echo_active: bool,
        barge_enabled: bool = True,
        barge_mode: str = "auto",
        ref_env_rms: float = 0.0,
        now: float | None = None,
    ) -> FrameDSPResult:
        n = mic.size
        mic_rms = rms_float(mic)
        t_now = time.monotonic() if now is None else now
        mode = normalize_barge_mode(barge_mode, barge_enabled=barge_enabled)
        if not echo_active or n == 0 or ref_ring.size < n + self.FFT_N:
            self.reset_turn()
            return FrameDSPResult(
                pcm=float_to_pcm(mic),
                raw_rms=mic_rms,
                ref_rms=0.0,
                residual_rms=mic_rms,
                correlation=0.0,
                barge_trigger=False,
                gate_state="passthrough",
                ref_env_rms=0.0,
                coupling_ratio=0.0,
                echo_ceiling=0.0,
                upstream_muted=False,
                regime="idle",
            )

        if self._last_echo_at > 0.0 and (t_now - self._last_echo_at) > (REVERB_TAIL_S + 0.08):
            self.reset_turn()
        self._last_echo_at = t_now
        self._turn_frames += 1

        recent_span = ref_ring[-min(ref_ring.size, self.MAX_BULK_DELAY + n + self.TAPS):]
        n_blocks = recent_span.size // self.SUBBLOCK
        if n_blocks > 0:
            blocks = recent_span[-n_blocks * self.SUBBLOCK:].reshape(n_blocks, self.SUBBLOCK)
            block_powers = np.mean(blocks * blocks, axis=1)
            span_rms = float(math.sqrt(float(np.mean(block_powers))))
            span_peak_rms = float(math.sqrt(float(np.max(block_powers))))
        else:
            span_rms = rms_float(recent_span)
            span_peak_rms = span_rms

        # 400 ms rolling peak far-end envelope using active frame clock
        self._env_hist.append((t_now, span_peak_rms))
        env_cutoff = t_now - ENVELOPE_WINDOW_S
        while self._env_hist and self._env_hist[0][0] < env_cutoff:
            self._env_hist.popleft()
        hist_env_peak = max((r for _, r in self._env_hist), default=0.0)
        self._recent_ref_peak = max(self._recent_ref_peak * 0.94, span_peak_rms, ref_env_rms)
        env_rms = max(span_peak_rms, hist_env_peak, ref_env_rms, self._recent_ref_peak * 0.85)
        if span_peak_rms < 45.0 and env_rms < 120.0:
            self._barge_streak = 0
            return FrameDSPResult(
                pcm=bytes(n * 2),
                raw_rms=mic_rms,
                ref_rms=span_rms,
                residual_rms=mic_rms,
                correlation=0.0,
                barge_trigger=False,
                gate_state="echo_suppressed",
                ref_env_rms=round(env_rms, 2),
                coupling_ratio=round(self._calibrated_coupling, 3),
                echo_ceiling=round(self.BARGE_MIN_RESIDUAL, 2),
                upstream_muted=True,
                regime="manual" if mode == "manual" else ("speakers" if self._onset_speaker_detected else "headphones"),
            )

        # Estimate bulk lag on cold start or periodically (avoid running 4096-pt FFT on every uncorrelated frame)
        self._delay_tick += 1
        if (
            self._delay_tick <= 2
            or (self._delay_conf < 0.45 and (self._delay_tick & 3) == 1)
            or (self._delay_tick & 15) == 1
        ):
            est_delay, est_corr = self._estimate_bulk_delay(mic, ref_ring)
            if est_corr > max(0.32, self._delay_conf * 0.85):
                if abs(est_delay - self._bulk_delay) >= 64:
                    self._W.fill(0)
                    self._P.fill(0.0)
                    self._p_init = False
                self._bulk_delay = est_delay
                self._delay_conf = est_corr
        else:
            est_corr = self._delay_conf

        B, N_fft = self.SUBBLOCK, self.FFT_N
        rfft = np.fft.rfft
        irfft = np.fft.irfft
        w_norm = float(np.linalg.norm(self._W))
        end_tail = ref_ring.size - self._bulk_delay
        aligned_tail = ref_ring[max(0, end_tail - n):end_tail]
        aligned_ref_rms = rms_float(aligned_tail)
        cur_tail_rms = rms_float(ref_ring[-n:]) if ref_ring.size >= n else aligned_ref_rms
        env_rms = max(env_rms, aligned_ref_rms, cur_tail_rms)

        subs = ((0, B), (B, n)) if n == FRAME_SAMPLES else ((0, min(B, n)),)
        need_filter = w_norm > 0.0
        can_consider_update = aligned_ref_rms > 40.0 and (est_corr >= 0.50 or self._linear_locked) and n == FRAME_SAMPLES

        X_subs: list[np.ndarray] = []
        y_prior_parts: list[np.ndarray] = []
        if need_filter or can_consider_update:
            for s_idx, e_idx in subs:
                sub_len = e_idx - s_idx
                seg_end = max(N_fft, end_tail - (n - e_idx))
                x_in = ref_ring[seg_end - N_fft:seg_end]
                if x_in.size < N_fft:
                    x_in = np.pad(x_in, (N_fft - x_in.size, 0))
                X = rfft(x_in)
                X_subs.append(X)
                if need_filter:
                    y_prior_parts.append(irfft(X * self._W, n=N_fft)[-sub_len:])

        if need_filter:
            echo_hat = np.concatenate(y_prior_parts) if len(y_prior_parts) > 1 else y_prior_parts[0]
            if echo_hat.size < n:
                echo_hat = np.pad(echo_hat, (0, n - echo_hat.size))
            err = mic - echo_hat[:n]
            res_rms = rms_float(err)
            # Energy-growth safety clamp: never let NLMS amplify noise above raw mic input.
            if res_rms > mic_rms:
                err = mic
                res_rms = mic_rms
                self._W *= 0.25
            eh_norm = float(np.linalg.norm(echo_hat[:n]))
            m_norm = float(np.linalg.norm(mic))
            if eh_norm > 1e-3 and m_norm > 1e-3:
                corr = float(np.clip(np.dot(mic, echo_hat[:n]) / (m_norm * eh_norm), -1.0, 1.0))
            else:
                corr = est_corr
        else:
            err = mic
            res_rms = mic_rms
            corr = est_corr

        # Envelope & syllable surge detector (suppresses barge streak & re-calibrates coupling during speaker volume jumps)
        inst_ref = cur_tail_rms if not self._linear_locked else aligned_ref_rms
        env_surged = self._prev_env_rms >= 200.0 and env_rms > self._prev_env_rms * 1.15
        inst_surged = self._prev_inst_ref >= 200.0 and inst_ref >= 500.0 and inst_ref > self._prev_inst_ref * 1.50
        if env_surged or inst_surged:
            self._surge_hold = 10  # ~200 ms settling window matching Windows APO/AGC response
        else:
            self._surge_hold = max(0, self._surge_hold - 1)
        self._prev_env_rms = env_rms
        self._prev_inst_ref = inst_ref

        res_ratio = res_rms / max(1.0, mic_rms)
        if w_norm >= 0.08 and corr >= 0.38 and res_ratio < 0.62:
            self._linear_streak += 1
            if self._linear_streak >= 2:
                self._linear_locked = True
        elif w_norm < 0.02 or (corr < 0.25 and res_ratio >= 0.90) or (corr < 0.15 and est_corr < 0.42):
            self._linear_streak = 0
            self._linear_locked = False
        cur_coupling = (mic_rms / max(1.0, env_rms)) if env_rms >= 200.0 else 0.0
        inst_coupling = (mic_rms / max(1.0, inst_ref)) if inst_ref >= 500.0 else cur_coupling

        # Regime classification + 300 ms onset coupling calibration
        if mode == "manual":
            regime = "manual"
        elif mode == "sensitive":
            regime = "headphones"
        elif mode == "conservative":
            regime = "speakers"
            if cur_coupling >= 0.25 and mic_rms >= 600.0:
                self._onset_speaker_detected = True
        else:
            if not self._onset_speaker_detected and (
                (self._turn_frames <= ONSET_CALIBRATION_FRAMES and cur_coupling >= 0.25 and mic_rms >= 600.0)
                or (self._output_hint == "speakers" and cur_coupling >= 0.20 and mic_rms >= 500.0)
                or (est_corr >= 0.30 and 0.22 <= cur_coupling <= 1.25 and mic_rms >= 600.0 and env_rms >= 800.0)
                or (0.30 <= cur_coupling <= 1.35 and mic_rms >= 1400.0 and env_rms >= 1500.0)
            ):
                self._onset_speaker_detected = True
                self._barge_streak = 0
                self._calibrated_coupling = max(self._calibrated_coupling, min(3.2, cur_coupling))
            regime = "speakers" if self._onset_speaker_detected else "headphones"

        in_onset = (
            (self._turn_frames <= ONSET_CALIBRATION_FRAMES and not self._linear_locked)
            if (regime == "speakers" or mode == "conservative")
            else self._turn_frames <= (2 if mode == "sensitive" else 3)
        )

        if env_rms >= 200.0 and res_ratio >= 0.70 and est_corr < 0.55 and not self._linear_locked:
            target = min(3.2, cur_coupling)
            if in_onset:
                if regime == "speakers":
                    self._calibrated_coupling = max(self._calibrated_coupling, target)
                else:
                    self._calibrated_coupling = target if self._leak_samples == 0 else (0.75 * self._calibrated_coupling + 0.25 * target)
                self._leak_samples += 1
            elif self._surge_hold > 0:
                # Re-calibrate upward during speaker syllable surges (never drag ceiling down on dips)
                self._calibrated_coupling = max(self._calibrated_coupling, min(3.2, max(target, inst_coupling)))
                self._leak_samples += 1
            elif self._barge_streak == 0 and regime == "headphones" and target <= max(0.20, self._calibrated_coupling * 1.18):
                self._calibrated_coupling = 0.78 * self._calibrated_coupling + 0.22 * target
                self._leak_samples += 1
        self._learned_leak = self._calibrated_coupling

        # Adapt NLMS only when waveform correlation supports real linear echo cancellation.
        if w_norm < 0.05 and est_corr >= 0.45 and mic_rms <= env_rms * 1.25 + 250.0:
            likely_double_talk = False
        elif self._linear_locked or (w_norm >= 0.05 and max(corr, est_corr) >= 0.35 and res_ratio < 0.70):
            likely_double_talk = mic_rms >= self.BARGE_MIN_MIC and res_rms >= max(self.BARGE_MIN_RESIDUAL, env_rms * 0.25 + 260.0)
        else:
            likely_double_talk = est_corr < 0.35

        # Update sub-block FDAF weights only when correlated far-end echo is present (prevents APO divergence)
        if can_consider_update and not likely_double_talk:
            post_parts: list[np.ndarray] = []
            pad_buf = self._pad_e
            for idx_sub, (s_idx, e_idx) in enumerate(subs):
                X = X_subs[idx_sub]
                if idx_sub == 0:
                    y_cur = y_prior_parts[0] if y_prior_parts else np.zeros(e_idx - s_idx, dtype=np.float32)
                else:
                    y_cur = irfft(X * self._W, n=N_fft)[-B:]
                e_sub = mic[s_idx:e_idx] - y_cur
                pad_buf[self.TAPS:] = e_sub
                E = rfft(pad_buf)
                px = X.real * X.real + X.imag * X.imag
                if not self._p_init:
                    self._P[:] = px
                    self._p_init = True
                else:
                    self._P = 0.75 * self._P + 0.25 * px
                self._W = self._W + (self.mu / (self._P + 1e3)) * np.conj(X) * E
                if idx_sub == len(subs) - 1:
                    w_t = irfft(self._W, n=N_fft)
                    w_t[self.TAPS:] = 0.0
                    self._W = rfft(w_t).astype(np.complex64)
                post_parts.append(mic[s_idx:e_idx] - irfft(X * self._W, n=N_fft)[-B:])
            self._W = np.nan_to_num(self._W, nan=0.0, posinf=0.0, neginf=0.0).astype(np.complex64)
            cand_err = np.concatenate(post_parts)
            cand_res_rms = rms_float(cand_err)
            if cand_res_rms <= mic_rms:
                err = cand_err
                res_rms = cand_res_rms
            else:
                # Filter update worsened energy: clamp output to raw mic and dampen diverging filter
                err = mic
                res_rms = mic_rms
                self._W *= 0.25
                if float(np.linalg.norm(self._W)) < 0.02:
                    self._W.fill(0)
                    self._p_init = False
            res_ratio = res_rms / max(1.0, mic_rms)
            w_norm = float(np.linalg.norm(self._W))
            if w_norm >= 0.08 and corr >= 0.38 and res_ratio < 0.62:
                self._linear_streak += 1
                if self._linear_streak >= 2:
                    self._linear_locked = True
            elif w_norm < 0.02 or (corr < 0.25 and res_ratio >= 0.90) or (corr < 0.15 and est_corr < 0.42):
                self._linear_streak = 0
                self._linear_locked = False
        self._delay_conf *= 0.995

        linear_aec_ok = (
            self._linear_locked
            and w_norm >= 0.05
            and corr >= 0.26
            and max(corr, est_corr) >= 0.35
        )
        if mode == "manual" or not barge_enabled:
            echo_ceiling = max(self.BARGE_MIN_RESIDUAL, env_rms * max(self._calibrated_coupling, 1.0) * 1.5 + 320.0)
            consec_needed = 999999
            is_dt = False
        elif linear_aec_ok:
            echo_ceiling = max(self.BARGE_MIN_RESIDUAL, env_rms * 0.25 + 260.0)
            consec_needed = 8 if mode == "conservative" else 6
            is_dt = (not in_onset) and mic_rms >= self.BARGE_MIN_MIC and res_rms >= echo_ceiling
        elif regime == "headphones":
            slope = max(0.08, self._calibrated_coupling * 1.30)
            echo_ceiling = max(self.BARGE_MIN_RESIDUAL, env_rms * slope + 240.0)
            consec_needed = 5  # ~100 ms in headphone regime
            is_dt = (not in_onset) and mic_rms >= self.BARGE_MIN_MIC and res_rms >= echo_ceiling
        else:
            if env_rms >= 200.0 and cur_coupling <= 1.25:
                peak_target = max(0.85, cur_coupling)
                if cur_coupling >= self._calibrated_coupling:
                    self._calibrated_coupling = max(0.85, 0.70 * self._calibrated_coupling + 0.30 * min(3.2, peak_target))
                else:
                    self._calibrated_coupling = max(0.85, 0.98 * self._calibrated_coupling + 0.02 * peak_target)
                self._learned_leak = self._calibrated_coupling
            speaker_coupling = max(self._calibrated_coupling, 0.85)
            sat_boost = 1.80 if mode == "conservative" else 1.48
            norm_boost = 1.65 if mode == "conservative" else 1.35
            safety = sat_boost if mic_rms > 8000.0 else norm_boost
            mult = speaker_coupling * safety
            echo_ceiling = max(850.0, env_rms * mult + 400.0)
            consec_needed = 10 if mode == "conservative" else 7  # ~140 ms sustained in auto mode
            surge_ok = self._surge_hold == 0
            is_dt = (not in_onset) and surge_ok and mic_rms >= self.BARGE_MIN_MIC and res_rms >= echo_ceiling
            if not is_dt and mode == "auto" and 0.22 <= cur_coupling <= 1.25 and mic_rms >= 600.0 and env_rms >= 600.0:
                self._session_speaker_confirm_frames += 1
                if self._session_speaker_confirm_frames >= 5:
                    self._session_speaker_detected = True
                self._session_speaker_coupling = (
                    max(0.85, cur_coupling)
                    if self._session_speaker_coupling <= 0.0
                    else max(0.85, 0.85 * self._session_speaker_coupling + 0.15 * min(1.25, cur_coupling))
                )

        if is_dt:
            self._barge_streak += 1
        else:
            self._barge_streak = 0 if in_onset else max(0, self._barge_streak - 1)

        barge_trigger = False
        if mode != "manual" and barge_enabled and self._barge_streak >= consec_needed and (t_now - self._last_barge_at) >= 0.6:
            self._barge_streak = 0
            self._last_barge_at = t_now
            barge_trigger = True

        # Strict Zero-Leak Upstream Gate: hold mic silent during speaker/reverb tail unless barge is locally confirmed
        if barge_trigger:
            gate_state = "double_talk"
            upstream_muted = False
            out_samples = err if max(corr, est_corr) > 0.35 else mic
        else:
            gate_state = "echo_suppressed"
            upstream_muted = True
            out_samples = np.zeros_like(mic, dtype=np.float32)

        return FrameDSPResult(
            pcm=float_to_pcm(out_samples),
            raw_rms=mic_rms,
            ref_rms=round(max(aligned_ref_rms, span_peak_rms), 2),
            residual_rms=round(res_rms, 2),
            correlation=round(corr, 3),
            barge_trigger=barge_trigger,
            gate_state=gate_state,
            ref_env_rms=round(env_rms, 2),
            coupling_ratio=round(cur_coupling, 3),
            echo_ceiling=round(echo_ceiling, 2),
            upstream_muted=upstream_muted,
            regime=regime,
        )


class AudioDSP:
    """Combined 20 ms conditioning + 24 kHz->16 kHz ref tracker + delay-aware NLMS AEC pipeline."""

    def __init__(self) -> None:
        self.hpf = HighPass80Hz()
        self.downsampler = Downsampler24To16()
        self.ref = ReferenceRingBuffer()
        self.aec = EchoCancellerNLMS()

    def set_output_device(self, device_name: str) -> None:
        low = str(device_name or "").lower()
        if any(tok in low for tok in ("headphone", "headset", "earbud", "buds", "airpod")):
            self.aec.set_output_hint("headphones")
        elif "speaker" in low:
            self.aec.set_output_hint("speakers")
        else:
            self.aec.set_output_hint("auto")

    def push_speaker_24k(self, pcm_24k: bytes, duration_s: float = 0.0, now: float | None = None) -> np.ndarray:
        ref_16k = self.downsampler.process(pcm_24k)
        self.ref.write(ref_16k, duration_s=duration_s, now=now)
        return ref_16k

    def flush_speaker(self) -> None:
        self.downsampler.reset()
        self.ref.clear_on_flush()
        self.aec.reset_turn()

    def process_mic_samples(
        self,
        samples_16k: np.ndarray,
        *,
        talking_hint: bool = False,
        barge_enabled: bool = True,
        barge_mode: str = "auto",
        now: float | None = None,
    ) -> FrameDSPResult:
        conditioned = self.hpf.process(samples_16k)
        ref_buf, ref_active, ref_env_rms, _ = self.ref.state_snapshot(
            tail_samples=self.aec.MAX_BULK_DELAY + FRAME_SAMPLES + self.aec.FFT_N + 64,
            now=now,
        )
        return self.aec.process(
            conditioned,
            ref_buf,
            echo_active=ref_active or talking_hint,
            barge_enabled=barge_enabled,
            barge_mode=barge_mode,
            ref_env_rms=ref_env_rms,
            now=now,
        )

    def process_mic_frame(
        self,
        pcm_16k: bytes,
        *,
        talking_hint: bool = False,
        barge_enabled: bool = True,
        barge_mode: str = "auto",
        now: float | None = None,
    ) -> FrameDSPResult:
        raw = pcm_to_float(pcm_16k)
        return self.process_mic_samples(
            raw,
            talking_hint=talking_hint,
            barge_enabled=barge_enabled,
            barge_mode=barge_mode,
            now=now,
        )
