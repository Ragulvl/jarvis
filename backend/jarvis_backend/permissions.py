"""Per-action permissions: Allow, Ask or Block for each kind of thing JARVIS can do.

Every tool call is mapped to a capability (or to none, for harmless and read-only steps), and the user's
policy for that capability decides whether it runs, asks first, or is refused. A few capabilities are
locked to at least Ask: they can be blocked, never silently allowed. Anyone else's install starts with
every change on Ask; the owner's "Full control" turns the everyday ones to Allow in one go."""
from __future__ import annotations

import re
from typing import Any, Literal

from .tools import ToolSpec

# id -> (what the user sees, locked to at least Ask, risk tier)
CAPABILITIES: dict[str, tuple[str, bool, Literal["LOW", "MEDIUM", "HIGH"]]] = {
    "change_files": ("Create, edit, copy and move files", False, "MEDIUM"),
    "delete_files": ("Delete files (to the Recycle Bin, recoverable)", False, "MEDIUM"),
    "erase_data": ("Erase for good: delete commands, git reset/force-push, dropping tables", True, "HIGH"),
    "run_commands": ("Run commands in PowerShell", False, "MEDIUM"),
    "end_processes": ("Close apps and end processes", False, "MEDIUM"),
    "close_windows": ("Close windows", False, "MEDIUM"),
    "install_software": ("Install or uninstall software", True, "HIGH"),
    "system_changes": ("Change system settings: registry, services, network, start-up", True, "HIGH"),
    "power": ("Restart, shut down or sleep the PC", True, "HIGH"),
    "send_or_pay": ("Press Send, Pay, Buy, Post, Delete or Confirm in an app", True, "HIGH"),
    "see_screen": ("Look at and read the screen", False, "LOW"),
    "read_messages": ("Read Gmail and WhatsApp", False, "LOW"),
    "downloads": ("Download files", False, "LOW"),
    "location": ("Know where this PC is (for maps, directions and places near you)", False, "LOW"),
    "send_data_out": ("Send to a website after reading private data (files, mail, messages, the screen)", True, "HIGH"),
    "connectors": ("Act through connectors (Slack, Notion, GitHub...): reading is always allowed", False, "MEDIUM"),
    "automations": ("Create or delete automations (jobs JARVIS runs by itself on a schedule)", True, "HIGH"),
    "calendar": ("Add or delete calendar events", False, "MEDIUM"),
    "other_agents": ("Send requests to other AI agents", True, "HIGH"),
    "coding_agents": ("Hand coding jobs to Claude Code, OpenCode or OpenHands, which change files by themselves", True, "HIGH"),
}
# cap id -> LOW / MEDIUM / HIGH, so callers can look up a tier without unpacking tuples.
RISK_TIER: dict[str, Literal["LOW", "MEDIUM", "HIGH"]] = {cap: entry[2] for cap, entry in CAPABILITIES.items()}
POLICIES = ("allow", "ask", "block")
ALLOWED_BY_DEFAULT = frozenset({"see_screen", "read_messages", "downloads"})
# What "Full control" (the owner's own PC) allows without asking.
FULL_CONTROL = frozenset({"change_files", "delete_files", "run_commands", "end_processes", "close_windows", "location", "calendar"})

RISKY_CLICK = re.compile(
    r"\b(send|pay|payment|buy|purchase|order|checkout|check out|delete|remove|uninstall|erase|format|wipe|submit|post|publish|tweet|"
    r"transfer|withdraw|confirm|accept|agree|allow|grant|sign ?out|log ?out|shut ?down|restart|discard|unsubscribe|reset|install|"
    r"forward|reply all|empty trash|clear (all|history|data))\b", re.I)

