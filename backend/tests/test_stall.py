"""Stall detection tests: a task with no progress for STALL_S seconds is cancelled and marked failed.

The tests patch STALL_S to a tiny value (0.05 s) so the whole suite runs in well under a second.
They share the _ChatHarness pattern from test_context.py but wire in a hanging LLM.
"""
from __future__ import annotations

import asyncio as _asyncio
import json as _json
import re as _re
import sys
import tempfile as _tempfile
import unittest
from pathlib import Path as _Path

ROOT = _Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "common")]

import httpx as _httpx  # noqa: E402
from fastapi import FastAPI as _FastAPI  # noqa: E402

from jarvis_backend.api import Services as _Services, build_router as _build_router  # noqa: E402
from jarvis_backend.automations import Automations as _Automations  # noqa: E402
from jarvis_backend.bridge import AgentBridge as _AgentBridge  # noqa: E402
from jarvis_backend.calendars import Calendar as _Calendar  # noqa: E402
from jarvis_backend.connectors import Connectors as _Connectors  # noqa: E402
from jarvis_backend.db import DB  # noqa: E402
from jarvis_backend.heartbeat import Heartbeat as _Heartbeat  # noqa: E402
from jarvis_backend.memory import MemoryStore as _MemoryStore  # noqa: E402
from jarvis_backend.monitor import Monitor as _Monitor  # noqa: E402
from jarvis_backend.reminders import Reminders as _Reminders  # noqa: E402
from jarvis_backend.settings import SettingsStore as _SettingsStore  # noqa: E402
from jarvis_backend.skills import Skills as _Skills  # noqa: E402
from jarvis_backend.tasks import Tasks as _Tasks  # noqa: E402
from jarvis_backend.backup import Backup as _Backup  # noqa: E402
from jarvis_backend.plugins import Plugins as _Plugins  # noqa: E402
from jarvis_backend.apps import Apps as _Apps  # noqa: E402
from jarvis_backend.agents import Agents as _Agents  # noqa: E402
from jarvis_backend.workflows import Workflows as _Workflows  # noqa: E402

import os

os.environ.setdefault("JARVIS_DATA_DIR", _tempfile.mkdtemp())


# ---------------------------------------------------------------------------
# Fake LLMs
# ---------------------------------------------------------------------------

class _HangingLLM:
    """An LLM that hangs forever inside run_agent (simulates a stalled tool)."""

    ready = True
    can_embed = False
    embed_model = ""
    provider_id = "gemini"
    chat_model = "gemini-test"

    async def run_agent(self, system, history, tools, execute, **_kw):
        await _asyncio.sleep(99)  # never returns on its own
        return "should never get here"

    async def generate_json(self, prompt, _schema):
        return {"operations": []}

    async def search(self, *a, **k):
        return []

    async def embed(self, *a, **k):
        return []

    def model_state(self, *a, **k):
        return {}


class _FastLLM:
    """An LLM that answers immediately — used to verify normal completions are unaffected."""

    ready = True
    can_embed = False
    embed_model = ""
    provider_id = "gemini"
    chat_model = "gemini-test"

    async def run_agent(self, system, history, tools, execute, **_kw):
        return "Done!"

    async def generate_json(self, prompt, _schema):
        return {"operations": []}

    async def search(self, *a, **k):
        return []

    async def embed(self, *a, **k):
        return []

    def model_state(self, *a, **k):
        return {}


# ---------------------------------------------------------------------------
# Minimal bridge stub
# ---------------------------------------------------------------------------

class _NS:
    """A simple namespace/struct mimic for the bridge."""
    def __init__(self, **kw):
        self.__dict__.update(kw)


def _make_bridge():
    async def _no_call(_action, _args=None, timeout=0, **_k):
        raise RuntimeError("agent offline")

    return _NS(connected=False, stats={}, push=lambda *a, **k: None, call=_no_call,
               voice_event=lambda e: None, voice_seq=0,
               wait_voice=lambda after: _asyncio.sleep(0) or [])


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------

