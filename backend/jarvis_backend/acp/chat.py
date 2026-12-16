"""K2.2 — Kiro ACP chat integration.

This module provides `kiro_chat()`, called from the api.py chat route
when the selected provider is "kiro". It wires the AcpClient into the
same SSE queue used by the standard LLM path, so the React UI sees
identical event shapes regardless of provider.

AcpClient lifetime (per conversation request):
  1. start() — spawn kiro-cli; initialize; session/new with JARVIS MCP server
  2. on_chunk -> queue.put("delta", {"text": chunk})
  3. on_tool_event -> queue.put("tool", update)
  4. on_permission -> pending_confirmations future (-> React PermissionCard)
  5. prompt() -> structured result with stopReason
  6. stop()  — terminate kiro-cli, unregister MCP session token
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import uuid
from pathlib import Path
from typing import Any

log = logging.getLogger("jarvis.acp.chat")


def _mcp_server_command(backend_port: int | None = None) -> list[str]:
    """Command list for the JARVIS MCP bridge subprocess."""
    # The bridge reads JARVIS_BACKEND_PORT from its own env (set by the ACP client).
    return [sys.executable, "-m", "jarvis_backend.mcpbridge.server"]


def _mcp_env_extras(backend_port: int | None, bearer: str) -> dict[str, str]:
    """Extra env vars the MCP server needs to reach the JARVIS backend."""
    env: dict[str, str] = {}
    if backend_port:
        env["JARVIS_BACKEND_PORT"] = str(backend_port)
    # Data dir so the MCP server can find runtime.json
    data_dir = os.environ.get("JARVIS_DATA_DIR") or str(
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "JARVIS")
    env["JARVIS_DATA_DIR"] = data_dir
    return env


def _format_kiro_prompt(system: str, history: list[tuple[str, str]], text: str) -> str:
    """Build Kiro's prompt text preserving system instructions and bounded multi-turn history."""
    from ..providers.base import DYNAMIC_MARK

    parts: list[str] = []
    clean_sys = (system or "").replace(DYNAMIC_MARK, "\n\n").strip()
    if clean_sys:
        parts.append(clean_sys)

    prior_turns = list(history or [])
    if prior_turns and prior_turns[-1][0] == "user" and prior_turns[-1][1].strip() == text.strip():
        prior_turns = prior_turns[:-1]
    if prior_turns:
        lines: list[str] = []
        for role, content in prior_turns[-12:]:
            speaker = "User" if role == "user" else "JARVIS"
            lines.append(f"{speaker}: {str(content or '').strip()[:600]}")
        if lines:
            parts.append("Conversation history (newest last):\n" + "\n".join(lines))

    parts.append(f"Current user request:\n{text}")
    return "\n\n".join(parts)


