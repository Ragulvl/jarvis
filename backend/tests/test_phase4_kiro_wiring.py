"""Phase 4 tests: Kiro ACP approval cards, Emergency Stop, lifecycle cleanup, multi-turn history, unified mcpbridge, embed fallback, and lockdown."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx
from fastapi import FastAPI

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

from jarvis_backend import api as api_mod  # noqa: E402
from jarvis_backend.acp import chat as acp_chat, lockdown  # noqa: E402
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
from jarvis_backend.mcpbridge import expose, pipeline, server as mcp_server, tools as mcp_compat_tools  # noqa: E402
from jarvis_backend.memory import MemoryStore  # noqa: E402
from jarvis_backend.monitor import Monitor  # noqa: E402
from jarvis_backend.plugins import Plugins  # noqa: E402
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


def _make_backend_app(td: str, bridge: AgentBridge | None = None):
    db = DB(Path(td) / "jarvis.db")
    try:
        settings = SettingsStore(Path(td) / "settings.dat")
        llm = LLM(settings)
        if bridge is None:
            bridge = AgentBridge()
        mem = MemoryStore(db, llm)
        rem = Reminders(db, bridge)
        busy = lambda: False  # noqa: E731
        svc = api_mod.Services(
            settings=settings,
            llm=llm,
            db=db,
            memory=mem,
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


class Phase4KiroWiringTests(unittest.IsolatedAsyncioTestCase):
    async def test_ask_permission_card_approval_denial_and_post_turn_hooks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bridge = AgentBridge()
            called_agent: list[tuple[str, dict]] = []

            async def fake_call(action: str, args: dict | None = None, timeout: float = 20.0):
                called_agent.append((action, dict(args or {})))
                if action == "write_file":
                    return {"written": (args or {}).get("path"), "bytes": 5}
                if action == "brightness":
                    return {"brightness_before": 30, "brightness_now": 0, "before_brightness": 30,
                            "after_brightness": 0, "target": 0, "previous_value": 30, "verified": True, "status": "ok"}
                return {"ok": True}

            bridge.call = fake_call  # type: ignore[method-assign]
            app, svc = _make_backend_app(td, bridge=bridge)
            svc.settings.set_provider("kiro")

            try:
                captured_prompts: list[str] = []

                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    # Seed an earlier turn for multi-turn continuity
                    cid_conv = "conv-kiro-1"
                    svc.db.run("INSERT INTO conversations (id, title, created_at, updated_at) VALUES (?,?,?,?)",
                               [cid_conv, "Test", 1.0, 1.0])
                    svc.db.run("INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES (?,?,?,?,?)",
                               ["m1", cid_conv, "user", "Set brightness earlier please", 2.0])
                    svc.db.run("INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES (?,?,?,?,?)",
                               ["m2", cid_conv, "model", "Sure, sir.", 3.0])

                    class FakeAcpClient:
                        instances: list["FakeAcpClient"] = []

                        def __init__(self, *, mcp_token=None, on_chunk=None, **_kw) -> None:
                            self.mcp_token = mcp_token
                            self.on_chunk = on_chunk
                            self.cancelled = False
                            self.stopped = False
                            FakeAcpClient.instances.append(self)

                        def _mcp_entry(self):
                            return {"name": "jarvis", "command": "py", "args": [], "env": [{"name": "JARVIS_MCP_TOKEN", "value": self.mcp_token}]}

                        async def start(self) -> None:
                            return None

                        async def new_session(self) -> str:
                            return "sess-1"

                        async def cancel(self) -> None:
                            self.cancelled = True

                        async def stop(self) -> None:
                            self.stopped = True

                        async def prompt(self, text: str, images=None) -> dict:
                            captured_prompts.append(text)
                            headers = {"X-JARVIS-MCP-Token": self.mcp_token}
                            # Verify 1-to-1 /internal/mcp-tools exposure
                            tl = await client.get("/api/internal/mcp-tools", headers=headers)
                            tool_names = {t["name"] for t in tl.json()["tools"]}
                            assert tool_names == {t["name"] for t in expose.mcp_tool_list()}

                            # 1. Allowed reversible action feeds Phase 3 _note_action
                            b_res = await client.post("/api/internal/mcp-call", headers=headers,
                                                      json={"name": "jarvis_brightness", "arguments": {"level": 0}})
                            assert b_res.json()["ok"] is True

                            # 2. Gated "ask" action -> PermissionCard -> wait for /confirm
                            async def approve_when_ready():
                                for _ in range(40):
                                    row = next((a for a in svc.tasks.current.actions if a.get("status") == "awaiting_confirmation"), None) if svc.tasks.current else None
                                    if row:
                                        await client.post(f"/api/confirm/{row['id']}", json={"approve": True})
                                        return
                                    await asyncio.sleep(0.02)

                            approver = asyncio.create_task(approve_when_ready())
                            w_res = await client.post("/api/internal/mcp-call", headers=headers,
                                                      json={"name": "jarvis_write_file", "arguments": {"path": "note.txt", "content": "hello"}})
                            await approver
                            assert w_res.json()["ok"] is True

                            # 3. Denied "ask" action -> refused, never hits bridge
                            async def deny_when_ready():
                                for _ in range(40):
                                    row = next((a for a in svc.tasks.current.actions if a.get("status") == "awaiting_confirmation"), None) if svc.tasks.current else None
                                    if row:
                                        await client.post(f"/api/confirm/{row['id']}", json={"approve": False})
                                        return
                                    await asyncio.sleep(0.02)

                            denier = asyncio.create_task(deny_when_ready())
                            d_res = await client.post("/api/internal/mcp-call", headers=headers,
                                                      json={"name": "jarvis_write_file", "arguments": {"path": "bad.txt", "content": "x"}})
                            await denier
                            assert d_res.json()["ok"] is False

                            if self.on_chunk:
                                self.on_chunk("Done, sir.")
                            return {"stopReason": "end_turn"}

                    with (
                        mock.patch("jarvis_backend.acp.client.AcpClient", FakeAcpClient),
                        mock.patch.object(svc.skills, "learn", wraps=svc.skills.learn) as learn_mock,
                    ):
                        resp = await client.post("/api/chat", json={"message": "Dim screen and write note.txt", "conversation_id": cid_conv})

                self.assertEqual(resp.status_code, 200)
                events = _parse_sse(resp.text)
                self.assertTrue(any(e == "tool" and d.get("status") == "awaiting_confirmation" and d.get("tool") == "write_file" for e, d in events))
                self.assertTrue(any(e == "delta" and "Done, sir." in d.get("text", "") for e, d in events))
                self.assertTrue(any(e == "done" and d.get("reply_id") for e, d in events))
                learn_mock.assert_called_once()

                # Prior history + English default prompt included
                self.assertEqual(len(captured_prompts), 1)
                self.assertIn("Set brightness earlier please", captured_prompts[0])
                self.assertIn("Default response language: English", captured_prompts[0])

                # Bridge only executed approved write_file, NOT denied one
                write_calls = [c for c in called_agent if c[0] == "write_file"]
                self.assertEqual(len(write_calls), 1)
                self.assertEqual(write_calls[0][1]["path"], "note.txt")

                # Task finished (no leak) + active_kiro cleared
                self.assertIsNone(svc.tasks.current)
                self.assertEqual(svc.active_kiro, {})
                self.assertTrue(FakeAcpClient.instances[0].stopped)

                # Phase 3 recent_actions recorded brightness transition + messages.actions persisted
                self.assertTrue(any("brightness: 30%->0%" in a for a in svc.recent_actions))
                saved_msg = svc.db.one("SELECT content, actions FROM messages WHERE conversation_id=? AND role='model' ORDER BY created_at DESC LIMIT 1", [cid_conv])
                self.assertIsNotNone(saved_msg)
                self.assertEqual(saved_msg["content"], "Done, sir.")
                saved_actions = json.loads(saved_msg["actions"])
                self.assertTrue(any(a.get("tool") == "brightness" and a.get("status") == "done" for a in saved_actions))
                self.assertTrue(any(a.get("tool") == "write_file" and a.get("status") == "done" for a in saved_actions))
            finally:
                svc.db.close()

    async def test_emergency_stop_cancels_kiro_prompt_and_cleans_up_task_and_mcp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app, svc = _make_backend_app(td)
            svc.settings.set_provider("kiro")
            try:
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    gate_started = asyncio.Event()
                    client_stopped = asyncio.Event()
                    mcp_called_after_stop = []

                    class HangingAcpClient:
                        last: "HangingAcpClient | None" = None

                        def __init__(self, *, mcp_token=None, on_chunk=None, **_kw) -> None:
                            self.mcp_token = mcp_token
                            self.on_chunk = on_chunk
                            self.cancelled = False
                            self.stopped = False
                            HangingAcpClient.last = self

                        def _mcp_entry(self):
                            return {"name": "jarvis", "command": "py", "args": [], "env": []}

                        async def start(self) -> None:
                            return None

                        async def new_session(self) -> str:
                            return "sess-stop"

                        async def cancel(self) -> None:
                            self.cancelled = True

                        async def stop(self) -> None:
                            self.stopped = True
                            client_stopped.set()

                        async def prompt(self, text: str, images=None) -> dict:
                            headers = {"X-JARVIS-MCP-Token": self.mcp_token}
                            gate_started.set()
                            res = await client.post("/api/internal/mcp-call", headers=headers,
                                                    json={"name": "jarvis_write_file", "arguments": {"path": "x.txt", "content": "1"}})
                            mcp_called_after_stop.append(res.json())
                            return {"stopReason": "cancelled"}

                    async def trigger_stop():
                        await gate_started.wait()
                        for _ in range(40):
                            if svc.tasks.current and any(a.get("status") == "awaiting_confirmation" for a in svc.tasks.current.actions):
                                break
                            await asyncio.sleep(0.02)
                        stop_resp = await client.post("/api/emergency-stop")
                        self.assertTrue(stop_resp.json()["kiro_cancelled"])

                    stopper = asyncio.create_task(trigger_stop())
                    with mock.patch("jarvis_backend.acp.client.AcpClient", HangingAcpClient):
                        chat_resp = await client.post("/api/chat", json={"message": "Write x.txt"})
                    await stopper
                    await asyncio.wait_for(client_stopped.wait(), 3.0)

                self.assertIsNotNone(HangingAcpClient.last)
                assert HangingAcpClient.last is not None
                self.assertTrue(HangingAcpClient.last.cancelled)
                self.assertTrue(HangingAcpClient.last.stopped)
                self.assertIsNone(svc.tasks.current)
                self.assertEqual(svc.active_kiro, {})
                self.assertFalse(mcp_called_after_stop[0]["ok"])
                self.assertEqual(_parse_sse(chat_resp.text)[-1][0], "done")
            finally:
                svc.db.close()

    async def test_kiro_exception_never_leaks_task_or_mcp_session(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app, svc = _make_backend_app(td)
            svc.settings.set_provider("kiro")
            registered: list[str] = []
            unregistered: list[str] = []

            async def failing_kiro(**kw):
                kw["register_mcp"]("tok-leak", object())
                registered.append("tok-leak")
                try:
                    raise RuntimeError("acp crash")
                finally:
                    kw["unregister_mcp"]("tok-leak")
                    unregistered.append("tok-leak")

            try:
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    with mock.patch("jarvis_backend.acp.chat.kiro_chat", side_effect=failing_kiro):
                        resp = await client.post("/api/chat", json={"message": "Hello"})

                events = _parse_sse(resp.text)
                self.assertTrue(any(e == "error" and "acp crash" in d.get("message", "") for e, d in events))
                self.assertEqual(registered, ["tok-leak"])
                self.assertEqual(unregistered, ["tok-leak"])
                self.assertIsNone(svc.tasks.current)
                self.assertEqual(svc.active_kiro, {})
            finally:
                svc.db.close()


class Phase4McpAndEmbedTests(unittest.TestCase):
    def test_mcp_server_pipeline_and_tools_share_exact_single_source_of_truth(self) -> None:
        self.assertIs(mcp_server.exposure, expose)
        self.assertEqual(mcp_server.exposure.mcp_tool_list(), expose.mcp_tool_list())
        self.assertEqual(mcp_compat_tools.mcp_tool_list(), expose.mcp_tool_list())
        names = {t["name"] for t in expose.mcp_tool_list()}
        for excluded in ("set_plan", "hand_off_code", "ask_agent"):
            self.assertNotIn("jarvis_" + excluded, names)

    def test_kiro_embedding_fallback_with_and_without_cloud_key(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            settings = SettingsStore(Path(td) / "settings.dat")
            settings.set_provider("kiro")
            llm = LLM(settings)
            db = DB(Path(td) / "m.db")
            mem = MemoryStore(db, llm)
            try:
                # Without any cloud embedding key saved -> stays cleanly on keyword fallback
                self.assertFalse(llm.can_embed)
                asyncio.run(mem.apply_ops(
                    [{"op": "create", "type": "preference", "subject": "theme", "content": "User prefers dark mode"}],
                    "conv",
                ))
                hits = asyncio.run(mem.search("dark mode"))
                self.assertEqual(len(hits), 1)

                # Configure Gemini key + embed model -> fallback resolves Gemini for embeddings while keeping provider='kiro'
                settings.set_api_key("gemini", "AIzaFakeGeminiKey12345")
                settings.set_provider_cfg("gemini", embed_model="gemini-embedding-test")
                self.assertTrue(llm.can_embed)
                self.assertEqual(llm.resolve_embed_provider(), ("gemini", "gemini-embedding-test"))
                self.assertEqual(settings.provider, "kiro")

                fake_prov = mock.MagicMock()
                fake_prov.embed = mock.AsyncMock(return_value=[[0.1, 0.2]])
                fake_prov.aclose = mock.AsyncMock()
                with mock.patch("jarvis_backend.llm.make_provider", return_value=fake_prov) as mk:
                    vecs = asyncio.run(llm.embed(["hello"], "RETRIEVAL_QUERY"))
                self.assertEqual(vecs, [[0.1, 0.2]])
                mk.assert_called_once()
                fake_prov.aclose.assert_awaited_once()

                # Explicit embed_provider setting persists across reload & invalid resets cleanly
                settings.update_profile({"embed_provider": "openai"})
                reloaded = SettingsStore(Path(td) / "settings.dat")
                self.assertEqual(reloaded.get("embed_provider"), "openai")
                reloaded.update_profile({"embed_provider": "invalid-prov"})
                self.assertEqual(reloaded.get("embed_provider"), "")
            finally:
                db.close()

    def test_lockdown_isolation_and_unset_default_agent_restore(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            prof = fake_home / ".kiro" / "agents" / "jarvis.json"
            sentinel_perm = fake_home / ".kiro" / "settings" / "permissions.yaml"
            sentinel_perm.parent.mkdir(parents=True, exist_ok=True)
            sentinel_perm.write_text("user_custom_rule: true\n", encoding="utf-8")
            calls: list[list[str]] = []

            def fake_run(cmd, **_kw):
                calls.append(list(cmd))
                res = mock.Mock()
                if cmd[1:] == ["settings", "chat.defaultAgent"]:
                    res.returncode = 1
                    res.stdout = ""
                else:
                    res.returncode = 0
                    res.stdout = ""
                return res

            with (
                mock.patch.object(lockdown, "AGENTS_DIR", prof.parent),
                mock.patch.object(lockdown, "PROFILE_PATH", prof),
                mock.patch.object(lockdown, "_kiro_binary", return_value="kiro-cli"),
                mock.patch.object(lockdown.subprocess, "run", side_effect=fake_run),
            ):
                lockdown.install()
                data = json.loads(prof.read_text(encoding="utf-8"))
                self.assertEqual(data["tools"], ["@jarvis"])
                self.assertFalse(data["includeMcpJson"])
                prev = lockdown.set_default_agent("jarvis")
                self.assertIsNone(prev)
                lockdown.restore_default_agent(prev)
                lockdown.restore()
                self.assertFalse(prof.exists())

            self.assertEqual(sentinel_perm.read_text(encoding="utf-8"), "user_custom_rule: true\n")
            self.assertIn(["kiro-cli", "settings", "chat.defaultAgent", "jarvis"], calls)
            self.assertIn(["kiro-cli", "settings", "--delete", "chat.defaultAgent"], calls)


if __name__ == "__main__":
    unittest.main()
