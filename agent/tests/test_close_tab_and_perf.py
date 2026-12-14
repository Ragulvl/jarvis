"""Tests for safe verified browser close_tab, WebView2/Edge attribution, and native 48->16 kHz capture."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

import numpy as np

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

from jarvis_agent import audio_dsp, live_audio, perf, speech, uictl  # noqa: E402


class CloseTabSafetyTests(unittest.TestCase):
    def test_closes_active_tab_without_closing_browser_window(self) -> None:
        win_state = [
            {
                "hwnd": 101,
                "pid": 2001,
                "process_name": "chrome.exe",
                "app": "chrome",
                "title": "Hot Topic - Google Chrome",
                "state": "normal",
                "is_fullscreen": False,
                "launched_by_jarvis": False,
                "jarvis": False,
            }
        ]
        tab_snapshots = [
            {101: {"hwnd": 101, "active_url": "https://www.hottopic.com", "tabs": [{"name": "Hot Topic", "selected": True}, {"name": "YouTube", "selected": False}]}},
            {101: {"hwnd": 101, "active_url": "https://www.youtube.com", "tabs": [{"name": "YouTube", "selected": True}]}},
        ]
        idx = {"n": 0}
        pressed: list[tuple[str, ...]] = []
        wm_closed: list[int] = []

        def fake_inspect(hwnds, timeout=2.5):
            snap = tab_snapshots[min(idx["n"], len(tab_snapshots) - 1)]
            return snap

        def fake_press(*keys):
            pressed.append(keys)
            idx["n"] = 1
            win_state[0]["title"] = "YouTube - Google Chrome"

        with (
            mock.patch.object(uictl, "_windows", side_effect=lambda: list(win_state)),
            mock.patch.object(uictl, "_inspect_desktop_browser_tabs", side_effect=fake_inspect),
            mock.patch.object(uictl, "_bring_up", return_value=True),
            mock.patch.object(uictl.win, "press", side_effect=fake_press),
            mock.patch.object(uictl.win, "post_wm_close", side_effect=lambda h: wm_closed.append(h)),
        ):
            res = uictl.close_tab({"browser": "chrome", "timeout": 0.4})

        self.assertTrue(res["ok"])
        self.assertTrue(res["verified"])
        self.assertEqual(res["status"], "tab_closed")
        self.assertEqual(res["before_tab_count"], 2)
        self.assertEqual(res["after_tab_count"], 1)
        self.assertEqual(res["closed_tab"], "Hot Topic")
        self.assertEqual(res["active_tab_after"], "YouTube")
        self.assertEqual(pressed, [("ctrl", "w")])
        self.assertEqual(wm_closed, [])

    def test_single_tab_window_closing_reports_last_tab_closed_window(self) -> None:
        win_state = [
            {
                "hwnd": 202,
                "pid": 2002,
                "process_name": "brave.exe",
                "app": "brave",
                "title": "Docs - Brave",
                "state": "normal",
                "is_fullscreen": False,
                "launched_by_jarvis": True,
                "jarvis": False,
            }
        ]

        def fake_press(*_keys):
            win_state.clear()

        with (
            mock.patch.object(uictl, "_windows", side_effect=lambda: list(win_state)),
            mock.patch.object(
                uictl,
                "_inspect_desktop_browser_tabs",
                return_value={202: {"hwnd": 202, "active_url": "https://docs.python.org", "tabs": [{"name": "Docs", "selected": True}]}},
            ),
            mock.patch.object(uictl, "_bring_up", return_value=True),
            mock.patch.object(uictl.win, "press", side_effect=fake_press),
        ):
            res = uictl.close_tab({"browser": "brave", "timeout": 0.4})

        self.assertTrue(res["ok"])
        self.assertTrue(res["verified"])
        self.assertEqual(res["status"], "last_tab_closed_window")
        self.assertEqual(res["after_tab_count"], 0)

    def test_ambiguous_multiple_browser_windows_refuses_without_keys(self) -> None:
        wins = [
            {"hwnd": 11, "pid": 10, "process_name": "chrome.exe", "app": "chrome", "title": "Work - Chrome", "jarvis": False},
            {"hwnd": 12, "pid": 11, "process_name": "edge.exe", "app": "edge", "title": "Personal - Edge", "jarvis": False},
        ]
        pressed: list[tuple[str, ...]] = []
        with (
            mock.patch.object(uictl, "_windows", return_value=wins),
            mock.patch.object(uictl, "_inspect_desktop_browser_tabs", return_value={}),
            mock.patch.object(uictl.win, "get_foreground_window_info", return_value={"hwnd": 999, "app": "jarvis"}),
            mock.patch.object(uictl.win, "press", side_effect=lambda *k: pressed.append(k)),
        ):
            res = uictl.close_tab({})

        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "ambiguous")
        self.assertEqual(len(res["candidates"]), 2)
        self.assertEqual(pressed, [])

    def test_focus_failure_or_unchanged_tabs_reports_honest_failure(self) -> None:
        wins = [
            {"hwnd": 303, "pid": 30, "process_name": "chrome.exe", "app": "chrome", "title": "Docs - Chrome", "jarvis": False},
        ]
        pressed: list[tuple[str, ...]] = []
        with (
            mock.patch.object(uictl, "_windows", return_value=wins),
            mock.patch.object(
                uictl,
                "_inspect_desktop_browser_tabs",
                return_value={303: {"hwnd": 303, "active_url": "", "tabs": [{"name": "Docs", "selected": True}, {"name": "Notes", "selected": False}]}},
            ),
            mock.patch.object(uictl, "_bring_up", return_value=False),
            mock.patch.object(uictl.win, "press", side_effect=lambda *k: pressed.append(k)),
        ):
            res = uictl.close_tab({"browser": "chrome"})
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "focus_failed")
        self.assertEqual(pressed, [])

        with (
            mock.patch.object(uictl, "_windows", return_value=wins),
            mock.patch.object(
                uictl,
                "_inspect_desktop_browser_tabs",
                return_value={303: {"hwnd": 303, "active_url": "", "tabs": [{"name": "Docs", "selected": True}, {"name": "Notes", "selected": False}]}},
            ),
            mock.patch.object(uictl, "_bring_up", return_value=True),
            mock.patch.object(uictl.win, "press"),
        ):
            res_stuck = uictl.close_tab({"browser": "chrome", "timeout": 0.2})
        self.assertFalse(res_stuck["ok"])
        self.assertFalse(res_stuck["verified"])
        self.assertEqual(res_stuck["status"], "unchanged")


class ProcessAttributionTests(unittest.TestCase):
    def test_separates_jarvis_webview2_and_background_msedge_from_visible_edge(self) -> None:
        cpu_by_name = {"msedgewebview2": 160.0, "msedge": 40.0, "python": 20.0}
        mem_by_name = {
            "msedgewebview2": 600 * 1024 * 1024,
            "msedge": 300 * 1024 * 1024,
            "python": 150 * 1024 * 1024,
        }
        # 8 cores -> total webview2 = 20%; say JARVIS UI accounts for 14% and 400 MB
        out = perf.normalize_process_usage(
            cpu_by_name,
            mem_by_name,
            cores=8,
            jarvis_wv_cpu_pct=14.0,
            jarvis_wv_mem_bytes=400 * 1024 * 1024,
            visible_stems={"chrome"},  # Microsoft Edge has NO visible window
        )
        cpu_names = [p["name"] for p in out["top_cpu"]]
        self.assertIn("JARVIS UI (WebView2)", cpu_names)
        self.assertIn("Windows WebView2 (background)", cpu_names)
        self.assertIn("msedge (background, no window open)", cpu_names)
        self.assertNotIn("Microsoft Edge", cpu_names)

        # When msedge actually owns a visible window, report Microsoft Edge honestly
        out_vis = perf.normalize_process_usage(cpu_by_name, mem_by_name, cores=8, visible_stems={"msedge"})
        vis_names = [p["name"] for p in out_vis["top_cpu"]]
        self.assertIn("Microsoft Edge", vis_names)


class AudioCaptureAndDebugWavTests(unittest.TestCase):
    def test_stream_resampler_maintains_exact_20ms_48k_to_16k_output_and_phase_continuity(self) -> None:
        rs = audio_dsp.StreamResampler(48000, 1, 16000)
        freq = 440.0
        # Feed 5 consecutive 20 ms blocks (960 samples each) of a continuous 440 Hz sine
        out_chunks: list[np.ndarray] = []
        for idx in range(5):
            n0 = idx * 960
            t = (n0 + np.arange(960, dtype=np.float32)) / 48000.0
            blk = np.clip(6000.0 * np.sin(2.0 * np.pi * freq * t), -32768.0, 32767.0).astype(np.int16)
            y = rs.process_bytes(blk.tobytes())
            self.assertEqual(len(y), 320)
            out_chunks.append(y)
        full = np.concatenate(out_chunks)[160:]  # after 10ms filter warmup
        self.assertGreater(audio_dsp.rms_float(full), 3000.0)
        self.assertLess(np.max(np.abs(np.diff(full))), 1500.0)  # no frame-boundary spikes

    def test_open_input_stream_prefers_native_wasapi_48k_before_auto_convert(self) -> None:
        attempts: list[tuple[int, int, bool]] = []

        class FakeSD:
            class WasapiSettings:
                def __init__(self, auto_convert=False):
                    self.auto_convert = auto_convert

            class PortAudioError(Exception):
                pass

            @staticmethod
            def RawInputStream(**kwargs):
                extra = kwargs.get("extra_settings")
                ac = bool(getattr(extra, "auto_convert", False))
                attempts.append((int(kwargs["samplerate"]), int(kwargs["channels"]), ac))
                return mock.MagicMock()

        info = {
            "index": 17,
            "name": "Intel Mic",
            "host_api": "Windows WASAPI",
            "is_wasapi": True,
            "default_samplerate": 48000,
            "channels": 2,
        }
        with (
            mock.patch.dict(sys.modules, {"sounddevice": FakeSD}),
            mock.patch.object(speech, "resolve_device_info", return_value=info),
        ):
            _stream, meta = speech.open_input_stream(target_rate=16000, frame_ms=20)

        self.assertEqual(meta["native_sr"], 48000)
        self.assertEqual(meta["channels"], 1)
        self.assertFalse(meta["auto_convert"])
        self.assertEqual(attempts, [(48000, 1, False)])

    def test_debug_mic_wav_only_written_when_env_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td, "JARVIS_VOICE_DEBUG_WAV": "1"}, clear=False):
                la = live_audio.LiveAudio(send=lambda *_a: None)
                pcm = (np.arange(320, dtype=np.int16) % 1000).tobytes()
                la._debug_ring.append(pcm)
                la._write_debug_wav()
                out_path = Path(td) / "logs" / "debug_mic_out.wav"
                self.assertTrue(out_path.is_file())
                with wave.open(str(out_path), "rb") as wf:
                    self.assertEqual(wf.getnchannels(), 1)
                    self.assertEqual(wf.getframerate(), 16000)
                    self.assertGreater(wf.getnframes(), 0)

    def test_delayed_laptop_speaker_onset_promotes_to_speakers_with_zero_false_barge(self) -> None:
        rng = np.random.default_rng(77)
        dsp = audio_dsp.AudioDSP()
        false_barges = 0
        t = 10.0
        # 25 startup frames where WASAPI output started but acoustic coupling to mic is still low (<200)
        for _ in range(25):
            dsp.ref.write(rng.normal(0.0, 7500.0, 320).astype(np.float32), duration_s=0.02, now=t)
            r = dsp.process_mic_frame(
                audio_dsp.float_to_pcm(rng.normal(0.0, 120.0, 320).astype(np.float32)),
                talking_hint=True,
                barge_mode="auto",
                now=t,
            )
            if r.barge_trigger:
                false_barges += 1
            t += 0.02
        # Then real laptop speaker bleed arrives cleanly after initial syllables (ref=7584, mic=6214)
        for _ in range(25):
            dsp.ref.write(rng.normal(0.0, 7584.0, 320).astype(np.float32), duration_s=0.02, now=t)
            r = dsp.process_mic_frame(
                audio_dsp.float_to_pcm(rng.normal(0.0, 6214.0, 320).astype(np.float32)),
                talking_hint=True,
                barge_mode="auto",
                now=t,
            )
            self.assertEqual(r.regime, "speakers")
            if r.barge_trigger:
                false_barges += 1
            t += 0.02
        self.assertEqual(false_barges, 0)

    def test_live_audio_flush_marks_reopen_and_drops_stale_chunks_loudly(self) -> None:
        import base64

        la = live_audio.LiveAudio(send=lambda *_a: None)
        fake_out = mock.MagicMock()
        la._active_out = fake_out
        la._playing_until = 9999999999.0
        traces: list[str] = []
        la._trace = lambda stage, **_kw: traces.append(stage)  # type: ignore[method-assign]
        la.flush(reason="aec_barge_in", min_gen=2)
        self.assertTrue(la._need_reopen)
        fake_out.abort.assert_called_once()
        # Old gen=1 chunk must trace speaker_chunk_dropped, never silent discard
        la.play(base64.b64encode(b"\x01\x00" * 240).decode(), gen=1)
        self.assertIn("speaker_chunk_dropped", traces)

    def test_agent_stats_include_storage_breakdown_and_os_cpu(self) -> None:
        from jarvis_agent import __main__ as agent_main

        self.assertEqual(agent_main.HEARTBEAT_INTERVAL_S, 2.0)
        stats = agent_main._stats()
        self.assertGreaterEqual(stats["cpu_percent"], 0.0)
        self.assertLessEqual(stats["cpu_percent"], 100.0)
        self.assertIsNotNone(stats["disk_percent"])
        self.assertIn("disk_used_gb", stats)
        self.assertIn("disk_total_gb", stats)

    def test_live_audio_double_flush_and_portaudio_recovery_plays_next_turn(self) -> None:
        import base64
        import time
        import sounddevice as sd
        from jarvis_agent import speech

        la = live_audio.LiveAudio(send=lambda *_a: None)
        fake_first = mock.MagicMock()
        la._active_out = fake_first
        la.flush(reason="aec_barge_in", min_gen=1)
        la.flush(reason="backend_flush", min_gen=2)
        # Double flush across threads must not double-abort an already-aborted PortAudio stream
        fake_first.abort.assert_called_once()

        written: list[bytes] = []

        class _FlakyStream:
            stopped = False

            def write(self, data: bytes) -> None:
                if not getattr(self, "_failed_once", False):
                    self._failed_once = True
                    raise sd.PortAudioError("transient WASAPI reset")
                written.append(data)

            def abort(self) -> None:
                pass

            def close(self) -> None:
                pass

        healthy = _FlakyStream()
        healthy._failed_once = True
        flaky = _FlakyStream()
        open_seq = iter([flaky, healthy])
        la._need_reopen = False
        pcm = base64.b64encode(b"\x10\x00" * 480).decode()
        with (
            mock.patch.object(speech, "open_output", side_effect=lambda _r: next(open_seq)),
            mock.patch.object(speech, "resolve_device_info", return_value={"name": "Speaker (Realtek(R) Audio)"}),
        ):
            la.play(pcm, gen=2, turn_id=12)
            deadline = time.monotonic() + 2.0
            while not written and time.monotonic() < deadline:
                time.sleep(0.02)
            la._play.put(None)
            if la._speaker is not None:
                la._speaker.join(timeout=1.0)
        self.assertTrue(any(written))

    def test_open_app_chrome_focuses_existing_and_window_control_closes_exact_chrome_title(self) -> None:
        from jarvis_agent import actions, win

        win.TRACKER.clear()
        win.JOURNAL.clear()
        chrome_main = {
            "hwnd": 7001, "pid": 9100, "process_name": "chrome.exe", "app": "chrome",
            "title": "Jarvis Project Handoff - Google Chrome", "class_name": "Chrome_WidgetWin_1",
            "minimized": False, "active": False, "state": "normal", "is_fullscreen": False,
            "jarvis": False, "launched_by_jarvis": False, "opened_at": None,
        }
        chrome_blank = {
            "hwnd": 7002, "pid": 9100, "process_name": "chrome.exe", "app": "chrome",
            "title": "Google Chrome", "class_name": "Chrome_WidgetWin_1",
            "minimized": False, "active": True, "state": "normal", "is_fullscreen": False,
            "jarvis": False, "launched_by_jarvis": False, "opened_at": None,
        }
        alive = {7001, 7002}
        wins = [chrome_main, chrome_blank]

        with (
            mock.patch.object(actions, "_match_apps", return_value=[(1.0, {"name": "Google Chrome", "id": "Chrome"})]),
            mock.patch("subprocess.Popen") as popen_mock,
            mock.patch.object(win, "inspect_windows", side_effect=lambda **_k: [w for w in wins if w["hwnd"] in alive]),
            mock.patch.object(win, "get_foreground_window_info", return_value=None),
            mock.patch.object(win, "focus_window", return_value=True) as focus_mock,
            mock.patch.object(win, "post_wm_close", side_effect=lambda h: alive.discard(h) or True),
            mock.patch.object(win, "is_window_alive", side_effect=lambda h: h in alive),
        ):
            focused = actions.open_app({"name": "chrome"})
            popen_mock.assert_not_called()
            focus_mock.assert_called_once()
            self.assertTrue(focused["focused_existing"])
            self.assertFalse(focused["new_window_detected"])
            self.assertIn(focused["hwnd"], (7001, 7002))

            closed = uictl.window_control({"action": "close", "window": "Google Chrome", "timeout": 0.2})
            self.assertEqual(closed["status"], "closed")
            self.assertTrue(closed["closed"])
            self.assertEqual(closed["hwnd"], 7002)
            self.assertIn(7001, alive)
            self.assertNotIn(7002, alive)

    def test_open_path_folder_focuses_newly_opened_explorer_window(self) -> None:
        from jarvis_agent import actions, win

        before_explorer = {
            "hwnd": 8100, "pid": 5100, "process_name": "explorer.exe", "app": "explorer",
            "title": "Home - File Explorer", "class_name": "CabinetWClass",
            "minimized": False, "active": False, "state": "normal", "is_fullscreen": False,
            "jarvis": False, "launched_by_jarvis": False, "opened_at": None,
        }
        new_explorer = {
            "hwnd": 8200, "pid": 5100, "process_name": "explorer.exe", "app": "explorer",
            "title": "Downloads", "class_name": "CabinetWClass",
            "minimized": False, "active": False, "state": "normal", "is_fullscreen": False,
            "jarvis": False, "launched_by_jarvis": False, "opened_at": None,
        }
        wins = [before_explorer]

        with tempfile.TemporaryDirectory() as td:
            folder = Path(td) / "Downloads"
            folder.mkdir()
            with (
                mock.patch("os.startfile", side_effect=lambda _p: wins.append(new_explorer)) as start_mock,
                mock.patch.object(win, "inspect_windows", side_effect=lambda **_k: list(wins)),
                mock.patch.object(win, "focus_window", return_value=True) as focus_mock,
            ):
                res = actions.open_path({"path": str(folder)})

        start_mock.assert_called_once_with(str(folder.resolve()))
        focus_mock.assert_called_once_with(8200, timeout=0.6)
        self.assertEqual(res["kind"], "folder")
        self.assertEqual(res["hwnd"], 8200)
        self.assertTrue(res["focused"])

    def test_open_url_focuses_desktop_browser_window_after_launch(self) -> None:
        from jarvis_agent import actions, win

        chrome_win = {
            "hwnd": 8301, "pid": 5200, "process_name": "chrome.exe", "app": "chrome",
            "title": "Inbox - Google Chrome", "class_name": "Chrome_WidgetWin_1",
            "minimized": False, "active": False, "state": "normal", "is_fullscreen": False,
            "jarvis": False, "launched_by_jarvis": False, "opened_at": None,
        }
        with (
            mock.patch.object(win, "inspect_windows", return_value=[chrome_win]),
            mock.patch.object(uictl, "find_or_focus_browser_tab", return_value=None),
            mock.patch("os.startfile", create=True) as start_mock,
            mock.patch.object(win, "focus_window", return_value=True) as focus_mock,
        ):
            res = actions.open_url({"url": "https://myaccount.google.com/apppasswords"})

        start_mock.assert_called_once_with("https://myaccount.google.com/apppasswords")
        focus_mock.assert_called_once_with(8301, timeout=0.4)
        self.assertTrue(res["ok"])
        self.assertTrue(res["focused"])
        self.assertEqual(res["hwnd"], 8301)


if __name__ == "__main__":
    unittest.main()