async def kiro_chat(
    *,
    svc: Any,
    text: str,
    system: str,
    conv_id: str,
    history: list[tuple[str, str]],
    queue: asyncio.Queue,
    pending_confirmations: dict[str, asyncio.Future],
    task: Any | None,
    image_bytes: bytes | None = None,
    cancel_event: asyncio.Event | None = None,
    backend_port: int | None = None,
    register_mcp: Any | None = None,
    unregister_mcp: Any | None = None,
    run_tool: Any | None = None,
    connector_specs: list[Any] | None = None,
    on_tool_track: Any | None = None,
    on_tool_complete: Any | None = None,
    on_client: Any | None = None,
    kiro_model: str | None = None,
) -> str:
    """Run one Kiro ACP conversation turn.

    Returns the final reply text (also streamed via queue as delta events).
    Raises on fatal ACP errors.
    """
    from .client import AcpClient
    from .protocol import KIRO_BINARY
    from ..mcpbridge.pipeline import McpContext, _wait_approval

    reply_parts: list[str] = []
    mcp_token = uuid.uuid4().hex

    def _emit(event: str, data: dict) -> None:
        clean_data = {k: v for k, v in data.items() if not k.startswith("_")}
        if event == "tool" and on_tool_track:
            try:
                on_tool_track(dict(data))
            except Exception:  # noqa: BLE001
                log.exception("kiro on_tool_track failed")
        try:
            queue.put_nowait((event, clean_data))
        except asyncio.QueueFull:
            pass

    def on_chunk(text_chunk: str) -> None:
        reply_parts.append(text_chunk)
        _emit("delta", {"text": text_chunk})

    def on_tool_event(update: dict) -> None:
        _emit("tool", {
            "id": update.get("toolCallId", ""),
            "tool": update.get("name", update.get("title", "")),
            "label": update.get("title", ""),
            "status": update.get("status", "running"),
        })

    def _emit_from_mcp(event: str, data: dict) -> None:
        clean_data = {k: v for k, v in data.items() if not k.startswith("_")}
        if event == "tool" and on_tool_track:
            try:
                on_tool_track(dict(data))
            except Exception:  # noqa: BLE001
                log.exception("mcp on_tool_track failed")
        try:
            queue.put_nowait((event, clean_data))
        except asyncio.QueueFull:
            pass

    ctx = McpContext(
        run_tool=run_tool,
        pending_confirmations=pending_confirmations,
        emit=_emit_from_mcp,
        token=mcp_token,
        cancel_event=cancel_event,
        connector_specs=list(connector_specs or []),
        on_tool_complete=on_tool_complete,
    )

    async def on_permission(params: dict) -> dict:
        """Route Kiro's session/request_permission to the React PermissionCard."""
        import json as _json
        opts = params.get("options", [])
        if not opts:
            return {"outcome": {"outcome": "cancelled"}}
        if cancel_event is not None and cancel_event.is_set():
            return {"outcome": {"outcome": "cancelled"}}
        tc = params.get("toolCall") or {}
        label = (tc.get("title") or "Kiro permission request").strip("@").replace("/", ": ")
        cid = uuid.uuid4().hex[:10]
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        pending_confirmations[cid] = fut
        _emit("tool", {
            "id": cid,
            "tool": label,
            "label": label,
            "status": "awaiting_confirmation",
            "detail": _json.dumps({
                "toolCallId": tc.get("toolCallId", ""),
                "options": [o["name"] for o in opts],
            }, ensure_ascii=False),
        })
        try:
            approved = await _wait_approval(fut, ctx)
        finally:
            pending_confirmations.pop(cid, None)
        if cancel_event is not None and cancel_event.is_set():
            _emit("tool", {"id": cid, "tool": label, "label": label, "status": "declined", "error": "cancelled"})
            return {"outcome": {"outcome": "cancelled"}}
        if not approved:
            _emit("tool", {"id": cid, "tool": label, "label": label, "status": "declined"})
            return {"outcome": {"outcome": "selected", "optionId":
                next((o["optionId"] for o in opts if "reject" in o.get("kind", "").lower()), opts[-1]["optionId"])}}
        _emit("tool", {"id": cid, "tool": label, "label": label, "status": "done"})
        return {"outcome": {"outcome": "selected", "optionId":
            next((o["optionId"] for o in opts if "accept" in o.get("kind", "").lower()), opts[0]["optionId"])}}

    # Build MCP server command with the extra backend env
    mcp_cmd = _mcp_server_command(backend_port)
    mcp_extras = _mcp_env_extras(backend_port, "")

    if register_mcp:
        register_mcp(mcp_token, ctx)

    client = AcpClient(
        kiro_binary=KIRO_BINARY,
        cwd=svc.settings.get("cwd") or os.getcwd(),
        mcp_server_command=mcp_cmd,
        mcp_token=mcp_token,
        on_chunk=on_chunk,
        on_tool_event=on_tool_event,
        on_permission=on_permission,
    )

    # Inject extra env into the MCP server entry without duplicating keys
    _orig_entry = client._mcp_entry
    def _patched_entry():
        entry = _orig_entry()
        if entry and mcp_extras:
            by_name = {item["name"]: item["value"] for item in entry.get("env", [])}
            by_name.update({k: v for k, v in mcp_extras.items() if v})
            entry["env"] = [{"name": k, "value": v} for k, v in by_name.items()]
        return entry
    client._mcp_entry = _patched_entry

    if on_client:
        on_client(client)

    try:
        if cancel_event is not None and cancel_event.is_set():
            return ""
        await client.start()
        if cancel_event is not None and cancel_event.is_set():
            return ""
        await client.new_session()
        selected_model = (kiro_model or (svc.settings.get("kiro_model") if hasattr(svc, "settings") else None) or "auto").strip() or "auto"
        if hasattr(client, "set_model"):
            cur_model = getattr(client, "current_model", "")
            if selected_model != "auto" or (cur_model and cur_model != "auto"):
                await client.set_model(selected_model)

        prompt_text = _format_kiro_prompt(system, history, text)
        images = [image_bytes] if image_bytes else None

        prompt_task = asyncio.create_task(client.prompt(prompt_text, images=images))
        if cancel_event is not None:
            cancel_waiter = asyncio.create_task(cancel_event.wait())
            done, _pending = await asyncio.wait(
                {prompt_task, cancel_waiter},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancel_waiter in done and not prompt_task.done():
                try:
                    await asyncio.wait_for(client.cancel(), timeout=2.0)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    result = await asyncio.wait_for(asyncio.shield(prompt_task), timeout=2.0)
                except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                    prompt_task.cancel()
                    try:
                        await prompt_task
                    except (asyncio.CancelledError, Exception):
                        pass
                    result = {"stopReason": "cancelled"}
            else:
                cancel_waiter.cancel()
                result = prompt_task.result()
        else:
            result = await asyncio.shield(prompt_task)

        stop = (result or {}).get("stopReason", "")
        if stop == "cancelled":
            _emit("notice", {"message": "Kiro cancelled the turn."})

        reply = "".join(reply_parts)
        return reply

    except Exception as e:
        log.error("kiro_chat error: %s", e)
        raise
    finally:
        if on_client:
            on_client(None)
        try:
            await client.stop()
        finally:
            if unregister_mcp:
                unregister_mcp(mcp_token)
