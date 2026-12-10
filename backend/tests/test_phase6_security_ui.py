"""Phase 6 backend tests: autonomy_level UI/API sync, action_history migration & filters, dynamic developer port, and memory secret filter."""
from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

from jarvis_backend import api as api_mod  # noqa: E402
from jarvis_backend import memory as mem  # noqa: E402
from jarvis_backend import permissions  # noqa: E402
from jarvis_backend.agents import Agents  # noqa: E402
from jarvis_backend.apps import Apps  # noqa: E402
from jarvis_backend.automations import Automations  # noqa: E402
from jarvis_backend.backup import Backup  # noqa: E402
from jarvis_backend.bridge import AgentBridge  # noqa: E402
from jarvis_backend.calendars import Calendar  # noqa: E402
from jarvis_backend.connectors import Connectors  # noqa: E402
from jarvis_backend.db import DB  # noqa: E402
from jarvis_backend.heartbeat import Heartbeat  # noqa: E402
from jarvis_backend.llm import LLM  # noqa: E402
from jarvis_backend.memory import MemoryStore  # noqa: E402
from jarvis_backend.monitor import Monitor  # noqa: E402
from jarvis_backend.plugins import Plugins  # noqa: E402
from jarvis_backend.reminders import Reminders  # noqa: E402
from jarvis_backend.settings import SettingsStore  # noqa: E402
from jarvis_backend.skills import Skills  # noqa: E402
from jarvis_backend.tasks import Tasks  # noqa: E402
from jarvis_backend.tools import BY_NAME  # noqa: E402
from jarvis_backend.workflows import Workflows  # noqa: E402


def _make_app(td: str, db_path: Path | None = None):
    db = DB(db_path or (Path(td) / "jarvis.db"))
    try:
        settings = SettingsStore(Path(td) / "settings.dat")
        llm = LLM(settings)
        bridge = AgentBridge()
        memory = MemoryStore(db, llm)
        rem = Reminders(db, bridge)
        busy = lambda: False  # noqa: E731
        svc = api_mod.Services(
            settings=settings,
            llm=llm,
            db=db,
            memory=memory,
            bridge=bridge,
            reminders=rem,
            monitor=Monitor(bridge, settings),
            tasks=Tasks(db),
            skills=Skills(db),
            connectors=Connectors(settings),
            automations=Automations(db),
            calendar=Calendar(db, settings, bridge),
            heartbeat=Heartbeat(settings, db, away=lambda: False, busy=busy),
        )
        svc.plugins = Plugins(db, svc.skills, settings)
        svc.apps = Apps(settings)
        svc.agents = Agents(db, busy=busy)
        svc.workflows = Workflows(db, llm)
        svc.backup = Backup(
            settings=settings, db=db, memory=svc.memory, skills=svc.skills,
            automations=svc.automations, calendar=svc.calendar, plugins=svc.plugins,
        )
        app = FastAPI()
        app.include_router(api_mod.build_router(svc, lambda: None))
        return app, svc
    except Exception:
        db.close()
        raise


class _FakeEmbedder:
    embed_model = "none"
    can_embed = False

    async def embed(self, texts, task):
        return []

    async def generate_json(self, prompt, schema):
        return {}


