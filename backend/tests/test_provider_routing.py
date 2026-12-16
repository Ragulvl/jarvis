"""Gemini v1beta enforcement + Smart Dual-Provider Routing (`Auto: Gemini + Kiro`) tests."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
from fastapi import FastAPI

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "common")]

from jarvis_backend import api as api_mod  # noqa: E402
from jarvis_backend.agents import Agents  # noqa: E402
from jarvis_backend.apps import Apps  # noqa: E402
from jarvis_backend.automations import Automations  # noqa: E402
from jarvis_backend.backup import Backup  # noqa: E402
from jarvis_backend.bridge import AgentBridge  # noqa: E402
from jarvis_backend.calendars import Calendar  # noqa: E402
from jarvis_backend.connectors import Connectors  # noqa: E402
from jarvis_backend.db import DB  # noqa: E402
from jarvis_backend.heartbeat import Heartbeat  # noqa: E402
from jarvis_backend.llm import LLM, LLMError  # noqa: E402
from jarvis_backend.memory import MemoryStore  # noqa: E402
from jarvis_backend.monitor import Monitor  # noqa: E402
from jarvis_backend.plugins import Plugins  # noqa: E402
from jarvis_backend.providers.base import Step  # noqa: E402
from jarvis_backend.providers.gemini import GEMINI_API_VERSION, GEMINI_BASE_URL, GeminiProvider  # noqa: E402
from jarvis_backend.providers.router import route_task  # noqa: E402
from jarvis_backend.reminders import Reminders  # noqa: E402
from jarvis_backend.settings import SettingsStore  # noqa: E402
from jarvis_backend.skills import Skills  # noqa: E402
from jarvis_backend.tasks import Tasks  # noqa: E402
from jarvis_backend.workflows import Workflows  # noqa: E402


def _parse_sse(raw: str) -> list[tuple[str, dict]]:
    out: list[tuple[str, dict]] = []
    for block in raw.split("\n\n"):
        if not block.strip() or block.lstrip().startswith(":"):
            continue
        ev, data_str = "", "{}"
        for line in block.splitlines():
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                data_str = line[5:].strip()
        if ev:
            out.append((ev, json.loads(data_str)))
    return out


def _make_backend_app(td: str):
    db = DB(Path(td) / "jarvis.db")
    settings = SettingsStore(Path(td) / "settings.dat")
    llm = LLM(settings)
    bridge = AgentBridge()
    busy = lambda: False  # noqa: E731
    svc = api_mod.Services(
        settings=settings,
        llm=llm,
        db=db,
        memory=MemoryStore(db, llm),
        bridge=bridge,
        reminders=Reminders(db, bridge),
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


class GeminiV1BetaRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_gemini_uses_v1beta_with_system_instruction_and_preview_model(self) -> None:
        from google import genai as real_genai
        from google.genai import types

        captured: list[tuple[str, dict]] = []
        async_transport = httpx.MockTransport(
            lambda req: (
                captured.append((str(req.url), json.loads(req.content.decode("utf-8")) if req.content else {})),
                httpx.Response(
                    200,
                    json={
                        "candidates": [
                            {"content": {"role": "model", "parts": [{"text": "Hello from preview v1beta."}]}}
                        ]
                    },
                ),
            )[1]
        )
        real_client_cls = real_genai.Client

        def fake_client_ctor(*, api_key, vertexai=None, http_options=None):
            self.assertEqual(http_options.api_version, "v1beta")
            self.assertEqual(http_options.base_url, "https://generativelanguage.googleapis.com")
            self.assertIs(vertexai, False)
            merged_opts = types.HttpOptions(
                base_url=http_options.base_url,
                api_version=http_options.api_version,
                httpx_async_client=httpx.AsyncClient(transport=async_transport),
            )
            return real_client_cls(api_key=api_key, vertexai=vertexai, http_options=merged_opts)

        with (
            mock.patch.dict(
                os.environ,
                {
                    "GOOGLE_GENAI_API_VERSION": "v1",
                    "GOOGLE_GEMINI_BASE_URL": "http://127.0.0.1:9999",
                    "GOOGLE_GENAI_USE_VERTEXAI": "true",
                },
            ),
            mock.patch("google.genai.Client", side_effect=fake_client_ctor),
        ):
            provider = GeminiProvider("AIzaTestKey123456")
            session = provider.tool_session(
                "You are JARVIS.",
                [("user", "Say hi")],
                [{"name": "ping", "description": "Ping", "parameters": {"type": "object", "properties": {}}}],
            )
            step = await session.step("antigravity-preview-05-2026")
            self.assertEqual(step.text, "Hello from preview v1beta.")
            await provider.client.aio._api_client._async_httpx_client.aclose()

        self.assertEqual(len(captured), 1)
        url, body = captured[0]
        self.assertIn(f"{GEMINI_BASE_URL}/{GEMINI_API_VERSION}/models/antigravity-preview-05-2026:generateContent", url)
        self.assertNotIn("/v1/", url)
        self.assertIn("systemInstruction", body)
        self.assertIn("tools", body)


class SmartRouterUnitTests(unittest.TestCase):
    BOTH_READY = {
        "gemini": {"ready": True, "cooling_s": 0},
        "kiro": {"ready": True, "installed": True, "logged_in": True, "lockdown_active": True, "cooling_s": 0},
    }

    def test_coding_prompts_route_to_kiro(self) -> None:
        prompts = [
            "Refactor backend/jarvis_backend/api.py to use async helpers",
            "Fix this traceback:\nTraceback (most recent call last):\n  File \"main.py\", line 12\nTypeError: bad type",
            "Write a unit test in pytest for the regex tokenizer",
            "Run cargo test and debug why C:\\Project\\jarvis\\src-tauri\\src\\lib.rs failed",
            "Inspect this code:\n```ts\nconst x: number = 1;\n```",
            "Implement an endpoint and SQL query for user metrics",
        ]
        for prompt in prompts:
            d = route_task(
                prompt,
                active_provider="gemini",
                smart_routing=True,
                available_providers=self.BOTH_READY,
            )
            self.assertEqual(d.provider, "kiro", f"Expected kiro for: {prompt!r}, got {d}")

    def test_general_and_pc_prompts_route_to_gemini(self) -> None:
        prompts = [
            "Good morning JARVIS, how are you?",
            "Check system health",
            "Open Notepad and set volume to 40%",
            "Draft an email to my manager asking for Friday off",
            "What is the capital of Japan?",
            "Summarize what is on my calendar today",
        ]
        for prompt in prompts:
            d = route_task(
                prompt,
                active_provider="kiro",
                smart_routing=True,
                available_providers=self.BOTH_READY,
            )
            self.assertEqual(d.provider, "gemini", f"Expected gemini for: {prompt!r}, got {d}")

    def test_explicit_provider_overrides(self) -> None:
        d1 = route_task(
            "Ask Kiro what day it is today",
            active_provider="gemini",
            smart_routing=True,
            available_providers=self.BOTH_READY,
        )
        self.assertEqual(d1.provider, "kiro")

        d2 = route_task(
            "Use Kiro for this quick summary",
            active_provider="gemini",
            smart_routing=True,
            available_providers=self.BOTH_READY,
        )
        self.assertEqual(d2.provider, "kiro")

        d3 = route_task(
            "Ask Gemini to explain this Python regex traceback in app.py",
            active_provider="kiro",
            smart_routing=True,
            available_providers=self.BOTH_READY,
        )
        self.assertEqual(d3.provider, "gemini")

        d4 = route_task(
            "Use Gemini to fix the bug in C:\\Project\\jarvis\\src\\App.tsx",
            active_provider="gemini",
            smart_routing=True,
            available_providers=self.BOTH_READY,
        )
        self.assertEqual(d4.provider, "gemini")

    def test_failover_when_provider_unhealthy_or_locked_or_cooling(self) -> None:
        # Kiro not logged in -> coding task fails over to Gemini with structured log
        with self.assertLogs("jarvis.router", level="INFO") as logs:
            d1 = route_task(
                "Debug failing pytest in test_api.py",
                active_provider="gemini",
                smart_routing=True,
                available_providers={
                    "gemini": {"ready": True},
                    "kiro": {"ready": True, "installed": True, "logged_in": False, "lockdown_active": True},
                },
            )
        self.assertEqual(d1.provider, "gemini")
        self.assertEqual(d1.fallback_from, "kiro")
        self.assertTrue(any("router: kiro -> gemini (fallback: not logged in)" in m for m in logs.output))

        # Kiro lockdown inactive / in lockdown -> fails over to Gemini
        with self.assertLogs("jarvis.router", level="INFO") as logs2:
            d2 = route_task(
                "Refactor ModelPicker.tsx",
                active_provider="gemini",
                smart_routing=True,
                available_providers={
                    "gemini": {"ready": True},
                    "kiro": {"installed": True, "logged_in": True, "lockdown_active": False},
                },
            )
        self.assertEqual(d2.provider, "gemini")
        self.assertTrue(any("router: kiro -> gemini (fallback:" in m for m in logs2.output))

        # Gemini in cooldown -> general task fails over to Kiro
        with self.assertLogs("jarvis.router", level="INFO") as logs3:
            d3 = route_task(
                "Tell me a joke",
                active_provider="gemini",
                smart_routing=True,
                available_providers={
                    "gemini": {"ready": False, "cooling_s": 90, "reason": "quota/rate-limit cooldown"},
                    "kiro": {"ready": True, "installed": True, "logged_in": True, "lockdown_active": True},
                },
            )
        self.assertEqual(d3.provider, "kiro")
        self.assertEqual(d3.fallback_from, "gemini")
        self.assertTrue(any("router: gemini -> kiro (fallback:" in m for m in logs3.output))

    def test_smart_routing_false_or_manual_override_respects_pin(self) -> None:
        d1 = route_task(
            "Refactor backend/jarvis_backend/api.py and run pytest",
            active_provider="gemini",
            smart_routing=False,
            available_providers=self.BOTH_READY,
        )
        self.assertEqual(d1.provider, "gemini")

        d2 = route_task(
            "What is the capital of France?",
            active_provider="kiro",
            smart_routing=False,
            available_providers=self.BOTH_READY,
        )
        self.assertEqual(d2.provider, "kiro")

        d3 = route_task(
            "Fix bug in ModelPicker.tsx",
            active_provider="gemini",
            smart_routing=True,
            available_providers=self.BOTH_READY,
            manual_override=True,
        )
        self.assertEqual(d3.provider, "gemini")


class DualRoutingEndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def test_chat_routes_coding_to_kiro_and_general_to_gemini_and_respects_pin(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app, svc = _make_backend_app(td)
            try:
                svc.settings.set_provider("gemini")
                svc.settings.set_api_key("gemini", "AIzaFakeDualKey1234")
                svc.settings.set_provider_cfg("gemini", chat_model="gemini-2.5-flash")

                kiro_calls: list[str] = []
                gemini_calls: list[str] = []

                async def fake_kiro_chat(**kw):
                    kiro_calls.append(kw["text"])
                    await kw["queue"].put(("delta", {"text": "Fixed via Kiro."}))
                    return "Fixed via Kiro."

                async def fake_run_agent(system, history, tools, execute, **kw):
                    gemini_calls.append(history[-1][1])
                    if kw.get("on_model"):
                        kw["on_model"]("gemini-2.5-flash")
                    return "Answered via Gemini."

                avail_both = {
                    "gemini": {"ready": True, "configured": True, "cooling_s": 0, "reason": ""},
                    "kiro": {"ready": True, "installed": True, "logged_in": True, "lockdown_active": True, "cooling_s": 0, "reason": ""},
                }
                with (
                    mock.patch("jarvis_backend.acp.chat.kiro_chat", side_effect=fake_kiro_chat),
                    mock.patch.object(svc.llm, "run_agent", side_effect=fake_run_agent),
                    mock.patch("jarvis_backend.acp.lockdown.verify", return_value=True),
                    mock.patch("shutil.which", return_value="kiro-cli"),
                ):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                        # 1. Settings & smart_routing default True
                        st = await client.get("/api/settings")
                        self.assertEqual(st.status_code, 200)
                        self.assertIs(st.json()["smart_routing"], True)

                        # 2. Coding prompt -> routed to kiro with SSE metadata
                        r_code = await client.post("/api/chat", json={"message": "Debug pytest failure in backend/jarvis_backend/api.py"})
                        self.assertEqual(r_code.status_code, 200)
                        ev_code = _parse_sse(r_code.text)
                        meta_code = dict(ev_code)[("meta")]
                        done_code = dict(ev_code)["done"]
                        self.assertEqual(meta_code["routed_provider"], "kiro")
                        self.assertEqual(done_code["routed_provider"], "kiro")
                        self.assertEqual(done_code["routed_model"], "kiro-acp")

                        # 3. General prompt -> routed to gemini
                        r_gen = await client.post("/api/chat", json={"message": "Good afternoon, draft a quick greeting email"})
                        self.assertEqual(r_gen.status_code, 200)
                        ev_gen = _parse_sse(r_gen.text)
                        done_gen = dict(ev_gen)["done"]
                        self.assertEqual(done_gen["routed_provider"], "gemini")
                        self.assertEqual(done_gen["routed_model"], "gemini-2.5-flash")

                        # 4. Disable smart_routing -> pinned gemini handles coding prompt
                        r_off = await client.put("/api/settings", json={"smart_routing": False})
                        self.assertEqual(r_off.status_code, 200)
                        self.assertIs(r_off.json()["smart_routing"], False)

                        r_pin = await client.post("/api/chat", json={"message": "Refactor test_api.py"})
                        done_pin = dict(_parse_sse(r_pin.text))["done"]
                        self.assertEqual(done_pin["routed_provider"], "gemini")

                self.assertEqual(len(kiro_calls), 1)
                self.assertEqual(len(gemini_calls), 2)
                _ = avail_both
            finally:
                svc.db.close()

    async def test_runtime_failover_kiro_to_gemini_and_gemini_to_kiro(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app, svc = _make_backend_app(td)
            try:
                svc.settings.set_provider("gemini")
                svc.settings.set_api_key("gemini", "AIzaFakeDualKey1234")
                svc.settings.set_provider_cfg("gemini", chat_model="gemini-2.5-flash")

                async def failing_kiro(**kw):
                    raise RuntimeError("401 not logged in")

                async def ok_gemini(system, history, tools, execute, **kw):
                    return "Fallback answer from Gemini."

                with (
                    mock.patch("jarvis_backend.acp.chat.kiro_chat", side_effect=failing_kiro),
                    mock.patch.object(svc.llm, "run_agent", side_effect=ok_gemini),
                    mock.patch("jarvis_backend.acp.lockdown.verify", return_value=True),
                    mock.patch("shutil.which", return_value="kiro-cli"),
                    self.assertLogs("jarvis.router", level="INFO") as logs,
                ):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                        resp = await client.post("/api/chat", json={"message": "Refactor backend/jarvis_backend/api.py"})
                        events = _parse_sse(resp.text)
                        done = dict(events)["done"]
                        self.assertEqual(done["routed_provider"], "gemini")
                        self.assertEqual(done["routed_model"], "gemini-2.5-flash")
                        self.assertTrue(any(e == "route" and d["routed_provider"] == "gemini" for e, d in events))
                        self.assertTrue(any("Fallback answer from Gemini." in d.get("text", "") for e, d in events if e == "delta"))
                    self.assertTrue(any("router: kiro -> gemini (fallback:" in m for m in logs.output))

                # Reset Kiro probe cache, fail Gemini with 429 -> falls back to Kiro ACP
                svc.kiro_probe["logged_in"] = True
                svc.kiro_probe["cooling_until"] = 0.0

                async def ok_kiro(**kw):
                    await kw["queue"].put(("delta", {"text": "Recovered on Kiro."}))
                    return "Recovered on Kiro."

                with (
                    mock.patch("jarvis_backend.acp.chat.kiro_chat", side_effect=ok_kiro),
                    mock.patch.object(svc.llm, "run_agent", side_effect=LLMError("Quota reached (429)")),
                    mock.patch("jarvis_backend.acp.lockdown.verify", return_value=True),
                    mock.patch("shutil.which", return_value="kiro-cli"),
                    self.assertLogs("jarvis.router", level="INFO") as logs2,
                ):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                        resp2 = await client.post("/api/chat", json={"message": "Hello, what is on my calendar?"})
                        events2 = _parse_sse(resp2.text)
                        done2 = dict(events2)["done"]
                        self.assertEqual(done2["routed_provider"], "kiro")
                        self.assertTrue(any(e == "route" and d["routed_provider"] == "kiro" for e, d in events2))
                        self.assertTrue(any("Recovered on Kiro." in d.get("text", "") for e, d in events2 if e == "delta"))
                    self.assertTrue(any("router: gemini -> kiro (fallback:" in m for m in logs2.output))
            finally:
                svc.db.close()


class InlineSystemInstructionAndMigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_inline_system_instruction_retry_and_cache_across_stream_json_and_tools(self) -> None:
        from google.genai import errors
        from jarvis_backend.providers import gemini as gemini_mod

        saved = set(gemini_mod._NO_SYSTEM_INSTRUCTION_MODELS)
        gemini_mod._NO_SYSTEM_INSTRUCTION_MODELS.clear()
        self.addCleanup(lambda: (gemini_mod._NO_SYSTEM_INSTRUCTION_MODELS.clear(), gemini_mod._NO_SYSTEM_INSTRUCTION_MODELS.update(saved)))

        stream_calls: list[dict] = []
        gen_calls: list[dict] = []

        async def fake_stream(*, model, contents, config):
            stream_calls.append({"model": model, "contents": contents, "system_instruction": getattr(config, "system_instruction", None)})
            if getattr(config, "system_instruction", None):
                raise errors.ClientError(400, f"Developer instruction is not enabled for models/{model}", {})

            async def _gen():
                yield SimpleNamespace(text="Inline stream ok.", usage_metadata=None)

            return _gen()

        async def fake_generate(*, model, contents, config):
            gen_calls.append({"model": model, "contents": contents, "system_instruction": getattr(config, "system_instruction", None)})
            if getattr(config, "system_instruction", None):
                raise errors.ClientError(400, f"Developer instruction is not enabled for models/{model}", {})
            is_json = getattr(config, "response_mime_type", None) == "application/json"
            txt = '{"ok": "yes"}' if is_json else "Tool step ok."
            part = SimpleNamespace(text=txt, thought=False)
            cand = SimpleNamespace(content=SimpleNamespace(role="model", parts=[part]))
            return SimpleNamespace(text=txt, candidates=[cand], function_calls=[], usage_metadata=None, prompt_feedback=None)

        fake_client = mock.MagicMock()
        fake_client.aio.models.generate_content_stream = fake_stream
        fake_client.aio.models.generate_content = fake_generate

        with mock.patch("google.genai.Client", return_value=fake_client):
            p = GeminiProvider("AIzaFakeKey123456")

            # 1. First stream_chat hits 400 -> logs & caches -> retries cleanly inline
            with self.assertLogs("jarvis.gemini", level="INFO") as logs:
                chunks = [c async for c in p.stream_chat("antigravity-preview-05-2026", "Be helpful.", [("user", "Hello")])]
            self.assertEqual("".join(chunks), "Inline stream ok.")
            self.assertEqual(len(stream_calls), 2)
            self.assertIsNotNone(stream_calls[0]["system_instruction"])
            self.assertIsNone(stream_calls[1]["system_instruction"])
            self.assertIn("Be helpful.", stream_calls[1]["contents"][0].parts[0].text)
            self.assertIn("antigravity-preview-05-2026", gemini_mod._NO_SYSTEM_INSTRUCTION_MODELS)
            self.assertTrue(any("does not support system_instruction; retrying inline" in m for m in logs.output))

            # 2. Subsequent stream_chat skips failed first attempt using cache (only 1 call!)
            chunks2 = [c async for c in p.stream_chat("antigravity-preview-05-2026", "Be concise.", [("user", "Again")])]
            self.assertEqual("".join(chunks2), "Inline stream ok.")
            self.assertEqual(len(stream_calls), 3)
            self.assertIsNone(stream_calls[2]["system_instruction"])
            self.assertIn("Be concise.", stream_calls[2]["contents"][0].parts[0].text)

            # 3. generate_json with cached model uses inline directly; tool session caches too
            out_cached = await p.generate_json("antigravity-preview-05-2026", "Return ok", {"type": "object"}, system="Strict JSON.")
            self.assertEqual(out_cached, {"ok": "yes"})
            self.assertIsNone(gen_calls[-1]["system_instruction"])
            self.assertIn("Strict JSON.", str(gen_calls[-1]["contents"]))

            session = p.tool_session(
                "Tool system rules.",
                [("user", "Run ping")],
                [{"name": "ping", "description": "Ping", "parameters": {"type": "object", "properties": {}}}],
            )
            before_gen = len(gen_calls)
            step_cached = await session.step("antigravity-preview-05-2026")
            self.assertEqual(step_cached.text, "Tool step ok.")
            self.assertEqual(len(gen_calls) - before_gen, 1)
            self.assertIsNone(gen_calls[-1]["system_instruction"])
            self.assertIn("Tool system rules.", gen_calls[-1]["contents"][0].parts[0].text)

            # 4. Uncached model rejects once in tool_session -> catches 400 -> caches -> retries inline
            before_un = len(gen_calls)
            session2 = p.tool_session(
                "Fresh tool rules.",
                [("user", "Go")],
                [{"name": "ping", "description": "Ping", "parameters": {"type": "object", "properties": {}}}],
            )
            step_retry = await session2.step("custom-preview-model")
            self.assertEqual(step_retry.text, "Tool step ok.")
            self.assertEqual(len(gen_calls) - before_un, 2)
            self.assertIsNotNone(gen_calls[before_un]["system_instruction"])
            self.assertIsNone(gen_calls[before_un + 1]["system_instruction"])
            self.assertIn("Fresh tool rules.", gen_calls[before_un + 1]["contents"][0].parts[0].text)

    async def test_auto_migrates_incompatible_saved_chat_model_to_top_free_tier(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app, svc = _make_backend_app(td)
            try:
                svc.settings.set_provider("gemini")
                svc.settings.set_api_key("gemini", "AIzaFakeFreeTierKey")
                svc.settings.set_provider_cfg("gemini", chat_model="antigravity-preview-05-2026")

                fake_raw = [
                    SimpleNamespace(name="models/antigravity-preview-05-2026", display_name="antigravity-preview-05-2026", supported_actions=["generateContent"]),
                    SimpleNamespace(name="models/gemini-4-carbon", display_name="Gemini 4 Carbon", supported_actions=["generateContent"]),
                    SimpleNamespace(name="models/gemini-3.8-flash", display_name="Gemini 3.8 Flash", supported_actions=["generateContent"]),
                    SimpleNamespace(name="models/gemini-4-hydrogen", display_name="Gemini 4 Hydrogen", supported_actions=["generateContent"]),
                ]
                fake_client = mock.MagicMock()
                fake_client.models.list = lambda: fake_raw

                with (
                    mock.patch("google.genai.Client", return_value=fake_client),
                    mock.patch("shutil.which", return_value=None),
                ):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                        res = await client.get("/api/models/status")
                        self.assertEqual(res.status_code, 200)
                        body = res.json()
                        self.assertIs(body["gemini_free_tier_only"], True)
                        self.assertEqual(body["current"], "gemini-4-hydrogen")
                        self.assertEqual(svc.settings.provider_cfg("gemini")["chat_model"], "gemini-4-hydrogen")
                        self.assertEqual([m["name"] for m in body["models"]], ["gemini-4-hydrogen", "gemini-3.8-flash"])
            finally:
                svc.db.close()


class KiroModelDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        from jarvis_backend.acp import models as kiro_models

        kiro_models.clear_kiro_models_cache()

    def tearDown(self) -> None:
        from jarvis_backend.acp import models as kiro_models

        kiro_models.clear_kiro_models_cache()

    def test_cli_and_acp_model_parsing_places_auto_first_and_filters_locked(self) -> None:
        from jarvis_backend.acp.models import parse_acp_models_result, parse_kiro_models_cli

        sample_cli = """
