"""Targeted regression tests for startup latency decoupling, direct Live connect, and reduced_effects."""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "common")]

from fastapi.testclient import TestClient  # noqa: E402
from google.genai import types  # noqa: E402

from jarvis_backend import live  # noqa: E402
from jarvis_backend.main import create_app  # noqa: E402
from jarvis_common import voice_trace  # noqa: E402

TOKEN = "test-startup-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class StartupAndUiPerfTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls._env = mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": cls._tmp.name})
        cls._env.start()
        os.environ.pop("JARVIS_PARENT_PID", None)
        cls.app = create_app(port=0, token=TOKEN)
        cls.client = TestClient(cls.app).__enter__()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.client.__exit__(None, None, None)
        finally:
            voice_trace.close_trace_handlers()
            cls._env.stop()
            cls._tmp.cleanup()

    def test_reduced_effects_settings_roundtrip(self):
        r0 = self.client.get("/api/settings", headers=AUTH)
        self.assertEqual(r0.status_code, 200, r0.text)
        self.assertFalse(r0.json()["reduced_effects"])

        r1 = self.client.put("/api/settings", headers=AUTH, json={"reduced_effects": True})
        self.assertEqual(r1.status_code, 200, r1.text)
        self.assertTrue(r1.json()["reduced_effects"])
        self.assertTrue(self.client.get("/api/settings", headers=AUTH).json()["reduced_effects"])

        r2 = self.client.put("/api/settings", headers=AUTH, json={"reduced_effects": False})
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertFalse(r2.json()["reduced_effects"])

    def test_briefing_uses_cached_heartbeat_and_skips_voice_status_in_live_mode(self):
        svc = self.app.state.services
        svc.briefing_delivered = False
        svc.bridge.ws = object()
        svc.bridge.last_heartbeat = time.monotonic()
        svc.bridge.stats = {
            "cpu_percent": 18,
            "ram_percent": 54,
            "ram_used_gb": 8.6,
            "ram_total_gb": 16.0,
            "disk_percent": 62,
            "disk_free_gb": 140,
            "battery_percent": 82,
            "battery_plugged": True,
            "net_down_kbps": 15.0,
            "net_up_kbps": 4.0,
            "front_app": "Code",
        }
        called_actions: list[str] = []
        started_calls: list[dict] = []

        async def spy_call(action: str, *_a, **_kw):
            called_actions.append(action)
            return {}

        async def fake_live_start(trigger: str, **kwargs):
            started_calls.append({"trigger": trigger, **kwargs})
            return {"live": True}

        r_set = self.client.put("/api/settings", headers=AUTH, json={"startup_briefing": True, "voice_mode": "live"})
        self.assertEqual(r_set.status_code, 200, r_set.text)

        try:
            with (
                mock.patch.object(svc.bridge, "call", side_effect=spy_call),
                mock.patch.object(svc.settings, "api_key", return_value="AIzaTestKey"),
                mock.patch.object(svc.live, "start", side_effect=fake_live_start),
            ):
                r = self.client.post("/api/briefing?force=1", headers=AUTH)
        finally:
            svc.bridge.ws = None
            svc.bridge.stats = {}

        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"started": True, "mode": "live"})
        self.assertNotIn("system_status", called_actions)
        self.assertNotIn("voice_status", called_actions)
        self.assertEqual(len(started_calls), 1)
        self.assertEqual(started_calls[0]["trigger"], "briefing")
        self.assertTrue(started_calls[0]["wait"])
        self.assertIn("54%", started_calls[0]["opening"])


class LiveDirectConnectTests(unittest.IsolatedAsyncioTestCase):
    async def test_connect_tries_direct_models_before_list_discovery(self):
        listed = 0
        attempted_models: list[str] = []

        class _FakeSession:
            pass

        class _FakeCM:
            def __init__(self, session):
                self._session = session

            async def __aenter__(self):
                return self._session

            async def __aexit__(self, *_a):
                return None

        class _FakeLive:
            def connect(self, *, model, config):
                attempted_models.append(model)
                return _FakeCM(_FakeSession())

        class _FakeAio:
            def __init__(self):
                self.live = _FakeLive()

        class _FakeModels:
            def list(self):
                nonlocal listed
                listed += 1
                raise AssertionError("models.list() should not run when direct MODELS connect succeeds")

        class _FakeClient:
            def __init__(self):
                self.aio = _FakeAio()
                self.models = _FakeModels()

        async def noop(*_a, **_k):
            return {}

        v = live.LiveVoice(
            api_key=lambda: "AIzaDummyKey",
            push_agent=noop,
            call_agent=noop,
            emit=lambda _e: None,
            system_prompt=lambda: "",
            tools=[],
            run_tool=None,
            save_turn=lambda *_a: "conv",
        )
        ctx, session, used_model = await v._connect(
            _FakeClient(),
            types,
            None,
        )
        try:
            self.assertIsNotNone(session)
            self.assertEqual(used_model, live.MODELS[0])
            self.assertEqual(attempted_models, [live.MODELS[0]])
            self.assertEqual(listed, 0)
        finally:
            await ctx.__aexit__(None, None, None)


if __name__ == "__main__":
    unittest.main()
