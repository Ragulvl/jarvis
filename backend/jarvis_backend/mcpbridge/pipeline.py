"""The per-call permission pipeline for MCP-originated tool calls (K1.1).

Every tools/call from the Kiro harness runs through here:

  1. Session-token check (the MCP entry authenticates itself)
  2. permissions.decide() on the mapped capability  [the REAL engine]
  3. "block" -> the blocked message, nothing runs
  4. "ask"   -> the SAME PermissionCard the chat agent uses
                (pending_confirmations + the awaiting_confirmation SSE
                frame -> the React UI); deny/timeout -> declination
  5. "allow" (or user-approved) -> the router's _run_tool executes
  6. scrub() + tag_result() + log_action() exactly like _execute
  7. information-flow: a completed PRIVATE_READS call sets the context's
     read_private latch, so a later SENDS_OUT call escalates to
     send_data_out (the Phase 2/3 rule, applied across MCP calls).

Cancellation: while an approval is pending, setting ctx.cancel_event
aborts the wait and returns a cancelled outcome with no execution.
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from . import expose as exposure
from .. import permissions
from ..api import _injection_check, _is_private_result, log_action, scrub, tag_result
from ..tools import describe_call

log = logging.getLogger("jarvis.mcpbridge")

APPROVAL_TIMEOUT_S = 120.0


@dataclass
class McpContext:
    """Everything the pipeline needs from the running backend.

    The router (api.py) fills run_tool / pending_confirmations / emit / hooks;
    the ACP client layer (K2) sets token per session and drives
    cancel_event. Tests inject their own pieces.
    """

    run_tool: Callable[..., Awaitable[Any]] | None
    pending_confirmations: dict[str, asyncio.Future] = field(default_factory=dict)
    emit: Callable[[str, dict], None] | None = None
    token: str = ""
    cancel_event: asyncio.Event | None = None
    read_private: bool = False
    declined_caps: set[str] = field(default_factory=set)
    connector_specs: list[Any] = field(default_factory=list)
    on_tool_event: Callable[[dict[str, Any]], None] | None = None
    on_tool_complete: Callable[[Any, dict[str, Any], Any], None] | None = None

    def broadcast(self, event: str, payload: dict) -> None:
        if event == "tool" and self.on_tool_event:
            try:
                self.on_tool_event(dict(payload))
            except Exception:  # noqa: BLE001
                log.exception("mcp on_tool_event failed")
        if self.emit:
            try:
                self.emit(event, payload)
            except Exception:  # noqa: BLE001
                log.exception("mcp emit failed")


def _json_args(args: dict[str, Any]) -> str:
    return json.dumps(args, ensure_ascii=False)


def _log(svc: Any, mcp_name: str, args: dict[str, Any], cap: str | None,
         decision: str, outcome: str, result_ok: int | None = None,
         error: str | None = None) -> None:
    """One action_history row for an MCP-originated call. Never raises."""
    try:
        log_action(svc.db, svc.secrets(), exposure.registry_name(mcp_name),
                   args, cap, decision, outcome, result_ok, error)
    except Exception:  # noqa: BLE001
        log.exception("mcp action-history write failed")


async def execute(svc: Any, ctx: McpContext, mcp_name: str, args: dict[str, Any],
                  mcp_token: str) -> dict[str, Any]:
    """Run one MCP tool call through the full permission pipeline."""
    if not mcp_token or not ctx.token or mcp_token != ctx.token:
        _log(svc, mcp_name, args or {}, None, "deny", "denied", None,
             "mcp session token mismatch")
        return {"ok": False,
                "error": "JARVIS MCP: authentication failed (bad session token)."}

    spec = exposure.spec_for(mcp_name, connector_specs=ctx.connector_specs or None)
    if spec is None:
        return {"ok": False, "error": "No JARVIS tool named '" + mcp_name + "'."}

    args = dict(args or {})
    cid = uuid.uuid4().hex[:10]
    label = describe_call(spec, args) or spec.name
    quiet = spec.name in ("more_tools", "memory_save", "memory_forget")

    def _emit_tool(status: str, **extra: Any) -> None:
        payload: dict[str, Any] = {
            "id": cid,
            "tool": spec.name,
            "label": label,
            "status": status,
            "quiet": quiet,
            "_args": args,
        }
        payload.update(extra)
        ctx.broadcast("tool", {k: v for k, v in payload.items() if not k.startswith("_") or k == "_args"})

    decision, cap = permissions.decide(
        spec, args, svc.settings.get("permissions"),
        bool(svc.settings.get("full_control")),
        read_private=ctx.read_private,
        autonomy=str(svc.settings.get("autonomy_level") or "standard"),
    )

    if decision == "block":
        _emit_tool("declined", error="blocked in Settings")
        _log(svc, mcp_name, args, cap, "block", "blocked")
        return {"ok": False, "error": permissions.blocked_message(cap)}

    if decision == "ask":
        if cap and cap in ctx.declined_caps:
            _emit_tool("declined", error="already declined in this request")
            _log(svc, mcp_name, args, cap, "ask", "denied", 0, "already declined in this request")
            return {"ok": False,
                    "error": "The user already said no to this kind of step in this request. Don't propose it again in "
                             "any form; tell the user it wasn't done."}
        if ctx.cancel_event is not None and ctx.cancel_event.is_set():
            _emit_tool("declined", error="cancelled")
            _log(svc, mcp_name, args, cap, "ask", "denied", None,
                 "cancelled before approval")
            return {"ok": False, "error": "Cancelled. Nothing was done."}
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        ctx.pending_confirmations[cid] = fut
        _emit_tool("awaiting_confirmation", detail=_json_args(args))
        try:
            approved = await _wait_approval(fut, ctx)
        finally:
            ctx.pending_confirmations.pop(cid, None)
        cancelled = bool(ctx.cancel_event is not None and ctx.cancel_event.is_set())
        if not approved:
            if cap and not cancelled:
                ctx.declined_caps.add(cap)
            _emit_tool("declined", error="cancelled" if cancelled else "user declined")
            _log(svc, mcp_name, args, cap, "ask", "denied")
            return {"ok": False,
                    "error": "Cancelled. Nothing was done." if cancelled else
                             "The user declined (or did not answer in time), so nothing was done. Do not retry unless asked."}

    _emit_tool("running")
    try:
        if ctx.run_tool is None:
            raise RuntimeError("MCP context has no tool runner configured.")
        result = await ctx.run_tool(spec, args)
    except Exception as e:  # noqa: BLE001
        error = scrub(str(e), svc.secrets())
        _emit_tool("failed", error=error)
        _log(svc, mcp_name, args, cap, decision, "failed", 0, error)
        return {"ok": False, "error": error}

    clean = scrub(result, svc.secrets())
    if _is_private_result(spec):
        _injection_check(spec, clean)
        ctx.read_private = True
    result_ok = 0 if isinstance(result, dict) and result.get("ok") is False else 1
    _log(svc, mcp_name, args, cap, decision, "allowed", result_ok)
    if ctx.on_tool_complete:
        try:
            ctx.on_tool_complete(spec, args, clean)
        except Exception:  # noqa: BLE001
            log.exception("mcp on_tool_complete failed")
    _emit_tool("done" if result_ok else "failed")
    clean = tag_result(spec, clean)
    return {"ok": True, "result": clean}


async def _wait_approval(fut: asyncio.Future, ctx: McpContext) -> bool:
    """Await the PermissionCard answer; the cancel_event aborts the wait."""
    if ctx.cancel_event is None:
        try:
            return await asyncio.wait_for(fut, APPROVAL_TIMEOUT_S)
        except asyncio.TimeoutError:
            return False
    waiter = asyncio.ensure_future(fut)
    canceller = asyncio.ensure_future(ctx.cancel_event.wait())
    done, pending = await asyncio.wait([waiter, canceller],
                                       return_when=asyncio.FIRST_COMPLETED)
    for t in pending:
        t.cancel()
    if fut.done() and not fut.cancelled():
        return bool(fut.result())
    return False
