"""Stage 1 tests for JARVIS v0.2.0: tray & window hibernation preferences persistence and API round-trip."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "common")]

from fastapi.testclient import TestClient  # noqa: E402

from jarvis_backend.main import create_app  # noqa: E402
from jarvis_backend.settings import SettingsStore  # noqa: E402
from jarvis_common import voice_trace  # noqa: E402

TOKEN = "test-v020-tray-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class TrayPrefsPersistenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls._env = mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": cls._tmp.name})
        cls._env.start()
        os.environ.pop("JARVIS_PARENT_PID", None)
        cls.app = create_app(port=0, token=TOKEN)
        cls.client = TestClient(cls.app).__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.client.__exit__(None, None, None)
        finally:
            voice_trace.close_trace_handlers()
            cls._env.stop()
            cls._tmp.cleanup()

    def test_tray_prefs_default_false_roundtrip_and_reload(self) -> None:
        r0 = self.client.get("/api/settings", headers=AUTH)
        self.assertEqual(r0.status_code, 200, r0.text)
        init = r0.json()
        self.assertFalse(init["close_to_tray"])
        self.assertFalse(init["minimize_to_tray"])
        self.assertFalse(init["start_minimized"])

        r_patch = self.client.patch(
            "/api/settings",
            headers=AUTH,
            json={"close_to_tray": True, "minimize_to_tray": True},
        )
        self.assertEqual(r_patch.status_code, 200, r_patch.text)
        patched = r_patch.json()
        self.assertTrue(patched["close_to_tray"])
        self.assertTrue(patched["minimize_to_tray"])
        self.assertFalse(patched["start_minimized"])

        r_put = self.client.put(
            "/api/settings",
            headers=AUTH,
            json={"start_minimized": True},
        )
        self.assertEqual(r_put.status_code, 200, r_put.text)
        put_data = r_put.json()
        self.assertTrue(put_data["close_to_tray"])
        self.assertTrue(put_data["minimize_to_tray"])
        self.assertTrue(put_data["start_minimized"])

        # Re-open encrypted settings.dat from disk and confirm persistence.
        reloaded = SettingsStore(Path(self._tmp.name) / "settings.dat")
        self.assertTrue(reloaded.get("close_to_tray"))
        self.assertTrue(reloaded.get("minimize_to_tray"))
        self.assertTrue(reloaded.get("start_minimized"))
        pub = reloaded.public()
        self.assertTrue(pub["close_to_tray"])
        self.assertTrue(pub["minimize_to_tray"])
        self.assertTrue(pub["start_minimized"])

        # Toggle individual flag back off cleanly via PATCH.
        r_off = self.client.patch(
            "/api/settings",
            headers=AUTH,
            json={"close_to_tray": False, "minimize_to_tray": False, "start_minimized": False},
        )
        self.assertEqual(r_off.status_code, 200, r_off.text)
        self.assertFalse(r_off.json()["close_to_tray"])
        self.assertFalse(r_off.json()["minimize_to_tray"])
        self.assertFalse(r_off.json()["start_minimized"])


if __name__ == "__main__":
    unittest.main()
