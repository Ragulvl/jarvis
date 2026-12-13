"""Backend tool schema and permission checks for Phase 1 safe window management."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

from jarvis_backend import permissions  # noqa: E402
from jarvis_backend.api import needs_approval  # noqa: E402
from jarvis_backend.tools import BY_NAME, describe_call  # noqa: E402


class WindowToolSchemasAndPermissionsTests(unittest.TestCase):
    def test_window_tool_schemas_expose_identity_and_safe_close_params(self) -> None:
        open_app = BY_NAME["open_app"]
        self.assertIn("wait_seconds", open_app.parameters["properties"])
        self.assertIn("new_window", open_app.parameters["properties"])

        close_app = BY_NAME["close_app"]
        for prop in ("name", "hwnd", "title", "only_jarvis_opened", "newly_opened", "latest"):
            self.assertIn(prop, close_app.parameters["properties"])
        self.assertEqual(close_app.parameters["required"], [])
        self.assertEqual(close_app.risk, "confirm")

        wc = BY_NAME["window_control"]
        for prop in ("action", "window", "title", "hwnd", "only_jarvis_opened", "newly_opened", "latest"):
            self.assertIn(prop, wc.parameters["properties"])
        self.assertEqual(wc.parameters["required"], ["action"])
        self.assertIn("enter_fullscreen", wc.description)
        self.assertIn("exit_fullscreen", wc.description)

        lw = BY_NAME["list_windows"]
        self.assertIn("hwnd", lw.description)
        self.assertIn("launched_by_jarvis", lw.description)
        self.assertIn("state", lw.description)
        self.assertIn("is_fullscreen", lw.description)

        for url_tool in ("open_url", "web_search", "web_open"):
            props = BY_NAME[url_tool].parameters["properties"]
            self.assertIn("reuse_existing", props, url_tool)
            self.assertIn("new_tab", props, url_tool)

    def test_permissions_preserved_with_new_optional_params(self) -> None:
        close_app = BY_NAME["close_app"]
        self.assertEqual(permissions.capability(close_app, {"hwnd": 2002, "only_jarvis_opened": True}), "end_processes")
        self.assertTrue(needs_approval(close_app, {"name": "antigravity", "only_jarvis_opened": True}, full_control=False))
        self.assertFalse(needs_approval(close_app, {"name": "antigravity", "only_jarvis_opened": True}, full_control=True))
        self.assertEqual(
            permissions.decide(close_app, {"hwnd": 2002}, {"end_processes": "allow"}, autonomy="supervised"),
            ("ask", "end_processes"),
        )

        wc = BY_NAME["window_control"]
        self.assertEqual(permissions.capability(wc, {"action": "close", "hwnd": 2002}), "close_windows")
        self.assertTrue(needs_approval(wc, {"action": "close", "hwnd": 2002}, full_control=False))
        self.assertFalse(needs_approval(wc, {"action": "close", "hwnd": 2002}, full_control=True))
        self.assertIsNone(permissions.capability(wc, {"action": "focus", "hwnd": 2002}))
        self.assertIsNone(permissions.capability(wc, {"action": "exit_fullscreen", "hwnd": 2002}))
        self.assertIsNone(permissions.capability(wc, {"action": "enter_fullscreen", "hwnd": 2002}))
        self.assertEqual(permissions.capability(BY_NAME["open_url"], {"url": "https://github.com", "new_tab": True}), None)
        self.assertIn("open_url", permissions.SENDS_OUT)
        self.assertIn("web_open", permissions.SENDS_OUT)
        self.assertIn("web_search", permissions.SENDS_OUT)

    def test_describe_call_handles_optional_name_and_window(self) -> None:
        self.assertEqual(describe_call(BY_NAME["close_app"], {"name": "antigravity", "only_jarvis_opened": True}), "Close antigravity")
        self.assertEqual(describe_call(BY_NAME["close_app"], {"hwnd": 2002}), "Close")
        self.assertEqual(describe_call(BY_NAME["window_control"], {"action": "close", "hwnd": 2002}), "close")


if __name__ == "__main__":
    unittest.main()
