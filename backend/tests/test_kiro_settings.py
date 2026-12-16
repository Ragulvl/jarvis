"""K2.3 lockdown manager tests + K2.4 endpoint tests."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "common")]

from jarvis_backend.acp import lockdown as lm


class LockdownTests(unittest.TestCase):
    """The lockdown is now an agent profile, NOT a global permissions.yaml."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self._profile = Path(self.d) / "jarvis.json"
        import jarvis_backend.acp.lockdown as lm
        self._lm = lm
        self._patcher = patch.object(lm, "PROFILE_PATH", self._profile)
        self._patcher.start()

    def tearDown(self):
        self._patcher.stop()
        import shutil
        shutil.rmtree(self.d, ignore_errors=True)

    def test_install_writes_agent_profile(self):
        import json
        self._lm.install()
        self.assertTrue(self._profile.exists())
        p = json.loads(self._profile.read_text())
        self.assertEqual(p["name"], "jarvis")
        self.assertEqual(p["tools"], ["@jarvis"])
        self.assertFalse(p["includeMcpJson"])

    def test_install_never_touches_global_permissions(self):
        global_perm = Path.home() / ".kiro" / "settings" / "permissions.yaml"
        before = global_perm.read_bytes() if global_perm.exists() else b""
        self._lm.install()
        after = global_perm.read_bytes() if global_perm.exists() else b""
        self.assertEqual(before, after)

    def test_verify_passes_on_fresh_install(self):
        self._lm.install()
        self.assertTrue(self._lm.verify())

    def test_verify_fails_when_not_installed(self):
        self.assertFalse(self._lm.verify())

    def test_restore_removes_profile(self):
        self._lm.install()
        self._lm.restore()
        self.assertFalse(self._profile.exists())


    def test_set_default_agent_preserves_original_unset(self):
        """If the user had no defaultAgent, restore must leave it unset."""
        import subprocess, shutil
        kiro = shutil.which("kiro-cli") or str(Path.home().parent.parent /
               "AppData/Local/Kiro-Cli/kiro-cli.exe")
        if not Path(kiro).is_file():
            self.skipTest("kiro-cli not installed")
        # Ensure the key is unset first
        subprocess.run([kiro, "settings", "--delete", "chat.defaultAgent"],
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
        from jarvis_backend.acp.lockdown import (
            _read_default_agent, set_default_agent, restore_default_agent)
        self.assertIsNone(_read_default_agent())
        prev = set_default_agent("jarvis")
        self.assertEqual(_read_default_agent(), "jarvis")
        restore_default_agent(prev)
        self.assertIsNone(_read_default_agent(), "unset original must remain unset")

    def test_set_default_agent_preserves_original_value(self):
        """If the user had a custom defaultAgent, restore must put it back."""
        import subprocess, shutil
        kiro = shutil.which("kiro-cli") or str(Path.home().parent.parent /
               "AppData/Local/Kiro-Cli/kiro-cli.exe")
        if not Path(kiro).is_file():
            self.skipTest("kiro-cli not installed")
        subprocess.run([kiro, "settings", "chat.defaultAgent", "my-test-agent"],
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
        from jarvis_backend.acp.lockdown import (
            _read_default_agent, set_default_agent, restore_default_agent)
        try:
            self.assertEqual(_read_default_agent(), "my-test-agent")
            prev = set_default_agent("jarvis")
            self.assertEqual(_read_default_agent(), "jarvis")
            restore_default_agent(prev)
            self.assertEqual(_read_default_agent(), "my-test-agent",
                             "original value must be restored exactly")
        finally:
            subprocess.run([kiro, "settings", "--delete", "chat.defaultAgent"],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
    def test_restore_never_touches_global_permissions(self):
        global_perm = Path.home() / ".kiro" / "settings" / "permissions.yaml"
        before = global_perm.read_bytes() if global_perm.exists() else b""
        self._lm.install()
        self._lm.restore()
        after = global_perm.read_bytes() if global_perm.exists() else b""
        self.assertEqual(before, after)


class KiroEndpointTests(unittest.TestCase):
    """K2.4: /api/kiro/* endpoint shape tests (mocked kiro-cli)."""

    def setUp(self):
        import os, json, tempfile
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from jarvis_backend.api import Services, build_router
        from jarvis_backend.bridge import AgentBridge
        from jarvis_backend.db import DB
        from jarvis_backend.settings import SettingsStore
        from jarvis_backend.memory import MemoryStore
        from jarvis_backend.reminders import Reminders
        from jarvis_backend.monitor import Monitor
        from jarvis_backend.connectors import Connectors
        from jarvis_backend.tasks import Tasks
        from jarvis_backend.skills import Skills
        from jarvis_backend.automations import Automations
        from jarvis_backend.calendars import Calendar
        from jarvis_backend.heartbeat import Heartbeat
        from jarvis_backend.backup import Backup
        from jarvis_backend.plugins import Plugins
        from jarvis_backend.apps import Apps
        from jarvis_backend.agents import Agents
        from jarvis_backend.workflows import Workflows

        self._os = os
        self._prev_data_dir = os.environ.get("JARVIS_DATA_DIR")
        self.d = tempfile.TemporaryDirectory()
        os.environ["JARVIS_DATA_DIR"] = self.d.name
        self.settings = SettingsStore(Path(self.d.name) / "settings.dat")
        self.db = DB(Path(self.d.name) / "j.db")
        bridge = AgentBridge()
        self.svc = Services(
            settings=self.settings, llm=None, db=self.db,
            memory=MemoryStore(self.db, None), bridge=bridge,
            reminders=Reminders(self.db, bridge),
            monitor=Monitor(bridge, self.settings),
            tasks=Tasks(self.db), skills=Skills(self.db),
            connectors=Connectors(self.settings),
            automations=Automations(self.db),
            calendar=Calendar(self.db, self.settings, bridge),
            heartbeat=Heartbeat(self.settings, self.db, away=lambda: False, busy=lambda: False),
        )
        self.svc.plugins = Plugins(self.db, self.svc.skills, self.settings)
        self.svc.apps = Apps(self.settings)
        self.svc.agents = Agents(self.db, busy=lambda: False)
        self.svc.workflows = Workflows(self.db, None)
        self.svc.backup = Backup(settings=self.settings, db=self.db,
            memory=self.svc.memory, skills=self.svc.skills,
            automations=self.svc.automations, calendar=self.svc.calendar,
            plugins=self.svc.plugins)

        app = FastAPI()
        app.include_router(build_router(self.svc, lambda: None))
        self.client = TestClient(app)

    def tearDown(self):
        self.db.close()
        if self._prev_data_dir is None:
            self._os.environ.pop("JARVIS_DATA_DIR", None)
        else:
            self._os.environ["JARVIS_DATA_DIR"] = self._prev_data_dir
        self.d.cleanup()

    def test_kiro_status_shape(self):
        resp = self.client.get("/api/kiro/status")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        for key in ("installed", "logged_in", "account", "lockdown_active", "is_selected"):
            self.assertIn(key, body, f"missing key: {key}")

    def test_kiro_connect_sets_provider(self):
        with patch("jarvis_backend.acp.lockdown.install"):
            resp = self.client.post("/api/kiro/connect")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["ok"])
        self.assertEqual(self.settings.provider, "kiro")

    def test_kiro_disconnect_restores_provider(self):
        self.settings.set_provider("kiro")
        with patch("jarvis_backend.acp.lockdown.restore"):
            resp = self.client.post("/api/kiro/disconnect")
        self.assertEqual(resp.status_code, 200)
        self.assertNotEqual(self.settings.provider, "kiro")


if __name__ == "__main__":
    unittest.main(verbosity=2)
