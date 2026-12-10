"""Streaming token delivery over SSE: tokens in order, a terminal frame on every path,
tool lifecycle frames, and a clean, prompt exit when the client drops mid-stream."""
import asyncio
import json
import re
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace as NS

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

import httpx
from fastapi import FastAPI

from jarvis_backend import api as api_mod
from jarvis_backend.agents import Agents
from jarvis_backend.api import Services, build_router
from jarvis_backend.apps import Apps
from jarvis_backend.automations import Automations
from jarvis_backend.backup import Backup
from jarvis_backend.calendars import Calendar
from jarvis_backend.connectors import Connectors
from jarvis_backend.db import DB
from jarvis_backend.heartbeat import Heartbeat
from jarvis_backend.llm import LLMError, ToolsUnsupported
from jarvis_backend.memory import MemoryStore
from jarvis_backend.monitor import Monitor
from jarvis_backend.plugins import Plugins
from jarvis_backend.providers.base import ToolCall
from jarvis_backend.reminders import Reminders
from jarvis_backend.settings import SettingsStore
from jarvis_backend.skills import Skills
from jarvis_backend.tasks import Tasks
from jarvis_backend.workflows import Workflows


class _StreamLLM:
    """Answers without any network; streams exactly what the test wants."""

    ready = True
    can_embed = False  # memory search falls back to the keyword ranker
    embed_model = ""
    provider_id = "gemini"
    chat_model = "gemini-test"

    def __init__(self, agent=None, chunks=(), midstream_error=None):
        self._agent = agent
        self._chunks = list(chunks)
        self._midstream_error = midstream_error
        self.after_sleep = False

    async def run_agent(self, system, history, tools, execute, **kw):
        if self._agent:
            return await self._agent(self, execute, kw)
        raise ToolsUnsupported("no tools here")

    async def stream_chat(self, system, history, on_notice=None):
        for i, chunk in enumerate(self._chunks):
            if self._midstream_error and i == 1:  # one token arrives, then the provider dies
                raise self._midstream_error
            yield chunk

    async def advise(self, prompt):
        return None

    async def generate_json(self, prompt, _schema):
        return {"operations": []}


def _make_svc(llm):
    d = tempfile.TemporaryDirectory()
    root = Path(d.name)
    settings = SettingsStore(root / "settings.dat")
    settings.update_profile({"user_name": "Ragul", "address": "sir"})
    db = DB(root / "j.db")

    async def _no_call(_a, _b=None, timeout=0, **_k):  # pragma: no cover - never reached offline
        raise RuntimeError("agent offline")

    bridge = NS(connected=False, stats={}, push=lambda *a, **k: None, call=_no_call, voice_event=lambda e: None)
    busy = lambda: False  # noqa: E731
    svc = Services(settings=settings, llm=llm, db=db,
                   memory=MemoryStore(db, llm), bridge=bridge,
                   reminders=Reminders(db, bridge), monitor=Monitor(bridge, settings),
                   tasks=Tasks(db), skills=Skills(db), connectors=Connectors(settings),
                   automations=Automations(db), calendar=Calendar(db, settings, bridge),
                   heartbeat=Heartbeat(settings, db, away=lambda: False, busy=busy))
    svc.plugins = Plugins(db, svc.skills, settings)
    svc.apps = Apps(settings)
    svc.agents = Agents(db, busy=busy)
    svc.workflows = Workflows(db, llm)
    svc.backup = Backup(settings=settings, db=db, memory=svc.memory, skills=svc.skills,
                        automations=svc.automations, calendar=svc.calendar, plugins=svc.plugins)
    return svc, d


def _app(svc) -> FastAPI:
    app = FastAPI()
    app.include_router(build_router(svc, lambda: None))
    return app


def _frames(body: str):
    """[(event, data-dict)] in order, ignoring keepalive comment blocks."""
    out = []
    for block in body.split("\n\n"):
        if not block.strip() or block.startswith(":"):
            continue
        m = re.match(r"event: (\S+)\ndata: (.+)", block, re.S)
        if m:
            out.append((m.group(1), json.loads(m.group(2))))
    return out


async def _chat(client, message="find weather APIs", conv=None):
    r = await client.post("/api/chat", json={"message": message, "conversation_id": conv})
    assert r.status_code == 200, r.text
    await asyncio.sleep(0.05)  # let the spawned memory/compaction tasks finish
    return r.text


