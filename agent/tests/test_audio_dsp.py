"""Tests for 20 ms speech conditioning, resampling, delay-aware NLMS AEC, DTD, and CPU budget."""
from __future__ import annotations

import math
import sys
import time
import unittest
from pathlib import Path

import numpy as np

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

from jarvis_agent import audio_dsp  # noqa: E402


class AudioDSPTests(unittest.TestCase):
    def test_hpf_removes_dc_and_low_rumble_while_preserving_speech_band(self) -> None:
        hpf = audio_dsp.HighPass80Hz()
        n = 3200
        t = np.arange(n, dtype=np.float32) / audio_dsp.TARGET_RATE
        dc_and_hum = np.full(n, 4500.0, dtype=np.float32) + 1200.0 * np.sin(2 * math.pi * 20.0 * t)
        # Skip initial transient (first 400 samples) to check steady-state rejection
        out_low = hpf.process(dc_and_hum)[800:]
        self.assertLess(audio_dsp.rms_float(out_low), 90.0)

        hpf.reset()
        voice_tone = 2000.0 * np.sin(2 * math.pi * 1000.0 * t)
        out_voice = hpf.process(voice_tone)[320:]
        self.assertGreater(audio_dsp.rms_float(out_voice), 1300.0)

    def test_24k_to_16k_rational_resampler_exact_length_and_antialias(self) -> None:
        ds = audio_dsp.Downsampler24To16()
        # 20 ms at 24 kHz = 480 samples -> exact 320 samples at 16 kHz
        t24 = np.arange(2400, dtype=np.float32) / 24000.0
        passband = (2500.0 * np.sin(2 * math.pi * 1000.0 * t24)).astype(np.float32)
        out_pass = ds.process(audio_dsp.float_to_pcm(passband))
        self.assertEqual(out_pass.size, 1600)
        self.assertGreater(audio_dsp.rms_float(out_pass[160:-160]), 1500.0)

        ds.reset()
        stopband = (2500.0 * np.sin(2 * math.pi * 9800.0 * t24)).astype(np.float32)
        out_stop = ds.process(audio_dsp.float_to_pcm(stopband))
        self.assertEqual(out_stop.size, 1600)
        self.assertLess(audio_dsp.rms_float(out_stop[160:-160]), 120.0)

    def test_stream_resampler_48k_stereo_to_16k_mono_20ms(self) -> None:
        rs = audio_dsp.StreamResampler(src_rate=48000, src_channels=2, dst_rate=16000)
        t48 = np.arange(960, dtype=np.float32) / 48000.0  # 20 ms
        mono = (2000.0 * np.sin(2 * math.pi * 500.0 * t48)).astype(np.float32)
        stereo = np.column_stack([mono, mono]).reshape(-1)
        out = rs.process_bytes(audio_dsp.float_to_pcm(stereo))
        self.assertEqual(out.size, 320)
        self.assertTrue(np.all(np.isfinite(out)))

    def test_echo_rejection_at_40ms_and_100ms_delays_without_false_barge(self) -> None:
        rng = np.random.default_rng(11)
        speech_16 = (
            1500.0 * np.sin(2 * math.pi * 340.0 * np.arange(16000) / 16000.0)
            + 900.0 * np.sin(2 * math.pi * 760.0 * np.arange(16000) / 16000.0)
            + rng.normal(0.0, 1000.0, 16000)
        ).astype(np.float32)
        for delay_ms in (40, 100):
            with self.subTest(delay_ms=delay_ms):
                delay = delay_ms * 16
                echo = np.concatenate([np.zeros(delay, dtype=np.float32), 0.6 * speech_16[:-delay]])
                dsp = audio_dsp.AudioDSP()
                erles: list[float] = []
                false_barges = 0
                for k in range(35):
                    s = k * 320
                    dsp.ref.write(speech_16[s:s + 320], duration_s=0.1)
                    mic = audio_dsp.float_to_pcm(echo[s:s + 320])
                    res = dsp.process_mic_frame(mic, talking_hint=True, now=10.0 + k * 0.02)
                    if res.barge_trigger:
                        false_barges += 1
                    if k >= 12:
                        erle = 10.0 * math.log10((res.raw_rms ** 2 + 1.0) / (res.residual_rms ** 2 + 1.0))
                        erles.append(erle)
                mean_erle = float(np.mean(erles))
                self.assertEqual(false_barges, 0)
                self.assertGreater(mean_erle, 15.0, f"ERLE too low at {delay_ms} ms: {mean_erle:.2f} dB")

    def test_double_talk_triggers_barge_within_160ms_and_preserves_speech(self) -> None:
        rng = np.random.default_rng(21)
        speech_16 = (1300.0 * np.sin(2 * math.pi * 310.0 * np.arange(16000) / 16000.0) + rng.normal(0.0, 900.0, 16000)).astype(np.float32)
        delay = 40 * 16
        echo = np.concatenate([np.zeros(delay, dtype=np.float32), 0.55 * speech_16[:-delay]])
        user_speech = (2500.0 * np.sin(2 * math.pi * 460.0 * np.arange(16000) / 16000.0)).astype(np.float32)
        dsp = audio_dsp.AudioDSP()
        barge_at_ms: int | None = None
        for k in range(32):
            s = k * 320
            dsp.ref.write(speech_16[s:s + 320], duration_s=0.1)
            sig = echo[s:s + 320].copy()
            if k >= 14:
                sig += user_speech[s:s + 320]
            res = dsp.process_mic_frame(audio_dsp.float_to_pcm(sig), talking_hint=True, now=20.0 + k * 0.02)
            self.assertFalse(math.isnan(res.residual_rms))
            if k >= 14 and res.barge_trigger and barge_at_ms is None:
                barge_at_ms = (k - 14 + 1) * 20
        self.assertIsNotNone(barge_at_ms)
        self.assertLessEqual(barge_at_ms, 160)

    def test_idle_and_headphone_passthrough_and_cpu_budget_under_2ms(self) -> None:
        dsp = audio_dsp.AudioDSP()
        # Warm up numpy FFT paths cleanly before timing
        dsp.process_mic_frame(audio_dsp.float_to_pcm(np.zeros(320, dtype=np.float32)), talking_hint=False, now=1.0)
        voice = (1800.0 * np.sin(2 * math.pi * 520.0 * np.arange(320) / 16000.0)).astype(np.float32)
        mic_bytes = audio_dsp.float_to_pcm(voice)
        res_idle = dsp.process_mic_frame(mic_bytes, talking_hint=False, now=2.0)
        self.assertEqual(res_idle.gate_state, "passthrough")
        self.assertGreater(audio_dsp.rms_float(audio_dsp.pcm_to_float(res_idle.pcm)), 1200.0)

        rng = np.random.default_rng(5)
        ref = rng.normal(0.0, 1200.0, 320).astype(np.float32)
        elapsed_ms: list[float] = []
        for k in range(40):
            dsp.ref.write(ref, duration_s=0.1)
            t0 = time.perf_counter()
            r = dsp.process_mic_frame(mic_bytes, talking_hint=True, now=5.0 + k * 0.02)
            elapsed_ms.append((time.perf_counter() - t0) * 1000.0)
            self.assertTrue(math.isfinite(r.residual_rms))
        mean_cpu = float(np.mean(elapsed_ms))
        self.assertLess(mean_cpu, 2.0, f"mean per-20ms-frame CPU {mean_cpu:.3f} ms exceeded 2.0 ms")

    def test_uncorrelated_apo_bleed_never_amplifies_and_zero_false_barge(self) -> None:
        rng = np.random.default_rng(99)
        dsp = audio_dsp.AudioDSP()
        false_barges = 0
        for k in range(20):
            # Different uncorrelated random sequences simulating phase-distorted Realtek APO bleed (~15835 vs ~8745 ref)
            ref = rng.normal(0.0, 8745.0, 320).astype(np.float32)
            bleed = rng.normal(0.0, 15835.0, 320).astype(np.float32) if k < 16 else rng.normal(0.0, 5586.0, 320).astype(np.float32)
            dsp.ref.write(ref, duration_s=0.02)
            r = dsp.process_mic_frame(audio_dsp.float_to_pcm(bleed), talking_hint=True, now=30.0 + k * 0.02)
            # Safety invariant: NLMS must NEVER amplify output energy above raw mic
            self.assertLessEqual(r.residual_rms, r.raw_rms + 1.0)
            if r.barge_trigger:
                false_barges += 1
        self.assertEqual(false_barges, 0)

    def test_loud_user_over_learned_speaker_bleed_and_headphones_barge_cleanly(self) -> None:
        rng = np.random.default_rng(101)
        dsp = audio_dsp.AudioDSP()
        # First 15 frames (300 ms): phase-shifted laptop bleed (~4000 mic vs ~5000 ref) calibrates onset coupling
        for k in range(15):
            ref = rng.normal(0.0, 5000.0, 320).astype(np.float32)
            bleed = rng.normal(0.0, 4000.0, 320).astype(np.float32)
            dsp.ref.write(ref, duration_s=0.04, now=40.0 + k * 0.02)
            r = dsp.process_mic_frame(audio_dsp.float_to_pcm(bleed), talking_hint=True, barge_mode="auto", now=40.0 + k * 0.02)
            self.assertFalse(r.barge_trigger)
            self.assertTrue(r.upstream_muted)
            self.assertFalse(any(r.pcm))
        # User speaks loudly decisively above speaker echo_ceiling (~6720 RMS)
        triggered = False
        for k in range(15, 30):
            ref = rng.normal(0.0, 5000.0, 320).astype(np.float32)
            loud_user = rng.normal(0.0, 4000.0, 320).astype(np.float32) + (14000.0 * np.sin(2 * math.pi * 420.0 * np.arange(320) / 16000.0)).astype(np.float32)
            dsp.ref.write(ref, duration_s=0.04, now=40.0 + k * 0.02)
            r = dsp.process_mic_frame(audio_dsp.float_to_pcm(loud_user), talking_hint=True, barge_mode="auto", now=40.0 + k * 0.02)
            if r.barge_trigger:
                triggered = True
                self.assertFalse(r.upstream_muted)
                self.assertTrue(any(r.pcm))
                break
        self.assertTrue(triggered)

        # Headphone regime (coupling < 0.25): low bleed (150) under loud 6000 ref, user voice triggers <= 140 ms
        dsp_hp = audio_dsp.AudioDSP()
        for k in range(5):
            dsp_hp.ref.write(rng.normal(0.0, 6000.0, 320).astype(np.float32), duration_s=0.04, now=50.0 + k * 0.02)
            r = dsp_hp.process_mic_frame(audio_dsp.float_to_pcm(rng.normal(0.0, 150.0, 320).astype(np.float32)), talking_hint=True, barge_mode="auto", now=50.0 + k * 0.02)
            self.assertFalse(r.barge_trigger)
            self.assertTrue(r.upstream_muted)
            self.assertEqual(r.regime, "headphones")
        hp_ms = None
        user_hp = (1800.0 * np.sin(2 * math.pi * 480.0 * np.arange(320) / 16000.0)).astype(np.float32)
        for k in range(5, 13):
            dsp_hp.ref.write(rng.normal(0.0, 6000.0, 320).astype(np.float32), duration_s=0.04, now=50.0 + k * 0.02)
            r = dsp_hp.process_mic_frame(audio_dsp.float_to_pcm(user_hp), talking_hint=True, barge_mode="auto", now=50.0 + k * 0.02)
            if r.barge_trigger and hp_ms is None:
                hp_ms = (k - 5 + 1) * 20
        self.assertIsNotNone(hp_ms)
        self.assertLessEqual(hp_ms, 140)

    def test_live_trace_replay_zero_false_barge_and_zero_leak_during_reverb_tail(self) -> None:
        """Replay exact session 813466d3e25b laptop APO bleed bursts + syllable dip + manual mode."""
        rng = np.random.default_rng(2026)
        # Replays observed speaker/mic RMS pairs: normal burst -> syllable dip -> APO saturation surges
        segments = [
            (7961.5, 2079.6, 12),   # 01:19:29Z
            (8465.2, 7369.5, 10),   # 01:19:36Z
            (6963.5, 10524.0, 12),  # 01:19:44Z
            (1260.5, 3244.7, 6),    # 01:19:03Z inter-syllable dip while 400ms ref_env_rms remains high!
            (8745.0, 15835.0, 10),  # 00:26:14Z saturation surge
        ]
        for mode in ("auto", "conservative", "manual"):
            with self.subTest(mode=mode):
                dsp = audio_dsp.AudioDSP()
                t = 100.0
                false_barges = 0
                for ref_rms, mic_rms, n_frames in segments:
                    for _ in range(n_frames):
                        ref = rng.normal(0.0, ref_rms, 320).astype(np.float32)
                        bleed = rng.normal(0.0, mic_rms, 320).astype(np.float32)
                        dsp.ref.write(ref, duration_s=0.02, now=t)
                        r = dsp.process_mic_frame(
                            audio_dsp.float_to_pcm(bleed),
                            talking_hint=True,
                            barge_enabled=(mode != "manual"),
                            barge_mode=mode,
                            now=t,
                        )
                        self.assertLessEqual(r.residual_rms, r.raw_rms + 1.0)
                        self.assertTrue(r.upstream_muted)
                        self.assertFalse(any(r.pcm), f"leak during SPEAKING under mode={mode}")
                        if r.barge_trigger:
                            false_barges += 1
                        t += 0.02
                # Hold zero-leak during 380 ms REVERB_TAIL_S after last speaker audio
                for _ in range(int(audio_dsp.REVERB_TAIL_S / 0.02) - 1):
                    tail_bleed = rng.normal(0.0, 4200.0, 320).astype(np.float32)
                    r = dsp.process_mic_frame(
                        audio_dsp.float_to_pcm(tail_bleed),
                        talking_hint=True,
                        barge_enabled=(mode != "manual"),
                        barge_mode=mode,
                        now=t,
                    )
                    self.assertTrue(r.upstream_muted)
                    self.assertFalse(any(r.pcm))
                    if r.barge_trigger:
                        false_barges += 1
                    t += 0.02
                self.assertEqual(false_barges, 0)

        # Manual mode ignores even sustained loud speech during active speaker output
        dsp_man = audio_dsp.AudioDSP()
        for k in range(25):
            dsp_man.ref.write(rng.normal(0.0, 2000.0, 320).astype(np.float32), duration_s=0.04, now=200.0 + k * 0.02)
            shout = (16000.0 * np.sin(2 * math.pi * 440.0 * np.arange(320) / 16000.0)).astype(np.float32)
            r = dsp_man.process_mic_frame(audio_dsp.float_to_pcm(shout), talking_hint=True, barge_mode="manual", now=200.0 + k * 0.02)
            self.assertFalse(r.barge_trigger)
            self.assertTrue(r.upstream_muted)
            self.assertFalse(any(r.pcm))


if __name__ == "__main__":
    unittest.main(verbosity=2)