# What a PowerShell command does, most serious first.
_COMMANDS: list[tuple[str, re.Pattern[str]]] = [
    ("power", re.compile(r"\b(restart-computer|stop-computer|shutdown(\.exe)?|logoff)\b", re.I)),
    ("install_software", re.compile(r"\b(winget|choco|scoop|msiexec|add-appxpackage|remove-appxpackage|install-package|"
                                    r"uninstall-package)\b|\buninstall\b", re.I)),
    ("system_changes", re.compile(r"\breg(\.exe)?\s+(add|delete|import)\b|\b(set-itemproperty|new-itemproperty|remove-itemproperty|"
                                  r"netsh|set-executionpolicy|stop-service|set-service|start-service|sc(\.exe)?\s+(config|delete|stop)|"
                                  r"schtasks|bcdedit|set-netfirewall\w*|new-netfirewall\w*)\b|\bdisable-\w+", re.I)),
    ("erase_data", re.compile(r"\b(remove-item|rm|rmdir|rd|del|erase|ri|clear-recyclebin|format-volume)\b|"
                              r"git\s+(push\b.*(\s-f\b|--force)|reset\s+--hard|clean\s+-[a-z]*f)|drop\s+(table|database)|truncate\s+table", re.I)),
    ("end_processes", re.compile(r"\b(stop-process|taskkill|kill)\b", re.I)),
]

# Tools that bring private data into the conversation, and tools that can carry it to an address the model chose. One of
# the second kind after one of the first, in the same request, is how a prompt injection would leak a file: it asks.
PRIVATE_READS = frozenset({"read_file", "read_document", "clipboard_get", "gmail_list", "gmail_open", "check_sent_email", "whatsapp_chats", "whatsapp_read",
                           "look_at_screen", "read_window", "screenshot", "find_controls", "recent_files", "recent_downloads",
                           "find_files", "list_folder", "stored_files", "my_location", "run_command", "list_processes",
                           "hardware_info", "search_everything", "app_items", "app_read", "deep_research"})
SENDS_OUT = frozenset({"call_api", "read_webpage", "download_file", "open_url", "web_open", "web_type", "web_click",
                       "web_search", "web_research", "deep_research", "type_text", "send_email", "ask_agent", "hand_off_code"})  # + connector actions
# (web_research / web_search / deep_research carry a model-composed query to the web; web_type / web_click / type_text
# put model-composed text into a page or app — after a private read, all of them are a possible leak, so they ask.)
_UPLOADS = re.compile(r"\b(invoke-webrequest|invoke-restmethod|iwr|irm|curl(\.exe)?|wget|net\.webclient|uploadstring|uploadfile|"
                      r"uploaddata|httpclient|bitsadmin|start-bitstransfer|ftp|scp|sftp|send-mailmessage)\b", re.I)

_SCREEN = frozenset({"look_at_screen", "screenshot", "read_window", "screen_click", "screen_drag", "click_text", "find_controls"})
_MESSAGES = frozenset({"gmail_list", "gmail_open", "check_sent_email", "whatsapp_chats", "whatsapp_read"})
_CHANGE_FILES = frozenset({"write_file", "edit_file", "create_folder", "move_path", "copy_path", "organize_folder", "create_document"})


def _near_me(name: str, args: dict[str, Any]) -> bool:
    where = str(args.get("near" if name == "maps_search" else "origin") or "me").strip().lower()
    return where in ("me", "here", "my location", "current location")


