"""Phase 1 tests: concrete window identity, JARVIS session launch tracking, and safe WM_CLOSE closing."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

from jarvis_agent import actions, uictl, win  # noqa: E402


class WindowTrackerTests(unittest.TestCase):
    def test_records_queries_and_prunes_stale_hwnds(self) -> None:
        live = {101, 202}
        tracker = win.WindowTracker(alive_fn=lambda h: h in live)
        tracker.record(101, pid=4000, app_name="Antigravity", process_name="Antigravity.exe", title="Workspace A", opened_at=10.0)
        tracker.record(202, pid=4001, app_name="Notepad", process_name="notepad.exe", title="Untitled", opened_at=20.0)

        self.assertIsNotNone(tracker.get(101))
        live.remove(101)

        snap = tracker.snapshot()
        self.assertNotIn(101, snap)
        self.assertIn(202, snap)
        self.assertIsNone(tracker.get(101, prune=False))


class _WinEnv:
    """In-memory mock desktop of visible top-level windows."""

    def __init__(self, windows: list[dict], stuck_hwnds: set[int] | None = None) -> None:
        self.windows = windows
        self.stuck = stuck_hwnds or set()
        self.wm_close_calls: list[int] = []

    def inspect_windows(self, include_jarvis: bool = False) -> list[dict]:
        win.TRACKER.prune(alive_fn=lambda h: any(w["hwnd"] == h for w in self.windows))
        snap = win.TRACKER.snapshot(prune=False)
        out = []
        for w in self.windows:
            if not include_jarvis and w.get("jarvis"):
                continue
            meta = snap.get(w["hwnd"])
            out.append({**w, "launched_by_jarvis": bool(meta), "opened_at": meta["opened_at"] if meta else None})
        return out

    def is_alive(self, hwnd: int) -> bool:
        return any(w["hwnd"] == hwnd for w in self.windows)

    def post_close(self, hwnd: int) -> bool:
        self.wm_close_calls.append(hwnd)
        if hwnd not in self.stuck:
            self.windows = [w for w in self.windows if w["hwnd"] != hwnd]
        return True


def _win(hwnd: int, pid: int, process_name: str, title: str, *, active: bool = False, minimized: bool = False) -> dict:
    app = process_name[:-4] if process_name.lower().endswith(".exe") else process_name
    return {
        "hwnd": hwnd,
        "pid": pid,
        "process_name": process_name,
        "app": app,
        "title": title,
        "class_name": "Chrome_WidgetWin_1",
        "minimized": minimized,
        "active": active,
        "jarvis": False,
    }


class SafeWindowOperationsTests(unittest.TestCase):
    def setUp(self) -> None:
        win.TRACKER.clear()

    def tearDown(self) -> None:
        win.TRACKER.clear()

    def test_list_windows_exposes_concrete_identity_and_ownership(self) -> None:
        env = _WinEnv([
            _win(1001, 4100, "Antigravity.exe", "jarvis - Antigravity", active=True),
            _win(2002, 4100, "Antigravity.exe", "scratch - Antigravity"),
        ])
        win.TRACKER.record(2002, pid=4100, app_name="Antigravity", process_name="Antigravity.exe", title="scratch - Antigravity", opened_at=55.5)

        with mock.patch.object(win, "inspect_windows", side_effect=env.inspect_windows):
            res = uictl.list_windows({})

        self.assertEqual(res["count"], 2)
        first, second = res["windows"]
        self.assertEqual(first["hwnd"], 1001)
        self.assertEqual(first["pid"], 4100)
        self.assertEqual(first["process_name"], "Antigravity.exe")
        self.assertFalse(first["launched_by_jarvis"])
        self.assertIsNone(first["opened_at"])
        self.assertEqual(second["hwnd"], 2002)
        self.assertTrue(second["launched_by_jarvis"])
        self.assertEqual(second["opened_at"], 55.5)

    def test_single_matching_window_closes_gracefully_with_wm_close(self) -> None:
        env = _WinEnv([_win(3001, 7700, "notepad.exe", "notes.txt - Notepad")])
        with (
            mock.patch.object(win, "inspect_windows", side_effect=env.inspect_windows),
            mock.patch.object(win, "post_wm_close", side_effect=env.post_close),
            mock.patch.object(win, "is_window_alive", side_effect=env.is_alive),
            mock.patch("psutil.process_iter", side_effect=AssertionError("close_app must never scan/kill processes")),
        ):
            res = actions.close_app({"name": "notepad", "timeout": 0.3})

        self.assertEqual(env.wm_close_calls, [3001])
        self.assertEqual(res["status"], "closed")
        self.assertTrue(res["closed"])
        self.assertEqual(res["hwnd"], 3001)
        self.assertEqual(res["remaining_count"], 0)

    def test_two_instances_of_same_app_return_ambiguous_and_close_neither(self) -> None:
        env = _WinEnv([
            _win(1001, 4100, "Antigravity.exe", "main-repo - Antigravity", active=True),
            _win(2002, 4100, "Antigravity.exe", "notes - Antigravity"),
        ])
        with (
            mock.patch.object(win, "inspect_windows", side_effect=env.inspect_windows),
            mock.patch.object(win, "post_wm_close", side_effect=env.post_close),
            mock.patch.object(win, "is_window_alive", side_effect=env.is_alive),
        ):
            app_res = actions.close_app({"name": "antigravity"})
            wc_res = uictl.window_control({"action": "close", "window": "Antigravity"})

        self.assertEqual(env.wm_close_calls, [])
        self.assertEqual(app_res["status"], "ambiguous")
        self.assertFalse(app_res["closed"])
        self.assertEqual(app_res["match_count"], 2)
        self.assertEqual([c["hwnd"] for c in app_res["candidates"]], [1001, 2002])
        self.assertEqual(wc_res["status"], "ambiguous")
        self.assertFalse(wc_res["closed"])
        self.assertEqual(len(env.windows), 2)

    def test_open_app_tracks_only_newly_opened_window_and_closes_only_it(self) -> None:
        env = _WinEnv([
            _win(1001, 4100, "Antigravity.exe", "user-workspace - Antigravity", active=True),
        ])

        def fake_popen(cmd, **kwargs):
            # Simulate Electron single-instance handoff: same PID opens a second HWND after launch.
            env.windows.append(_win(2002, 4100, "Antigravity.exe", "Welcome - Antigravity", active=True))
            return mock.MagicMock(pid=4999)

        with (
            mock.patch.object(actions, "_match_apps", return_value=[(1.0, {"name": "Antigravity", "id": "Antigravity.App"})]),
            mock.patch("subprocess.Popen", side_effect=fake_popen),
            mock.patch.object(win, "inspect_windows", side_effect=env.inspect_windows),
            mock.patch.object(win, "post_wm_close", side_effect=env.post_close),
            mock.patch.object(win, "is_window_alive", side_effect=env.is_alive),
        ):
            opened = actions.open_app({"name": "antigravity", "wait_seconds": 0.5})
            self.assertTrue(opened["new_window_detected"])
            self.assertFalse(opened["focused_existing"])
            self.assertTrue(opened["launched_by_jarvis"])
            self.assertEqual(opened["hwnd"], 2002)
            # Pre-existing user window must NOT be recorded as launched by JARVIS.
            self.assertIsNone(win.TRACKER.get(1001))
            self.assertIsNotNone(win.TRACKER.get(2002))

            closed = actions.close_app({"name": "antigravity", "only_jarvis_opened": True, "timeout": 0.3})

        self.assertEqual(env.wm_close_calls, [2002])
        self.assertEqual(closed["status"], "closed")
        self.assertTrue(closed["closed"])
        self.assertEqual(closed["hwnd"], 2002)
        self.assertTrue(closed["launched_by_jarvis"])
        self.assertEqual(closed["remaining_count"], 1)
        self.assertEqual(closed["remaining_windows"][0]["hwnd"], 1001)
        self.assertTrue(env.is_alive(1001))
        self.assertIsNone(win.TRACKER.get(2002, prune=False))

    def test_open_app_focus_existing_does_not_claim_preexisting_window(self) -> None:
        env = _WinEnv([
            _win(1001, 4100, "Antigravity.exe", "user-workspace - Antigravity", active=True),
        ])
        with (
            mock.patch.object(actions, "_match_apps", return_value=[(1.0, {"name": "Antigravity", "id": "Antigravity.App"})]),
            mock.patch("subprocess.Popen", return_value=mock.MagicMock(pid=4999)),
            mock.patch.object(win, "inspect_windows", side_effect=env.inspect_windows),
        ):
            opened = actions.open_app({"name": "antigravity", "wait_seconds": 0.05})
            self.assertFalse(opened["new_window_detected"])
            self.assertTrue(opened["focused_existing"])
            self.assertFalse(opened["launched_by_jarvis"])
            self.assertEqual(opened["hwnd"], 1001)
            with self.assertRaises(actions.ActionError):
                actions.close_app({"name": "antigravity", "only_jarvis_opened": True})

    def test_multiple_jarvis_opened_windows_require_latest_or_hwnd(self) -> None:
        env = _WinEnv([
            _win(1001, 4100, "Antigravity.exe", "user - Antigravity"),
            _win(2002, 4100, "Antigravity.exe", "first-jarvis - Antigravity"),
            _win(3003, 4200, "Antigravity.exe", "second-jarvis - Antigravity"),
        ])
        win.TRACKER.record(2002, pid=4100, app_name="Antigravity", process_name="Antigravity.exe", title="first-jarvis - Antigravity", opened_at=100.0)
        win.TRACKER.record(3003, pid=4200, app_name="Antigravity", process_name="Antigravity.exe", title="second-jarvis - Antigravity", opened_at=200.0)

        with (
            mock.patch.object(win, "inspect_windows", side_effect=env.inspect_windows),
            mock.patch.object(win, "post_wm_close", side_effect=env.post_close),
            mock.patch.object(win, "is_window_alive", side_effect=env.is_alive),
        ):
            amb = actions.close_app({"name": "antigravity", "only_jarvis_opened": True})
            self.assertEqual(amb["status"], "ambiguous")
            self.assertEqual([c["hwnd"] for c in amb["candidates"]], [2002, 3003])
            self.assertEqual(env.wm_close_calls, [])

            closed = actions.close_app({"name": "antigravity", "only_jarvis_opened": True, "latest": True, "timeout": 0.3})

        self.assertEqual(env.wm_close_calls, [3003])
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["hwnd"], 3003)
        self.assertEqual([w["hwnd"] for w in closed["remaining_windows"]], [1001, 2002])

    def test_blocked_wm_close_reports_still_open_without_force_kill(self) -> None:
        env = _WinEnv([_win(4001, 8800, "notepad.exe", "*unsaved.txt - Notepad")], stuck_hwnds={4001})
        with (
            mock.patch.object(win, "inspect_windows", side_effect=env.inspect_windows),
            mock.patch.object(win, "post_wm_close", side_effect=env.post_close),
            mock.patch.object(win, "is_window_alive", side_effect=env.is_alive),
        ):
            res = actions.close_app({"name": "notepad", "timeout": 0.2})

        self.assertEqual(env.wm_close_calls, [4001])
        self.assertEqual(res["status"], "still_open")
        self.assertFalse(res["closed"])
        self.assertEqual(res["hwnd"], 4001)
        self.assertTrue(env.is_alive(4001))

    def test_protected_system_processes_remain_blocked(self) -> None:
        for bad in ("explorer", "applicationframehost", "jarvis", "python"):
            with self.assertRaises(actions.ActionError, msg=bad):
                actions.close_app({"name": bad})

    def test_disambiguation_by_hwnd_title_and_multiprocess_siblings(self) -> None:
        env = _WinEnv([
            _win(1001, 4100, "Antigravity.exe", "repo-alpha - Antigravity"),
            _win(2002, 4250, "Antigravity.exe", "repo-beta - Antigravity"),
        ])
        with (
            mock.patch.object(win, "inspect_windows", side_effect=env.inspect_windows),
            mock.patch.object(win, "post_wm_close", side_effect=env.post_close),
            mock.patch.object(win, "is_window_alive", side_effect=env.is_alive),
        ):
            r1 = actions.close_app({"name": "antigravity", "title": "repo-beta", "timeout": 0.2})
            self.assertEqual(env.wm_close_calls, [2002])
            self.assertEqual(r1["status"], "closed")
            self.assertEqual(r1["remaining_windows"][0]["hwnd"], 1001)

            r2 = uictl.window_control({"action": "close", "hwnd": 1001, "timeout": 0.2})
            self.assertEqual(env.wm_close_calls, [2002, 1001])
            self.assertEqual(r2["status"], "closed")
            self.assertEqual(r2["remaining_count"], 0)

    def test_aliases_and_store_frame_fallback_close_only_matching_window(self) -> None:
        env = _WinEnv([
            _win(5001, 1200, "Code.exe", "app.py - Visual Studio Code"),
            _win(5002, 1300, "ApplicationFrameHost.exe", "Calculator"),
            _win(5003, 1300, "ApplicationFrameHost.exe", "Photos"),
        ])
        with (
            mock.patch.object(win, "inspect_windows", side_effect=env.inspect_windows),
            mock.patch.object(win, "post_wm_close", side_effect=env.post_close),
            mock.patch.object(win, "is_window_alive", side_effect=env.is_alive),
        ):
            c_code = actions.close_app({"name": "vs code", "timeout": 0.2})
            c_calc = actions.close_app({"name": "calculator", "timeout": 0.2})

        self.assertEqual(c_code["hwnd"], 5001)
        self.assertTrue(c_code["closed"])
        self.assertEqual(c_calc["hwnd"], 5002)
        self.assertTrue(c_calc["closed"])
        self.assertTrue(env.is_alive(5003))  # Photos Store app left untouched


if __name__ == "__main__":
    unittest.main()
