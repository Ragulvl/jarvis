"""Phase 2 tests: state-aware fullscreen/window control and browser tab reuse."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

from jarvis_agent import actions, uictl, webdrive, win  # noqa: E402


def _rect(left: int, top: int, right: int, bottom: int) -> dict[str, int]:
    return {"left": left, "top": top, "right": right, "bottom": bottom}


def _mk_win(
    hwnd: int,
    pid: int,
    process_name: str,
    title: str,
    *,
    state: str = "normal",
    is_fullscreen: bool = False,
    minimized: bool = False,
    active: bool = False,
) -> dict:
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
        "state": state,
        "is_fullscreen": is_fullscreen,
        "jarvis": False,
        "launched_by_jarvis": False,
        "opened_at": None,
    }


def _mk_state(
    hwnd: int,
    *,
    state: str = "normal",
    is_foreground: bool = True,
) -> dict:
    mon = _rect(0, 0, 1920, 1080)
    work = _rect(0, 0, 1920, 1032)
    if state == "fullscreen":
        return {
            "hwnd": hwnd,
            "alive": True,
            "window_rect": mon,
            "monitor_rect": mon,
            "work_area": work,
            "placement": "normal",
            "is_fullscreen": True,
            "state": "fullscreen",
            "is_foreground": is_foreground,
            "has_caption": False,
        }
    if state == "maximized":
        return {
            "hwnd": hwnd,
            "alive": True,
            "window_rect": _rect(-8, -8, 1928, 1040),
            "monitor_rect": mon,
            "work_area": work,
            "placement": "maximized",
            "is_fullscreen": False,
            "state": "maximized",
            "is_foreground": is_foreground,
            "has_caption": True,
        }
    if state == "minimized":
        return {
            "hwnd": hwnd,
            "alive": True,
            "window_rect": _rect(-32000, -32000, -31840, -31972),
            "monitor_rect": mon,
            "work_area": work,
            "placement": "minimized",
            "is_fullscreen": False,
            "state": "minimized",
            "is_foreground": False,
            "has_caption": True,
        }
    return {
        "hwnd": hwnd,
        "alive": True,
        "window_rect": _rect(120, 80, 1400, 920),
        "monitor_rect": mon,
        "work_area": work,
        "placement": "normal",
        "is_fullscreen": False,
        "state": "normal",
        "is_foreground": is_foreground,
        "has_caption": True,
    }


class FullscreenClassificationTests(unittest.TestCase):
    def test_distinguishes_fullscreen_maximized_normal_and_minimized(self) -> None:
        mon = _rect(0, 0, 1920, 1080)
        work = _rect(0, 0, 1920, 1032)

        # True borderless/F11 fullscreen covering full rcMonitor
        state, is_fs, place = win.classify_window_state(mon, mon, work, minimized=False, zoomed=False, has_caption=False)
        self.assertTrue(is_fs)
        self.assertEqual(state, "fullscreen")
        self.assertEqual(place, "normal")

        # Fullscreen within +-3px DPI rounding tolerance
        state, is_fs, _ = win.classify_window_state(
            _rect(2, 1, 1918, 1079), mon, work, minimized=False, zoomed=False, has_caption=False
        )
        self.assertTrue(is_fs)
        self.assertEqual(state, "fullscreen")

        # Standard Windows 11 maximized window (8px offscreen DWM frame, leaves taskbar visible)
        state, is_fs, place = win.classify_window_state(
            _rect(-8, -8, 1928, 1040), mon, work, minimized=False, zoomed=True, has_caption=True
        )
        self.assertFalse(is_fs)
        self.assertEqual(state, "maximized")
        self.assertEqual(place, "maximized")

        # Maximized when taskbar is auto-hidden (work_area == monitor_rect) still has WS_CAPTION + IsZoomed
        state, is_fs, _ = win.classify_window_state(
            _rect(-8, -8, 1928, 1088), mon, mon, minimized=False, zoomed=True, has_caption=True
        )
        self.assertFalse(is_fs)
        self.assertEqual(state, "maximized")

        # Normal windowed
        state, is_fs, place = win.classify_window_state(
            _rect(100, 100, 1300, 900), mon, work, minimized=False, zoomed=False, has_caption=True
        )
        self.assertFalse(is_fs)
        self.assertEqual(state, "normal")
        self.assertEqual(place, "normal")

        # Minimized
        state, is_fs, place = win.classify_window_state(
            _rect(-32000, -32000, -31840, -31972), mon, work, minimized=True, zoomed=False, has_caption=True
        )
        self.assertFalse(is_fs)
        self.assertEqual(state, "minimized")
        self.assertEqual(place, "minimized")


class StateAwareWindowControlTests(unittest.TestCase):
    def setUp(self) -> None:
        win.TRACKER.clear()

    def tearDown(self) -> None:
        win.TRACKER.clear()

    def test_exit_fullscreen_when_not_fullscreen_sends_zero_keys(self) -> None:
        hwnd = 7101
        wins = [_mk_win(hwnd, 4100, "brave.exe", "Docs - Brave", state="maximized", active=True)]
        sent: list[tuple[str, ...]] = []

        with (
            mock.patch.object(win, "inspect_windows", return_value=wins),
            mock.patch.object(win, "get_window_state", return_value=_mk_state(hwnd, state="maximized")),
            mock.patch.object(win, "press", side_effect=lambda *k: sent.append(k)),
        ):
            res = uictl.window_control({"action": "exit_fullscreen", "window": "brave"})

        self.assertEqual(sent, [])
        self.assertEqual(res["status"], "already_not_fullscreen")
        self.assertTrue(res["verified"])
        self.assertFalse(res["is_fullscreen"])
        self.assertEqual(res["keys_sent"], [])

    def test_enter_fullscreen_when_already_fullscreen_sends_zero_keys(self) -> None:
        hwnd = 7102
        wins = [_mk_win(hwnd, 4100, "brave.exe", "Video - Brave", state="fullscreen", is_fullscreen=True)]
        sent: list[tuple[str, ...]] = []

        with (
            mock.patch.object(win, "inspect_windows", return_value=wins),
            mock.patch.object(win, "get_window_state", return_value=_mk_state(hwnd, state="fullscreen")),
            mock.patch.object(win, "press", side_effect=lambda *k: sent.append(k)),
        ):
            res = uictl.window_control({"action": "enter_fullscreen", "hwnd": hwnd})

        self.assertEqual(sent, [])
        self.assertEqual(res["status"], "already_fullscreen")
        self.assertTrue(res["verified"])
        self.assertTrue(res["is_fullscreen"])

    def test_dom_fullscreen_fallback_f11_then_escape_verifies_exit(self) -> None:
        hwnd = 7103
        wins = [_mk_win(hwnd, 4100, "brave.exe", "YouTube - Brave", state="fullscreen", is_fullscreen=True)]
        cur = {"state": "fullscreen"}
        sent: list[tuple[str, ...]] = []

        def fake_press(*keys: str) -> None:
            sent.append(keys)
            # Simulate HTML5 DOM fullscreen: F11 leaves fullscreen=True, Escape exits fullscreen
            if keys == ("esc",):
                cur["state"] = "maximized"

        with (
            mock.patch.object(win, "inspect_windows", return_value=wins),
            mock.patch.object(win, "focus_window", return_value=True),
            mock.patch.object(win, "get_window_state", side_effect=lambda h: _mk_state(h, state=cur["state"])),
            mock.patch.object(win, "press", side_effect=fake_press),
        ):
            res = uictl.window_control({"action": "exit_fullscreen", "hwnd": hwnd, "timeout": 0.15})

        self.assertEqual(sent, [("f11",), ("esc",)])
        self.assertEqual(res["status"], "exited_fullscreen")
        self.assertTrue(res["verified"])
        self.assertEqual(res["keys_sent"], ["f11", "esc"])
        self.assertEqual(res["before_state"]["state"], "fullscreen")
        self.assertEqual(res["after_state"]["state"], "maximized")

    def test_failed_fullscreen_exit_reports_unchanged_not_verified(self) -> None:
        hwnd = 7104
        wins = [_mk_win(hwnd, 4100, "brave.exe", "Stuck - Brave", state="fullscreen", is_fullscreen=True)]
        sent: list[tuple[str, ...]] = []

        with (
            mock.patch.object(win, "inspect_windows", return_value=wins),
            mock.patch.object(win, "focus_window", return_value=True),
            mock.patch.object(win, "get_window_state", side_effect=lambda h: _mk_state(h, state="fullscreen")),
            mock.patch.object(win, "press", side_effect=lambda *k: sent.append(k)),
        ):
            res = uictl.window_control({"action": "exit_fullscreen", "hwnd": hwnd, "timeout": 0.12})

        self.assertEqual(sent, [("f11",), ("esc",)])
        self.assertEqual(res["status"], "unchanged")
        self.assertFalse(res["verified"])
        self.assertFalse(res["done"])
        self.assertTrue(res["is_fullscreen"])

    def test_focus_guard_failure_sends_zero_keys(self) -> None:
        hwnd = 7105
        wins = [_mk_win(hwnd, 4100, "brave.exe", "Background - Brave", state="fullscreen", is_fullscreen=True)]
        sent: list[tuple[str, ...]] = []

        with (
            mock.patch.object(win, "inspect_windows", return_value=wins),
            mock.patch.object(win, "focus_window", return_value=False),
            mock.patch.object(win, "get_window_state", side_effect=lambda h: _mk_state(h, state="fullscreen", is_foreground=False)),
            mock.patch.object(win, "press", side_effect=lambda *k: sent.append(k)),
        ):
            res = uictl.window_control({"action": "exit_fullscreen", "hwnd": hwnd})

        self.assertEqual(sent, [])
        self.assertEqual(res["status"], "focus_failed")
        self.assertFalse(res["verified"])
        self.assertFalse(res["done"])

    def test_ambiguous_window_control_refuses_without_acting(self) -> None:
        wins = [
            _mk_win(7110, 4100, "brave.exe", "Profile 1 - Brave", state="fullscreen", is_fullscreen=True),
            _mk_win(7111, 4100, "brave.exe", "Profile 2 - Brave", state="normal"),
        ]
        sent: list[tuple[str, ...]] = []
        with (
            mock.patch.object(win, "inspect_windows", return_value=wins),
            mock.patch.object(win, "press", side_effect=lambda *k: sent.append(k)),
            mock.patch.object(uictl.user32, "ShowWindow") as show_mock,
        ):
            res = uictl.window_control({"action": "exit_fullscreen", "window": "brave"})

        self.assertEqual(res["status"], "ambiguous")
        self.assertFalse(res["done"])
        self.assertEqual(res["match_count"], 2)
        self.assertEqual([c["hwnd"] for c in res["candidates"]], [7110, 7111])
        self.assertEqual(sent, [])
        show_mock.assert_not_called()

    def test_minimize_maximize_restore_verify_postcondition_and_report_failures(self) -> None:
        hwnd = 7120
        wins = [_mk_win(hwnd, 5100, "notepad.exe", "Notes - Notepad")]
        cur = {"state": "normal"}

        def fake_show(target_hwnd: int, cmd: int) -> int:
            if target_hwnd == hwnd and cmd == 6:
                cur["state"] = "minimized"
            elif target_hwnd == hwnd and cmd == 3:
                cur["state"] = "maximized"
            elif target_hwnd == hwnd and cmd == 9:
                cur["state"] = "normal"
            return 1

        with (
            mock.patch.object(win, "inspect_windows", return_value=wins),
            mock.patch.object(win, "focus_window", return_value=True),
            mock.patch.object(win, "get_window_state", side_effect=lambda h: _mk_state(h, state=cur["state"])),
            mock.patch.object(uictl.user32, "ShowWindow", side_effect=fake_show) as show_mock,
        ):
            r_min = uictl.window_control({"action": "minimize", "hwnd": hwnd, "timeout": 0.12})
            self.assertEqual(r_min["status"], "minimized")
            self.assertTrue(r_min["verified"])

            # Redundant minimize skips ShowWindow
            calls_before = show_mock.call_count
            r_min_again = uictl.window_control({"action": "minimize", "hwnd": hwnd})
            self.assertEqual(r_min_again["status"], "already_minimized")
            self.assertTrue(r_min_again["verified"])
            self.assertEqual(show_mock.call_count, calls_before)

            r_max = uictl.window_control({"action": "maximize", "hwnd": hwnd, "timeout": 0.12})
            self.assertEqual(r_max["status"], "maximized")
            self.assertTrue(r_max["verified"])

            r_rest = uictl.window_control({"action": "restore", "hwnd": hwnd, "timeout": 0.12})
            self.assertEqual(r_rest["status"], "restored")
            self.assertTrue(r_rest["verified"])

        # Honest failure when window refuses to minimize
        with (
            mock.patch.object(win, "inspect_windows", return_value=wins),
            mock.patch.object(win, "get_window_state", return_value=_mk_state(hwnd, state="normal")),
            mock.patch.object(uictl.user32, "ShowWindow", return_value=1),
        ):
            r_fail = uictl.window_control({"action": "minimize", "hwnd": hwnd, "timeout": 0.1})
            self.assertEqual(r_fail["status"], "unchanged")
            self.assertFalse(r_fail["verified"])
            self.assertFalse(r_fail["done"])


class CdpTabReuseTests(unittest.TestCase):
    def setUp(self) -> None:
        webdrive._TARGETS.clear()

    def tearDown(self) -> None:
        webdrive._TARGETS.clear()

    def test_cdp_reuses_matching_tab_and_respects_new_tab(self) -> None:
        pages = [
            {
                "id": "tab-gh",
                "type": "page",
                "url": "https://www.github.com/openai/whisper?utm_source=test#readme",
                "title": "openai/whisper",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/page/tab-gh",
            },
            {
                "id": "tab-yt",
                "type": "page",
                "url": "https://www.youtube.com/watch?v=111",
                "title": "Video 111",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/page/tab-yt",
            },
        ]
        sent_cmds: list[tuple[str, dict | None]] = []
        created_tabs: list[str] = []

        class FakeTab:
            def __init__(self, job: str = "shop") -> None:
                self.job = job

            def __enter__(self):
                return self

            def __exit__(self, *exc) -> None:
                return None

            def send(self, method: str, params: dict | None = None) -> dict:
                sent_cmds.append((method, params))
                return {}

        def fake_get(path: str, method: str = "GET"):
            if path == "/json/list":
                return pages
            if path.startswith("/json/activate/"):
                return {}
            if path == "/json/new?about:blank" and method == "PUT":
                new_tab = {
                    "id": f"tab-new-{len(created_tabs) + 1}",
                    "type": "page",
                    "url": "about:blank",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/page/new",
                }
                created_tabs.append(new_tab["id"])
                pages.append(new_tab)
                return new_tab
            return {}

        with (
            mock.patch.object(webdrive, "ensure_browser"),
            mock.patch.object(webdrive, "_get", side_effect=fake_get),
            mock.patch.object(webdrive, "_Tab", FakeTab),
            mock.patch.object(webdrive, "_settled", return_value={"title": "openai/whisper", "url": "https://github.com/openai/whisper"}),
        ):
            reused = webdrive.open_page("https://github.com/openai/whisper/")
            self.assertTrue(reused["reused_existing_tab"])
            self.assertEqual(reused["tab_id"], "tab-gh")
            self.assertEqual(webdrive._TARGETS["shop"], "tab-gh")
            self.assertEqual(sent_cmds, [("Page.bringToFront", None)])
            self.assertEqual(created_tabs, [])

            # Different video on same domain must NOT reuse v=111
            sent_cmds.clear()
            diff_video = webdrive.open_page("https://www.youtube.com/watch?v=222")
            self.assertFalse(diff_video["reused_existing_tab"])
            self.assertIn(("Page.navigate", {"url": "https://www.youtube.com/watch?v=222"}), sent_cmds)

            # Explicit new_tab=True forces creating a fresh tab even when tab-gh matches
            sent_cmds.clear()
            forced_new = webdrive.open_page("https://github.com/openai/whisper", new_tab=True)
            self.assertFalse(forced_new["reused_existing_tab"])
            self.assertEqual(len(created_tabs), 1)
            self.assertIn(("Page.navigate", {"url": "https://github.com/openai/whisper"}), sent_cmds)


class DesktopBrowserTabReuseTests(unittest.TestCase):
    def test_open_url_focuses_matching_desktop_tab_and_selects_inactive_tab(self) -> None:
        brave_win = _mk_win(8101, 6200, "brave.exe", "Welcome - Brave")
        uia_info = {
            8101: {
                "hwnd": 8101,
                "active_url": "https://example.com/other",
                "tabs": [
                    {"name": "Example Domain", "selected": True},
                    {"name": "GitHub - openai/whisper: Speech Recognition", "selected": False},
                ],
            }
        }
        with (
            mock.patch.object(win, "inspect_windows", return_value=[brave_win]),
            mock.patch.object(uictl, "_inspect_desktop_browser_tabs", return_value=uia_info),
            mock.patch.object(uictl, "_select_desktop_browser_tab", return_value=True) as select_mock,
            mock.patch.object(win, "focus_window", return_value=True) as focus_mock,
            mock.patch.object(os, "startfile", create=True) as startfile_mock,
            mock.patch.object(actions.subprocess, "Popen") as popen_mock,
        ):
            res = actions.open_url({"url": "https://github.com/openai/whisper"})

        self.assertTrue(res["reused_existing_tab"])
        self.assertEqual(res["hwnd"], 8101)
        self.assertEqual(res["matched_by"], "uia_tab")
        select_mock.assert_called_once_with(8101, "GitHub - openai/whisper: Speech Recognition", timeout=2.0)
        focus_mock.assert_called_once_with(8101, timeout=0.6)
        startfile_mock.assert_not_called()
        popen_mock.assert_not_called()

    def test_open_url_does_not_conflate_different_videos_and_degrades_cleanly_on_uia_error(self) -> None:
        brave_win = _mk_win(8102, 6200, "brave.exe", "Lo-fi Beats - YouTube - Brave")
        uia_info = {
            8102: {
                "hwnd": 8102,
                "active_url": "https://www.youtube.com/watch?v=OLD_ID",
                "tabs": [{"name": "Lo-fi Beats - YouTube", "selected": True}],
            }
        }
        with (
            mock.patch.object(win, "inspect_windows", return_value=[brave_win]),
            mock.patch.object(uictl, "_inspect_desktop_browser_tabs", return_value=uia_info),
            mock.patch.object(os, "startfile", create=True) as startfile_mock,
        ):
            res = actions.open_url({"url": "https://www.youtube.com/watch?v=NEW_ID"})

        self.assertFalse(res["reused_existing_tab"])
        startfile_mock.assert_called_once_with("https://www.youtube.com/watch?v=NEW_ID")

        # When UIA throws/times out, open_url still succeeds cleanly without crashing
        with (
            mock.patch.object(win, "inspect_windows", return_value=[_mk_win(8103, 6200, "brave.exe", "Docs - Brave")]),
            mock.patch.object(uictl, "_ps", side_effect=actions.ActionError("timeout")),
            mock.patch.object(os, "startfile", create=True) as startfile_mock2,
        ):
            res2 = actions.open_url({"url": "https://python.org/downloads/"})

        self.assertFalse(res2["reused_existing_tab"])
        startfile_mock2.assert_called_once_with("https://python.org/downloads/")

    def test_open_url_new_tab_bypasses_reuse(self) -> None:
        brave_win = _mk_win(8104, 6200, "brave.exe", "GitHub - Brave")
        with (
            mock.patch.object(win, "inspect_windows", return_value=[brave_win]),
            mock.patch.object(uictl, "find_or_focus_browser_tab") as finder_mock,
            mock.patch.object(os, "startfile", create=True) as startfile_mock,
        ):
            res = actions.open_url({"url": "https://github.com", "new_tab": True})

        self.assertFalse(res["reused_existing_tab"])
        self.assertTrue(res["new_tab"])
        finder_mock.assert_not_called()
        startfile_mock.assert_called_once_with("https://github.com")


if __name__ == "__main__":
    unittest.main()
