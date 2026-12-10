"""Phase 3 tests: action pre/post verification, previous foreground capture, and reversible action journal."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

from jarvis_agent import actions, uictl, win  # noqa: E402


def _state(hwnd: int, *, state: str = "normal", fg: bool = True) -> dict:
    return {
        "hwnd": hwnd,
        "alive": True,
        "window_rect": {"left": 50, "top": 50, "right": 1000, "bottom": 800},
        "monitor_rect": {"left": 0, "top": 0, "right": 1920, "bottom": 1080},
        "work_area": {"left": 0, "top": 0, "right": 1920, "bottom": 1032},
        "placement": state if state != "fullscreen" else "normal",
        "is_fullscreen": state == "fullscreen",
        "state": state,
        "is_foreground": fg,
        "has_caption": True,
    }


class VolumeVerificationTests(unittest.TestCase):
    def setUp(self) -> None:
        win.JOURNAL.clear()

    def tearDown(self) -> None:
        win.JOURNAL.clear()

    def test_volume_set_within_quantization_tolerance_verifies_and_journals(self) -> None:
        reads = [(35, False), (40, False)]  # before=35, Windows rounds 41->40 within +-2 tolerance
        with (
            mock.patch.object(win, "get_volume", side_effect=reads),
            mock.patch.object(win, "set_volume") as set_mock,
        ):
            res = actions.volume({"action": "set", "level": 41})

        set_mock.assert_called_once_with(41)
        self.assertTrue(res["verified"])
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["before_volume"], 35)
        self.assertEqual(res["after_volume"], 40)
        self.assertEqual(res["volume_before"], 35)
        self.assertEqual(res["volume_now"], 40)
        self.assertEqual(res["previous_value"], {"level": 35, "muted": False})

        entry = win.JOURNAL.last("volume")
        self.assertIsNotNone(entry)
        assert entry is not None
        self.assertEqual(entry["before"], {"level": 35, "muted": False})
        self.assertEqual(entry["after"], {"level": 40, "muted": False})
        self.assertTrue(entry["verified"])

    def test_volume_and_mute_mismatch_reports_unverified(self) -> None:
        with (
            mock.patch.object(win, "get_volume", side_effect=[(35, False), (35, False)]),
            mock.patch.object(win, "set_volume"),
        ):
            res = actions.volume({"action": "set", "level": 80})
        self.assertFalse(res["verified"])
        self.assertEqual(res["status"], "unchanged")

        with (
            mock.patch.object(win, "get_volume", side_effect=[(35, False), (55, False)]),
            mock.patch.object(win, "set_volume"),
        ):
            res_mis = actions.volume({"action": "set", "level": 80})
        self.assertFalse(res_mis["verified"])
        self.assertEqual(res_mis["status"], "mismatch")

        with (
            mock.patch.object(win, "get_volume", side_effect=[(40, False), (40, False)]),
            mock.patch.object(win, "set_mute") as mute_mock,
        ):
            res_mute = actions.volume({"action": "mute"})
        mute_mock.assert_called_once_with(True)
        self.assertFalse(res_mute["verified"])
        self.assertEqual(res_mute["status"], "unchanged")
        self.assertFalse(res_mute["after_muted"])


class BrightnessVerificationTests(unittest.TestCase):
    def setUp(self) -> None:
        win.JOURNAL.clear()

    def tearDown(self) -> None:
        win.JOURNAL.clear()

    def test_brightness_set_verifies_and_supports_deterministic_revert(self) -> None:
        cur = {"level": 30}

        def fake_set(val: int) -> None:
            cur["level"] = val

        with (
            mock.patch.object(win, "get_brightness", side_effect=lambda: cur["level"]),
            mock.patch.object(win, "set_brightness", side_effect=fake_set),
        ):
            res = actions.brightness({"level": 0})
            self.assertTrue(res["verified"])
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["before_brightness"], 30)
            self.assertEqual(res["after_brightness"], 0)
            self.assertEqual(res["brightness_before"], 30)
            self.assertEqual(res["brightness_now"], 0)
            self.assertEqual(res["previous_value"], 30)

            prior = win.JOURNAL.last("brightness")
            self.assertIsNotNone(prior)
            assert prior is not None
            reverted = actions.brightness({"level": prior["before"]["level"]})

        self.assertTrue(reverted["verified"])
        self.assertEqual(reverted["before_brightness"], 0)
        self.assertEqual(reverted["after_brightness"], 30)

    def test_brightness_wmi_failure_or_mismatch_reports_verified_false(self) -> None:
        with (
            mock.patch.object(win, "get_brightness", return_value=30),
            mock.patch.object(win, "set_brightness"),
        ):
            res_unchanged = actions.brightness({"level": 80})
        self.assertFalse(res_unchanged["verified"])
        self.assertEqual(res_unchanged["status"], "unchanged")
        self.assertEqual(res_unchanged["before_brightness"], 30)
        self.assertEqual(res_unchanged["after_brightness"], 30)

        with mock.patch.object(win, "get_brightness", side_effect=win.WinError("not supported")):
            res_unsup = actions.brightness({"level": 50})
        self.assertFalse(res_unsup["verified"])
        self.assertEqual(res_unsup["status"], "unsupported")

        with (
            mock.patch.object(win, "get_brightness", side_effect=[40, win.WinError("readback failed")]),
            mock.patch.object(win, "set_brightness"),
        ):
            res_unver = actions.brightness({"level": 75})
        self.assertFalse(res_unver["verified"])
        self.assertEqual(res_unver["status"], "unverified")


class FocusAndJournalTests(unittest.TestCase):
    def setUp(self) -> None:
        win.TRACKER.clear()
        win.JOURNAL.clear()

    def tearDown(self) -> None:
        win.TRACKER.clear()
        win.JOURNAL.clear()

    def test_window_focus_and_open_app_capture_previous_foreground(self) -> None:
        wins = [
            {
                "hwnd": 1001, "pid": 4000, "process_name": "WINWORD.EXE", "app": "WINWORD",
                "title": "report.docx - Word", "class_name": "OpusApp",
                "minimized": False, "active": True, "state": "normal", "is_fullscreen": False,
                "jarvis": False, "launched_by_jarvis": False, "opened_at": None,
            },
            {
                "hwnd": 2002, "pid": 4100, "process_name": "brave.exe", "app": "brave",
                "title": "Docs - Brave", "class_name": "Chrome_WidgetWin_1",
                "minimized": False, "active": False, "state": "normal", "is_fullscreen": False,
                "jarvis": False, "launched_by_jarvis": False, "opened_at": None,
            },
        ]

        with (
            mock.patch.object(win, "inspect_windows", return_value=wins),
            mock.patch.object(win, "get_foreground_window_info", return_value={
                "hwnd": 1001, "pid": 4000, "process_name": "WINWORD.EXE", "app": "WINWORD", "title": "report.docx - Word"
            }),
            mock.patch.object(win, "focus_window", return_value=True),
            mock.patch.object(win, "get_window_state", return_value=_state(2002, fg=True)),
        ):
            res = uictl.window_control({"action": "focus", "hwnd": 2002})

        self.assertTrue(res["verified"])
        self.assertEqual(res["previous_hwnd"], 1001)
        self.assertEqual(res["previous_title"], "report.docx - Word")
        self.assertEqual(res["previous_process"], "WINWORD.EXE")

        journal_entry = win.JOURNAL.last("window_control:focus")
        self.assertIsNotNone(journal_entry)
        assert journal_entry is not None
        self.assertEqual(journal_entry["before"]["previous_hwnd"], 1001)

        # open_app unverified launch (no window detected or existing)
        with (
            mock.patch.object(actions, "_match_apps", return_value=[]),
            mock.patch.object(actions.shutil, "which", return_value=r"C:\Windows\System32\notepad.exe"),
            mock.patch.object(actions.subprocess, "Popen", return_value=mock.Mock(pid=9900)),
            mock.patch.object(win, "inspect_windows", return_value=wins),
            mock.patch.object(win, "get_foreground_window_info", return_value={
                "hwnd": 1001, "pid": 4000, "process_name": "WINWORD.EXE", "app": "WINWORD", "title": "report.docx - Word"
            }),
        ):
            opened = actions.open_app({"name": "notepad", "wait_seconds": 0})
        self.assertEqual(opened["previous_hwnd"], 1001)
        self.assertEqual(opened["previous_title"], "report.docx - Word")
        self.assertFalse(opened["verified"])

    def test_action_journal_respects_bounded_capacity(self) -> None:
        j = win.ActionJournal(maxlen=3)
        for i in range(5):
            j.record("brightness", before={"level": i * 10}, after={"level": (i + 1) * 10})
        rec = j.recent(limit=10)
        self.assertEqual(len(rec), 3)
        self.assertEqual([r["before"]["level"] for r in rec], [40, 30, 20])


if __name__ == "__main__":
    unittest.main()
