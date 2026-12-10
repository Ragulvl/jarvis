"""Speed and cost: the changing context moves to the end so providers can cache the rest; long tasks shrink
old tool results; tool search sends only what a request needs; token use is counted per model."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

from jarvis_backend import toolsearch  # noqa: E402
from jarvis_backend.db import DB  # noqa: E402
from jarvis_backend.persona import build_system_prompt  # noqa: E402
from jarvis_backend.providers.anthropic import _AnthropicTools, _mark_last  # noqa: E402
from jarvis_backend.providers.base import DYNAMIC_MARK, ToolCall, split_system, stub, with_context  # noqa: E402
from jarvis_backend.usage import QuotaTracker  # noqa: E402


class Caching(unittest.TestCase):
    def test_changing_context_goes_last(self) -> None:
        p = build_system_prompt({"address": "sir"}, [], [], tools_enabled=True, context={"reminders": []})
        static, dynamic = split_system(p)
        self.assertIn("You are JARVIS", static)
        self.assertNotIn("Current local time", static)  # the time changes every minute: never in the cached part
        self.assertIn("Current local time", dynamic)
        turns = with_context([("user", "hi"), ("model", "hello"), ("user", "open spotify")], dynamic)
        self.assertEqual(turns[:2], [("user", "hi"), ("model", "hello")])  # earlier turns unchanged: cacheable
        self.assertTrue(turns[2][1].startswith("[Context right now") and turns[2][1].endswith("open spotify"))

    def test_claude_marks_a_cache_breakpoint_on_the_last_block(self) -> None:
        msgs = [{"role": "user", "content": "a"}, {"role": "assistant", "content": [{"type": "text", "text": "b"}]}]
        marked = _mark_last(msgs)
        self.assertEqual(marked[-1]["content"][-1]["cache_control"], {"type": "ephemeral"})
        self.assertNotIn("cache_control", msgs[-1]["content"][-1])  # the session's own history is left as it was


class LongTasks(unittest.TestCase):
    def test_old_tool_results_shrink_but_recent_ones_stay(self) -> None:
        s = _AnthropicTools(type("P", (), {"_messages": lambda self, h, d="": [{"role": "user", "content": "go"}]})(), "sys", [], [])
        big = {"ok": True, "result": "x" * 5000}
        for i in range(6):
            s.add_results([(ToolCall(id=f"c{i}", name="read_file", args={}), big)])
        self.assertEqual(s.trim_results(keep=4), 2)
        sizes = [len(b["content"]) for m in s.messages if isinstance(m["content"], list) for b in m["content"]]
        self.assertTrue(all(n < 400 for n in sizes[:2]) and all(n > 4000 for n in sizes[2:]))
        self.assertIn("cleared_to_save_space", stub(json.dumps(big)))


class AgentLoop(unittest.TestCase):
    """The loop's own pieces: more_tools loads tools, effort is set per step, the advisor's note reaches the model."""

    def test_more_tools_effort_and_advisor(self) -> None:
        import asyncio

        from jarvis_backend.llm import LLM
        from jarvis_backend.providers.base import Step, ToolSession

        class Session(ToolSession):
            def __init__(self) -> None:
                self.n, self.added, self.efforts, self.results = 0, [], [], []

            async def step(self, model: str) -> Step:
                self.efforts.append(self.effort)
                self.n += 1
                if self.n == 1:
                    return Step(calls=[ToolCall(id="a", name="more_tools", args={"need": "gmail"})], thought="I need mail tools")
                if self.n == 2:
                    return Step(calls=[ToolCall(id="b", name="gmail_list", args={})])
                return Step(text="Two new mails, sir.")

            def add_results(self, results) -> None:
                self.results.append(results)

            def add_tools(self, tools) -> None:
                self.added += [t["name"] for t in tools]

        class FakeLLM(LLM):
            chat_model = "m"
            provider_id = "gemini"

        llm = object.__new__(FakeLLM)
        llm._cooldown, llm._failures, llm.usage = {}, {}, None
        session = Session()
        llm.provider = lambda: type("P", (), {"tool_session": lambda *a: session})()

        async def candidates():
            return ["m"]

        llm._chat_candidates = candidates
        thoughts: list[str] = []

        async def execute(call):
            return {"ok": False, "error": "Gmail is not signed in"}

        async def advise(rounds, results):
            return "Ask the user to sign in to Gmail in the JARVIS browser window." if not results[-1][1].get("ok", True) else None

        reply = asyncio.run(llm.run_agent("sys", [("user", "any mail?")], [], execute, effort=lambda: "high", on_thought=thoughts.append,
                                          advise=advise, find_tools=toolsearch.find))
        self.assertEqual(reply, "Two new mails, sir.")
        self.assertIn("gmail_list", session.added)
        self.assertEqual(set(session.efforts), {"high"})
        self.assertEqual(thoughts, ["I need mail tools"])
        self.assertIn("sign in to Gmail", session.results[1][-1][1]["advisor"])


class ToolSearch(unittest.TestCase):
    def test_requests_get_core_plus_what_matches(self) -> None:
        names = [t["name"] for t in toolsearch.select("any important mail today?")]
        self.assertIn("gmail_list", names)
        self.assertIn("more_tools", names)
        self.assertNotIn("whatsapp_read", names)
        self.assertLess(len(names), 40)
        self.assertIn("set_alarm", [t["name"] for t in toolsearch.find("wake me up at 6")])


class Tokens(unittest.TestCase):
    def test_counted_per_model_with_cache_share(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            db = DB(Path(d) / "t.db")
            q = QuotaTracker(db)
            q.record_tokens("gemini-x", {"input": 1000, "output": 50, "cached": 600})
            q.record_tokens("gemini-x", {"input": 1000, "output": 50, "cached": 900})
            snap = q.snapshot(["gemini-x"])
            self.assertEqual(snap["tokens"], {"input": 2000, "output": 100, "cached": 1500})
            self.assertEqual(snap["models"][0]["tokens_cached"], 1500)
            db.close()


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# Task 16: the context assembly pipeline (Requirements 3.1)
# core memories, top-8 relevant memories, custom instructions, skills, time,
# reminders due within 2 hours, the 24-message window with compaction, and
# conversation state surviving a mid-conversation provider switch.
# ---------------------------------------------------------------------------

import asyncio as _asyncio
import json as _json
import random as _random
import re as _re
import tempfile as _tempfile
import time as _time
import uuid as _uuid
from datetime import datetime as _dt, timedelta as _td
from pathlib import Path as _Path
from types import SimpleNamespace as _NS

from fastapi import FastAPI as _FastAPI  # noqa: E402
import httpx as _httpx  # noqa: E402

from jarvis_backend.agents import Agents as _Agents  # noqa: E402
from jarvis_backend.api import Services as _Services, build_router as _build_router  # noqa: E402
from jarvis_backend.apps import Apps as _Apps  # noqa: E402
from jarvis_backend.automations import Automations as _Automations  # noqa: E402
from jarvis_backend.backup import Backup as _Backup  # noqa: E402
from jarvis_backend.calendars import Calendar as _Calendar  # noqa: E402
from jarvis_backend.connectors import Connectors as _Connectors  # noqa: E402
from jarvis_backend.heartbeat import Heartbeat as _Heartbeat  # noqa: E402
from jarvis_backend.memory import MemoryStore as _MemoryStore  # noqa: E402
from jarvis_backend.monitor import Monitor as _Monitor  # noqa: E402
from jarvis_backend.plugins import Plugins as _Plugins  # noqa: E402
from jarvis_backend.reminders import Reminders as _Reminders  # noqa: E402
from jarvis_backend.settings import SettingsStore as _SettingsStore  # noqa: E402
from jarvis_backend.skills import Skills as _Skills  # noqa: E402
from jarvis_backend.tasks import Tasks as _Tasks  # noqa: E402
from jarvis_backend.workflows import Workflows as _Workflows  # noqa: E402


class _FakeLLM:
    """Records exactly what the pipeline assembles; answers without any network."""

    ready = True
    can_embed = False  # memory search uses the keyword fallback: real ranking, no embeddings needed
    embed_model = ""

    def __init__(self) -> None:
        self.calls: list[tuple[str, list[tuple[str, str]]]] = []
        self.provider_id = "gemini"
        self.chat_model = "gemini-test"

    async def run_agent(self, system, history, tools, execute, **_kw):
        self.calls.append((system, list(history)))
        return "Done, sir."

    async def generate_json(self, prompt, _schema):
        if "running summary" in prompt:  # compaction
            return {"summary": "The user and JARVIS agreed on the orion deployment plan: blue-green, Friday 9am."}
        return {"operations": []}  # memory extraction: nothing to store


class _ChatHarness:
    def __init__(self) -> None:
        self.dir = _tempfile.TemporaryDirectory()
        self.llm = _FakeLLM()
        root = _Path(self.dir.name)
        self.settings = _SettingsStore(root / "settings.dat")
        self.settings.update_profile({"user_name": "Ragul", "address": "sir", "instructions": "Always answer with a haiku."})
        self.db = DB(root / "j.db")

        async def _no_call(_action, _args=None, timeout=0, **_k):  # pragma: no cover - never reached offline
            raise RuntimeError("agent offline")

        self.bridge = _NS(connected=False, stats={}, push=lambda *a, **k: None, call=_no_call,
                           voice_event=lambda e: None)

        self.reminders = _Reminders(self.db, self.bridge)
        busy = lambda: False  # noqa: E731
        self.svc = _Services(settings=self.settings, llm=self.llm, db=self.db,
                             memory=_MemoryStore(self.db, self.llm), bridge=self.bridge,
                             reminders=self.reminders, monitor=_Monitor(self.bridge, self.settings),
                             tasks=_Tasks(self.db), skills=_Skills(self.db),
                             connectors=_Connectors(self.settings), automations=_Automations(self.db),
                             calendar=_Calendar(self.db, self.settings, self.bridge),
                             heartbeat=_Heartbeat(self.settings, self.db, away=lambda: False, busy=busy))
        self.svc.plugins = _Plugins(self.db, self.svc.skills, self.settings)
        self.svc.apps = _Apps(self.settings)
        self.svc.agents = _Agents(self.db, busy=busy)
        self.svc.workflows = _Workflows(self.db, self.llm)
        self.svc.backup = _Backup(settings=self.settings, db=self.db, memory=self.svc.memory, skills=self.svc.skills,
                                  automations=self.svc.automations, calendar=self.svc.calendar, plugins=self.svc.plugins)

    def app(self) -> _FastAPI:
        def allow() -> None:  # auth is not what these tests check
            return None
        app = _FastAPI()
        app.include_router(_build_router(self.svc, allow))
        return app

    async def chat(self, message: str, conv_id: str | None = None) -> dict:
        async with _httpx.AsyncClient(transport=_httpx.ASGITransport(app=self.app()), base_url="http://t") as client:
            r = await client.post("/api/chat", json={"message": message, "conversation_id": conv_id})
            self.assertEqual(r.status_code, 200, r.text)
            await _asyncio.sleep(0.05)  # let the spawned compaction/extraction tasks finish
            meta = _json.loads(_re.search(r"event: meta\ndata: (.+)", r.text).group(1))
            return meta

    def seed_conversation(self, conv_id: str, n: int, summary: str = "", upto: float = 0.0) -> None:
        now = _time.time()
        self.db.run("INSERT INTO conversations (id, title, created_at, updated_at, summary, summary_upto) VALUES (?,?,?,?,?,?)",
                    [conv_id, "seeded", now, now, summary, upto])
        base = now - n - 60
        for i in range(n):
            self.db.run("INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES (?,?,?,?,?)",
                        [_uuid.uuid4().hex, conv_id, "user" if i % 2 == 0 else "model", f"seed message {i}", base + i])

    def add_memory(self, type_: str, subject: str, content: str, importance: float = 0.6) -> None:
        now = _time.time()
        self.db.run("INSERT INTO memories (id, type, subject, content, importance, status, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,'active',?,?)",
                    [_uuid.uuid4().hex, type_, subject, content, importance, now, now])

    def close(self) -> None:
        self.db.close()
        self.dir.cleanup()


class ContextAssemblyTests(unittest.TestCase, _ChatHarness):
    """The system prompt carries everything the design says the model must see (Requirements 3.1)."""

    def setUp(self) -> None:
        _ChatHarness.__init__(self)
        self.add_memory("identity", "who", "Goes by Ragul; runs the orion platform.")  # core: always in context
        self.add_memory("project", "orion", "The orion service deployment checklist lives in orion/deploy.md")
        self.svc.skills.save_mine("Orion deployment", "use when deploying the orion service",
                                   "1. Read orion/deploy.md\n2. Confirm the checklist\n3. Ship blue-green")
        soon = (_dt.now() + _td(minutes=30)).isoformat(timespec="seconds")
        far = (_dt.now() + _td(hours=5)).isoformat(timespec="seconds")
        self.reminders.add("Take the cake out of the oven", soon)
        self.reminders.add("Water the ferns", far)

    def tearDown(self) -> None:
        self.close()

    def test_prompt_carries_time_memory_instructions_skill_and_soon_reminders(self) -> None:
        """Validates: Requirements 3.1 — the assembled context, end to end through /api/chat."""
        meta = _asyncio.run(self.chat("run the deployment checklist for the orion service"))
        system, history = self.llm.calls[-1]
        self.assertIn("Current local time", system)  # time
        self.assertIn("Goes by Ragul", system)  # a core memory, always present
        self.assertIn("orion/deploy.md", system)  # a relevant memory found by search
        self.assertIn("haiku", system)  # the user's custom instructions
        self.assertIn("Orion deployment", system)  # skill guidance for a matching skill
        self.assertIn("Take the cake out of the oven", system)  # due within 2 hours
        self.assertNotIn("Water the ferns", system)  # 5 hours away: outside the window
        self.assertEqual(history[-1], ("user", "run the deployment checklist for the orion service"))

    def test_history_is_the_last_24_messages(self) -> None:
        conv = _uuid.uuid4().hex
        self.seed_conversation(conv, 30)
        _asyncio.run(self.chat("and where is the checklist now?", conv_id=conv))
        _system, history = self.llm.calls[-1]
        prior = [h for h in history[:-1]]
        self.assertEqual(len(prior), 24)  # the window, not the whole conversation
        self.assertIn("seed message 29", [c for _r, c in prior])
        self.assertNotIn("seed message 3", [c for _r, c in prior])


class CompactionTests(unittest.TestCase, _ChatHarness):
    """Beyond 32 messages, the start is folded into a summary and the next request uses summary + window."""

    def setUp(self) -> None:
        _ChatHarness.__init__(self)

    def tearDown(self) -> None:
        self.close()

    def test_long_conversation_compacts_and_the_summary_is_used_next(self) -> None:
        conv = _uuid.uuid4().hex
        self.seed_conversation(conv, 40)
        _asyncio.run(self.chat("continue the orion deployment discussion", conv_id=conv))

        row = self.db.one("SELECT summary, summary_upto FROM conversations WHERE id=?", [conv])
        self.assertTrue((row["summary"] or "").strip())  # the start was folded into a summary
        self.assertGreater(row["summary_upto"], 0)
        self.assertIn("orion deployment plan", row["summary"])  # the fake summariser's words

        _asyncio.run(self.chat("so what did we agree on", conv_id=conv))
        _system, history = self.llm.calls[-1]
        self.assertTrue(history[0][1].startswith("[Summary of the earlier part of this conversation]"))
        self.assertIn("blue-green, Friday 9am", history[0][1])  # the summary text, carried into the next request
        self.assertEqual(history[1], ("model", "Understood; carrying on from there."))
        self.assertIn("so what did we agree on", [c for _r, c in history])  # the new message is there too
        # the window after compaction: 24 prior + the new one
        self.assertEqual(len(history) - 2, 25)

    def test_short_conversation_is_not_compacted(self) -> None:
        conv = _uuid.uuid4().hex
        self.seed_conversation(conv, 10)
        _asyncio.run(self.chat("hello there", conv_id=conv))
        row = self.db.one("SELECT summary FROM conversations WHERE id=?", [conv])
        self.assertFalse((row["summary"] or "").strip())


class ProviderSwitchTests(unittest.TestCase, _ChatHarness):
    """Switching the provider or model mid-conversation must not lose a word (Phase 2 emphasis)."""

    def setUp(self) -> None:
        _ChatHarness.__init__(self)

    def tearDown(self) -> None:
        self.close()

    def test_conversation_survives_a_mid_conversation_switch(self) -> None:
        conv = _uuid.uuid4().hex
        self.seed_conversation(conv, 6, summary="Earlier: the user set up the orion project.", upto=1.0)
        meta1 = _asyncio.run(self.chat("what is the deployment plan", conv_id=conv))
        before = self.db.one("SELECT COUNT(*) AS n FROM messages WHERE conversation_id=?", [conv])["n"]

        # the switch: another provider, another model, between requests
        self.settings.set_provider("openai")
        self.settings.set_provider_cfg("openai", chat_model="gpt-test", embed_model="")
        self.llm.provider_id, self.llm.chat_model = "openai", "gpt-test"

        meta2 = _asyncio.run(self.chat("does the plan still stand", conv_id=meta1["conversation_id"]))
        self.assertEqual(meta2["conversation_id"], meta1["conversation_id"])  # the same conversation
        after = self.db.one("SELECT COUNT(*) AS n FROM messages WHERE conversation_id=?", [conv])["n"]
        self.assertEqual(after, before + 2)  # the new user message and reply were stored

        _system, history = self.llm.calls[-1]
        self.assertTrue(history[0][1].startswith("[Summary of the earlier part"))  # the summary survived
        self.assertIn("the orion project", history[0][1])
        contents = [c for _r, c in history]
        self.assertIn("what is the deployment plan", contents)  # the pre-switch turns are still in context
        self.assertIn("Done, sir.", contents)  # the pre-switch reply too
        self.assertIn("does the plan still stand", contents)

    def test_provider_switch_without_conversation_id_starts_fresh(self) -> None:
        _asyncio.run(self.chat("first message"))
        self.settings.set_provider("anthropic")
        self.llm.provider_id, self.llm.chat_model = "anthropic", "claude-test"
        meta = _asyncio.run(self.chat("second message"))
        self.assertNotEqual(meta["conversation_id"], "")
        _system, history = self.llm.calls[-1]
        self.assertEqual([c for _r, c in history], ["second message"])  # nothing leaked from the other conversation


class ReminderWindowProperty(unittest.TestCase):
    """For any spread of due times, the 2-hour window keeps exactly what is due inside it."""

    def test_pending_window_matches_due_times(self) -> None:
        with _tempfile.TemporaryDirectory() as d:
            db = DB(_Path(d) / "r.db")
            bridge = _NS(connected=False, stats={})
            rem = _Reminders(db, bridge)
            rnd = _random.Random(16)
            now = _time.time()
            expected: set[str] = set()
            for i in range(120):
                offset = rnd.uniform(-1800, 6 * 3600)  # from just past to six hours out
                text = f"r{i}"
                rem._insert(text, now + offset, "reminder")
                if offset <= 7200:  # due inside the window, or still pending after passing
                    expected.add(text)
            got = {r["text"] for r in rem.pending(within_s=7200)}
            self.assertEqual(got, expected)
            self.assertEqual(len(rem.pending()), 120)  # without a window, everything pending shows
            db.close()
