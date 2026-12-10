"""Tool surface policy for the JARVIS MCP bridge (K1.2).

This module is the single authoritative place that decides:
  1. Which built-in JARVIS tools are reachable via MCP.
  2. How connector tools (MCP servers the user added) are exposed.
  3. What metadata a Kiro model sees for each tool.

Built-in policy (overrides imports from tools.py):
  EXCLUDED_BUILTIN - tools that must never appear in the MCP surface:
    * set_plan        — JARVIS Task-panel concept; Kiro has no task object
    * hand_off_code   — Kiro IS the coding agent; no delegation loop
    * ask_agent       — same loop concern for generic sub-agents
  All other TOOLS entries are exposed; the permission engine (not this
  list) decides what each call may do at execution time.

Connector policy:
  Connector tools ARE exposed so the Kiro harness can read Slack threads,
  query Notion, etc. — the user deliberately added those connectors.
  Write-capable connector tools map to the "connectors" capability (MEDIUM);
  read-only map to None (allow always). The permission engine handles both.
"""
from __future__ import annotations

from ..tools import TOOLS, ToolSpec

# ── Built-in tool exclusions ──────────────────────────────────────────────
EXCLUDED_BUILTIN: frozenset[str] = frozenset({
    "set_plan",       # JARVIS Task-panel concept
    "hand_off_code",  # loop: Kiro IS the coding agent
    "ask_agent",      # loop: Kiro IS the agent
})

PREFIX = "jarvis_"


def _build_index() -> dict[str, ToolSpec]:
    idx: dict[str, ToolSpec] = {}
    for spec in TOOLS:
        if spec.name not in EXCLUDED_BUILTIN:
            idx[PREFIX + spec.name] = spec
    return idx


_BUILTIN_INDEX: dict[str, ToolSpec] = _build_index()


# ── Public interface (delegating to tools.py for backward compat) ─────────

def exposed_specs() -> list[ToolSpec]:
    """All exposed built-in ToolSpecs in TOOLS registry order."""
    return list(_BUILTIN_INDEX.values())


def mcp_tool_list(connector_specs: list[ToolSpec] | None = None) -> list[dict]:
    """MCP tools/list payload.  Optionally includes dynamic connector tools."""
    out = []
    for mcp_name, spec in _BUILTIN_INDEX.items():
        out.append({"name": mcp_name, "description": spec.description,
                    "inputSchema": spec.parameters})
    for spec in (connector_specs or []):
        out.append({"name": PREFIX + spec.name,
                    "description": spec.description,
                    "inputSchema": spec.parameters})
    return out


def spec_for(mcp_name: str, connector_specs: list[ToolSpec] | None = None) -> ToolSpec | None:
    """ToolSpec for an MCP name, checking built-ins then connectors."""
    if mcp_name in _BUILTIN_INDEX:
        return _BUILTIN_INDEX[mcp_name]
    if connector_specs:
        bare = mcp_name[len(PREFIX):] if mcp_name.startswith(PREFIX) else mcp_name
        for s in connector_specs:
            if s.name == bare:
                return s
    return None


def registry_name(mcp_name: str) -> str:
    """Strip the jarvis_ prefix to get the JARVIS registry name."""
    return mcp_name[len(PREFIX):] if mcp_name.startswith(PREFIX) else mcp_name


def coverage_report() -> dict:
    """How many TOOLS are exposed vs excluded vs total."""
    total = len(TOOLS)
    excluded = len([s for s in TOOLS if s.name in EXCLUDED_BUILTIN])
    exposed = len(_BUILTIN_INDEX)
    return {"total": total, "exposed": exposed, "excluded": excluded,
            "excluded_names": sorted(EXCLUDED_BUILTIN)}
