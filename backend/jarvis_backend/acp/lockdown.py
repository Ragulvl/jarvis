"""K2.3 — JARVIS Kiro lockdown (agent-profile approach).

The lockdown is implemented as a dedicated Kiro agent profile:
  ~/.kiro/agents/jarvis.json

That file is scoped to Kiro sessions that explicitly select the "jarvis"
agent. The user's global ~/.kiro/settings/permissions.yaml is NEVER
read, modified, or deleted. The user's normal Kiro IDE session is
completely unaffected.

Agent selection is done by setting chat.defaultAgent = "jarvis" in the
kiro-cli settings before ACP is spawned, and clearing it on disconnect.
The setting lives in the kiro-cli SQLite database, not in any YAML file.

Security model: the agent profile denies shell, fs_read, fs_write,
power, skill, and all MCP servers except the JARVIS bridge. The
deny-overrides rule in Kiro's permission engine ensures these denials
hold even if the session also carries allow rules from other scopes.
JARVIS's Python permission engine remains the authoritative gatekeeper
for every tool execution.
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
from pathlib import Path

log = logging.getLogger("jarvis.acp.lockdown")

AGENTS_DIR = Path.home() / ".kiro" / "agents"
PROFILE_PATH = AGENTS_DIR / "jarvis.json"

PROFILE = {
    "name": "jarvis",
    "description": "JARVIS desktop AI — restricted to JARVIS MCP tools only",
    "prompt": (
        "You are JARVIS, an intelligent personal desktop assistant. "
        "All computer-control actions run through the JARVIS MCP server. "
        "Never attempt built-in shell, filesystem, or web tools directly "
        "— the JARVIS MCP bridge handles everything through its own permission engine."
    ),
    "tools": ["@jarvis"],
    "includeMcpJson": False,
    "includePowers": False,
    "permissions": {
        "rules": [
            {"capability": "shell",      "effect": "deny"},
            {"capability": "fs_write",   "effect": "deny"},
            {"capability": "fs_read",    "effect": "deny"},
            {"capability": "power",      "effect": "deny"},
            {"capability": "skill",      "effect": "deny"},
            {"capability": "web_fetch",  "effect": "deny"},
            {"capability": "web_search", "effect": "deny"},
            {"capability": "subagent",   "effect": "deny"},
            {"capability": "mcp",        "effect": "allow"},
        ]
    },
}


def install() -> None:
    """Write the JARVIS agent profile. Never touches permissions.yaml."""
    AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    PROFILE_PATH.write_text(
        json.dumps(PROFILE, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    log.info("jarvis agent profile written to %s", PROFILE_PATH)


def restore() -> None:
    """Remove the agent profile on disconnect. Never touches permissions.yaml."""
    if PROFILE_PATH.exists() and _is_jarvis_profile(PROFILE_PATH):
        PROFILE_PATH.unlink()
        log.info("jarvis agent profile removed")


def verify() -> bool:
    """Return True when the JARVIS agent profile is installed and correct."""
    if not PROFILE_PATH.exists():
        return False
    try:
        p = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
        return (
            p.get("name") == "jarvis"
            and not p.get("includeMcpJson", True)
            and "@jarvis" in (p.get("tools") or [])
        )
    except (OSError, ValueError):
        return False


def _is_jarvis_profile(path: Path) -> bool:
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("name") == "jarvis"
    except (OSError, ValueError):
        return False


def _run_kiro_settings(*args: str) -> subprocess.CompletedProcess[str] | None:
    kiro = _kiro_binary()
    if not kiro:
        return None
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(
        [kiro, *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        creationflags=flags,
    )


def _read_default_agent() -> str | None:
    """Read the current chat.defaultAgent; None if unset."""
    try:
        r = _run_kiro_settings("settings", "chat.defaultAgent")
        if r is None or r.returncode != 0:
            return None
        raw = r.stdout.strip()
        if not raw or raw.startswith("error:"):
            return None
        return raw.split(" (")[0]  # strip the (global)/(workspace) suffix
    except (OSError, subprocess.TimeoutExpired):
        return None


def set_default_agent(agent_name: str) -> str | None:
    """Set chat.defaultAgent, returning the PREVIOUS value for safe restore.
    Returns None when the previous value was unset.
    """
    previous = _read_default_agent()
    try:
        _run_kiro_settings("settings", "chat.defaultAgent", agent_name)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return previous


def restore_default_agent(previous: str | None) -> None:
    """Restore chat.defaultAgent to exactly the pre-JARVIS value.
    Pass the return value of set_default_agent() here on disconnect.
    previous=None means the key was originally unset: we delete it.
    """
    try:
        if previous is None:
            _run_kiro_settings("settings", "--delete", "chat.defaultAgent")
        else:
            _run_kiro_settings("settings", "chat.defaultAgent", previous)
    except (OSError, subprocess.TimeoutExpired):
        pass


def clear_default_agent() -> None:
    """Back-compat alias: unconditionally delete chat.defaultAgent.
    Prefer restore_default_agent() when the original value is known.
    """
    restore_default_agent(None)


def _kiro_binary() -> str | None:
    from .protocol import KIRO_BINARY
    p = Path(KIRO_BINARY)
    if p.is_file():
        return str(p)
    found = shutil.which("kiro-cli")
    return found


# Legacy API surface kept for compat; these never touched permissions.yaml.
def install_global_lockdown() -> None:   # no-op
    install()

def restore_global_lockdown() -> None:   # no-op
    restore()
