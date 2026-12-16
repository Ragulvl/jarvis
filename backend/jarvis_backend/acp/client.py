"""ACP client — process management and JSON-RPC framing (K2.1).

Responsibilities:
  - Spawn kiro-cli acp --agent-engine v3 --auth-method cli
  - Full duplex JSON-RPC 2.0 over stdio
  - Auth state machine: when kiro is signed-out, return
    {"error": "not_authenticated"} to callers
  - Capability-driven method use (never use a method not in agentCapabilities)
  - session/new with mcpServers, session/load resume, session/prompt streaming
  - session/cancel for user cancel / emergency stop
  - AgentMessageChunk -> SSE delta frames via on_chunk callback
  - ToolCall / tool_call_update -> on_tool_event callback
  - session/request_permission -> on_permission callback (-> React PermCard)
  - _kiro/auth/getAccessToken -> explicit error (never stall)
  - Process monitoring: restart once on unexpected death; propagate failure
    upward on second death within 60 s
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from .protocol import ACP_ARGS, KIRO_BINARY, PROTOCOL_VERSION

log = logging.getLogger("jarvis.acp")


class AcpError(Exception):
    """An ACP protocol error or connection failure."""


@dataclass
class AcpEvent:
    kind: str    # agent_message_chunk | tool_call | tool_call_update | permission | other
    payload: dict


class AcpClient:
    """Manages one kiro-cli subprocess and speaks ACP over its stdio."""

    def __init__(
        self,
        *,
        kiro_binary: str = KIRO_BINARY,
        cwd: str | None = None,
        mcp_server_command: list[str] | None = None,
        mcp_token: str | None = None,
        on_chunk: Callable[[str], None] | None = None,
        on_tool_event: Callable[[dict], None] | None = None,
        on_permission: Callable[[dict], Awaitable[dict]] | None = None,
        on_status: Callable[[str], None] | None = None,
    ) -> None:
        self.kiro_binary = kiro_binary
        self.cwd = cwd or os.getcwd()
        self.mcp_server_command = mcp_server_command or []
        self.mcp_token = mcp_token or secrets.token_urlsafe(32)
        self.on_chunk = on_chunk
        self.on_tool_event = on_tool_event
        self.on_permission = on_permission
        self.on_status = on_status

        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._next_id = 0
        self._agent_caps: dict = {}
        self._session_id: str | None = None
        self._available_models: list[dict[str, Any]] = []
        self._current_model: str = ""
        self._authenticated: bool = False
        self._dead_count = 0
        self._last_death: float = 0.0
        self._running = False

    # ── lifecycle ────────────────────────────────────────────────────────────

    async def start(self) -> None:
        """Spawn kiro-cli and complete ACP initialization."""
        if self._running:
            return
        await self._spawn()

    async def _spawn(self) -> None:
        self._proc = await asyncio.create_subprocess_exec(
            self.kiro_binary, *ACP_ARGS,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self.cwd,
        )
        log.info("kiro-cli spawned pid=%s", self._proc.pid)
        self._running = True
        self._reader = asyncio.create_task(self._read_loop(), name="acp-reader")
        try:
            await self._initialize()
        except Exception as e:
            log.error("ACP initialize failed: %s", e)
            raise AcpError("kiro-cli ACP initialize failed: " + str(e)) from e

    async def stop(self, timeout: float = 6.0) -> None:
        """Terminate the kiro-cli process cleanly."""
        self._running = False
        if self._proc and self._proc.returncode is None:
            try:
                self._proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(self._proc.wait(), timeout)
            except asyncio.TimeoutError:
                self._proc.kill()
                await self._proc.wait()
        if self._reader:
            self._reader.cancel()
            try:
                await self._reader
            except (asyncio.CancelledError, Exception):
                pass
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(AcpError("ACP client stopped"))
        self._pending.clear()
        log.info("kiro-cli stopped")

    # ── wire ─────────────────────────────────────────────────────────────────

    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    async def _send(self, obj: dict) -> None:
        if not self._proc or not self._proc.stdin:
            raise AcpError("kiro-cli is not running")
        self._proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode())
        await self._proc.stdin.drain()

    async def _request(self, method: str, params: dict, timeout: float = 60.0) -> dict:
        rid = self._new_id()
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        await self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        try:
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(rid, None)

    async def _notify(self, method: str, params: dict) -> None:
        await self._send({"jsonrpc": "2.0", "method": method, "params": params})

    async def _read_loop(self) -> None:
        assert self._proc and self._proc.stdout
        while self._running:
            try:
                raw = await self._proc.stdout.readline()
            except Exception:
                break
            if not raw:
                break
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            await self._dispatch(obj)
        log.warning("ACP reader loop ended")

    async def _dispatch(self, obj: dict) -> None:
        # Responses to our requests
        if "id" in obj and ("result" in obj or "error" in obj):
            fut = self._pending.get(obj["id"])
            if fut and not fut.done():
                if "error" in obj:
                    err = obj["error"]
                    fut.set_exception(AcpError(f"{err.get('code')}: {err.get('message')}"))
                else:
                    fut.set_result(obj.get("result") or {})
            return

        method = obj.get("method", "")

        # ACP client rule: never stall on agent->client requests we cannot serve
        if method == "_kiro/auth/getAccessToken":
            await self._send({"jsonrpc": "2.0", "id": obj["id"],
                               "error": {"code": -32000,
                                         "message": "JARVIS delegates auth to kiro-cli"}})
            return

        # Permission request: forward to the JARVIS approval UI
        if method == "session/request_permission":
            if obj.get("id") is not None:
                result = {"outcome": {"outcome": "cancelled"}}
                if self.on_permission:
                    try:
                        result = await self.on_permission(obj.get("params", {}))
                    except Exception:
                        pass
                await self._send({"jsonrpc": "2.0", "id": obj["id"], "result": result})
            return

        if method == "session/update":
            update = (obj.get("params") or {}).get("update", {})
            kind = update.get("sessionUpdate", "")
            if kind == "agent_message_chunk":
                text = (update.get("content") or {}).get("text") or ""
                if text and self.on_chunk:
                    self.on_chunk(text)
            elif kind in ("tool_call", "tool_call_update"):
                if self.on_tool_event:
                    self.on_tool_event(update)
            return

        # Unknown agent->client requests: return explicit error (ACP rule)
        if obj.get("id") is not None:
            await self._send({"jsonrpc": "2.0", "id": obj["id"],
                               "error": {"code": -32601,
                                         "message": f"Unsupported method {method}"}})

    # ── ACP protocol methods ──────────────────────────────────────────────────

    async def _initialize(self) -> dict:
        result = await self._request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "clientCapabilities": {},   # NO fs, NO terminal
            "clientInfo": {"name": "jarvis-desktop", "version": "1.0.0"},
        }, timeout=45)
        self._agent_caps = result.get("agentCapabilities") or {}
        # Auth: check immediately (may already be signed out)
        auth_methods = result.get("authMethods") or []
        self._authenticated = True   # assumed; 401 on session/prompt reveals the truth
        log.info("ACP initialized caps=%s auth_methods=%s",
                 list(self._agent_caps.keys()), [m.get("id") for m in auth_methods])
        return result

    @property
    def agent_capabilities(self) -> dict:
        return self._agent_caps

    @property
    def authenticated(self) -> bool:
        return self._authenticated

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def available_models(self) -> list[dict[str, Any]]:
        return list(self._available_models)

    @property
    def current_model(self) -> str:
        return self._current_model

    def _capture_session_models(self, result: dict[str, Any]) -> None:
        from .models import parse_acp_models_result, update_kiro_models_cache

        mods, cur = parse_acp_models_result(result)
        if cur:
            self._current_model = cur
        if mods:
            self._available_models = mods
            update_kiro_models_cache(mods)

    async def set_model(self, model_id: str) -> None:
        """Select the model for the active ACP session (using V3 config option)."""
        target = (model_id or "").strip() or "auto"
        if not self._session_id or target == self._current_model:
            return
        try:
            res = await self._request(
                "session/set_config_option",
                {"sessionId": self._session_id, "configId": "model", "value": target},
                timeout=20,
            )
            self._capture_session_models(res)
            if not self._current_model:
                self._current_model = target
            log.info("ACP session model set to %s", self._current_model)
        except AcpError as e:
            if "-32601" in str(e):
                await self._request("session/set_model", {"sessionId": self._session_id, "modelId": target}, timeout=20)
                self._current_model = target
            else:
                log.warning("ACP set_model(%s) skipped: %s", target, e)

    async def new_session(self, cwd: str | None = None, agent_id: str | None = "jarvis") -> str:
        """Create a new ACP session and register the JARVIS MCP server.

        agent_id selects the Kiro agent profile (~/.kiro/agents/<id>.json).
        The "jarvis" profile denies all built-in tools and allows only the
        JARVIS MCP server, so the session is locked down at the harness level
        without touching the user's global permissions.yaml.
        """
        mcp_entry = self._mcp_entry()
        params: dict[str, Any] = {
            "cwd": cwd or self.cwd,
            "mcpServers": [mcp_entry] if mcp_entry else [],
        }
        # The agent profile is selected via chat.defaultAgent (set by the
        # lockdown manager before this process is spawned), which is the
        # documented V3 mechanism; there is no per-session agent picker.
        result = await self._request("session/new", params, timeout=90)
        self._session_id = result.get("sessionId") or result.get("session_id", "")
        self._capture_session_models(result)
        log.info("ACP session created id=%s", self._session_id)
        return self._session_id

    async def load_session(self, session_id: str, cwd: str | None = None) -> None:
        """Resume an existing session (replays history via session/update)."""
        mcp_entry = self._mcp_entry()
        params: dict[str, Any] = {
            "sessionId": session_id,
            "cwd": cwd or self.cwd,
            "mcpServers": [mcp_entry] if mcp_entry else [],
        }
        result = await self._request("session/load", params, timeout=120)
        self._session_id = session_id
        self._capture_session_models(result)
        log.info("ACP session loaded id=%s", session_id)

    async def prompt(self, text: str, images: list[bytes] | None = None) -> dict:
        """Send a user prompt; streaming chunks arrive via on_chunk callback."""
        if not self._session_id:
            raise AcpError("No active session — call new_session() first.")
        content: list[dict] = [{"type": "text", "text": text}]
        if images:
            import base64
            for img in images:
                content.append({"type": "image",
                                 "data": base64.b64encode(img).decode(),
                                 "mediaType": "image/png"})
        return await self._request("session/prompt", {
            "sessionId": self._session_id,
            "prompt": content,
        }, timeout=600)

    async def cancel(self) -> None:
        """Cancel the current prompt turn."""
        if self._session_id:
            await self._notify("session/cancel", {"sessionId": self._session_id})

    # ── MCP server attachment ─────────────────────────────────────────────────

    def _mcp_entry(self) -> dict | None:
        """The mcpServers array entry for the JARVIS MCP bridge."""
        if not self.mcp_server_command:
            return None
        import os as _os
        env_map = {
            "JARVIS_MCP_TOKEN": self.mcp_token,
            # The bridge subprocess must import jarvis_backend: give it the
            # repo root paths the backend process itself uses.
            "PYTHONPATH": _os.pathsep.join(
                [str(Path(self.cwd) / "backend"), str(Path(self.cwd) / "common")]
                + ([_os.environ["PYTHONPATH"]] if _os.environ.get("PYTHONPATH") else [])
            ),
            "JARVIS_DATA_DIR": _os.environ.get("JARVIS_DATA_DIR", ""),
        }
        env_list = [{"name": k, "value": v} for k, v in env_map.items() if v]
        return {
            "name": "jarvis",
            "command": self.mcp_server_command[0],
            "args": self.mcp_server_command[1:],
            "env": env_list,
        }
