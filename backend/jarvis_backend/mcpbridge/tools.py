"""Backward-compatible re-export over `expose.py` (single authoritative MCP tool policy)."""
from __future__ import annotations

from .expose import (  # noqa: F401
    EXCLUDED_BUILTIN,
    PREFIX,
    coverage_report,
    exposed_specs,
    mcp_tool_list,
    registry_name,
    spec_for,
)

EXCLUDED = EXCLUDED_BUILTIN

__all__ = [
    "EXCLUDED",
    "EXCLUDED_BUILTIN",
    "PREFIX",
    "coverage_report",
    "exposed_specs",
    "mcp_tool_list",
    "registry_name",
    "spec_for",
]
