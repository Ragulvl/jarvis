"""Agent verification tests for empty_recycle_bin, close_app verification, and webdrive about:blank reload guard."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

from jarvis_agent import actions, webdrive, win  # noqa: E402


class RecycleBinAndCloseVerifyTests(unittest.TestCase):
    def test_empty_recycle_bin_handles_already_empty_hresult_with_zero_items(self) -> None:
        queries = [
            (0, 1, 2048),  # before: 1 item
            (0, 0, 0),     # after: 0 items
        ]

        def fake_query(_root, info_ptr):
            hr, items, size = queries.pop(0)
            info = info_ptr._obj
            info.i64NumItems = items
            info.i64Size = size
            return hr

        with mock.patch.object(win.shell32, "SHQueryRecycleBinW", side_effect=fake_query), \
             mock.patch.object(win.shell32, "SHEmptyRecycleBinW", return_value=-2147418113):  # E_UNEXPECTED
            res = actions.empty_recycle_bin({})
        self.assertTrue(res["ok"])
        self.assertTrue(res["verified"])
        self.assertEqual(res["remaining_items"], 0)
        self.assertEqual(res["status"], "emptied")

    def test_empty_recycle_bin_fails_when_items_remain(self) -> None:
        queries = [
            (0, 2, 4096),
            (0, 2, 4096),
        ]

        def fake_query(_root, info_ptr):
            hr, items, size = queries.pop(0)
            info = info_ptr._obj
            info.i64NumItems = items
            info.i64Size = size
            return hr

        with mock.patch.object(win.shell32, "SHQueryRecycleBinW", side_effect=fake_query), \
             mock.patch.object(win.shell32, "SHEmptyRecycleBinW", return_value=-2147467259):
            res = actions.empty_recycle_bin({})
        self.assertFalse(res["ok"])
        self.assertFalse(res["verified"])
        self.assertEqual(res["remaining_items"], 2)

    def test_close_app_reports_honest_ok_and_still_open(self) -> None:
        wins = [{"hwnd": 101, "pid": 400, "process_name": "chrome.exe", "app": "chrome", "title": "Google Chrome", "launched_by_jarvis": False}]
        with mock.patch.object(win, "inspect_windows", return_value=wins), \
             mock.patch.object(win, "post_wm_close", return_value=True), \
             mock.patch.object(win, "is_window_alive", return_value=True):
            still = actions.close_app({"name": "chrome", "timeout": 0.1})
        self.assertFalse(still["ok"])
        self.assertFalse(still["verified"])
        self.assertFalse(still["closed"])
        self.assertTrue(still["still_open"])
        self.assertEqual(still["status"], "still_open")

        with mock.patch.object(win, "inspect_windows", return_value=wins), \
             mock.patch.object(win, "post_wm_close", return_value=True), \
             mock.patch.object(win, "is_window_alive", side_effect=[True, False, False]):
            closed = actions.close_app({"name": "chrome", "timeout": 0.5})
        self.assertTrue(closed["ok"])
        self.assertTrue(closed["verified"])
        self.assertTrue(closed["closed"])
        self.assertFalse(closed["still_open"])
        self.assertEqual(closed["status"], "closed")

    def test_webdrive_reload_guards_about_blank_and_navigates_when_target_known(self) -> None:
        calls: list[tuple[str, dict | None]] = []

        class _BlankTab:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return None

            def eval(self, js: str):
                if "location.href" in js:
                    return "about:blank"
                return "complete"

            def send(self, method: str, params=None):
                calls.append((method, params))
                return {}

        webdrive._LAST_URLS.clear()
        with mock.patch.object(webdrive, "ensure_browser"), mock.patch.object(webdrive, "_Tab", return_value=_BlankTab()):
            res_blank = webdrive.reload_page()
        self.assertFalse(res_blank["ok"])
        self.assertEqual(res_blank["status"], "blank_page")
        self.assertFalse(any(m == "Page.reload" for m, _ in calls))

        # When a remembered URL or explicit URL exists, navigates instead of reloading about:blank
        webdrive._LAST_URLS["shop"] = "https://mail.google.com/mail/u/0/#sent"
        with mock.patch.object(webdrive, "ensure_browser"), \
             mock.patch.object(webdrive, "_Tab", return_value=_BlankTab()), \
             mock.patch.object(webdrive, "open_page", return_value={"url": "https://mail.google.com/mail/u/0/#sent", "title": "Sent"}) as m_open:
            res_nav = webdrive.reload_page()
        m_open.assert_called_once()
        self.assertTrue(res_nav.get("navigated_from_blank"))
        self.assertFalse(any(m == "Page.reload" for m, _ in calls))


if __name__ == "__main__":
    unittest.main(verbosity=2)
