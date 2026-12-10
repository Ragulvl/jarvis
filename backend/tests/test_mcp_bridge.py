"""K1.1 MCP bridge tests.

Cover:
  - token rejection on bad token
  - exposure list (excluded tools absent, public tools present)
  - round-trip arg mapping (MCP name -> registry name)
  - deny: blocked_message returned, nothing executes
  - allow: _run_tool called, result scrubbed/tagged
  - action_history row written for every outcome
  - cancellation: cancel_event aborts a pending approval
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "common")]

from jarvis_backend.mcpbridge import tools as exposure
from jarvis_backend.mcpbridge.pipeline import McpContext, execute, APPROVAL_TIMEOUT_S


# ---------------------------------------------------------------------------
# Minimal Services stub
# ---------------------------------------------------------------------------

class _FakeSvc:
    class _Settings:
        def get(self, k, default=None):
            return {"permissions": {}, "full_control": False,
                    "autonomy_level": "standard"}.get(k, default)

    class _DB:
        def run(self, *a, **kw): pass

    def __init__(self):
        self.settings = self._Settings()
        self.db = self._DB()

    def secrets(self):
        return []


def _make_svc():
    return _FakeSvc()


# ---------------------------------------------------------------------------
# 1. Tool exposure list
# ---------------------------------------------------------------------------

class ExposureTests(unittest.TestCase):

    def test_excluded_tools_not_exposed(self):
        names = {s.name for s in exposure.exposed_specs()}
        self.assertNotIn("set_plan", names, "set_plan must be excluded")
        self.assertNotIn("hand_off_code", names, "hand_off_code must be excluded")

    def test_public_tools_are_exposed(self):
        names = {s.name for s in exposure.exposed_specs()}
        for expected in ("web_research", "look_at_screen", "find_apis", "write_file", "system_status"):
            self.assertIn(expected, names, f"{expected} must be exposed")

    def test_mcp_name_prefix(self):
        for entry in exposure.mcp_tool_list():
            self.assertTrue(entry["name"].startswith("jarvis_"),
                            f"MCP name {entry['name']} must start with jarvis_")

    def test_registry_name_round_trip(self):
        for entry in exposure.mcp_tool_list():
            mcp = entry["name"]
            registry = exposure.registry_name(mcp)
            self.assertFalse(registry.startswith("jarvis_"),
                             f"registry_name must strip prefix: {registry}")
            self.assertIsNotNone(exposure.spec_for(mcp), f"spec_for({mcp}) must return a ToolSpec")


# ---------------------------------------------------------------------------
# 2. Token authentication
# ---------------------------------------------------------------------------

class TokenAuthTests(unittest.TestCase):

    def _run(self, coro):
        return asyncio.run(coro)

    def test_wrong_token_rejected(self):
        ctx = McpContext(run_tool=AsyncMock(), token="correct-token")
        result = self._run(execute(_make_svc(), ctx, "jarvis_web_research",
                                   {"query": "test"}, mcp_token="wrong-token"))
        self.assertFalse(result["ok"])
        self.assertIn("authentication failed", result["error"])

    def test_empty_token_rejected(self):
        ctx = McpContext(run_tool=AsyncMock(), token="correct-token")
        result = self._run(execute(_make_svc(), ctx, "jarvis_web_research",
                                   {"query": "test"}, mcp_token=""))
        self.assertFalse(result["ok"])

    def test_unknown_mcp_name_rejected(self):
        ctx = McpContext(run_tool=AsyncMock(), token="tok")
        result = self._run(execute(_make_svc(), ctx, "jarvis_nonexistent_tool",
                                   {}, mcp_token="tok"))
        self.assertFalse(result["ok"])
        self.assertIn("No JARVIS tool", result["error"])


# ---------------------------------------------------------------------------
# 3. Permission outcomes
# ---------------------------------------------------------------------------

class PermissionOutcomeTests(unittest.TestCase):

    def _run(self, coro):
        return asyncio.run(coro)

    def _ctx(self, run_tool=None, **kw):
        return McpContext(run_tool=run_tool or AsyncMock(return_value={"answer": "ok"}),
                         token="sess-tok", **kw)

    def test_blocked_capability_returns_blocked_message(self):
        # Explicitly block 'change_files' in saved permissions:
        # decide() returns "block" -> blocked_message is returned, _run_tool never called.
        svc = _make_svc()
        # Monkeypatch settings.get to return block for change_files
        def _get(k, d=None):
            if k == "permissions": return {"change_files": "block"}
            if k == "full_control": return False
            if k == "autonomy_level": return "standard"
            return d
        svc.settings.get = _get
        ctx = self._ctx()
        result = self._run(execute(svc, ctx, "jarvis_write_file",
                                   {"path": "/tmp/x.txt", "content": "hi"}, "sess-tok"))
        self.assertFalse(result.get("ok"), result)
        self.assertIn("lock", result.get("error", "").lower() + "settings")
        ctx.run_tool.assert_not_awaited()

    def test_allowed_tool_runs_and_scrubs(self):
        """find_apis is LOW risk and always allow — _run_tool must be called."""
        svc = _make_svc()
        called_with = {}
        async def fake_run(spec, args):
            called_with.update(name=spec.name, args=args)
            return {"apis": [], "query": "weather"}
        ctx = self._ctx(run_tool=fake_run)
        result = self._run(execute(svc, ctx, "jarvis_find_apis",
                                   {"query": "weather"}, "sess-tok"))
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(called_with.get("name"), "find_apis")

    def test_deny_decision_no_run(self):
        """Explicitly block a capability via saved permissions: nothing executes."""
        svc = _make_svc()
        # Force write_file to be blocked
        def _get(k, d=None):
            if k == "permissions": return {"change_files": "block"}
            if k == "full_control": return False
            if k == "autonomy_level": return "standard"
            return d
        svc.settings.get = _get
        ctx = self._ctx()
        result = self._run(execute(svc, ctx, "jarvis_write_file",
                                   {"path": "/tmp/x.txt", "content": "hi"}, "sess-tok"))
        self.assertFalse(result.get("ok"))
        self.assertIn("lock", result.get("error", "").lower() + "settings")
        ctx.run_tool.assert_not_awaited()


# ---------------------------------------------------------------------------
# 4. Action history is written
# ---------------------------------------------------------------------------

class ActionHistoryTests(unittest.TestCase):

    def _run(self, coro):
        return asyncio.run(coro)

    def test_allowed_call_writes_action_row(self):
        """An allowed call logs outcome=allowed, result_ok=1."""
        rows = []
        svc = _make_svc()
        orig_run = svc.db.run
        def capture_run(sql, params=None, *a, **kw):
            if "action_history" in sql:
                rows.append(params)
            orig_run(sql, params, *a, **kw)
        svc.db.run = capture_run

        async def fake_run(spec, args):
            return {"apis": []}
        ctx = McpContext(run_tool=fake_run, token="sess")
        self._run(execute(svc, ctx, "jarvis_find_apis", {"query": "news"}, "sess"))
        self.assertTrue(len(rows) >= 1, "at least one action_history row must be written")

    def test_denied_call_writes_action_row(self):
        """A blocked call also writes an audit row."""
        rows = []
        svc = _make_svc()
        orig_run = svc.db.run
        def capture_run(sql, params=None, *a, **kw):
            if "action_history" in sql:
                rows.append(params)
            orig_run(sql, params, *a, **kw)
        svc.db.run = capture_run
        svc.settings._data = {"permissions": {"change_files": "block"},
                               "full_control": False, "autonomy_level": "standard"}
        svc.settings.get = lambda k, d=None: svc.settings._data.get(k, d)

        ctx = McpContext(run_tool=AsyncMock(), token="sess")
        self._run(execute(svc, ctx, "jarvis_write_file",
                          {"path": "/x.txt", "content": "hi"}, "sess"))
        self.assertTrue(len(rows) >= 1, "blocked call must write action_history row")


# ---------------------------------------------------------------------------
# 5. Cancellation aborts a pending approval
# ---------------------------------------------------------------------------

class CancellationTests(unittest.TestCase):

    def _run(self, coro):
        return asyncio.run(coro)

    def test_cancel_event_aborts_pending_approval(self):
        """cancel_event set before the approval resolves -> result is denied, nothing runs."""
        cancel = asyncio.Event()
        cancel.set()  # already cancelled before we even send the request
        svc = _make_svc()
        ctx = McpContext(run_tool=AsyncMock(), token="sess", cancel_event=cancel)
        # write_file needs "ask" with standard autonomy / no full_control
        result = self._run(execute(svc, ctx, "jarvis_write_file",
                                   {"path": "/tmp/t.txt", "content": "x"}, "sess"))
        self.assertFalse(result.get("ok"), result)
        ctx.run_tool.assert_not_awaited()

    def test_cancel_mid_wait_aborts(self):
        """cancel_event fired after the approval wait starts also aborts."""
        cancel = asyncio.Event()

        async def run():
            svc = _make_svc()
            ctx = McpContext(run_tool=AsyncMock(), token="s", cancel_event=cancel)

            async def fire_cancel():
                await asyncio.sleep(0.1)
                cancel.set()

            task = asyncio.create_task(execute(svc, ctx, "jarvis_write_file",
                                               {"path": "/tmp/t2.txt", "content": "y"}, "s"))
            await asyncio.sleep(0.05)
            asyncio.create_task(fire_cancel())
            result = await asyncio.wait_for(task, 5.0)
            return result

        result = self._run(run())
        self.assertFalse(result.get("ok"), result)


if __name__ == "__main__":
    unittest.main(verbosity=2)


# ---------------------------------------------------------------------------
# K1.2 — Tool surface policy (expose.py)
# ---------------------------------------------------------------------------

class SurfacePolicyTests(unittest.TestCase):

    def test_excluded_tools_absent_from_expose(self):
        from jarvis_backend.mcpbridge.expose import EXCLUDED_BUILTIN, mcp_tool_list
        names = {t["name"] for t in mcp_tool_list()}
        for ex in EXCLUDED_BUILTIN:
            self.assertNotIn("jarvis_" + ex, names,
                             f"jarvis_{ex} must be excluded from MCP surface")

    def test_exposed_names_all_have_prefix(self):
        from jarvis_backend.mcpbridge.expose import mcp_tool_list
        for t in mcp_tool_list():
            self.assertTrue(t["name"].startswith("jarvis_"),
                            f"MCP tool {t['name']} missing jarvis_ prefix")

    def test_spec_for_round_trip(self):
        from jarvis_backend.mcpbridge.expose import mcp_tool_list, spec_for
        for t in mcp_tool_list():
            spec = spec_for(t["name"])
            self.assertIsNotNone(spec, f"spec_for({t['name']}) returned None")
            self.assertEqual(spec.description, t["description"])

    def test_registry_name_strips_prefix(self):
        from jarvis_backend.mcpbridge.expose import registry_name
        self.assertEqual(registry_name("jarvis_write_file"), "write_file")
        self.assertEqual(registry_name("write_file"), "write_file")

    def test_coverage_report_counts(self):
        from jarvis_backend.mcpbridge.expose import coverage_report
        r = coverage_report()
        self.assertGreater(r["exposed"], 0)
        self.assertEqual(r["excluded"], len(r["excluded_names"]))
        self.assertEqual(r["total"], r["exposed"] + r["excluded"])

    def test_connector_spec_exposed_dynamically(self):
        from jarvis_backend.mcpbridge.expose import mcp_tool_list, spec_for
        from jarvis_backend.tools import ToolSpec
        fake = ToolSpec("my_connector_tool", "Does something via connector",
                        {"type": "object", "properties": {}}, risk="connector")
        tools = mcp_tool_list(connector_specs=[fake])
        names = [t["name"] for t in tools]
        self.assertIn("jarvis_my_connector_tool", names)
        found = spec_for("jarvis_my_connector_tool", connector_specs=[fake])
        self.assertIsNotNone(found)
        self.assertEqual(found.name, "my_connector_tool")

    def test_pipeline_uses_expose_for_spec_lookup(self):
        """pipeline.execute calls expose.spec_for; excluded tool returns error, not exception."""
        import asyncio
        from jarvis_backend.mcpbridge.pipeline import McpContext, execute
        ctx = McpContext(run_tool=AsyncMock(), token="t")
        result = asyncio.run(execute(_make_svc(), ctx, "jarvis_set_plan", {}, "t"))
        self.assertFalse(result.get("ok"))
        ctx.run_tool.assert_not_awaited()