class StreamTests(unittest.TestCase):
    def _run(self, coro):
        return asyncio.run(coro)

    def test_stream_tokens_in_order_and_done_frame_last(self):
        """Validates: Requirements 17 — deltas arrive in order, the done frame is the terminal one."""
        llm = _StreamLLM(chunks=["Hello", ", ", "world", "!"])
        svc, d = _make_svc(llm)
        try:

            async def go():
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(svc)), base_url="http://t") as c:
                    return await _chat(c, "hi there")

            frames = _frames(self._run(go()))
        finally:
            svc.db.close()
            d.cleanup()
        deltas = [p["text"] for e, p in frames if e == "delta"]
        self.assertEqual(deltas, ["Hello", ", ", "world", "!"])
        self.assertEqual(frames[-1][0], "done")
        self.assertIn("reply_id", frames[-1][1])
        self.assertNotIn("error", [e for e, _ in frames])

    def test_stream_llm_error_midstream_emits_error_frame_and_completes(self):
        """Validates: Requirements 17 — a mid-stream failure ends with an error frame, not a hang; the partial reply is kept."""
        llm = _StreamLLM(chunks=["Partial ", "words "], midstream_error=LLMError("upstream gone"))
        svc, d = _make_svc(llm)
        body = row = ""
        try:

            async def go():
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(svc)), base_url="http://t") as c:
                    return await _chat(c, "hello?")

            body = self._run(go())
            frames = _frames(body)
            meta = [p for e, p in frames if e == "meta"][0]
            # the partial reply was persisted, so a resync keeps what the user already saw
            row = (svc.db.one("SELECT content FROM messages WHERE id=?", [meta["reply_id"]]) or {}).get("content", "")
        finally:
            svc.db.close()
            d.cleanup()
        frames = _frames(body)
        events = [e for e, _ in frames]
        self.assertIn("error", events)
        self.assertEqual(frames[-1][0], "error")  # the error frame is terminal: nothing after it
        self.assertIn("cut off", frames[-1][1]["message"])
        self.assertIn("upstream gone", frames[-1][1]["message"])
        self.assertNotIn("done", events)
        self.assertEqual(row, "Partial ")

    def test_stream_client_disconnect_after_first_event_ends_promptly(self):
        """Validates: Requirements 17 — a dropped client cancels the agent and ends the stream without hanging."""
        async def agent(self, execute, kw):
            kw["on_notice"]("Looking into it…")
            await asyncio.sleep(10)
            self.after_sleep = True
            return "Late reply."

        llm = _StreamLLM(agent=agent)
        svc, d = _make_svc(llm)
        app = _app(svc)
        body = json.dumps({"message": "slow question", "conversation_id": None}).encode()
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
                 "scheme": "http", "path": "/api/chat", "raw_path": b"/api/chat", "root_path": "",
                 "query_string": b"", "headers": [(b"content-type", b"application/json")],
                 "client": ("127.0.0.1", 1234), "server": ("testserver", 80)}
        sent, state = [], {"gone": False, "reads": 0}

        async def receive():
            state["reads"] += 1
            if state["reads"] == 1:
                return {"type": "http.request", "body": body, "more_body": False}
            if state["gone"]:
                return {"type": "http.disconnect"}  # no await: is_disconnected's cancelled poll still sees it
            await asyncio.sleep(0.01)  # hold the line open until the client actually drops
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            if message["type"] == "http.response.body" and message.get("body"):
                sent.append(message["body"].decode())

        async def drive():
            async def turn_off():  # the client drops once the first frame has arrived
                await asyncio.sleep(0.3)
                state["gone"] = True
            asyncio.create_task(turn_off())
            await app(scope, receive, send)

        old_tick = api_mod.STREAM_TICK_S
        api_mod.STREAM_TICK_S = 0.05
        try:
            t0 = time.monotonic()
            self._run(drive())
            elapsed = time.monotonic() - t0
        finally:
            api_mod.STREAM_TICK_S = old_tick
            svc.db.close()
            d.cleanup()
        self.assertLess(elapsed, 3.0, "the generator must exit promptly after the client drops, not run the full task")
        self.assertFalse(llm.after_sleep, "the running agent task must be cancelled, not left to finish")
        self.assertFalse(any("event: done" in s for s in sent), "no done frame should reach a gone client")

    def test_stream_tool_frames_running_then_done_around_a_tool_call(self):
        """Validates: Requirements 17 — tool lifecycle frames bracket each tool call."""
        async def agent(self, execute, kw):
            out = await execute(ToolCall(id="t1", name="find_apis", args={"query": "weather"}))
            if not out.get("ok"):
                raise AssertionError(out)
            return "I found weather APIs, sir."

        llm = _StreamLLM(agent=agent)
        svc, d = _make_svc(llm)
        try:

            async def go():
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(svc)), base_url="http://t") as c:
                    return await _chat(c, "find me weather APIs")

            frames = _frames(self._run(go()))
        finally:
            svc.db.close()
            d.cleanup()
        tools = [(p["tool"], p["status"]) for e, p in frames if e == "tool"]
        self.assertIn(("find_apis", "running"), tools)
        self.assertLess(tools.index(("find_apis", "running")), tools.index(("find_apis", "done")))
        self.assertEqual(frames[-1][0], "done")
        delta = [p["text"] for e, p in frames if e == "delta"]
        self.assertTrue(any("weather" in t.lower() for t in delta))


if __name__ == "__main__":
    unittest.main()
