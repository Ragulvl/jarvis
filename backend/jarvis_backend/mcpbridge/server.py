"""The MCP stdio server the Kiro harness spawns (K1.1).

kiro-cli runs this process as its MCP child (per the mcpServers entry of
the ACP session) and speaks MCP over stdio. On every tools/call it
forwards to the JARVIS backend's internal endpoint, where the full
permission pipeline runs. It holds no logic of its own beyond transport.

Environment (set by the ACP client layer via the mcpServers env list):
  JARVIS_MCP_TOKEN   the per-session MCP token (must match the backend)
  JARVIS_BACKEND_PORT (optional) backend port; else read from runtime.json

The backend address comes from runtime.json (%LOCALAPPDATA%/JARVIS) —
port plus the backend's own auth token, exactly like the supervisor.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import httpx

from . import expose as exposure

PROTOCOL_VERSION = "2025-06-18"
CALL_TIMEOUT_S = 190.0  # above the 120s approval window, below kiro's 300s MCP wait


def _backend() -> tuple[str, str]:
    """(base_url, bearer_token) of the running JARVIS backend."""
    port = os.environ.get("JARVIS_BACKEND_PORT")
    token = ""
    if not port or not token:
        data_dir = os.environ.get("JARVIS_DATA_DIR") or str(
            Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "JARVIS")
        try:
            rt = json.loads((Path(data_dir) / "runtime.json").read_text(encoding="utf-8"))
            port = port or rt.get("port")
            token = token or rt.get("token", "")
        except (OSError, ValueError):
            pass
    return f"http://127.0.0.1:{port}", token


def _write(obj: dict) -> None:
    sys.stdout.buffer.write((json.dumps(obj, ensure_ascii=False) + "\n").encode())
    sys.stdout.buffer.flush()


async def _call_backend(client: httpx.AsyncClient, base: str, bearer: str,
                         mcp_token: str, name: str, args: dict) -> dict:
    r = await client.post(
        base + "/api/internal/mcp-call",
        headers={"Authorization": "Bearer " + bearer,
                 "X-JARVIS-MCP-Token": mcp_token},
        json={"name": name, "arguments": args},
        timeout=CALL_TIMEOUT_S,
    )
    r.raise_for_status()
    return r.json()


async def _fetch_tools(client: httpx.AsyncClient, base: str, bearer: str, mcp_token: str) -> list[dict]:
    """Fetch active session tool list (including enabled connectors) from backend, falling back cleanly."""
    if base and bearer and mcp_token and not base.endswith(":None"):
        try:
            r = await client.get(
                base + "/api/internal/mcp-tools",
                headers={"Authorization": "Bearer " + bearer, "X-JARVIS-MCP-Token": mcp_token},
                timeout=3.0,
            )
            if r.status_code == 200:
                tools = r.json().get("tools")
                if isinstance(tools, list):
                    return tools
        except Exception:  # noqa: BLE001 - fall back cleanly when offline or during unit tests
            pass
    return exposure.mcp_tool_list()


async def serve() -> None:
    mcp_token = os.environ.get("JARVIS_MCP_TOKEN", "")
    base, bearer = _backend()
    async with httpx.AsyncClient() as client:
        while True:
            line = await asyncio.to_thread(sys.stdin.buffer.readline)
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            method = obj.get("method")
            rid = obj.get("id")
            if method == "initialize" and rid is not None:
                _write({"jsonrpc": "2.0", "id": rid, "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "jarvis-mcp-bridge",
                                   "version": "0.1.0"}}})
            elif method == "tools/list" and rid is not None:
                _write({"jsonrpc": "2.0", "id": rid,
                        "result": {"tools": await _fetch_tools(client, base, bearer, mcp_token)}})
            elif method == "tools/call" and rid is not None:
                params = obj.get("params", {})
                name = params.get("name", "")
                args = params.get("arguments") or {}
                if not mcp_token:
                    _write({"jsonrpc": "2.0", "id": rid, "result": {
                        "content": [{"type": "text",
                                     "text": "JARVIS MCP: no session token."}],
                        "isError": True}})
                    continue
                try:
                    out = await _call_backend(client, base, bearer, mcp_token, name, args)
                except Exception as e:  # noqa: BLE001
                    out = {"ok": False, "error": "JARVIS backend unreachable: " + str(e)}
                _write({"jsonrpc": "2.0", "id": rid, "result": {
                    "content": [{"type": "text",
                                 "text": json.dumps(out, ensure_ascii=False)}]}})
            elif rid is None:
                continue
            else:
                _write({"jsonrpc": "2.0", "id": rid,
                        "error": {"code": -32601,
                                  "message": "Unknown method " + str(method)}})


if __name__ == "__main__":
    asyncio.run(serve())