class Phase6SecurityAndUiApiTests(unittest.TestCase):
    def test_legacy_action_history_migrates_forward_and_supports_filters(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "legacy.db"
            raw = sqlite3.connect(db_path)
            raw.executescript(
                """
                CREATE TABLE action_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    tool_args TEXT NOT NULL DEFAULT '{}',
                    capability TEXT,
                    risk_tier TEXT,
                    policy TEXT,
                    outcome TEXT NOT NULL,
                    result_ok INTEGER,
                    error_msg TEXT
                );
                INSERT INTO action_history (ts, tool_name, tool_args, capability, risk_tier, policy, outcome, result_ok)
                VALUES ('2026-01-01T00:00:00+00:00', 'read_file', '{"path":"a.txt"}', NULL, NULL, 'allow', 'allowed', 1);
                """
            )
            raw.commit()
            raw.close()

            app, svc = _make_app(td, db_path=db_path)
            try:
                cols = {r["name"] for r in svc.db.all("PRAGMA table_info(action_history)")}
                self.assertIn("conversation_id", cols)
                self.assertIn("task_id", cols)

                api_mod.log_action(
                    svc.db, [], "run_command", {"command": "Remove-Item x"},
                    "erase_data", "ask", "denied", 0, "user declined",
                    conversation_id="conv-1", task_id="task-9",
                )
                api_mod.log_action(
                    svc.db, [], "download_file", {"url": "https://example.com/a"},
                    "downloads", "allow", "allowed", 1, None,
                )

                client = TestClient(app)
                all_rows = client.get("/api/action-history").json()
                self.assertEqual(len(all_rows), 3)
                self.assertEqual(all_rows[0]["tool_name"], "download_file")
                self.assertEqual(all_rows[1]["conversation_id"], "conv-1")
                self.assertEqual(all_rows[1]["task_id"], "task-9")

                denied_rows = client.get("/api/action-history?outcome=denied").json()
                self.assertEqual([r["tool_name"] for r in denied_rows], ["run_command"])

                high_rows = client.get("/api/action-history?risk_tier=HIGH").json()
                self.assertEqual([r["capability"] for r in high_rows], ["erase_data"])
            finally:
                svc.db.close()

    def test_autonomy_level_roundtrip_and_high_risk_never_auto_allows(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app, svc = _make_app(td)
            try:
                client = TestClient(app)
                for level in ("supervised", "standard", "full"):
                    r = client.put("/api/settings", json={"autonomy_level": level, "full_control": level == "full"})
                    self.assertEqual(r.status_code, 200)
                    self.assertEqual(r.json()["autonomy_level"], level)

                    perms = client.get("/api/permissions").json()
                    by_id = {p["id"]: p for p in perms}
                    self.assertIn("risk_tier", by_id["erase_data"])
                    for cap_id, item in by_id.items():
                        if item["locked"] or item["risk_tier"] == "HIGH":
                            self.assertNotEqual(item["policy"], "allow", f"{cap_id} auto-allowed at {level}")

                    if level == "supervised":
                        for cap_id, item in by_id.items():
                            self.assertEqual(item["policy"], "ask", f"{cap_id} did not ask under supervised")

                # Verify runtime permissions.decide matches locked HIGH-risk invariant even under full.
                decision, cap = permissions.decide(
                    BY_NAME["run_command"], {"command": "Remove-Item C:\\x"},
                    saved={"erase_data": "allow"}, full_control=True, autonomy="full",
                )
                self.assertEqual((decision, cap), ("ask", "erase_data"))
            finally:
                svc.db.close()

    def test_developer_endpoint_uses_actual_port(self) -> None:
        async def _check() -> None:
            with tempfile.TemporaryDirectory() as td:
                app, svc = _make_app(td)
                try:
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8769") as client:
                        r = await client.get("/api/developer")
                        self.assertEqual(r.status_code, 200)
                        self.assertEqual(r.json()["a2a_url"], "http://127.0.0.1:8769")

                    app.state.port = 8771
                    with mock.patch.dict(os.environ, {}, clear=False):
                        os.environ.pop("JARVIS_PORT", None)
                        tc = TestClient(app)
                        self.assertEqual(tc.get("/api/developer").json()["a2a_url"], "http://127.0.0.1:8771")
                finally:
                    svc.db.close()

        asyncio.run(_check())


class MemorySecretFilterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(Path(self.tmp.name) / "mem.db")
        self.store = MemoryStore(self.db, _FakeEmbedder())

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_secret_patterns_never_persist_across_apply_manual_import_or_insert(self) -> None:
        secrets = [
            "User Gemini key is AIzaSyD1234567890abcdefghijklmnop",
            "OpenAI key sk-proj-abc1234567890defghijkl",
            "GitHub token ghp_1234567890abcdefghij1234567890",
            "Slack token xoxb-1234567890-abcdefghijk",
            "Header Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9_abcdef",
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA...",
            "Login uses password=supersecret123 for staging",
            "Service config has api_key: secret_value_9988",
        ]
        ops = [
            {"op": "create", "type": "preference", "subject": f"s{i}", "content": text, "importance": 0.6}
            for i, text in enumerate(secrets)
        ]
        # Include benign facts (including prose mentioning the word "password" without a secret assignment).
        ops.append({"op": "create", "type": "preference", "subject": "ui", "content": "Prefers dark mode for coding.", "importance": 0.6})
        ops.append({"op": "create", "type": "behavior", "subject": "security", "content": "Never stores passwords in plain text.", "importance": 0.7})

        res = asyncio.run(self.store.apply_ops(ops, "conv-sec"))
        self.assertEqual(res["skipped"], len(secrets))
        self.assertEqual(res["created"], 2)

        stored = {m["subject"]: m["content"] for m in self.store.list()}
        self.assertEqual(set(stored.keys()), {"ui", "security"})

        valid_id = self.store.list()[0]["id"]
        with self.assertRaises(ValueError):
            self.store.update_manual(valid_id, {"content": "Updated sk-live-secretkey123456"})

        imp = self.store.import_items([
            {"type": "preference", "subject": "tok", "content": "ghp_1234567890abcdefghij1234567890"},
            {"type": "preference", "subject": "tea", "content": "Drinks masala chai at 4pm."},
        ])
        self.assertEqual(imp, {"added": 1, "skipped": 1})

        with self.assertRaises(ValueError):
            self.store._insert("preference", "direct", "AIzaSyD1234567890abcdefghijklmnop", 0.5, "manual", None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