def capability(spec: ToolSpec, args: dict[str, Any]) -> str | None:
    """The kind of action a tool call is, or None when it needs no permission."""
    name = spec.name
    if spec.risk in ("connector", "connector_read"):  # a connector tool: reading needs no permission, changing does
        return None if spec.risk == "connector_read" else "connectors"
    if name == "screen_click" and RISKY_CLICK.search(str(args.get("target", ""))) or \
            name == "click_text" and RISKY_CLICK.search(str(args.get("text", ""))):
        return "send_or_pay"
    if name in _SCREEN or name == "type_into" or name == "screen_scroll" and args.get("over"):
        return "see_screen"
    if name in _MESSAGES:
        return "read_messages"
    if name == "download_file":
        return "downloads"
    if name == "my_location" or name in ("maps_search", "maps_directions") and _near_me(name, args):
        return "location"
    if name == "organize_folder":
        return None if args.get("dry_run", True) is not False else "change_files"  # a dry run only reports a plan
    if name in _CHANGE_FILES:
        return "change_files"
    if name == "delete_path":
        return "delete_files"
    if name == "empty_recycle_bin":
        return "erase_data"
    if name == "send_email":
        return "send_or_pay"
    if name in ("web_navigate", "web_reload"):
        return None
    if name in ("kill_process", "close_app"):
        return "end_processes"
    if name == "close_tab":
        return "close_windows"
    if name == "window_control":
        return "close_windows" if str(args.get("action", "")).lower() == "close" else None
    if name in ("create_automation", "delete_automation", "create_agent", "delete_agent", "create_workflow"):  # runs later, unattended: always asks first
        return "automations"
    if name == "calendar_add":  # google / outlook_web only open a filled-in page; the user saves it there
        return None if str(args.get("calendar") or "").lower() in ("google", "outlook_web") else "calendar"
    if name == "calendar_delete":
        return "calendar"
    if name == "ask_agent":
        return "other_agents"
    if name == "hand_off_code":
        return "coding_agents"
    if name in ("power", "sleep_pc"):
        return "power"
    if name == "autostart":
        return None if str(args.get("action", "status")).lower() == "status" else "system_changes"
    if name == "run_command":
        cmd = str(args.get("command", ""))
        return next((cap for cap, rx in _COMMANDS if rx.search(cmd)), "run_commands")
    if spec.risk in ("confirm", "danger"):
        return "system_changes"  # a risky tool not mapped above: treat it as seriously as possible
    return None


AUTONOMY_LEVELS = ("supervised", "standard", "full")  # Task 30: autonomy_level setting, user-only


def policy(cap: str, saved: dict[str, str] | None, full_control: bool, autonomy: str = "standard") -> str:
    """allow, ask or block for one capability. autonomy (Task 30): "supervised" prompts for every mapped
    capability (a block stays a block); "standard" is the usual behaviour; "full" allows what the owner's
    Full control would. Locked capabilities are never "allow" at any level."""
    locked_tier = CAPABILITIES.get(cap, ("", True, "HIGH"))
    locked, tier = locked_tier[1], locked_tier[2]
    if autonomy not in AUTONOMY_LEVELS:
        autonomy = "standard"
    chosen = (saved or {}).get(cap)
    if autonomy == "supervised":
        return "block" if chosen == "block" else "ask"  # every mapped capability asks; nothing runs silently
    effective_full = full_control or (autonomy == "full")
    if chosen not in POLICIES:
        chosen = "allow" if cap in ALLOWED_BY_DEFAULT or (effective_full and cap in FULL_CONTROL) else "ask"
    if locked and chosen == "allow":
        return "ask"  # a locked capability can be blocked, never silently allowed, at any autonomy level
    if autonomy == "full" and tier == "HIGH" and chosen == "allow":
        return "ask"  # high risk always prompts, even with full autonomy
    return chosen


def decide(spec: ToolSpec, args: dict[str, Any], saved: dict[str, str] | None = None, full_control: bool = False,
           read_private: bool = False, *, autonomy: str = "standard") -> tuple[str, str | None]:
    """(allow | ask | block, capability) for one tool call. read_private: private data was read earlier in this request.
    autonomy (Task 30): "supervised"|"standard"|"full" — threaded from settings.autonomy_level."""
    cap = capability(spec, args)
    web_calendar = spec.name == "calendar_add" and str(args.get("calendar") or "").lower() in ("google", "outlook_web")
    if read_private and (spec.name in SENDS_OUT or spec.risk == "connector" or web_calendar or
                         spec.name == "run_command" and _UPLOADS.search(str(args.get("command", "")))):
        cap = "send_data_out"
    if cap is None:
        return "allow", None
    return policy(cap, saved, full_control, autonomy), cap


def overview(saved: dict[str, str] | None, full_control: bool, autonomy: str = "standard") -> list[dict[str, Any]]:
    """Every capability with its current policy, for Settings."""
    return [{"id": cap, "label": label, "locked": locked, "risk_tier": tier, "policy": policy(cap, saved, full_control, autonomy)}
            for cap, (label, locked, tier) in CAPABILITIES.items()]


def blocked_message(cap: str) -> str:
    return (f"Blocked in Settings > Permissions ({CAPABILITIES[cap][0]}), so nothing was done. "
            "Tell the user they can change it there.")