Available models (* = default):

  claude-haiku-4.5     0.40x credits      Claude Haiku 4.5 model
* auto                 1.00x credits      Models chosen by task for optimal usage and consistent quality
  claude-sonnet-4.5    1.30x credits      Claude Sonnet 4.5 model
  enterprise-pro       2.00x credits      Enterprise only (locked)
  qwen3-coder-next     0.05x credits      Experimental preview of Qwen3 Coder Next
"""
        parsed = parse_kiro_models_cli(sample_cli)
        ids = [m["id"] for m in parsed]
        self.assertEqual(ids[0], "auto")
        self.assertEqual(ids, ["auto", "claude-haiku-4.5", "claude-sonnet-4.5", "qwen3-coder-next"])
        self.assertEqual(parsed[1]["credits"], "0.40x credits")

        acp_result = {
            "sessionId": "s-1",
            "configOptions": [
                {
                    "id": "model",
                    "category": "model",
                    "currentValue": "claude-haiku-4.5",
                    "options": [
                        {"value": "claude-haiku-4.5", "name": "claude-haiku-4.5", "description": "Fast", "_meta": {"kiro": {"rateMultiplier": 0.4, "rateUnit": "Credit"}}},
                        {"value": "auto", "name": "auto", "description": "Auto", "_meta": {"kiro": {"rateMultiplier": 1, "rateUnit": "Credit"}}},
                    ],
                }
            ],
        }
        mods, cur = parse_acp_models_result(acp_result)
        self.assertEqual(cur, "claude-haiku-4.5")
        self.assertEqual([m["id"] for m in mods], ["auto", "claude-haiku-4.5"])
        self.assertEqual(mods[1]["credits"], "0.40x credits")

    async def test_missing_cli_graceful_fallback_and_endpoint_plus_acp_set_model(self) -> None:
        from jarvis_backend.acp.client import AcpClient
        from jarvis_backend.acp.models import list_kiro_models

        # 1. Missing CLI falls back cleanly to auto
        with mock.patch("jarvis_backend.acp.models._kiro_bin", return_value=None):
            mods = await list_kiro_models(force_refresh=True)
        self.assertEqual([m["id"] for m in mods], ["auto"])

        # 2. Endpoint serves parsed models and saves kiro_model setting
        cli_out = "* auto                 1.00x credits      Auto\n  claude-haiku-4.5     0.40x credits      Haiku 4.5\n"
        with tempfile.TemporaryDirectory() as td:
            app, svc = _make_backend_app(td)
            try:
                fake_proc = SimpleNamespace(returncode=0, stdout=cli_out, stderr="")
                with (
                    mock.patch("jarvis_backend.acp.models._kiro_bin", return_value="kiro-cli"),
                    mock.patch("subprocess.run", return_value=fake_proc),
                ):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                        rk = await client.get("/api/kiro/models?refresh=true")
                        self.assertEqual(rk.status_code, 200)
                        self.assertEqual([m["id"] for m in rk.json()["models"]], ["auto", "claude-haiku-4.5"])
                        rs = await client.put("/api/settings", json={"kiro_model": "claude-haiku-4.5"})
                        self.assertEqual(rs.status_code, 200)
                        self.assertEqual(rs.json()["kiro_model"], "claude-haiku-4.5")
            finally:
                svc.db.close()

        # 3. AcpClient.set_model sends V3 session/set_config_option for configId="model"
        acp = AcpClient()
        acp._session_id = "sess-v3"
        acp._current_model = "auto"
        sent: list[tuple[str, dict]] = []

        async def fake_req(method, params, timeout=20):
            sent.append((method, params))
            return {"configOptions": [{"id": "model", "currentValue": params["value"], "options": []}]}

        acp._request = fake_req  # type: ignore[method-assign]
        await acp.set_model("claude-haiku-4.5")
        self.assertEqual(sent, [("session/set_config_option", {"sessionId": "sess-v3", "configId": "model", "value": "claude-haiku-4.5"})])
        self.assertEqual(acp.current_model, "claude-haiku-4.5")


class GeminiFast503AndCacheTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _make_genai_wrapper(calls: list[tuple[str, str]], *, all_503: bool = False):
        from google import genai as real_genai
        from google.genai import types

        real_client_cls = real_genai.Client

        def handler(req: httpx.Request) -> httpx.Response:
            calls.append((req.method, req.url.path))
            if req.method == "GET" and req.url.path.endswith("/models"):
                models = [
                    {
                        "name": "models/gemini-4-hydrogen",
                        "displayName": "Gemini 4 Hydrogen",
                        "supportedGenerationMethods": ["generateContent"],
                        "inputTokenLimit": 65536,
                    },
                    {
                        "name": "models/gemini-3.8-flash",
                        "displayName": "Gemini 3.8 Flash",
                        "supportedGenerationMethods": ["generateContent"],
                        "inputTokenLimit": 65536,
                    },
                    {
                        "name": "models/gemini-3.5-flash-lite",
                        "displayName": "Gemini 3.5 Flash Lite",
                        "supportedGenerationMethods": ["generateContent"],
                        "inputTokenLimit": 65536,
                    },
                ]
                return httpx.Response(200, json={"models": models})
            if req.method == "POST":
                is_lite = "/models/gemini-3.5-flash-lite:" in req.url.path
                if all_503 or not is_lite:
                    return httpx.Response(
                        503,
                        json={
                            "error": {
                                "code": 503,
                                "message": "This model is currently experiencing high demand.",
                                "status": "UNAVAILABLE",
                            }
                        },
                    )
                if ":streamGenerateContent" in req.url.path:
                    payload = json.dumps(
                        {"candidates": [{"content": {"role": "model", "parts": [{"text": "Hello from flash-lite"}]}}]}
                    )
                    return httpx.Response(
                        200,
                        content=f"data: {payload}\n\n".encode("utf-8"),
                        headers={"content-type": "text/event-stream"},
                    )
                return httpx.Response(
                    200,
                    json={"candidates": [{"content": {"role": "model", "parts": [{"text": "Hello from flash-lite"}]}}]},
                )
            return httpx.Response(404, json={"error": {"code": 404, "message": "not found"}})

        def fake_client_ctor(*, api_key, vertexai=None, http_options=None):
            transport = httpx.MockTransport(handler)
            merged_opts = types.HttpOptions(
                base_url=http_options.base_url if http_options else GEMINI_BASE_URL,
                api_version=http_options.api_version if http_options else GEMINI_API_VERSION,
                timeout=http_options.timeout if http_options else None,
                retry_options=http_options.retry_options if http_options else None,
                httpx_client=httpx.Client(transport=transport),
                httpx_async_client=httpx.AsyncClient(transport=transport),
            )
            return real_client_cls(api_key=api_key, vertexai=vertexai, http_options=merged_opts)

        return fake_client_ctor

    async def test_503_immediate_cooldown_fallback_and_next_turn_skip(self) -> None:
        calls: list[tuple[str, str]] = []
        with tempfile.TemporaryDirectory() as td:
            _app, svc = _make_backend_app(td)
            try:
                svc.settings.set_provider("gemini")
                svc.settings.set_api_key("gemini", "AIzaFast503TestKey1")
                svc.settings.set_provider_cfg("gemini", chat_model="gemini-4-hydrogen")
                svc.settings.update_profile({"gemini_free_tier_only": True})

                with mock.patch("google.genai.Client", side_effect=self._make_genai_wrapper(calls, all_503=False)):
                    # Turn 1: gemini-4-hydrogen & gemini-3.8-flash 503 -> 1 HTTP attempt each, zero backoff -> flash-lite 200
                    t0 = time.monotonic()
                    chunks1: list[str] = []
                    seen1: list[str] = []
                    async for ch in svc.llm.stream_chat("Be helpful.", [("user", "hi")], on_model=seen1.append):
                        chunks1.append(ch)
                    elapsed = time.monotonic() - t0
                    self.assertLess(elapsed, 1.5)
                    self.assertEqual("".join(chunks1), "Hello from flash-lite")
                    self.assertEqual(seen1, ["gemini-3.5-flash-lite"])
                    self.assertEqual(
                        [p for m, p in calls if m == "POST"],
                        [
                            "/v1beta/models/gemini-4-hydrogen:streamGenerateContent",
                            "/v1beta/models/gemini-3.8-flash:streamGenerateContent",
                            "/v1beta/models/gemini-3.5-flash-lite:streamGenerateContent",
                        ],
                    )
                    self.assertGreater(svc.llm.model_state("gemini-4-hydrogen")["cooling_s"], 60)
                    self.assertGreater(svc.llm.model_state("gemini-3.8-flash")["cooling_s"], 60)
                    self.assertEqual(svc.llm.model_state("gemini-3.5-flash-lite")["cooling_s"], 0)
                    self.assertEqual(svc.llm.provider_cooling_info("gemini")[0], 0)

                    # Turn 2: cooled models are skipped directly and /v1beta/models stays cached
                    calls.clear()
                    chunks2: list[str] = []
                    seen2: list[str] = []
                    async for ch in svc.llm.stream_chat("Be helpful.", [("user", "follow up")], on_model=seen2.append):
                        chunks2.append(ch)
                    self.assertEqual("".join(chunks2), "Hello from flash-lite")
                    self.assertEqual(seen2, ["gemini-3.5-flash-lite"])
                    self.assertEqual(
                        calls,
                        [("POST", "/v1beta/models/gemini-3.5-flash-lite:streamGenerateContent")],
                    )
            finally:
                svc.db.close()

    async def test_all_gemini_503_fails_over_to_kiro_via_chat_api(self) -> None:
        calls: list[tuple[str, str]] = []
        kiro_prompts: list[str] = []

        async def fake_kiro_chat(**kw):
            kiro_prompts.append(kw["text"])
            await kw["queue"].put(("delta", {"text": "Kiro rescued after Gemini 503."}))
            return "Kiro rescued after Gemini 503."

        with tempfile.TemporaryDirectory() as td:
            app, svc = _make_backend_app(td)
            try:
                svc.settings.set_provider("gemini")
                svc.settings.set_api_key("gemini", "AIzaFast503AllOut1")
                svc.settings.set_provider_cfg("gemini", chat_model="gemini-4-hydrogen")
                svc.settings.update_profile({"gemini_free_tier_only": True, "smart_routing": True})

                with (
                    mock.patch("google.genai.Client", side_effect=self._make_genai_wrapper(calls, all_503=True)),
                    mock.patch("jarvis_backend.llm.gateway.installed", return_value=False),
                    mock.patch("jarvis_backend.llm.gateway.reachable", new=mock.AsyncMock(return_value=False)),
                    mock.patch("jarvis_backend.acp.chat.kiro_chat", side_effect=fake_kiro_chat),
                    mock.patch("jarvis_backend.acp.lockdown.verify", return_value=True),
                    mock.patch("shutil.which", return_value="kiro-cli"),
                ):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                        t0 = time.monotonic()
                        r1 = await client.post("/api/chat", json={"message": "Draft a short welcome note"})
                        elapsed = time.monotonic() - t0
                        self.assertEqual(r1.status_code, 200)
                        self.assertLess(elapsed, 2.0)
                        ev1 = _parse_sse(r1.text)
                        done1 = dict(ev1)["done"]
                        self.assertEqual(done1["routed_provider"], "kiro")
                        self.assertIn("Kiro rescued after Gemini 503.", r1.text)
                        self.assertEqual(len([p for m, p in calls if m == "POST"]), 3)
                        self.assertGreater(svc.llm.provider_cooling_info("gemini")[0], 0)

                        # Next turn routes straight to Kiro without hitting overloaded Gemini again
                        calls.clear()
                        r2 = await client.post("/api/chat", json={"message": "Summarize my day"})
                        self.assertEqual(r2.status_code, 200)
                        ev2 = _parse_sse(r2.text)
                        self.assertEqual(dict(ev2)["meta"]["routed_provider"], "kiro")
                        self.assertEqual(calls, [])
                        self.assertEqual(len(kiro_prompts), 2)
            finally:
                svc.db.close()

    async def test_list_models_60s_ttl_dedup_and_refresh_invalidation(self) -> None:
        calls: list[tuple[str, str]] = []
        with tempfile.TemporaryDirectory() as td:
            app, svc = _make_backend_app(td)
            try:
                svc.settings.set_provider("gemini")
                svc.settings.set_api_key("gemini", "AIzaCacheDedupKey1")
                svc.settings.set_provider_cfg("gemini", chat_model="gemini-4-hydrogen")
                svc.settings.update_profile({"gemini_free_tier_only": True})

                with (
                    mock.patch("google.genai.Client", side_effect=self._make_genai_wrapper(calls)),
                    mock.patch("shutil.which", return_value=None),
                ):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                        r_models1 = await client.get("/api/models")
                        self.assertEqual(r_models1.status_code, 200)
                        r_status = await client.get("/api/models/status")
                        self.assertEqual(r_status.status_code, 200)
                        r_models2 = await client.get("/api/models")
                        self.assertEqual(r_models2.status_code, 200)
                        self.assertEqual(len([1 for m, _p in calls if m == "GET"]), 1)

                        r_refresh = await client.get("/api/models?refresh=true")
                        self.assertEqual(r_refresh.status_code, 200)
                        self.assertEqual(len([1 for m, _p in calls if m == "GET"]), 2)

                        r_toggle = await client.put("/api/settings", json={"gemini_free_tier_only": False})
                        self.assertEqual(r_toggle.status_code, 200)
                        r_models3 = await client.get("/api/models")
                        self.assertEqual(r_models3.status_code, 200)
                        self.assertEqual(len([1 for m, _p in calls if m == "GET"]), 3)
            finally:
                svc.db.close()

    async def test_chat_stops_active_live_session_before_responding(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app, svc = _make_backend_app(td)
            gate = asyncio.Event()
            dummy_task = asyncio.create_task(gate.wait())
            try:
                svc.settings.set_provider("gemini")
                svc.settings.set_api_key("gemini", "AIzaStopLiveKey123")
                svc.settings.set_provider_cfg("gemini", chat_model="gemini-4-hydrogen")
                svc.live._task = dummy_task
                self.assertTrue(svc.live.active)

                order: list[str] = []
                real_stop = svc.live.stop

                async def tracked_stop(source: str = "ui_stop") -> None:
                    order.append(f"stop:{source}")
                    await real_stop(source=source)

                async def fake_run_agent(system, history, tools, execute, **kw):
                    order.append("run_agent")
                    if kw.get("on_model"):
                        kw["on_model"]("gemini-4-hydrogen")
                    return "Text reply after stopping briefing."

                with (
                    mock.patch.object(svc.live, "stop", side_effect=tracked_stop),
                    mock.patch.object(svc.llm, "run_agent", side_effect=fake_run_agent),
                    mock.patch("shutil.which", return_value=None),
                ):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                        seq_before = (await client.get("/api/voice/seq")).json()["seq"]
                        r = await client.post("/api/chat", json={"message": "What can you automate?"})
                        self.assertEqual(r.status_code, 200)
                        events = _parse_sse(r.text)
                        done = dict(events)["done"]
                        self.assertEqual(done["routed_provider"], "gemini")
                        self.assertIn("Text reply after stopping briefing.", r.text)
                        self.assertEqual(order, ["stop:text_chat", "run_agent"])
                        self.assertTrue(svc.live._stop.is_set())

                        # Voice event stream notifies frontend cleanly that voice became idle/interrupted
                        ve = (await client.get(f"/api/voice/events?after={seq_before}")).json()
                        self.assertTrue(any(e.get("event") == "idle" and e.get("reason") == "interrupted" for e in ve))
            finally:
                gate.set()
                try:
                    await dummy_task
                except Exception:
                    pass
                svc.db.close()


if __name__ == "__main__":
    unittest.main()