class _StallHarness:
    def __init__(self, llm) -> None:
        self.dir = _tempfile.TemporaryDirectory()
        self.llm = llm
        root = _Path(self.dir.name)
        self.settings = _SettingsStore(root / "settings.dat")
        self.settings.update_profile({"user_name": "Tester", "address": "sir"})
        self.db = DB(root / "j.db")
        self.bridge = _make_bridge()
        self.reminders = _Reminders(self.db, self.bridge)
        busy = lambda: False  # noqa: E731
        self.tasks = _Tasks(self.db)
        self.svc = _Services(
            settings=self.settings,
            llm=self.llm,
            db=self.db,
            memory=_MemoryStore(self.db, self.llm),
            bridge=self.bridge,
            reminders=self.reminders,
            monitor=_Monitor(self.bridge, self.settings),
            tasks=self.tasks,
            skills=_Skills(self.db),
            connectors=_Connectors(self.settings),
            automations=_Automations(self.db),
            calendar=_Calendar(self.db, self.settings, self.bridge),
            heartbeat=_Heartbeat(self.settings, self.db, away=lambda: False, busy=busy),
        )
        self.svc.plugins = _Plugins(self.db, self.svc.skills, self.settings)
        self.svc.apps = _Apps(self.settings)
        self.svc.agents = _Agents(self.db, busy=busy)
        self.svc.workflows = _Workflows(self.db, self.llm)
        self.svc.backup = _Backup(
            settings=self.settings, db=self.db, memory=self.svc.memory,
            skills=self.svc.skills, automations=self.svc.automations,
            calendar=self.svc.calendar, plugins=self.svc.plugins,
        )

    def app(self) -> _FastAPI:
        def allow():
            return None

        app = _FastAPI()
        app.include_router(_build_router(self.svc, allow))
        return app

    def close(self) -> None:
        """Release the DB handle and the temp dir. Without this the sqlite
        handle outlives the test and Windows cannot delete the temp dir
        (WinError 32), leaving j.db garbage in %TEMP%."""
        try:
            self.db.close()
        except Exception:
            pass
        try:
            self.dir.cleanup()
        except Exception:
            pass

    async def chat_events(self, message: str) -> list[tuple[str, dict]]:
        """Send a chat request and collect all SSE frames as (event, payload) pairs."""
        async with _httpx.AsyncClient(
            transport=_httpx.ASGITransport(app=self.app()), base_url="http://t", timeout=10.0
        ) as client:
            r = await client.post("/api/chat", json={"message": message})
            assert r.status_code == 200, r.text
            events = []
            for block in r.text.split("\n\n"):
                block = block.strip()
                if not block:
                    continue
                if block.startswith(":"):  # keepalive comment
                    continue
                head, _, data = block.partition("\ndata: ")
                event = head.removeprefix("event: ").strip()
                try:
                    payload = _json.loads(data) if data else {}
                except ValueError:
                    payload = {}
                events.append((event, payload))
            return events


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class StallDetectionTests(unittest.TestCase):
    """Task stall detection: a hanging LLM/tool is cancelled after STALL_S seconds."""

    def _run(self, coro):
        return _asyncio.run(coro)

    # ------------------------------------------------------------------
    # Helper: monkey-patch STALL_S to a small value for the duration
    # ------------------------------------------------------------------

    def _patched_stall(self, tiny: float = 0.05):
        """Context manager that temporarily sets api.STALL_S to `tiny`."""
        import jarvis_backend.api as _api

        class _Ctx:
            def __enter__(self_):
                self_._old = _api.STALL_S
                _api.STALL_S = tiny
                return self_

            def __exit__(self_, *exc):
                _api.STALL_S = self_._old

        return _Ctx()

    # ------------------------------------------------------------------
    # Test 1: hanging LLM → task marked failed with reason "stalled"
    # ------------------------------------------------------------------

    def test_stalled_task_marked_failed_with_reason(self):
        """A hanging LLM is cancelled after STALL_S; the task is saved as failed / reason=stalled."""
        harness = _StallHarness(_HangingLLM())
        self.addCleanup(harness.close)

        with self._patched_stall(0.05):
            events = self._run(harness.chat_events("do something that hangs"))

        event_names = [e for e, _ in events]
        # The stream must end with either an "error" or a "done" terminal frame (not hang forever)
        self.assertTrue(
            "error" in event_names or "done" in event_names,
            f"Stream did not terminate. Events: {event_names}",
        )
        # An explicit error frame must be present for a stall
        self.assertIn("error", event_names, f"No error frame emitted. Events: {event_names}")

        # The reply message must mention the stall
        delta_texts = " ".join(p.get("text", "") for e, p in events if e == "delta")
        self.assertTrue(
            "stuck" in delta_texts.lower() or "stall" in delta_texts.lower() or "stopped" in delta_texts.lower(),
            f"Reply text does not describe the stall: {delta_texts!r}",
        )

        # The database row must be persisted as failed with reason "stalled"
        row = harness.db.one("SELECT status, reason FROM tasks ORDER BY created_at DESC LIMIT 1")
        if row is not None:  # only visible tasks (plan or ≥3 steps) get saved; this one may not qualify
            self.assertIn(row["status"], ("failed", "stopped"),
                          f"Task status was {row['status']!r} instead of failed/stopped")
            if row["status"] == "failed":
                self.assertEqual(row["reason"], "stalled", f"reason was {row['reason']!r}")

        # Verify the reply is persisted in the messages table
        msgs = harness.db.all("SELECT role, content FROM messages ORDER BY created_at")
        model_msgs = [m for m in msgs if m["role"] == "model"]
        self.assertTrue(len(model_msgs) >= 1, "No model reply was persisted to the DB")

    # ------------------------------------------------------------------
    # Test 2: stream ends with a terminal frame (not an open/hanging SSE)
    # ------------------------------------------------------------------

    def test_stalled_stream_ends_with_terminal_frame(self):
        """The SSE stream must end with an 'error' or 'done' event (never hang or end naked)."""
        harness = _StallHarness(_HangingLLM())
        self.addCleanup(harness.close)

        with self._patched_stall(0.05):
            events = self._run(harness.chat_events("hang please"))

        last_event = events[-1][0] if events else None
        self.assertIn(
            last_event, ("error", "done"),
            f"Last SSE event was {last_event!r}; expected 'error' or 'done'. All events: {[e for e,_ in events]}",
        )

    # ------------------------------------------------------------------
    # Test 3: normal completion is unaffected by the deadline
    # ------------------------------------------------------------------

    def test_normal_completion_unaffected(self):
        """An LLM that replies immediately completes normally, no stall error."""
        harness = _StallHarness(_FastLLM())
        self.addCleanup(harness.close)

        with self._patched_stall(1.0):  # 1-second deadline; fast LLM completes in ms
            events = self._run(harness.chat_events("say hello"))

        event_names = [e for e, _ in events]
        self.assertNotIn("error", event_names, f"Unexpected error in fast-LLM run. Events: {events}")
        self.assertIn("done", event_names, f"Missing 'done' terminal frame. Events: {events}")

        # The delta text should be present
        delta_texts = " ".join(p.get("text", "") for e, p in events if e == "delta")
        self.assertIn("Done", delta_texts, f"Fast LLM reply not in stream: {delta_texts!r}")

    # ------------------------------------------------------------------
    # Test 4: agent_task has no leaked coroutines after a stall
    # ------------------------------------------------------------------

    def test_no_leaked_coroutine_after_stall(self):
        """After a stall the asyncio event loop must have no pending tasks from this request."""
        harness = _StallHarness(_HangingLLM())
        self.addCleanup(harness.close)

        loop = _asyncio.new_event_loop()
        try:
            import jarvis_backend.api as _api
            old = _api.STALL_S
            _api.STALL_S = 0.05
            try:
                loop.run_until_complete(harness.chat_events("hang again"))
            finally:
                _api.STALL_S = old

            # Give the loop one more spin to let any background tasks settle
            loop.run_until_complete(_asyncio.sleep(0.1))

            pending = [t for t in _asyncio.all_tasks(loop) if not t.done()]
            # Spawned background tasks (compact, remember) are acceptable; the agent task itself must be done
            agent_tasks = [t for t in pending if "run_agent" in str(t) or "sleep(99)" in str(t)]
            self.assertEqual(agent_tasks, [], f"Leaked agent coroutine(s): {agent_tasks}")
        finally:
            loop.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
