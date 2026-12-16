"""Native speech-to-speech with Gemini Live.

The agent streams the microphone here (16 kHz PCM); this relays it to a Gemini Live session and sends
the spoken reply (24 kHz PCM) back to the agent's speakers as it arrives. Gemini hears the user
directly, answers in its own voice and can call JARVIS's tools. JARVIS is not cut off by whatever the
microphone picks up while it talks (Google's NO_INTERRUPTION mode, and the agent sends silence meanwhile);
saying "Hey JARVIS" over it stops it (barge()). Both sides are transcribed, and every finished exchange is
saved as a normal conversation. A session opened within CONTINUE_S of the last exchange continues that
conversation, so a pause or an interruption does not start a new one.

A session opens on the wake word or push-to-talk and closes after IDLE_S of quiet, or when the user
says something like "that's all". With an opening message (the start-up briefing) JARVIS speaks first.
It talks to Google directly with the saved Gemini key. If Google drops the connection mid-conversation, it reconnects and resumes
the same conversation with a session-resumption handle, and asks JARVIS to finish a cut-off reply.
If the line is too slow for live audio (a reply arrives slower than it plays, or the connection drops twice),
the session ends and on_slow is called, so JARVIS can carry on with the offline voice instead."""
from __future__ import annotations

import asyncio
import base64
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
import logging
import os
from pathlib import Path
import re
import struct
import time
import uuid
import wave
from typing import Any, Awaitable, Callable

from jarvis_common import paths as common_paths, voice_trace

log = logging.getLogger("jarvis.live")

GOOGLE_LIVE_BASE_URL = "https://generativelanguage.googleapis.com"
LIVE_API_VERSION = "v1beta"
LIVE_API_VERSIONS = ("v1beta", "v1alpha")
MODELS = (
    "gemini-3.1-flash-live-preview",
    "gemini-2.5-flash-native-audio-preview-12-2025",
    "gemini-2.5-flash-native-audio-latest",
    "gemini-2.5-flash-native-audio-preview-09-2025",
)
LIVE_MISSING_KEY_MSG = "Live voice requires a Gemini API key in Settings -> AI & models"


def wake_opening_prompt(address: str = "sir") -> str:
    """Short wake-word opening cue so Gemini greets briefly once WebView2 audio attaches."""
    who = (address or "sir").strip() or "sir"
    return (
        f"[The user just called you by name ('Hey JARVIS') to wake you up. Reply immediately in 2-4 natural spoken words — "
        f"vary casually across short replies like 'Yes, {who}?', 'Hmm? Yes, {who}.', 'Right here, {who}.', "
        f"'Go ahead, {who}.' — and then wait silently for their request.]"
    )


WAKE_OPENING_PROMPT = wake_opening_prompt()
VOICE = "Charon"  # a deep, composed male voice
IDLE_S = 120.0  # 2 minutes of total silence before auto-sleeping an idle Live session (default; configurable 30..1800s)
RECONNECTS = 5  # bounded consecutive reconnect attempts without a healthy completed turn
MIC_QUEUE_MAX_FRAMES = 25  # 500 ms drop-oldest ring buffer at 20 ms/frame
CONTINUE_S = 10 * 60  # a new session within this long of the last exchange carries on that conversation
SLOW_CHECK_S = 4.0  # how long into an active audio burst before judging whether audio keeps up
SLOW_RATIO = 0.55  # only flag sustained severe audio starvation, never short bursts or pauses
BYTES_PER_S = 48000  # Gemini's 24 kHz 16-bit mono
DEBUG_WAV_MAX_BYTES = 16000 * 2 * 15  # 15 seconds rolling buffer at 16 kHz mono int16
STALL_S = 10.0  # mid-reply with nothing from Google this long: treat connection as dead and reconnect
_BYE_PHRASES = (
    r"that'?s all|that will be all|that'?ll be all|goodbye|good night|bye jarvis|stop listening|"
    r"thank you,?\s*that'?s it|end call|end this call|end the call|hang up|go to sleep|"
    r"stand\s*by|be silent|stay silent|nothing for now|that'?s it for now"
)
_BYE_PREFIX = (
    r"(?:ok(?:ay)?|alright|all right|no|nope|nah|yes|yeah|yep|well|so|please|jarvis|"
    r"thanks|thank you|there(?:'s| is)|you can|can you|could you|would you|will you|"
    r"i\s+(?:just\s+)?want(?:ed)?\s+(?:you\s+)?to)"
)
_BYE_SUFFIX = (
    r"(?:please|now|for now|for a (?:bit|moment|while)|today|jarvis|sir|alright|all right|"
    r"thanks|thank you|have a (?:good|nice|pleasant) (?:night|evening|day)|"
    r"until (?:i |you )?(?:need|call|ask|summon|speak)[^.!?,;]*)"
)
_BYE = re.compile(
    rf"(?:^|[.!?,;]\s*)(?:{_BYE_PREFIX}[,\s]+)*"
    rf"(?:{_BYE_PHRASES})"
    rf"(?:(?:[,\s]+|[.!?]\s*){_BYE_SUFFIX})*\s*[.!?]*\s*$",
    re.I,
)
_REPLY_ACK = (
    r"(?:very well|understood|of course|certainly|alright|all right|okay|sure|roger|"
    r"no problem(?: at all)?|i(?:'ll| will| shall| am|'m)(?:\s+(?:be|remain|stay|go))?)"
)
_REPLY_CORE = (
    r"(?:silently\s+)?standing\s*by|going silent|staying silent|remaining silent|"
    r"(?:be|remain|stay|go)\s+(?:silent|quiet)(?:\s+(?:now|for now|until[^.!?]*))?|"
    r"silent(?:\s+(?:now|for now|until[^.!?]*))?|"
    r"ending (?:the|this) call|signing off|going to sleep"
)
_REPLY_TRAIL = (
    r"(?:sir|now|for now|naturally|again|until\s+[^.!?]+|"
    r"(?:just|simply)\s+say\s+the\s+word|"
    r"(?:let me know|call me|say the word|summon me|speak up|reach out)\s+(?:if|when|whenever)\s+[^.!?]+|"
    r"whenever\s+you\s+need\s+me|"
    r"have\s+a\s+(?:good|pleasant|great|lovely)\s+(?:night|evening|day|rest of[^.!?]*))"
)
_REPLY_BYE = re.compile(
    rf"^(?:(?:{_REPLY_ACK}|sir)[.,!?\s]+)*"
    rf"(?:{_REPLY_CORE})"
    rf"(?:(?:[,;\s]+|[.!?]\s*){_REPLY_TRAIL})*\s*[.!?]*\s*$",
    re.I,
)
_STAND_DOWN_QUESTION_RE = re.compile(r"^\s*(?:what|why|how|when|where|who|tell me|explain|describe)\b", re.I)
_INTERRUPT = re.compile(r"^\s*(?:(?:please|jarvis)[,\s]+)*(stop(?:\s+it)?|wait|hold on|cancel|never\s*mind|shut up|be quiet|be silent|silence|quiet)(?:\s+(?:talking|speaking|now|please|that|jarvis))*\s*[.!?]*\s*$", re.I)
_INTERRUPT_TAIL = re.compile(r"(?:^|[.!?,]\s*)(?:(?:please|jarvis)[,\s]+)*(stop(?:\s+it)?|wait|hold on|cancel|never\s*mind|shut up|be quiet|be silent|silence|quiet)(?:\s+(?:talking|speaking|now|please|that|jarvis))*\s*[.!?]*\s*$", re.I)


def _should_stand_down(user: str, reply: str = "") -> bool:
    user_txt = (user or "").strip()
    if _BYE.search(user_txt):
        return True
    user_words = re.findall(r"[a-z0-9']+", user_txt.lower())
    reply_txt = (reply or "").strip()
    reply_words = re.findall(r"[a-z0-9']+", reply_txt.lower())
    if (
        1 <= len(user_words) <= 8
        and 1 <= len(reply_words) <= 22
        and not _STAND_DOWN_QUESTION_RE.match(user_txt)
    ):
        return bool(_REPLY_BYE.search(reply_txt))
    return False


def _matches_interrupt(text: str) -> bool:
    return bool(_INTERRUPT.match(text) or _INTERRUPT_TAIL.search(text))


class _Reconnect(Exception):
    """Internal signal to recycle and resume the Live session cleanly."""


class LiveError(Exception):
    pass


class SlowLine(LiveError):
    """The connection cannot carry live audio in real time."""


class VoiceState(str, Enum):
    IDLE = "IDLE"
    CONNECTING = "CONNECTING"
    LISTENING = "LISTENING"
    THINKING = "THINKING"
    WORKING = "WORKING"
    AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
    SPEAKING = "SPEAKING"
    FLUSHING = "FLUSHING"
    RECONNECTING = "RECONNECTING"
    STOPPING = "STOPPING"


INTERRUPT_SOURCES = (
    "agent_barge_in",
    "gemini_server_vad",
    "spoken_stop_word",
    "ui_stop",
    "ui_interrupt",
    "emergency_stop",
)


@dataclass
class VoiceSessionFSM:
    """Single authoritative voice state machine carrying (session_id, turn_id, epoch)."""

    session_id: str = ""
    turn_id: int = 1
    epoch: int = 0
    state: VoiceState = VoiceState.IDLE
    barged: bool = False
    barge_at: float = 0.0
    last_interrupt_source: str = ""
    awaiting_confirm: bool = False
    last_user_transcript: str = ""
    transcript_seq: int = 0
    recent_user_transcripts: list[str] = field(default_factory=list)
    task_grants: dict[str, dict[str, Any]] = field(default_factory=dict)
    greeted_session: bool = False

    def reset(self, session_id: str, *, preserve_greeted: bool = True) -> None:
        self.session_id = session_id
        self.turn_id = 1
        self.epoch = 0
        self.state = VoiceState.IDLE
        self.barged = False
        self.barge_at = 0.0
        self.last_interrupt_source = ""
        self.awaiting_confirm = False
        self.last_user_transcript = ""
        self.transcript_seq = 0
        self.recent_user_transcripts = []
        self.task_grants.clear()
        if not preserve_greeted:
            self.greeted_session = False

    def note_user_transcript(self, text: str) -> None:
        cleaned = (text or "").strip()
        prev = self.last_user_transcript
        self.last_user_transcript = cleaned
        if cleaned and cleaned != prev:
            self.transcript_seq += 1
        if not cleaned:
            return
        if not self.recent_user_transcripts or self.recent_user_transcripts[-1] != cleaned:
            self.recent_user_transcripts.append(cleaned)
            if len(self.recent_user_transcripts) > 6:
                del self.recent_user_transcripts[:-6]

    def grant_task(self, cap: str, *, target_scope: str = "", ttl_s: float = 60.0) -> None:
        if not cap:
            return
        key = f"{cap}:{target_scope}"
        self.task_grants[key] = {
            "cap": cap,
            "scope": target_scope,
            "expires_at": time.monotonic() + max(5.0, float(ttl_s)),
        }

    def has_task_grant(self, cap: str, *, target_scope: str = "") -> bool:
        if not cap or not self.task_grants:
            return False
        now = time.monotonic()
        expired = [k for k, v in self.task_grants.items() if now > float(v.get("expires_at", 0.0))]
        for k in expired:
            self.task_grants.pop(k, None)
        return (f"{cap}:{target_scope}" in self.task_grants) or (f"{cap}:" in self.task_grants)

    def clear_task_grants(self) -> None:
        self.task_grants.clear()

    def transition(
        self,
        to_state: VoiceState,
        *,
        reason: str = "",
        source: str = "",
        bump_epoch: bool = False,
        next_turn: bool = False,
        trace_fn: Callable[..., None] | None = None,
    ) -> tuple[VoiceState, VoiceState]:
        prev = self.state
        if next_turn:
            self.turn_id += 1
        if bump_epoch:
            self.epoch += 1
        if source:
            self.last_interrupt_source = source
        self.state = to_state
        if trace_fn is not None:
            trace_fn(
                "fsm_transition",
                turn_id=self.turn_id,
                from_state=prev.value,
                to_state=to_state.value,
                reason=reason,
                source=source,
                epoch=self.epoch,
            )
        return prev, to_state


def _scrub_secret(text: str, secret: str) -> str:
    if not text:
        return text
    out = re.sub(r"([?&]key=)[^&\s\"']+", r"\1***", text)
    if secret and len(secret) >= 4:
        out = out.replace(secret, "***")
    return out


def _is_auth_error(err: Exception) -> bool:
    msg = str(err).lower()
    return any(tok in msg for tok in (
        "401", "403", "api_key_invalid", "api key not valid", "permission_denied", "unauthenticated"
    ))


def _is_not_found_error(err: Exception) -> bool:
    msg = str(err).lower()
    return any(tok in msg for tok in (
        "404", "not found", "is not supported for bidigeneratecontent"
    ))


def _is_version_fallback_error(err: Exception) -> bool:
    msg = str(err).lower()
    return _is_not_found_error(err) or "1008" in msg or "policy violation" in msg


def _extract_close_code(err: Any) -> int | None:
    if err is None:
        return None
    for attr in ("code", "rcvd_then_sent", "status_code"):
        val = getattr(err, attr, None)
        if isinstance(val, int) and val >= 100:
            return val
    m = re.search(r"\b(10\d\d|4\d\d\d)\b", str(err))
    return int(m.group(1)) if m else None


def _is_live_model_name(name: str) -> bool:
    low = name.lower()
    return "native-audio" in low or "live" in low


SIDE_EFFECT_LIVE_TOOLS = frozenset({
    "open_url", "web_open", "web_navigate", "web_search", "open_app", "close_app", "close_tab",
    "window_control", "open_settings", "kill_process", "delete_path", "empty_recycle_bin", "move_path",
    "copy_path", "write_file", "edit_file", "run_command", "run_sandboxed",
    "sleep_pc", "lock_screen", "power", "send_email", "gmail_send", "whatsapp_send",
    "calendar_add", "type_into", "type_text", "press_keys",
    "my_location", "maps_search", "maps_directions",
})
DESTRUCTIVE_OR_EXTERNAL_LIVE_TOOLS = frozenset({
    "delete_path", "empty_recycle_bin", "send_email", "move_path", "kill_process", "run_command", "power", "sleep_pc",
})
_SPOKEN_YES_RE = re.compile(
    r"\b(yes|yeah|yep|yup|sure|do it|go ahead|go for it|proceed|confirm(?:ed)?|"
    r"send it|delete it|remove it|both|all of them|haan|han|okay|ok|please do|absolutely)\b",
    re.I,
)
_SPOKEN_NO_RE = re.compile(
    r"\b(no|nope|nah|don'?t|do not|stop|cancel|skip|keep|wait|nahi|mat|never ?mind)\b",
    re.I,
)


def classify_spoken_confirmation(text: str) -> str:
    """Classify a voice confirmation utterance cleanly as 'yes', 'no', or 'unclear'."""
    raw = (text or "").strip()
    if not raw:
        return "unclear"
    norm = re.sub(r"[^\w\s']", " ", raw.lower())
    norm = re.sub(r"\s+", " ", norm).strip()
    if not norm:
        return "unclear"
    if _SPOKEN_NO_RE.search(norm):
        return "no"
    if _SPOKEN_YES_RE.search(norm):
        return "yes"
    return "unclear"
_LOCATION_INTENT_WORDS = frozenset({
    "where", "location", "weather", "temperature", "forecast", "near", "nearby",
    "around", "city", "area", "place", "places", "restaurant", "cafe", "hospital",
    "shop", "map", "maps", "direction", "directions", "route", "distance",
    "traffic", "here", "local", "locate", "timezone",
})
_SYSTEM_STATUS_INTENT_WORDS = frozenset({
    "system", "status", "health", "report", "spec", "specs", "hardware",
    "cpu", "processor", "ram", "memory", "disk", "drive", "storage", "space",
    "battery", "charge", "charging", "network", "wifi", "internet", "uptime",
    "process", "processes", "task", "tasks", "running", "load", "usage",
    "performance", "slow", "lag", "lagging", "sluggish", "hot", "warm",
    "temperature", "temp", "fan", "resource", "resources", "laptop", "pc", "computer",
})
_FILLER_WORDS = frozenset({"uh", "um", "hmm", "hm", "ah", "er", "oh", "eh", "huh", "sir", "jarvis", "hey", "ok", "okay"})
_CONFIRM_WORDS = frozenset({"yes", "yeah", "yep", "yup", "sure", "confirm", "proceed", "ahead", "no", "nope", "cancel", "stop", "abort"})
_DEICTIC_WORDS = frozenset({"this", "that", "it", "tab", "window", "page", "browser", "app", "one", "newly", "opened", "previous", "last", "back", "revert", "undo", "fullscreen", "screen", "screenshot"})
_CLOSE_VERBS = frozenset({"close", "shut", "exit", "quit", "kill", "remove", "end", "tab", "window", "browser", "app"})
_ACTION_INTENT_WORDS = frozenset({
    "open", "launch", "start", "run", "execute", "close", "shut", "exit", "quit",
    "kill", "terminate", "end", "delete", "remove", "erase", "trash", "bin",
    "recycle", "clean", "empty", "move", "copy", "write", "edit", "save", "create",
    "send", "email", "mail", "gmail", "whatsapp", "message", "calendar", "schedule",
    "remind", "book", "type", "press", "paste", "search", "google", "find", "look",
    "lookup", "browse", "navigate", "reload", "refresh", "sleep", "lock", "shutdown",
    "restart", "reboot", "hibernate", "power", "minimize", "maximize", "restore",
    "focus", "switch", "window", "tab", "fullscreen", "revert", "undo", "settings",
    "screenshot", "snap", "mute", "unmute", "play", "pause", "volume", "brightness",
})
_GENERIC_URL_TOKENS = frozenset({"www", "com", "org", "net", "io", "in", "co", "uk", "us", "ai", "app", "dev", "gov", "edu", "http", "https"})
_TARGET_ALIASES: dict[str, tuple[str, ...]] = {
    "taskmgr": ("task", "manager"),
    "calc": ("calc", "calculator"),
    "mspaint": ("paint",),
    "notepad": ("notepad", "note"),
    "wt": ("terminal", "windows"),
    "cmd": ("command", "prompt", "cmd"),
    "powershell": ("powershell", "shell", "terminal"),
    "msedge": ("edge",),
    "explorer": ("explorer", "files", "folder"),
}


def check_live_tool_grounding(
    tool_name: str,
    args: dict[str, Any] | None,
    current_transcript: str,
    recent_transcripts: tuple[str, ...] | list[str] = (),
    *,
    awaiting_confirm: bool = False,
) -> dict[str, Any] | None:
    """Return a structured block payload if a side-effecting Live tool call lacks grounded voice intent."""
    tname = str(tool_name or "").strip()
    cur = (current_transcript or "").strip()
    if tname == "system_status":
        cur_words = set(re.findall(r"[a-z0-9']+", cur.lower()))
        if not (cur_words & _SYSTEM_STATUS_INTENT_WORDS):
            return {
                "ok": False,
                "blocked": True,
                "reason": "ungrounded_system_status",
                "tool": tname,
                "transcript": cur,
                "error": "The user did not ask for CPU, RAM, or system metrics. Do NOT call system_status or mention memory, CPU, or warning states unprompted.",
            }
        return None
    if tname not in SIDE_EFFECT_LIVE_TOOLS:
        return None
    args = args or {}

    def _block(reason: str, detail: str) -> dict[str, Any]:
        return {
            "ok": False,
            "blocked": True,
            "reason": reason,
            "tool": tname,
            "transcript": cur,
            "error": f"{detail} Ask the user briefly in English to repeat or clarify what they want.",
        }

    words = re.findall(r"[a-z0-9']+", cur.lower())
    if awaiting_confirm:
        verdict = classify_spoken_confirmation(cur)
        if verdict in ("yes", "no"):
            return None
        if tname in DESTRUCTIVE_OR_EXTERNAL_LIVE_TOOLS or cur:
            return {
                "ok": False,
                "blocked": True,
                "needs_clarification": True,
                "needs_confirmation": True,
                "deleted": False,
                "sent": False,
                "reason": "unclear_confirmation",
                "tool": tname,
                "transcript": cur,
                "error": (
                    f"I heard '{cur}' while waiting for confirmation, which is not a clear yes or no. "
                    "Nothing was done. Ask once clearly: say yes to proceed or no to skip."
                ),
            }
    if not cur:
        return _block("empty_transcript", "No clear user speech was heard before that action.")
    if re.fullmatch(r"[\d\W_]+", cur):
        return _block("numeric_or_unintelligible_fragment", f"Heard only '{cur}', which is too unclear to trigger an action.")
    meaningful = [w for w in words if w not in _FILLER_WORDS]
    if not meaningful:
        return _block("filler_only_fragment", f"Heard only filler '{cur}', not a clear command.")
    if len(meaningful) == 1 and len(meaningful[0]) < 5 and meaningful[0] not in _DEICTIC_WORDS:
        return _block("ambiguous_short_fragment", f"Heard only '{cur}', which is too short and ambiguous to act on.")

    transcript_alnum = re.sub(r"[^a-z0-9]", "", cur.lower())
    context_text = " ".join([cur, *[str(x) for x in (recent_transcripts or ())[-2:]]]).lower()
    context_alnum = re.sub(r"[^a-z0-9]", "", context_text)

    if tname == "delete_path":
        raw_path = str(args.get("path") or "").strip().lower().replace("\\", "/").rsplit("/", 1)[-1]
        stem = raw_path.rsplit(".", 1)[0] if "." in raw_path else raw_path
        path_tokens = [tok for tok in re.split(r"[^a-z0-9]+", stem) if len(tok) >= 3]
        delete_verbs = {"delete", "remove", "erase", "trash", "bin", "recycle", "clean", "uninstall", "installer", "installers", "both", "all"}
        ctx_words = set(re.findall(r"[a-z0-9']+", context_text))
        if not (ctx_words & delete_verbs) and not any(tok in context_alnum for tok in path_tokens):
            return {
                "ok": False,
                "blocked": True,
                "deleted": False,
                "reason": "ungrounded_delete",
                "tool": tname,
                "transcript": cur,
                "error": f"Speech '{cur}' did not clearly mention '{raw_path}' or ask to delete anything. Ask clearly before deleting.",
            }

    if tname == "empty_recycle_bin":
        ctx_words = set(re.findall(r"[a-z0-9']+", context_text))
        if not (ctx_words & {"recycle", "bin", "trash", "empty"}):
            return _block("ungrounded_target", f"Speech '{cur}' did not ask to empty the Recycle Bin.")

    if tname == "send_email":
        ctx_words = set(re.findall(r"[a-z0-9']+", context_text))
        recip = str(args.get("to") or "").strip().lower()
        local = recip.split("@", 1)[0] if "@" in recip else ""
        if not (ctx_words & {"email", "mail", "gmail", "send", "message"}) and (not local or local not in context_alnum):
            return {
                "ok": False,
                "blocked": True,
                "sent": False,
                "reason": "ungrounded_target",
                "tool": tname,
                "transcript": cur,
                "error": f"Speech '{cur}' did not ask to send an email.",
            }

    if tname in ("open_url", "web_open", "web_navigate"):
        url = str(args.get("url") or "").strip()
        host = re.sub(r"^https?://", "", url, flags=re.I).split("/", 1)[0].split(":", 1)[0].lower()
        host_tokens = [tok for tok in re.split(r"[^a-z0-9]+", host) if len(tok) >= 3 and tok not in _GENERIC_URL_TOKENS]
        has_host_match = any(tok in context_alnum for tok in host_tokens) or (len(host.replace(".", "")) >= 4 and host.replace(".", "") in context_alnum)
        url_path_tokens = [tok for tok in re.split(r"[^a-z0-9]+", url.lower()) if len(tok) >= 4 and tok not in _GENERIC_URL_TOKENS]
        has_path_match = any(tok in context_alnum for tok in url_path_tokens)
        has_deictic = any(tok in words for tok in ("url", "link", "site", "website", "page", "that", "it", "sent", "gmail", "inbox"))
        if host_tokens and not (has_host_match or has_path_match or has_deictic):
            return _block("ungrounded_target", f"Speech '{cur}' does not mention '{host}'.")

    if tname in ("open_app", "open_settings"):
        raw_target = str(args.get("name") or args.get("app") or args.get("page") or "").strip().lower()
        if "outlook" in raw_target and "gmail" in context_text and "outlook" not in context_text:
            return _block("ungrounded_target", "User asked for Gmail; use send_email instead of opening Outlook.")
        target_words = [tok for tok in re.split(r"[^a-z0-9]+", raw_target) if len(tok) >= 2]
        expanded: list[str] = list(target_words)
        for tw in target_words:
            expanded.extend(_TARGET_ALIASES.get(tw, ()))
        if tname == "open_settings":
            expanded.append("setting")
        if expanded:
            matched = any(
                (tok in context_alnum) or (len(tok) >= 4 and tok[:4] in context_alnum)
                for tok in expanded
                if len(tok) >= 3
            )
            if not matched and not any(tok in words for tok in ("this", "that", "it", "settings")):
                return _block("ungrounded_target", f"Speech '{cur}' does not match opening '{raw_target}'.")

    if tname == "web_search":
        q = str(args.get("query") or "").strip().lower()
        q_tokens = [tok for tok in re.split(r"[^a-z0-9]+", q) if len(tok) >= 3 and tok not in _FILLER_WORDS]
        if q_tokens and not any(tok in context_alnum for tok in q_tokens) and not any(tok in words for tok in ("search", "google", "youtube", "find", "look")):
            return _block("ungrounded_target", f"Speech '{cur}' does not match searching for '{q}'.")

    if tname in ("close_app", "close_tab"):
        raw_target = str(args.get("name") or args.get("browser") or args.get("title") or "").strip().lower()
        t_tokens = [tok for tok in re.split(r"[^a-z0-9]+", raw_target) if len(tok) >= 3]
        if not any(w in _CLOSE_VERBS for w in words) and not any(tok in transcript_alnum for tok in t_tokens):
            return _block("ungrounded_target", f"Speech '{cur}' does not clearly ask to close an app or tab.")

    if tname in ("my_location", "maps_search", "maps_directions"):
        all_words = set(re.findall(r"[a-z0-9']+", context_text))
        if not (all_words & _LOCATION_INTENT_WORDS):
            return _block("ungrounded_location_access", f"Speech '{cur}' did not ask for location, weather, or directions.")

    if len(meaningful) <= 2:
        if tname in ("my_location", "maps_search", "maps_directions"):
            allowed_intent = _LOCATION_INTENT_WORDS | _ACTION_INTENT_WORDS
        elif tname == "web_search":
            allowed_intent = _ACTION_INTENT_WORDS | _LOCATION_INTENT_WORDS | _SYSTEM_STATUS_INTENT_WORDS
        elif tname in ("open_url", "web_open", "web_navigate"):
            allowed_intent = _ACTION_INTENT_WORDS | _LOCATION_INTENT_WORDS
        else:
            allowed_intent = _ACTION_INTENT_WORDS
        if not (set(meaningful) & allowed_intent):
            return _block(
                "ambiguous_short_fragment",
                f"Heard only '{cur}', which lacks clear action intent to trigger '{tname}'.",
            )

    return None


def format_live_instruction(base_prompt: str, language: str = "en", *, greeted: bool = False) -> str:
    """Append the persisted language, pronunciation, and grounding rules to a Gemini Live instruction."""
    lang = "hi" if str(language or "").strip().lower() == "hi" else "en"
    prompt = (base_prompt or "").strip()
    if lang == "hi":
        rule = ("The user chose Hindi. Reply in natural spoken Hindi unless the user speaks English.")
        if "chose Hindi" not in prompt and "Hindi" not in prompt:
            prompt = f"{prompt}\n\n{rule}".strip()
    else:
        lang_rule = (
            "Default response language: English. Always hear, transcribe, and reply in English "
            "(including Indian English accents and the wake name 'JARVIS' / 'Jarvis' — never misinterpret it as Spanish 'sabes' "
            "or reply in Spanish, French, Korean, German, or other unintended languages) unless the user explicitly asks to speak or translate into another language."
        )
        if "Default response language: English" not in prompt:
            prompt = f"{prompt}\n\n{lang_rule}".strip()
        live_rules = (
            "If an input transcript arrives in a non-English script or unexpected foreign language (such as French, Korean, German, or Spanish) while English is active, "
            "treat it as misheard noisy English speech and briefly ask the user to repeat rather than guessing or switching languages. "
            "If audio sounds unclear, cut off, or just a tiny fragment, ask briefly at most once ('Sorry, say that again?') — never repeat apology phrases like 'I couldn't hear you', 'nothing but background noise', or 'check your microphone' across consecutive turns. "
            "If nothing clearly meant for you was spoken (ambient room noise, breathing, background talk, or unintelligible fragments), produce no spoken reply at all (stay completely silent). "
            "Use close_tab (never close_app) to close a browser tab. "
            "Use send_email for email and check_sent_email for Sent mail; never open Outlook, mailto:, or background browser compose for Gmail, and never say an email was sent unless send_email returned sent=true. "
            "JARVIS Settings UI guide: Settings -> General -> Email (Gmail) holds the encrypted Gmail address and 16-char Google App Password with Save + Test connection (never tell the user to paste their Gmail App Password into an external app); Settings -> Voice holds microphone/speaker selection and interruption mode; Settings -> AI & models holds API keys and models. Google App Passwords live at myaccount.google.com/apppasswords (requires 2-Step Verification; Google AI Pro / Google One are personal accounts, not Workspace). "
            "Always use open_url (user's real signed-in browser) for signed-in Google Account / myaccount.google.com / Gmail / banking pages — never web_open, web_navigate, or web_read. If JARVIS's separate unsigned background browser shows a Google login screen, never say the user is signed out of Chrome; clarify it is JARVIS's separate browser and use open_url. Never say you opened a page unless open_url actually ran in this turn and returned ok=true. "
            "Use empty_recycle_bin (not PowerShell) to empty the Recycle Bin, and web_navigate/web_reload cleanly (never reload about:blank). "
            "Never ask 'Shall I proceed?' before calling a gated tool — call it once and ask only when needs_confirmation=true; accept clear affirmatives ('yeah', 'yep', 'do it', 'go ahead') immediately without re-asking."
        )
        if "JARVIS Settings UI guide:" not in prompt:
            prompt = f"{prompt}\n\n{live_rules}".strip()
    telemetry_rule = (
        "Never call system_status or volunteer CPU, RAM/memory, disk, battery, reminder, or warning-state updates "
        "unprompted after the startup briefing (even after closing apps or on brief acknowledgements like 'okay'); "
        "only check or report system metrics when the user explicitly asks."
    )
    apology_rule = (
        "Never loop apologies when no clear request was heard: if you hear only ambient noise, fan hum, "
        "coughing, or unclear fragments, remain silent instead of repeatedly saying 'I didn't quite catch that', "
        "'nothing but background noise', or asking to check the microphone."
    )
    session_rule = (
        "You are currently in an active live voice session (call) with the user. "
        "If the user asks to end the call, hang up, go silent, be quiet, stand by, or go to sleep "
        "(e.g., 'end call', 'be silent', 'stand by', 'go to sleep'), acknowledge briefly in one short sentence "
        "(such as 'Standing by, sir.') and never say you are not connected to a call."
    )
    if session_rule not in prompt:
        prompt = f"{prompt}\n\n{session_rule}".strip()
    if apology_rule not in prompt:
        prompt = f"{prompt}\n\n{apology_rule}".strip()
    if telemetry_rule not in prompt:
        prompt = f"{prompt}\n\n{telemetry_rule}".strip()
    if greeted and "already delivered in this launch" not in prompt:
        prompt = f"{prompt}\n\n[Startup greeting already delivered in this launch; do not repeat the startup greeting or system briefing unless asked.]".strip()
    return prompt


import array as _array
import math as _math
import sys as _sys


def _pcm16_rms(pcm: bytes) -> float:
    """Return root-mean-square amplitude of little-endian 16-bit mono PCM samples."""
    usable = len(pcm) & ~1
    if usable <= 0:
        return 0.0
    samples = _array.array("h")
    samples.frombytes(pcm[:usable])
    if _sys.byteorder != "little":
        samples.byteswap()
    total_sq = sum(s * s for s in samples)
    return _math.sqrt(total_sq / len(samples))


class AdaptiveMicGate:
    """Adaptive noise-floor gate with pre-roll for 16 kHz int16 mono PCM before send_realtime_input.

    Emits exact digital silence (zero bytes) when closed so quiet room/fan noise never triggers
    Gemini Live's server VAD or hallucinated foreign transcripts, while flushing a 160 ms
    pre-roll ring buffer on speech onset so initial syllables stay intact.
    """

    FRAME_BYTES = 640  # 20 ms at 16 kHz mono int16
    PREROLL_FRAMES = 8  # 160 ms pre-roll ring
    LISTEN_OPEN_FRAMES = 2  # 40 ms consecutive onset debounce while listening
    SPEAK_OPEN_FRAMES = 4  # 80 ms consecutive onset debounce while JARVIS speaks
    HANGOVER_S = 0.80  # 800 ms hold across natural inter-word pauses

    def __init__(self, initial_noise_floor: float = 60.0) -> None:
        self._init_floor = max(25.0, min(105.0, float(initial_noise_floor)))
        self.noise_floor_rms: float = self._init_floor
        self.is_open: bool = False
        self._preroll: deque[bytes] = deque(maxlen=self.PREROLL_FRAMES)
        self._pending_onset: list[bytes] = []
        self._open_streak: int = 0
        self._last_voice_ts: float = 0.0
        self._last_speaking: bool = False
        self.open_count: int = 0
        self.close_count: int = 0
        self.last_rms: float = 0.0
        self.last_threshold: float = 220.0

    def reset(self, *, reset_floor: bool = False) -> None:
        if reset_floor:
            self.noise_floor_rms = self._init_floor
            self.open_count = 0
            self.close_count = 0
        self.is_open = False
        self._preroll.clear()
        self._pending_onset.clear()
        self._open_streak = 0
        self._last_voice_ts = 0.0
        self._last_speaking = False
        self.last_rms = 0.0

    def open_threshold(self, *, speaking: bool) -> float:
        if speaking:
            return max(self.noise_floor_rms * 4.5, 420.0)
        return max(self.noise_floor_rms * 3.2, 220.0)

    def _hold_threshold(self, *, speaking: bool) -> float:
        if speaking:
            return self.open_threshold(speaking=True) * 0.80
        return max(self.noise_floor_rms * 2.4, 175.0)

    def _discard_pending_as_silence(self, out_parts: list[bytes], *, save_to_preroll: bool) -> None:
        if not self._pending_onset:
            return
        total = 0
        for p in self._pending_onset:
            total += len(p)
            if save_to_preroll:
                self._preroll.append(p)
        self._pending_onset.clear()
        out_parts.append(bytes(total))

    def process(
        self,
        pcm: bytes,
        *,
        speaking: bool = False,
        aec_route: str = "webrtc_loopback",
        now: float | None = None,
    ) -> tuple[bytes, list[tuple[str, dict[str, Any]]]]:
        if not pcm:
            return b"", []
        base_now = time.monotonic() if now is None else float(now)
        # Split coalesced packets into 20 ms (640 B) frames so debounce and pre-roll stay frame-accurate.
        slices = [pcm[i:i + self.FRAME_BYTES] for i in range(0, len(pcm), self.FRAME_BYTES)]
        out_parts: list[bytes] = []
        events: list[tuple[str, dict[str, Any]]] = []
        route = str(aec_route or "webrtc_loopback")
        aec_ok = route == "webrtc_loopback"

        t_offset = 0.0
        for sub in slices:
            sub_now = base_now + t_offset
            t_offset += len(sub) / 32000.0
            if speaking != self._last_speaking:
                self._open_streak = 0
                self._discard_pending_as_silence(out_parts, save_to_preroll=(not speaking or aec_ok))
                self._last_speaking = speaking

            rms = _pcm16_rms(sub)
            self.last_rms = rms

            # Strict digital-zero gate when speaker playback has no WebRTC AEC3 loopback reference.
            if speaking and not aec_ok:
                self._discard_pending_as_silence(out_parts, save_to_preroll=False)
                if self.is_open:
                    self.is_open = False
                    self.close_count += 1
                    events.append((
                        "mic_gate_close",
                        {
                            "reason": "no_aec_speaking",
                            "rms": round(rms, 1),
                            "noise_floor": round(self.noise_floor_rms, 1),
                            "speaking": speaking,
                            "aec_route": route,
                        },
                    ))
                self._open_streak = 0
                self._preroll.clear()
                out_parts.append(bytes(len(sub)))
                continue

            thresh = self.open_threshold(speaking=speaking)
            self.last_threshold = thresh
            needed = self.SPEAK_OPEN_FRAMES if speaking else self.LISTEN_OPEN_FRAMES

            if self.is_open:
                if rms >= self._hold_threshold(speaking=speaking):
                    self._last_voice_ts = sub_now
                if (sub_now - self._last_voice_ts) <= self.HANGOVER_S:
                    out_parts.append(sub)
                    continue
                self.is_open = False
                self._open_streak = 0
                self.close_count += 1
                self._preroll.clear()
                events.append((
                    "mic_gate_close",
                    {
                        "reason": "hangover_expired",
                        "rms": round(rms, 1),
                        "threshold": round(thresh, 1),
                        "noise_floor": round(self.noise_floor_rms, 1),
                        "speaking": speaking,
                        "aec_route": route,
                    },
                ))
                # Fall through with gate closed so sub can immediately re-open if voiced.

            if rms >= thresh:
                self._open_streak += 1
                if self._open_streak >= needed:
                    preroll_bytes = list(self._preroll)
                    onset_bytes = list(self._pending_onset)
                    self._preroll.clear()
                    self._pending_onset.clear()
                    self.is_open = True
                    self._open_streak = 0
                    self._last_voice_ts = sub_now
                    self.open_count += 1
                    flushed = b"".join(preroll_bytes)
                    events.append((
                        "mic_gate_open",
                        {
                            "rms": round(rms, 1),
                            "threshold": round(thresh, 1),
                            "noise_floor": round(self.noise_floor_rms, 1),
                            "speaking": speaking,
                            "aec_route": route,
                            "preroll_frames": len(preroll_bytes),
                            "preroll_bytes": len(flushed),
                        },
                    ))
                    out_parts.append(flushed + b"".join(onset_bytes) + sub)
                    continue
                # Hold tentative onset frames briefly so 2-frame debounce never duplicates or drops frame 1.
                self._pending_onset.append(sub)
                continue

            self._open_streak = 0
            self._discard_pending_as_silence(out_parts, save_to_preroll=True)
            # Adapt noise floor slowly only on genuinely quiet listening frames.
            if not speaking and rms <= max(self.noise_floor_rms * 2.0, 140.0):
                self.noise_floor_rms = max(25.0, min(105.0, self.noise_floor_rms * 0.96 + rms * 0.04))

            self._preroll.append(sub)
            out_parts.append(bytes(len(sub)))

        if not out_parts:
            return b"", events
        return (out_parts[0] if len(out_parts) == 1 else b"".join(out_parts)), events


class LiveVoice:
    def __init__(
        self,
        api_key: Callable[[], str],
        push_agent: Callable[[dict[str, Any]], Awaitable[None]],
        call_agent: Callable[..., Awaitable[Any]],
        emit: Callable[[dict[str, Any]], None],
        system_prompt: Callable[[], str],
        tools: list[dict[str, Any]],
        run_tool: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
        save_turn: Callable[[str | None, str, str, str | None], str],
        after_turn: Callable[[str, str, str], None] | None = None,
        recent_conversation: Callable[[float], str | None] = lambda _age: None,
        on_slow: Callable[[str, str, bool, str], None] | None = None,
        language: Callable[[], str] | str = "en",
        on_interrupt: Callable[[], None] | None = None,
        on_greeted: Callable[[], None] | None = None,
        is_greeted: Callable[[], bool] | None = None,
        barge_in_mode: Callable[[], str] | str = "auto",
        idle_timeout_s: Callable[[], float | int | None] | float | int | None = None,
        has_agent_sink: Callable[[], bool] | None = None,
        web_audio_pending: Callable[[], bool] | None = None,
    ) -> None:
        self.api_key = api_key
        self.push_agent = push_agent
        self.call_agent = call_agent
        self.emit = emit
        self.system_prompt = system_prompt
        self.language = language
        self.on_interrupt = on_interrupt
        self.on_greeted = on_greeted
        self.is_greeted = is_greeted
        self.barge_in_mode = barge_in_mode
        self._idle_timeout_s = idle_timeout_s
        self._has_agent_sink = has_agent_sink
        self._web_audio_pending = web_audio_pending
        self.tools = tools
        self.run_tool = run_tool
        self.heard = ""  # what the user said in the current turn, for spoken confirmations
        self.turns = 0
        self.save_turn = save_turn
        self.after_turn = after_turn
        self.recent_conversation = recent_conversation
        self.on_slow = on_slow  # (reason, what the user just said, whether a tool already ran for it, origin)
        self.conversation_id: str | None = None  # the conversation this session adds to (its history goes in the prompt)
        self.fsm = VoiceSessionFSM()
        self._task: asyncio.Task | None = None
        self._mic: asyncio.Queue[bytes] = asyncio.Queue(maxsize=MIC_QUEUE_MAX_FRAMES)  # drop-oldest 500 ms real-time bound
        self._stop = asyncio.Event()
        self._available: list[str] | None = None
        self._api_version: str = LIVE_API_VERSION
        self._handle: str | None = None  # Google's handle for resuming this conversation after a drop
        self._barge_cb: Callable[[], None] | None = None
        self._dropped_mic: int = 0
        self._last_drop_log: float = 0.0
        self._reconnecting: bool = False
        self._started_mono: float = 0.0
        self._debug_ring: deque[bytes] = deque()
        self._debug_ring_bytes: int = 0
        self._web_ws: Any = None
        self._web_meta: dict[str, Any] = {}
        self._web_session_id: str | None = None
        self._active_run_sid: str | None = None
        self._web_attached_ev = asyncio.Event()
        self._agent_mic_on: bool = False
        self._mic_gate = AdaptiveMicGate()

    @property
    def session_id(self) -> str:
        return self.fsm.session_id

    @session_id.setter
    def session_id(self, value: str) -> None:
        self.fsm.session_id = value

    @property
    def turn_id(self) -> int:
        return self.fsm.turn_id

    @turn_id.setter
    def turn_id(self, value: int) -> None:
        self.fsm.turn_id = int(value)

    @property
    def _reply_gen(self) -> int:
        return self.fsm.epoch

    @_reply_gen.setter
    def _reply_gen(self, value: int) -> None:
        self.fsm.epoch = int(value)

    @property
    def _interrupt_gen(self) -> int:
        return self.fsm.epoch

    @_interrupt_gen.setter
    def _interrupt_gen(self, value: int) -> None:
        self.fsm.epoch = int(value)

    @property
    def _barge_epoch(self) -> int:
        return self.fsm.epoch

    @_barge_epoch.setter
    def _barge_epoch(self, value: int) -> None:
        self.fsm.epoch = int(value)

    @property
    def _barged(self) -> bool:
        return self.fsm.barged

    @_barged.setter
    def _barged(self, value: bool) -> None:
        self.fsm.barged = bool(value)

    @property
    def _barge_at(self) -> float:
        return self.fsm.barge_at

    @_barge_at.setter
    def _barge_at(self, value: float) -> None:
        self.fsm.barge_at = float(value)

    def _trace(self, stage: str, turn_id: int | None = None, **data: Any) -> None:
        voice_trace.trace_event(
            "backend",
            stage,
            session_id=self.fsm.session_id,
            turn_id=self.fsm.turn_id if turn_id is None else turn_id,
            epoch=self.fsm.epoch,
            fsm_state=self.fsm.state.value,
            data=data,
        )

    def _flush_mic(self) -> int:
        dropped = 0
        while not self._mic.empty():
            try:
                self._mic.get_nowait()
                dropped += 1
            except asyncio.QueueEmpty:
                break
        return dropped

    def _effective_idle_s(self) -> float:
        base_idle = float(IDLE_S)
        # Allow unit/integration tests that monkeypatch live.IDLE_S (< 30s) to override configured timeout.
        if self._idle_timeout_s is None or base_idle < 30.0:
            return base_idle
        raw = self._idle_timeout_s() if callable(self._idle_timeout_s) else self._idle_timeout_s
        if isinstance(raw, bool) or raw is None:
            return base_idle
        try:
            secs = float(raw)
        except (TypeError, ValueError):
            return base_idle
        return max(30.0, min(1800.0, secs))

    @property
    def active(self) -> bool:
        return self._task is not None and not self._task.done()

    # ----- control -----

    async def start(self, origin: str, opening: str | None = None, label: str | None = None, wait: bool = False,
                    said: str | None = None) -> dict[str, Any]:
        """Open a session. opening: a text turn JARVIS answers out loud before listening; said: what the user
        already said to wake JARVIS (answered first, and saved as their words); label titles the saved
        conversation. wait: return only once connected, raising LiveError if it cannot connect."""
        if self.active:
            return {"live": True, "already": True}
        key = (self.api_key() or "").strip()
        if not key:
            raise LiveError(LIVE_MISSING_KEY_MSG)
        self._stop = asyncio.Event()
        self.fsm.reset(uuid.uuid4().hex[:12])
        if self._web_ws is not None:
            self._web_session_id = self.fsm.session_id
        else:
            self._web_attached_ev.clear()
        self._available = None
        self._api_version = LIVE_API_VERSION
        self._dropped_mic = 0
        self._last_drop_log = 0.0
        self._reconnecting = False
        self._started_mono = time.monotonic()
        self._debug_ring.clear()
        self._debug_ring_bytes = 0
        self._mic_gate.reset(reset_floor=True)
        self._mic = asyncio.Queue(maxsize=MIC_QUEUE_MAX_FRAMES)
        opened: asyncio.Future = asyncio.get_running_loop().create_future()
        self._task = asyncio.create_task(self._run(origin, opening or said, label, opened, said or ""))
        if wait:
            err = await opened
            if err:
                raise LiveError(err)
        return {"live": True}

    async def stop(self, source: str = "ui_stop") -> None:
        self.fsm.transition(
            VoiceState.STOPPING,
            reason=source,
            source=source,
            bump_epoch=True,
            trace_fn=self._trace if self.active else None,
        )
        self._stop.set()
        self.fsm.barged = True
        if self.on_interrupt:
            try:
                self.on_interrupt()
            except Exception:  # noqa: BLE001
                pass
        try:
            await self._flush_output(source, self.fsm.epoch, self.fsm.turn_id)
            await self._push_web_json({"type": "stop", "reason": source})
        except Exception:  # noqa: BLE001
            pass

    def web_audio_connected(self) -> bool:
        return self._web_ws is not None

    async def attach_web_audio(self, ws: Any, meta: dict[str, Any] | None = None) -> None:
        """Bind a full-duplex WebView2 WebRTC-AEC3 audio WebSocket to LiveVoice."""
        run_active = self.active and not self._stop.is_set() and self._active_run_sid == self.fsm.session_id
        sync_epoch = self.fsm.epoch if run_active else 0
        sync_turn = self.fsm.turn_id if run_active else 1
        # Send sync directly before exposing _web_ws so outbound Turn 1 PCM can never race ahead
        # of sync or get wiped by a post-await reset while run_active is true.
        try:
            await ws.send_json({
                "type": "sync",
                "epoch": sync_epoch,
                "generation": sync_epoch,
                "authoritative": (not run_active),
                "turn_id": sync_turn,
                "reset": (not run_active),
                "reason": "attach",
                "session_id": self.fsm.session_id if run_active else "",
            })
        except Exception:  # noqa: BLE001
            return
        self._web_ws = ws
        self._web_meta = dict(meta or {})
        self._web_session_id = self._active_run_sid if run_active else None
        self._web_attached_ev.set()
        self._trace(
            "web_audio_attached",
            aec_route=str(self._web_meta.get("aec_route") or ""),
            sample_rate=int(self._web_meta.get("sample_rate") or 0),
            track_sample_rate=self._web_meta.get("track_sample_rate"),
            channel_count=self._web_meta.get("track_channel_count"),
            device_label=str(self._web_meta.get("device_label") or "")[:100],
            echo_cancellation=bool(self._web_meta.get("echo_cancellation", True)),
            noise_suppression=bool(self._web_meta.get("noise_suppression", False)),
            auto_gain_control=bool(self._web_meta.get("auto_gain_control", False)),
            session_active=run_active,
        )
        if run_active and self._agent_mic_on:
            self._agent_mic_on = False
            try:
                await self.call_agent("live_mic", {"on": False}, timeout=5)
                await self.push_agent({"type": "speaker_flush"})
            except Exception:  # noqa: BLE001
                pass

    def note_web_metrics(self, meta: dict[str, Any]) -> None:
        if not isinstance(meta, dict):
            return
        if meta.get("aec_route"):
            self._web_meta["aec_route"] = str(meta["aec_route"])
        if meta.get("ctx_state") is not None:
            self._web_meta["ctx_state"] = str(meta["ctx_state"])

    def _drop_summary(
        self,
        *,
        layer: str,
        reason: str,
        close_code: int | None = None,
        turns_completed: int = 0,
        consecutive_failures: int = 0,
    ) -> None:
        uptime_s = (time.monotonic() - self._started_mono) if self._started_mono > 0 else 0.0
        self._trace(
            "voice_drop_summary",
            layer=layer,
            reason=str(reason)[:160],
            close_code=close_code,
            uptime_s=round(max(0.0, uptime_s), 2),
            turns_completed=int(turns_completed),
            consecutive_failures=int(consecutive_failures),
            aec_route=str(self._web_meta.get("aec_route") or ("agent" if self._agent_mic_on else "")),
            ctx_state=str(self._web_meta.get("ctx_state") or ""),
        )

    def detach_web_audio(self, ws: Any, reason: str = "ws_closed") -> None:
        if self._web_ws is ws:
            was_active = self.active and not self._stop.is_set()
            if was_active:
                self._drop_summary(
                    layer="local_web_audio",
                    reason=reason,
                    turns_completed=self.turns,
                    consecutive_failures=0,
                )
            self._web_ws = None
            self._web_meta = {}
            self._web_session_id = None
            self._web_attached_ev.clear()

    async def _push_web_json(self, msg: dict[str, Any]) -> bool:
        ws = self._web_ws
        if ws is None:
            return False
        try:
            await ws.send_json(msg)
            return True
        except Exception:  # noqa: BLE001 - browser socket closing; clean detach
            self.detach_web_audio(ws)
            return False

    async def _push_web_audio(self, pcm: bytes, epoch: int, turn_id: int) -> bool:
        ws = self._web_ws
        if ws is None:
            return False
        try:
            pkt = struct.pack("<II", max(0, int(epoch)), max(0, int(turn_id))) + pcm
            await ws.send_bytes(pkt)
            return True
        except Exception:  # noqa: BLE001
            self.detach_web_audio(ws)
            return False

    async def _flush_output(self, reason: str, epoch: int, turn_id: int) -> None:
        """Flush active speaker output (< 5 ms in WebView2 worklet, or SoundDevice fallback)."""
        sent_web = await self._push_web_json({
            "type": "flush",
            "epoch": epoch,
            "generation": epoch,
            "turn_id": turn_id,
            "reason": reason,
        })
        if not sent_web or self._agent_mic_on:
            await self.push_agent({"type": "speaker_flush"})
            await self.push_agent({"type": "speaker_sync", "gen": epoch, "turn_id": turn_id, "reason": reason})

    async def _sync_output(
        self,
        epoch: int,
        turn_id: int,
        reason: str,
        *,
        reset: bool = False,
        authoritative: bool = False,
    ) -> None:
        msg = {
            "type": "sync",
            "epoch": epoch,
            "generation": epoch,
            "turn_id": turn_id,
            "reset": reset,
            "authoritative": authoritative,
            "reason": reason,
            "session_id": self.fsm.session_id,
        }
        if not await self._push_web_json(msg):
            await self.push_agent({"type": "speaker_sync", "gen": epoch, "turn_id": turn_id, "reason": reason})

    async def barge(self, source: str = "agent_barge_in") -> None:
        """The user interrupted JARVIS (agent barge, spoken stop word, UI stop, or server VAD): flush immediately."""
        if not self.active:
            return
        src = source if source in INTERRUPT_SOURCES else "agent_barge_in"
        self.fsm.barged = True
        self.fsm.barge_at = time.monotonic()
        self.fsm.awaiting_confirm = False
        self.fsm.transition(VoiceState.FLUSHING, reason="barge", source=src, bump_epoch=True, trace_fn=self._trace)
        cur_epoch = self.fsm.epoch
        flushed_mic = 0  # Preserve pre-roll onset speech across barge-in
        if self._barge_cb:
            try:
                self._barge_cb()
            except Exception:  # noqa: BLE001
                pass
        if self.on_interrupt:
            try:
                self.on_interrupt()
            except Exception:  # noqa: BLE001
                pass
        await self._flush_output(src, cur_epoch, self.fsm.turn_id)
        self._trace(
            "turn_interrupted",
            reason="user_barge",
            source=src,
            interrupt_source=src,
            reply_gen=cur_epoch,
            epoch=cur_epoch,
            flushed_mic_frames=flushed_mic,
        )
        self.emit({
            "event": "interrupted",
            "reason": "user",
            "source": src,
            "interrupt_source": src,
            "session_id": self.fsm.session_id,
            "turn_id": self.fsm.turn_id,
            "epoch": cur_epoch,
            "fsm_state": VoiceState.FLUSHING.value,
        })
        self.fsm.transition(VoiceState.LISTENING, reason="flush_complete", source=src, trace_fn=self._trace)
        self.emit({
            "event": "live_idle",
            "conversation_id": self.conversation_id,
            "session_id": self.fsm.session_id,
            "turn_id": self.fsm.turn_id,
            "epoch": cur_epoch,
            "fsm_state": self.fsm.state.value,
        })
        log.info("live: reply interrupted (%s)", src)

    def _record_debug_pcm(self, pkt: bytes) -> None:
        if os.environ.get("JARVIS_VOICE_DEBUG_WAV") != "1" or not pkt:
            return
        self._debug_ring.append(pkt)
        self._debug_ring_bytes += len(pkt)
        while self._debug_ring_bytes > DEBUG_WAV_MAX_BYTES and self._debug_ring:
            dropped = self._debug_ring.popleft()
            self._debug_ring_bytes -= len(dropped)

    def _write_debug_wav(self) -> Path | None:
        if os.environ.get("JARVIS_VOICE_DEBUG_WAV") != "1" or not self._debug_ring:
            return None
        try:
            dest = common_paths.logs_dir() / "debug_gemini_rx_16k.wav"
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(".tmp")
            payload = b"".join(self._debug_ring)
            with wave.open(str(tmp), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(payload)
            os.replace(tmp, dest)
            self._debug_ring.clear()
            self._debug_ring_bytes = 0
            self._trace("debug_wav_written", path=str(dest), bytes=len(payload))
            return dest
        except Exception:  # noqa: BLE001 - diagnostic dump must never disrupt Live shutdown
            return None

    def feed_pcm(self, pkt: bytes) -> None:
        """Accept raw 16 kHz mono int16 PCM bytes from WebView2 AEC3 or agent SoundDevice."""
        if not self.active or not pkt:
            return
        try:
            self._mic.put_nowait(pkt)
        except asyncio.QueueFull:
            try:
                self._mic.get_nowait()  # tight 500 ms drop-oldest ring: real-time audio never lags behind
                if not self._reconnecting:
                    self._dropped_mic += 1
            except asyncio.QueueEmpty:
                pass
            if not self._reconnecting:
                now = time.monotonic()
                if now - self._last_drop_log >= 1.0:
                    self._last_drop_log = now
                    self._trace("mic_frames_dropped", reason="mic_queue_overflow", dropped_count=self._dropped_mic, queue_depth=self._mic.qsize())
            try:
                self._mic.put_nowait(pkt)
            except asyncio.QueueFull:
                pass

    def feed(self, b64: str) -> None:
        """A 20 ms or 40 ms base64-encoded microphone frame from the agent."""
        if not self.active or not b64:
            return
        self.feed_pcm(base64.b64decode(b64))

    # ----- session -----

    @staticmethod
    def _build_client(genai: Any, types: Any, key: str, api_version: str = LIVE_API_VERSION) -> Any:
        """Build a direct Google Gemini client pinned to the official Live host & api_version.

        Explicit http_options + vertexai=False ensure third-party gateways, OmniRoute, Kiro,
        custom base_url env vars, or SDK default v1 endpoints never intercept Live voice.
        """
        http_cls = getattr(types, "HttpOptions", None)
        if http_cls is not None:
            opts = http_cls(base_url=GOOGLE_LIVE_BASE_URL, api_version=api_version)
            return genai.Client(api_key=key, vertexai=False, http_options=opts)
        return genai.Client(api_key=key)

    def _models(self, client: Any) -> list[str]:
        if self._available is None:
            try:
                listed = list(client.models.list())
                all_names: list[str] = []
                bidi_names: list[str] = []
                for m in listed:
                    short = (getattr(m, "name", "") or "").rsplit("/", 1)[-1]
                    if not short:
                        continue
                    all_names.append(short)
                    actions = [str(a) for a in (getattr(m, "supported_actions", None) or ())]
                    if any(a.lower() == "bidigeneratecontent" for a in actions):
                        bidi_names.append(short)
                pool = set(bidi_names) if bidi_names else {n for n in all_names if _is_live_model_name(n)}
                preferred = [m for m in MODELS if m in pool]
                extra_live = [n for n in bidi_names if n not in preferred and _is_live_model_name(n)]
                other_bidi = [n for n in bidi_names if n not in preferred and n not in extra_live]
                self._available = preferred + extra_live + other_bidi or list(MODELS)
            except Exception:  # noqa: BLE001 - listing failed; just try valid Live models in order
                self._available = list(MODELS)
        return self._available

    def _resolved_language(self) -> str:
        lang = self.language() if callable(self.language) else self.language
        return "hi" if str(lang or "").strip().lower() == "hi" else "en"

    def build_system_instruction(self) -> str:
        lang = self._resolved_language()
        greeted = bool(self.fsm.greeted_session or (self.is_greeted() if self.is_greeted else False))
        return format_live_instruction(self.system_prompt(), lang, greeted=greeted)

    def _config(
        self,
        types: Any,
        voice: bool,
        resume: bool = False,
        steady: bool = True,
        compression: bool = True,
        lang_cfg: bool = True,
        speech_lang: bool = True,
        vad_tuning: bool = True,
    ) -> Any:
        decls = [types.FunctionDeclaration(name=t["name"], description=t["description"], parameters_json_schema=t["parameters"]) for t in self.tools]
        lang = self._resolved_language()
        tx_fields = getattr(types.AudioTranscriptionConfig, "model_fields", None) or {}
        if lang_cfg and "language_codes" in tx_fields:
            tx_codes = ["hi-IN", "en-IN"] if lang == "hi" else ["en-IN", "en-US"]
            try:
                in_tx = types.AudioTranscriptionConfig(language_codes=tx_codes)
            except TypeError:
                in_tx = types.AudioTranscriptionConfig()
        else:
            in_tx = types.AudioTranscriptionConfig()
        kw: dict[str, Any] = dict(
            response_modalities=["AUDIO"],
            system_instruction=self.build_system_instruction(),
            tools=[types.Tool(function_declarations=decls)],
            input_audio_transcription=in_tx,
            output_audio_transcription=types.AudioTranscriptionConfig(),
        )
        if steady:  # Enable Gemini native server-side VAD interruption on full-duplex AEC3 audio unless set to manual
            barge_mode = str((self.barge_in_mode() if callable(self.barge_in_mode) else self.barge_in_mode) or "auto").strip().lower()
            act_handling = (
                types.ActivityHandling.NO_INTERRUPTION
                if barge_mode == "manual"
                else types.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS
            )
            rt_kw: dict[str, Any] = {"activity_handling": act_handling}
            if vad_tuning and hasattr(types, "AutomaticActivityDetection") and hasattr(types, "StartSensitivity") and hasattr(types, "EndSensitivity"):
                start_sens = (
                    types.StartSensitivity.START_SENSITIVITY_HIGH
                    if barge_mode == "sensitive"
                    else types.StartSensitivity.START_SENSITIVITY_LOW
                )
                silence_ms = 550 if barge_mode == "sensitive" else (750 if barge_mode == "conservative" else 650)
                prefix_ms = 200 if barge_mode == "sensitive" else 240
                rt_kw["automatic_activity_detection"] = types.AutomaticActivityDetection(
                    start_of_speech_sensitivity=start_sens,
                    end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_HIGH,
                    prefix_padding_ms=prefix_ms,
                    silence_duration_ms=silence_ms,
                )
            kw["realtime_input_config"] = types.RealtimeInputConfig(**rt_kw)
        if resume:
            kw["session_resumption"] = types.SessionResumptionConfig(handle=self._handle)
        if compression and hasattr(types, "ContextWindowCompressionConfig") and hasattr(types, "SlidingWindow"):
            kw["context_window_compression"] = types.ContextWindowCompressionConfig(sliding_window=types.SlidingWindow())
        if voice:
            sc_fields = getattr(types.SpeechConfig, "model_fields", None) or {}
            sc_kw: dict[str, Any] = {"voice_config": types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=VOICE))}
            if speech_lang and "language_code" in sc_fields:
                sc_kw["language_code"] = "hi-IN" if lang == "hi" else "en-GB"
            try:
                kw["speech_config"] = types.SpeechConfig(**sc_kw)
            except TypeError:
                kw["speech_config"] = types.SpeechConfig(voice_config=sc_kw["voice_config"])
        return types.LiveConnectConfig(**kw)

    async def _connect(
        self,
        client: Any,
        types: Any,
        models: list[str] | None = None,
        *,
        api_version: str = LIVE_API_VERSION,
        secret: str = "",
    ) -> tuple[Any, Any, str]:
        last: Exception | None = None

        async def _try_pool(pool: list[str]) -> tuple[Any, Any, str] | None:
            nonlocal last
            for model in pool:
                # Prefer language-pinned transcription & compression; fall back cleanly if rejected by model
                combos = (
                    (True, True, True, True, True, True, True),
                    (True, True, True, True, True, False, False),
                    (True, True, True, True, False, False, False),
                    (True, True, False, True, False, False, False),
                    (True, False, True, True, False, False, False),
                    (True, False, False, True, False, False, False),
                    (True, False, False, False, False, False, False),
                    (False, False, False, False, False, False, False),
                )
                for voice, resume, steady, compression, lang_cfg, speech_lang, vad_tuning in combos:
                    if self._stop.is_set():
                        raise asyncio.CancelledError("live session stopped")
                    try:
                        cm = client.aio.live.connect(
                            model=model,
                            config=self._config(
                                types,
                                voice,
                                resume,
                                steady,
                                compression,
                                lang_cfg=lang_cfg,
                                speech_lang=speech_lang,
                                vad_tuning=vad_tuning,
                            ),
                        )
                        enter_task = asyncio.create_task(cm.__aenter__())
                        stop_task = asyncio.create_task(self._stop.wait())
                        done_c, _ = await asyncio.wait([enter_task, stop_task], timeout=20.0, return_when=asyncio.FIRST_COMPLETED)
                        stop_task.cancel()
                        if self._stop.is_set() or enter_task not in done_c:
                            enter_task.cancel()
                            await asyncio.gather(enter_task, stop_task, return_exceptions=True)
                            if self._stop.is_set():
                                raise asyncio.CancelledError("live session stopped")
                            raise asyncio.TimeoutError("live connect timed out")
                        await asyncio.gather(stop_task, return_exceptions=True)
                        session = enter_task.result()
                        return cm, session, model
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:  # noqa: BLE001
                        last = e
                        err_msg = _scrub_secret(str(e), secret)
                        log.warning(
                            "live connect failed",
                            extra={"fields": {
                                "model": model, "api_version": api_version,
                                "voice": voice, "resume": resume, "steady": steady,
                                "compression": compression, "error": err_msg[:200],
                            }},
                        )
                        self._trace(
                            "live_connect_failed",
                            turn_id=self.turn_id,
                            model=model,
                            api_version=api_version,
                            voice=voice,
                            resume=resume,
                            steady=steady,
                            compression=compression,
                            error=err_msg[:200],
                        )
                        if _is_auth_error(e):
                            raise LiveError(f"Could not open a live voice session: {err_msg}") from e
                        if _is_not_found_error(e):
                            break  # retrying config combos on the same missing model/endpoint won't fix 404
            return None

        if models is not None:
            hit = await _try_pool(list(models))
            if hit is not None:
                return hit
        else:
            direct = list(self._available or MODELS)
            hit = await _try_pool(direct)
            if hit is not None:
                return hit
            # Direct known Live models all failed: discover additional bidi models off the event loop.
            self._available = None
            discovered = await asyncio.to_thread(self._models, client)
            extra = [m for m in discovered if m not in direct]
            if extra:
                hit = await _try_pool(extra)
                if hit is not None:
                    return hit
        raise LiveError(f"Could not open a live voice session: {_scrub_secret(str(last), secret)}")

    async def _connect_best(
        self,
        genai: Any,
        types: Any,
        key: str,
        models: list[str] | None = None,
    ) -> tuple[Any, Any, Any, str, str]:
        last_err: Exception | None = None
        for api_version in LIVE_API_VERSIONS:
            if models is None:
                self._available = None
            client = self._build_client(genai, types, key, api_version)
            try:
                cm, session, model = await self._connect(client, types, models, api_version=api_version, secret=key)
                return client, cm, session, model, api_version
            except LiveError as e:
                last_err = e
                if _is_auth_error(e) or not _is_version_fallback_error(e):
                    raise
        raise last_err or LiveError("Could not open a live voice session.")

    async def _send_text(self, session: Any, types: Any, text: str, send_lock: asyncio.Lock | None = None) -> None:
        async def _do() -> None:
            try:
                await asyncio.wait_for(
                    session.send_realtime_input(text=text),  # Gemini 3 live models take text as realtime input
                    timeout=5.0,
                )
            except asyncio.TimeoutError:
                raise _Reconnect("send_text timeout")
            except Exception:  # noqa: BLE001 - older live models take it as a client turn
                await asyncio.wait_for(
                    session.send_client_content(turns=types.Content(role="user", parts=[types.Part(text=text)]), turn_complete=True),
                    timeout=5.0,
                )

        if send_lock is not None:
            async with send_lock:
                await _do()
        else:
            await _do()

    async def _run(self, origin: str, opening: str | None, label: str | None, opened: asyncio.Future, said: str = "") -> None:
        from google import genai
        from google.genai import types

        # carry on the conversation from a few minutes ago; the start-up briefing always starts its own
        run_sid = self.fsm.session_id
        self._active_run_sid = run_sid
        conv_id: str | None = None if label else self.recent_conversation(CONTINUE_S)
        self.conversation_id = conv_id
        self._handle = None
        self._barged = False
        key = (self.api_key() or "").strip()
        live_notified = False
        try:
            if not key:
                raise LiveError(LIVE_MISSING_KEY_MSG)
            self.fsm.transition(VoiceState.CONNECTING, reason=origin or "start", trace_fn=self._trace)
            self.emit({"event": "live_connecting", "origin": origin, "session_id": run_sid, "fsm_state": self.fsm.state.value, "turn_id": self.fsm.turn_id, "epoch": self.fsm.epoch})
            try:
                await self.call_agent("voice_live_state", {"active": True}, timeout=5)
                live_notified = True
            except Exception:  # noqa: BLE001 - agent may be absent in standalone/unit tests
                pass
            client, cm, session, model, api_version = await self._connect_best(genai, types, key)
        except Exception as e:  # noqa: BLE001
            if live_notified:
                try:
                    await self.call_agent("voice_live_state", {"active": False}, timeout=5)
                except Exception:  # noqa: BLE001
                    pass
            msg = _scrub_secret(str(e), key)
            self.fsm.transition(VoiceState.IDLE, reason="connect_failed", trace_fn=self._trace)
            self.emit({"event": "error", "message": msg, "session_id": run_sid, "fsm_state": self.fsm.state.value, "turn_id": self.fsm.turn_id, "epoch": self.fsm.epoch})
            self._trace("live_session_end", reason="connect_failed", reconnects=0, turns=0)
            opened.set_result(msg)
            return
        opened.set_result(None)
        self._api_version = api_version
        log.info("live session open", extra={"fields": {"model": model, "api_version": api_version, "origin": origin}})
        self._trace("live_session_start", turn_id=self.turn_id, model=model, api_version=api_version, origin=origin, label=label or "")
        state = {
            "last": time.monotonic(),
            "playing_until": 0.0,
            "user": said,
            "jarvis": "",
            "bye": False,
            "opening": bool(opening),
            "done": not bool(opening),
            "reconnecting": False,
            "heard_at": time.monotonic(),
            "reply_t0": 0.0,
            "reply_bytes": 0,
            "last_audio_at": 0.0,
            "acted": False,
            "in_tool": 0,
            "go_away": False,
            "captions": [],
            "turns_since_drop": 0,
            "turn_started_at": time.monotonic(),
            "tools_called": 0,
            "audio_out_bytes": 0,
            "first_audio_logged": False,
            "first_rx_logged": False,
            "tx_frames": 0,
            "tx_bytes": 0,
            "tx_summary_at": time.monotonic(),
            "barge_drop_logged": False,
            "sink_missing_logged": False,
            "post_barge_audio_at": 0.0,
            "awaiting_reply_at": 0.0,
            "send_lock": asyncio.Lock(),
            "tool_tasks": set(),
        }

        def _emit_if_gen(expected_gen: int, payload: dict[str, Any]) -> None:
            if expected_gen != self.fsm.epoch:
                self._trace("stale_event_discarded", reason="superseded_timer", expected_gen=expected_gen, expected_epoch=expected_gen, current_gen=self.fsm.epoch, current_epoch=self.fsm.epoch, event=payload.get("event"))
                return
            if payload.get("event") == "live_idle":
                target = VoiceState.AWAITING_CONFIRMATION if self.fsm.awaiting_confirm else VoiceState.LISTENING
                if self.fsm.state != target:
                    self.fsm.transition(target, reason="audio_drained", trace_fn=self._trace)
                payload = {**payload, "fsm_state": self.fsm.state.value, "epoch": self.fsm.epoch}
            self.emit(payload)

        def caption(text: str, gen: int | None = None) -> None:
            """Show JARVIS's words promptly as audio starts playing, correlated to reply epoch."""
            expected = self.fsm.epoch if gen is None else gen
            wait = min(0.25, max(0.0, state["playing_until"] - time.monotonic()))
            loop = asyncio.get_running_loop()
            state["captions"] = [h for h in state["captions"] if not h.cancelled()]
            state["captions"].append(loop.call_later(wait, _emit_if_gen, expected, {"event": "jarvis_text", "text": text, "turn_id": self.fsm.turn_id, "epoch": expected, "fsm_state": VoiceState.SPEAKING.value}))

        def schedule_idle(delay: float, cid: str | None, gen: int | None = None) -> None:
            expected = self.fsm.epoch if gen is None else gen
            loop = asyncio.get_running_loop()
            state["captions"] = [h for h in state["captions"] if not h.cancelled()]
            state["captions"].append(loop.call_later(max(0.0, delay), _emit_if_gen, expected, {"event": "live_idle", "conversation_id": cid, "turn_id": self.fsm.turn_id, "epoch": expected}))

        def drop_captions() -> None:
            for h in state["captions"]:
                h.cancel()
            state["captions"] = []

        def cancel_tools() -> None:
            for t in list(state["tool_tasks"]):
                if not t.done():
                    t.cancel()

        def handle_barge() -> None:
            cancel_tools()
            drop_captions()
            state["opening"] = False
            state["playing_until"] = 0.0
            state["reply_t0"] = 0.0
            state["reply_bytes"] = 0
            state["last_audio_at"] = 0.0
            state["done"] = True
            state["barge_drop_logged"] = False
            state["post_barge_audio_at"] = 0.0
            state["last"] = time.monotonic()

        self._barge_cb = handle_barge
        reconnects = 0
        total_reconnects = 0
        slow: SlowLine | None = None
        try:
            if not self.web_audio_connected() and self._web_audio_pending is not None and (
                self._web_audio_pending() or origin == "wake"
            ):
                try:
                    await asyncio.wait_for(self._web_attached_ev.wait(), timeout=2.5 if origin == "wake" else 1.5)
                except asyncio.TimeoutError:
                    pass
            if self.web_audio_connected():
                self._agent_mic_on = False
                self._web_session_id = run_sid
                await self._sync_output(self.fsm.epoch, self.fsm.turn_id, "session_ready", reset=(state["audio_out_bytes"] == 0))
            else:
                await self.call_agent("live_mic", {"on": True, "session_id": self.fsm.session_id, "epoch": self.fsm.epoch}, timeout=10)
                self._agent_mic_on = True
            self.fsm.transition(VoiceState.THINKING if opening else VoiceState.LISTENING, reason="session_ready", trace_fn=self._trace)
            self.emit({"event": "live_start", "model": model, "origin": origin, "turn_id": self.fsm.turn_id, "session_id": self.fsm.session_id, "epoch": self.fsm.epoch, "fsm_state": self.fsm.state.value, "audio_transport": "web" if self.web_audio_connected() else "agent"})
            if said:
                self.fsm.note_user_transcript(said)
                self._trace("turn_start", trigger=origin or "wake", text=said[:120])
                self.emit({"event": "user_text", "text": said, "turn_id": self.turn_id})
            if opening:
                if origin == "briefing" or label == "Start-up briefing":
                    self.fsm.greeted_session = True
                    if self.on_greeted:
                        try:
                            self.on_greeted()
                        except Exception:  # noqa: BLE001
                            pass
                await self._send_text(session, types, opening, state["send_lock"])

            async def send() -> None:
                self._mic_gate.reset(reset_floor=False)
                last_keepalive = time.monotonic()
                while not self._stop.is_set():
                    try:
                        chunk = await asyncio.wait_for(self._mic.get(), timeout=0.5)
                    except asyncio.TimeoutError:
                        now_idle = time.monotonic()
                        if (self.web_audio_connected() or self._agent_mic_on) and (now_idle - last_keepalive) >= 25.0:
                            last_keepalive = now_idle
                            try:
                                async with state["send_lock"]:
                                    await asyncio.wait_for(
                                        session.send_realtime_input(audio=types.Blob(data=bytes(640), mime_type="audio/pcm;rate=16000")),
                                        timeout=2.0,
                                    )
                            except Exception:  # noqa: BLE001
                                pass
                        continue
                    last_keepalive = time.monotonic()
                    # Coalesce up to 3 buffered 20 ms chunks (<= 60 ms / 1920 B) to cut WS send overhead 2-3x
                    parts = [chunk]
                    total_bytes = len(chunk)
                    while total_bytes < 1920 and not self._mic.empty():
                        try:
                            nxt = self._mic.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                        parts.append(nxt)
                        total_bytes += len(nxt)
                    pkt = parts[0] if len(parts) == 1 else b"".join(parts)
                    if state["opening"]:
                        if not self.web_audio_connected() and (not state["done"] or time.monotonic() < state["playing_until"]):
                            # Legacy non-AEC agent path masks opening playback; WebView2 AEC3 stays continuous full-duplex.
                            pkt = bytes(len(pkt))
                        elif state["done"] and time.monotonic() >= state["playing_until"]:
                            state["opening"] = False
                    speaking_now = (self.fsm.state == VoiceState.SPEAKING) or (time.monotonic() < state["playing_until"])
                    aec_route = str(self._web_meta.get("aec_route") or "webrtc_loopback")
                    pkt, gate_events = self._mic_gate.process(
                        pkt,
                        speaking=speaking_now,
                        aec_route=aec_route,
                        now=time.monotonic(),
                    )
                    for ev_stage, ev_data in gate_events:
                        self._trace(ev_stage, **ev_data)
                    if not pkt:
                        continue
                    if not state["first_rx_logged"] and any(pkt):
                        state["first_rx_logged"] = True
                        self._trace("audio_rx_first", bytes=len(pkt), queue_depth=self._mic.qsize())
                    self._record_debug_pcm(pkt)
                    try:
                        async with state["send_lock"]:
                            await asyncio.wait_for(
                                session.send_realtime_input(audio=types.Blob(data=pkt, mime_type="audio/pcm;rate=16000")),
                                timeout=3.0,
                            )
                    except asyncio.TimeoutError:
                        self._trace("send_stalled", reason="send_realtime_input_timeout", bytes=len(pkt), queue_depth=self._mic.qsize())
                        raise _Reconnect("send_realtime_input timeout")
                    state["tx_frames"] += len(parts)
                    state["tx_bytes"] += len(pkt)
                    now_tx = time.monotonic()
                    if now_tx - state["tx_summary_at"] >= 1.0:
                        self._trace(
                            "audio_tx_gemini_summary",
                            frames=state["tx_frames"],
                            bytes=state["tx_bytes"],
                            queue_depth=self._mic.qsize(),
                        )
                        state["tx_frames"] = 0
                        state["tx_bytes"] = 0
                        state["tx_summary_at"] = now_tx

            def finish_turn(*, notify_idle: bool = True) -> None:
                nonlocal conv_id, reconnects
                user, reply = state["user"].strip(), state["jarvis"].strip()
                finished_turn = self.turn_id
                now_f = time.monotonic()
                total_turn_ms = round((now_f - state["turn_started_at"]) * 1000.0, 1)
                audio_out = state["audio_out_bytes"]
                tools_n = state["tools_called"]
                state["user"] = state["jarvis"] = ""
                self.fsm.last_user_transcript = ""
                state["turn_started_at"] = now_f
                state["tools_called"] = 0
                state["audio_out_bytes"] = 0
                state["first_audio_logged"] = False
                state["first_rx_logged"] = False
                self.fsm.barged = False
                state["barge_drop_logged"] = False
                state["sink_missing_logged"] = False
                state["post_barge_audio_at"] = 0.0
                self.turns += 1
                self.fsm.transition(self.fsm.state, reason="turn_complete", next_turn=True, bump_epoch=False, trace_fn=self._trace)
                idle_gen = self.fsm.epoch
                if user or reply or tools_n > 0 or audio_out > 0:
                    state["turns_since_drop"] += 1
                    reconnects = 0  # healthy turn clears consecutive reconnect count so long 20+ turn sessions endure
                self._trace("turn_complete", turn_id=finished_turn, total_turn_ms=total_turn_ms, audio_bytes_out=audio_out, tools_called=tools_n)
                if user or reply:
                    conv_id = self.save_turn(conv_id, user, reply, label)
                    self.conversation_id = conv_id
                    self.emit({"event": "live_turn", "conversation_id": conv_id, "turn_id": finished_turn, "epoch": idle_gen})
                    if self.after_turn and user and reply:
                        self.after_turn(user, reply, conv_id)
                if notify_idle:
                    if state["in_tool"] > 0 or (tools_n > 0 and audio_out == 0 and not reply):
                        state["awaiting_reply_at"] = now_f
                        target_st = VoiceState.AWAITING_CONFIRMATION if self.fsm.awaiting_confirm else (VoiceState.WORKING if state["in_tool"] > 0 else VoiceState.THINKING)
                        self.fsm.transition(target_st, reason="awaiting_post_tool_reply", trace_fn=self._trace)
                        self.emit({"event": "live_thinking", "turn_id": self.fsm.turn_id, "epoch": idle_gen, "fsm_state": self.fsm.state.value})
                    else:
                        state["awaiting_reply_at"] = 0.0
                        remaining = max(0.0, state["playing_until"] - time.monotonic())
                        if remaining > 0.05:
                            schedule_idle(remaining + 0.05, conv_id, idle_gen)
                        else:
                            target_st = VoiceState.AWAITING_CONFIRMATION if self.fsm.awaiting_confirm else VoiceState.LISTENING
                            self.fsm.transition(target_st, reason="turn_finished", trace_fn=self._trace)
                            self.emit({"event": "live_idle", "conversation_id": conv_id, "turn_id": finished_turn, "epoch": idle_gen, "fsm_state": self.fsm.state.value})
                if _should_stand_down(user, reply):
                    state["bye"] = True

            async def _exec_tool_calls(tool_call: Any, active_turn: int, active_epoch: int) -> None:
                try:
                    responses = []
                    for fc in tool_call.function_calls or []:
                        if self._stop.is_set() or active_epoch != self.fsm.epoch:
                            self._trace("stale_event_discarded", turn_id=active_turn, expected_epoch=active_epoch, current_epoch=self.fsm.epoch, reason="tool_superseded_before_exec", tool_name=fc.name or "")
                            return
                        if self.fsm.state != VoiceState.WORKING:
                            self.fsm.transition(VoiceState.WORKING, reason=f"tool:{fc.name or ''}", trace_fn=self._trace)
                        self.emit({"event": "live_tool", "tool": fc.name, "turn_id": active_turn, "epoch": active_epoch, "fsm_state": self.fsm.state.value})
                        self.heard = state["user"]
                        self.fsm.note_user_transcript(state["user"])
                        state["acted"] = True
                        try:
                            result = await self.run_tool(fc.name or "", dict(fc.args or {}))
                        except Exception as tool_err:  # noqa: BLE001 - report error cleanly without crashing Live session
                            log.exception("live tool call failed")
                            result = {"ok": False, "error": str(tool_err)}
                        if self._stop.is_set() or active_epoch != self.fsm.epoch:
                            self._trace("stale_event_discarded", turn_id=active_turn, expected_epoch=active_epoch, current_epoch=self.fsm.epoch, reason="tool_superseded_after_exec", tool_name=fc.name or "")
                            return
                        if isinstance(result, dict) and result.get("needs_confirmation"):
                            self.fsm.awaiting_confirm = True
                            self.fsm.transition(VoiceState.AWAITING_CONFIRMATION, reason=f"confirm:{fc.name or ''}", trace_fn=self._trace)
                            self.emit({"event": "live_state", "fsm_state": self.fsm.state.value, "turn_id": active_turn, "epoch": active_epoch})
                        elif isinstance(result, dict) and (result.get("ok") or result.get("cancelled")):
                            self.fsm.awaiting_confirm = False
                        self._trace("gemini_tool_call", turn_id=active_turn, tool_name=fc.name or "", call_id=fc.id or "", ok=bool(isinstance(result, dict) and result.get("ok", True)))
                        responses.append(types.FunctionResponse(id=fc.id, name=fc.name, response=result))
                    if responses:
                        if self._stop.is_set() or active_epoch != self.fsm.epoch:
                            self._trace("stale_event_discarded", turn_id=active_turn, expected_epoch=active_epoch, current_epoch=self.fsm.epoch, reason="tool_superseded_before_send", count=len(responses))
                            return
                        async with state["send_lock"]:
                            await asyncio.wait_for(session.send_tool_response(function_responses=responses), timeout=5.0)
                        state["awaiting_reply_at"] = time.monotonic()
                        if not self.fsm.awaiting_confirm and active_epoch == self.fsm.epoch:
                            self.fsm.transition(VoiceState.THINKING, reason="tool_response_sent", trace_fn=self._trace)
                            self.emit({"event": "live_thinking", "turn_id": active_turn, "epoch": active_epoch, "fsm_state": self.fsm.state.value})
                except asyncio.CancelledError:
                    self._trace("stale_event_discarded", turn_id=active_turn, reason="tool_task_cancelled")
                except asyncio.TimeoutError:
                    self._trace("send_stalled", turn_id=active_turn, reason="send_tool_response_timeout")
                finally:
                    state["in_tool"] = max(0, state["in_tool"] - 1)
                    now_t = time.monotonic()
                    state["last"] = now_t
                    state["heard_at"] = now_t

            async def receive() -> None:
                # google-genai AsyncSession.receive() returns at every turn_complete; keep iterating
                # over the same live WS until stopped, server go_away, or an actual closed/EOF stream.
                while not self._stop.is_set():
                    saw_turn_complete = False
                    yielded = False
                    async for msg in session.receive():
                        yielded = True
                        if self._stop.is_set():
                            return
                        state["heard_at"] = time.monotonic()
                        upd = msg.session_resumption_update
                        if upd and upd.resumable and upd.new_handle:
                            self._handle = upd.new_handle
                        if msg.go_away:
                            state["go_away"] = True
                            log.info("live: server will close the connection soon", extra={"fields": {"time_left": str(msg.go_away.time_left)}})
                        sc = msg.server_content
                        if msg.tool_call:
                            if self.fsm.barged and (time.monotonic() - self.fsm.barge_at) >= 0.25:
                                self.fsm.barged = False
                                state["barge_drop_logged"] = False
                                state["post_barge_audio_at"] = 0.0
                            state["in_tool"] += 1
                            state["tools_called"] += len(msg.tool_call.function_calls or [])
                            state["reply_t0"] = 0.0
                            state["reply_bytes"] = 0
                            task = asyncio.create_task(_exec_tool_calls(msg.tool_call, self.fsm.turn_id, self.fsm.epoch))
                            state["tool_tasks"].add(task)
                            task.add_done_callback(state["tool_tasks"].discard)
                        if sc:
                            if sc.interrupted:
                                log.info("live: reply interrupted (gemini_server_vad)")
                                was_confirming = self.fsm.awaiting_confirm
                                self.fsm.barged = False
                                if not was_confirming:
                                    self.fsm.awaiting_confirm = False
                                self.fsm.transition(
                                    VoiceState.FLUSHING,
                                    reason="server_interrupted",
                                    source="gemini_server_vad",
                                    bump_epoch=True,
                                    trace_fn=self._trace,
                                )
                                cur_epoch = self.fsm.epoch
                                cancel_tools()
                                await self._flush_output("gemini_server_vad", cur_epoch, self.fsm.turn_id)
                                state["opening"] = False
                                state["playing_until"] = 0.0
                                state["reply_t0"] = 0.0
                                state["reply_bytes"] = 0
                                state["last_audio_at"] = 0.0
                                state["awaiting_reply_at"] = 0.0
                                state["done"] = True
                                state["barge_drop_logged"] = False
                                state["post_barge_audio_at"] = 0.0
                                state["last"] = time.monotonic()
                                drop_captions()
                                self._trace(
                                    "turn_interrupted",
                                    reason="server_interrupted",
                                    source="gemini_server_vad",
                                    interrupt_source="gemini_server_vad",
                                    reply_gen=cur_epoch,
                                    epoch=cur_epoch,
                                )
                                if state["jarvis"].strip():
                                    state["jarvis"] += " ..."
                                    finish_turn(notify_idle=False)
                                self.emit({
                                    "event": "interrupted",
                                    "reason": "server",
                                    "source": "gemini_server_vad",
                                    "interrupt_source": "gemini_server_vad",
                                    "turn_id": self.fsm.turn_id,
                                    "epoch": cur_epoch,
                                    "fsm_state": VoiceState.FLUSHING.value,
                                })
                                self.fsm.transition(
                                    VoiceState.LISTENING,
                                    reason="flush_complete",
                                    source="gemini_server_vad",
                                    trace_fn=self._trace,
                                )
                                self.emit({
                                    "event": "live_idle",
                                    "conversation_id": conv_id,
                                    "turn_id": self.fsm.turn_id,
                                    "epoch": self.fsm.epoch,
                                    "fsm_state": self.fsm.state.value,
                                })
                                if self.on_interrupt and not was_confirming:
                                    try:
                                        self.on_interrupt()
                                    except Exception:  # noqa: BLE001
                                        pass
                            if sc.input_transcription and sc.input_transcription.text:
                                chunk_txt = sc.input_transcription.text
                                # If a prior reply was interrupted manually/locally and fresh user speech starts
                                # before turn_complete arrives, clear the stale barged block promptly.
                                if self.fsm.barged and (time.monotonic() - self.fsm.barge_at) >= 0.1 and chunk_txt.strip():
                                    self.fsm.barged = False
                                    state["barge_drop_logged"] = False
                                    state["post_barge_audio_at"] = 0.0
                                    if state["jarvis"].strip():
                                        state["jarvis"] += " ..."
                                        finish_turn(notify_idle=False)
                                    self._trace("stale_event_discarded", reason="superseded_barged_turn")
                                if not state["user"].strip():
                                    state["turn_started_at"] = time.monotonic()
                                    if self.fsm.state == VoiceState.IDLE:
                                        self.fsm.transition(VoiceState.LISTENING, reason="user_speech", trace_fn=self._trace)
                                    self._trace("turn_start", trigger="speech", text=chunk_txt.strip()[:120])
                                state["user"] += chunk_txt
                                state["last"] = time.monotonic()
                                state["awaiting_reply_at"] = 0.0
                                self.fsm.note_user_transcript(state["user"])
                                self._trace("gemini_input_transcript", text=state["user"].strip()[:160])
                                self.emit({"event": "user_text", "text": state["user"].strip(), "turn_id": self.fsm.turn_id, "epoch": self.fsm.epoch, "fsm_state": self.fsm.state.value})
                                if _matches_interrupt(state["user"]) and (time.monotonic() < state["playing_until"] or not state["done"]):
                                    await self.barge(source="spoken_stop_word")
                                    state["playing_until"] = 0.0
                                    state["reply_t0"] = 0.0
                                    state["reply_bytes"] = 0
                                    state["done"] = True
                                    drop_captions()
                            if sc.output_transcription and sc.output_transcription.text:
                                state["awaiting_reply_at"] = 0.0
                                self._trace("gemini_output_transcript", text=sc.output_transcription.text.strip()[:160])
                                if not self.fsm.barged:
                                    state["jarvis"] += sc.output_transcription.text
                                    state["done"] = False
                                    caption(state["jarvis"].strip(), self.fsm.epoch)
                                elif not state["jarvis"]:
                                    state["jarvis"] += sc.output_transcription.text
                            if sc.model_turn:
                                msg_epoch = self.fsm.epoch
                                now_mt = time.monotonic()
                                if (
                                    self.fsm.barged
                                    and (now_mt - self.fsm.barge_at) >= 2.0
                                    and state["post_barge_audio_at"] > 0.0
                                    and (now_mt - state["post_barge_audio_at"]) >= 1.5
                                ):
                                    self.fsm.barged = False
                                    state["barge_drop_logged"] = False
                                    state["post_barge_audio_at"] = 0.0
                                    self._trace("stale_event_discarded", reason="post_barge_silence_recovered")
                                for part in sc.model_turn.parts or []:
                                    if part.inline_data and part.inline_data.data:
                                        if self.fsm.barged or msg_epoch != self.fsm.epoch:
                                            state["post_barge_audio_at"] = time.monotonic()
                                            if not state["barge_drop_logged"]:
                                                state["barge_drop_logged"] = True
                                                self._trace("stale_event_discarded", reason="post_barge_model_audio", reply_gen=self.fsm.epoch, expected_epoch=msg_epoch, current_epoch=self.fsm.epoch)
                                            continue  # the user stopped this reply or epoch advanced
                                        state["awaiting_reply_at"] = 0.0
                                        if self.fsm.state != VoiceState.SPEAKING:
                                            self.fsm.transition(VoiceState.SPEAKING, reason="audio_rx", trace_fn=self._trace)
                                            self.emit({
                                                "event": "live_speaking",
                                                "turn_id": self.fsm.turn_id,
                                                "epoch": msg_epoch,
                                                "fsm_state": self.fsm.state.value,
                                            })
                                        pcm = part.inline_data.data
                                        now = time.monotonic()
                                        if not state["first_audio_logged"]:
                                            state["first_audio_logged"] = True
                                            ttfa_ms = round((now - state["turn_started_at"]) * 1000.0, 1)
                                            self._trace("gemini_first_audio_rx", ttfa_ms=ttfa_ms, first_bytes=len(pcm), reply_gen=msg_epoch)
                                        # Reset pacing across speech gaps (>1.5s) so natural pauses don't trigger SlowLine
                                        if not state["reply_t0"] or (state["last_audio_at"] and now - state["last_audio_at"] > 1.5):
                                            state["reply_t0"] = now
                                            state["reply_bytes"] = 0
                                        state["last_audio_at"] = now
                                        state["reply_bytes"] += len(pcm)
                                        state["audio_out_bytes"] += len(pcm)
                                        took = now - state["reply_t0"]
                                        if took >= SLOW_CHECK_S and state["reply_bytes"] < SLOW_RATIO * BYTES_PER_S * took:
                                            raise SlowLine(f"reply audio arrived at {state['reply_bytes'] / took / 1000:.0f} KB/s; "
                                                           f"playing it needs {BYTES_PER_S / 1000:.0f} KB/s")
                                        if not await self._push_web_audio(pcm, msg_epoch, self.fsm.turn_id):
                                            has_agent = bool(self._has_agent_sink()) if self._has_agent_sink is not None else True
                                            if has_agent:
                                                await self.push_agent({
                                                    "type": "speaker",
                                                    "pcm": base64.b64encode(pcm).decode(),
                                                    "gen": msg_epoch,
                                                    "epoch": msg_epoch,
                                                    "turn_id": self.fsm.turn_id,
                                                })
                                            elif not state["sink_missing_logged"]:
                                                state["sink_missing_logged"] = True
                                                self._trace(
                                                    "speaker_sink_missing",
                                                    turn_id=self.fsm.turn_id,
                                                    epoch=msg_epoch,
                                                    bytes=len(pcm),
                                                    web_connected=self.web_audio_connected(),
                                                    agent_connected=False,
                                                )
                                                self.emit({
                                                    "event": "audio_warning",
                                                    "session_id": run_sid,
                                                    "turn_id": self.fsm.turn_id,
                                                    "epoch": msg_epoch,
                                                    "message": "Speaker audio unavailable — reconnecting audio output",
                                                })
                                        now = time.monotonic()
                                        state["playing_until"] = max(state["playing_until"], now) + len(pcm) / 48000.0
                                        state["last"] = now
                                        state["done"] = False
                            if sc.turn_complete:
                                saw_turn_complete = True
                                state["done"] = True
                                state["opening"] = False
                                state["reply_t0"], state["reply_bytes"], state["last_audio_at"] = 0.0, 0, 0.0
                                state["barge_drop_logged"] = False
                                state["last"] = time.monotonic()
                                if self.fsm.barged:
                                    self.fsm.barged = False
                                    state["playing_until"] = 0.0
                                    drop_captions()
                                    if state["jarvis"].strip():
                                        state["jarvis"] += " ..."
                                finish_turn(notify_idle=True)
                        if state["go_away"] and state["done"] and not state["in_tool"] and time.monotonic() >= state["playing_until"]:
                            raise _Reconnect("server go_away")
                    if self._stop.is_set():
                        return
                    if saw_turn_complete and yielded:
                        continue  # normal per-turn break from google-genai SDK; keep reading on same session
                    raise _Reconnect("receive stream ended")

            async def stall() -> None:
                while not self._stop.is_set():
                    wait_s = 1.0
                    if state["go_away"] and state["done"] and not state["in_tool"] and state["playing_until"] > time.monotonic():
                        wait_s = min(1.0, max(0.02, state["playing_until"] - time.monotonic() + 0.02))
                    await asyncio.sleep(wait_s)
                    now_s = time.monotonic()
                    has_partial = bool(state["jarvis"] or state["reply_bytes"] > 0)
                    last_activity = max(state["heard_at"], state["playing_until"])
                    if not state["done"] and not state["in_tool"] and has_partial and now_s >= state["playing_until"] and now_s - last_activity > STALL_S:
                        if state["audio_out_bytes"] > 0 and state["jarvis"].strip():
                            # Reply audio already played cleanly without trailing turn_complete: close turn to LISTENING.
                            self._trace("stale_event_discarded", reason="missing_turn_complete_recovered", audio_bytes=state["audio_out_bytes"])
                            state["done"] = True
                            state["opening"] = False
                            state["reply_t0"], state["reply_bytes"], state["last_audio_at"] = 0.0, 0, 0.0
                            finish_turn(notify_idle=True)
                            continue
                        raise LiveError("Google stopped sending mid-reply")
                    if self.fsm.barged and not state["in_tool"]:
                        last_barge_act = max(self.fsm.barge_at, state["post_barge_audio_at"])
                        if (now_s - last_barge_act) > STALL_S:
                            self.fsm.barged = False
                            state["barge_drop_logged"] = False
                            state["post_barge_audio_at"] = 0.0
                            self._trace("stale_event_discarded", reason="post_barge_turn_complete_timeout")
                            finish_turn(notify_idle=True)
                            continue
                    if state["awaiting_reply_at"] and not state["in_tool"] and state["done"] and now_s - state["awaiting_reply_at"] > STALL_S:
                        state["awaiting_reply_at"] = 0.0
                        self._trace("stale_event_discarded", reason="awaiting_reply_timeout")
                        self.fsm.transition(VoiceState.LISTENING, reason="awaiting_reply_timeout", trace_fn=self._trace)
                        self.emit({"event": "live_idle", "conversation_id": conv_id, "turn_id": self.fsm.turn_id, "epoch": self.fsm.epoch, "fsm_state": self.fsm.state.value})
                    if state["go_away"] and state["done"] and not state["in_tool"] and now_s >= state["playing_until"]:
                        raise _Reconnect("server go_away")

            async def watch() -> str:
                while not self._stop.is_set():
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=0.4)
                        break
                    except asyncio.TimeoutError:
                        pass
                    now = time.monotonic()
                    speaking = now < state["playing_until"]
                    if state["bye"] and not speaking:
                        return "goodbye"
                    if state["reconnecting"] or state["in_tool"] or state["awaiting_reply_at"] or (state["go_away"] and state["done"] and not state["in_tool"]) or (not state["done"] and (state["jarvis"] or state["reply_bytes"] > 0)):
                        continue  # mid-reply, draining go_away refresh, or running a tool: stall() handles it
                    idle_limit = self._effective_idle_s()
                    if not speaking and now - max(state["last"], state["playing_until"]) > idle_limit:
                        return "quiet"
                return "stopped"  # the mic button, the pill, or a stop request

            watcher = asyncio.create_task(watch())
            try:
                while not self._stop.is_set():
                    state["heard_at"] = time.monotonic()
                    talk = [asyncio.create_task(send()), asyncio.create_task(receive()), asyncio.create_task(stall())]
                    done, _ = await asyncio.wait([*talk, watcher], return_when=asyncio.FIRST_COMPLETED)
                    for t in talk:
                        t.cancel()
                    err = next((t.exception() for t in done if t is not watcher and not t.cancelled() and t.exception()), None)
                    await asyncio.gather(*talk, return_exceptions=True)
                    if watcher in done:
                        break  # quiet for a while, user stopped, or said goodbye
                    if isinstance(err, SlowLine):
                        slow = err
                        break  # sustained slow audio line
                    if err is None or self._stop.is_set():
                        break
                    proactive = isinstance(err, _Reconnect)
                    total_reconnects += 1
                    if not proactive:
                        reconnects += 1
                        if reconnects > RECONNECTS:
                            self._drop_summary(
                                layer="upstream_gemini",
                                reason="reconnect_budget_exhausted",
                                close_code=_extract_close_code(err),
                                turns_completed=self.turns,
                                consecutive_failures=reconnects,
                            )
                            raise err
                    state["reconnecting"] = True
                    self._reconnecting = True
                    state["go_away"] = False
                    state["awaiting_reply_at"] = 0.0
                    state["turns_since_drop"] = 0
                    stale_or_moved_on = (
                        self._barged
                        or bool(state["user"].strip())
                        or bool(state["last_audio_at"] and time.monotonic() - state["last_audio_at"] > 4.0)
                    )
                    has_partial = not state["done"] and bool(state["jarvis"].strip())
                    cut_off = has_partial and not stale_or_moved_on
                    reason_str = str(err)[:120]
                    # Clear resumption handle on stall, multi-drop reconnect, or unrecovered partial audio so completed turns never replay 3x
                    if "stopped sending" in reason_str.lower() or reconnects >= 2 or (has_partial and state["audio_out_bytes"] > 0):
                        self._handle = None
                    self.fsm.transition(VoiceState.RECONNECTING, reason=reason_str, bump_epoch=True, trace_fn=self._trace)
                    self._drop_summary(
                        layer="upstream_gemini",
                        reason="refresh" if "go_away" in reason_str else reason_str,
                        close_code=_extract_close_code(err),
                        turns_completed=self.turns,
                        consecutive_failures=reconnects,
                    )
                    log.warning("live connection %s; reconnecting",
                                "refreshing" if "go_away" in reason_str else "dropped",
                                extra={"fields": {"attempt": reconnects, "resumable": bool(self._handle), "error": str(err)[:200]}})
                    self._trace(
                        "live_session_reconnect",
                        reason="refresh" if "go_away" in reason_str else reason_str,
                        attempt=reconnects,
                        handle_present=bool(self._handle),
                    )
                    self.emit({"event": "live_connecting", "origin": "reconnect", "session_id": run_sid, "fsm_state": VoiceState.RECONNECTING.value, "turn_id": self.fsm.turn_id, "epoch": self.fsm.epoch})
                    was_opening = bool(state["opening"])
                    if cut_off:
                        state["jarvis"] += " ..."
                        finish_turn(notify_idle=False)
                    elif state["jarvis"].strip():
                        if was_opening and state["audio_out_bytes"] > 0 and not self.fsm.barged:
                            state["jarvis"] += " ..."
                            finish_turn(notify_idle=False)
                        else:
                            self._trace("stale_event_discarded", reason="skip_stale_cut_off_replay", jarvis=state["jarvis"][:80])
                            state["jarvis"] = ""
                            state["done"] = True
                    if was_opening and state["audio_out_bytes"] > 0:
                        state["opening"] = False
                        self.fsm.greeted_session = True
                        if self.on_greeted:
                            try:
                                self.on_greeted()
                            except Exception:  # noqa: BLE001
                                pass
                    try:
                        await cm.__aexit__(None, None, None)
                    except Exception:  # noqa: BLE001 - already closed
                        pass
                    self._flush_mic()
                    self.fsm.barged = False
                    state["barge_drop_logged"] = False
                    if not proactive:
                        backoff_s = min(4.0, float(2 ** max(0, reconnects - 1)))
                        try:
                            await asyncio.wait_for(self._stop.wait(), timeout=backoff_s)
                            break
                        except asyncio.TimeoutError:
                            pass
                    try:
                        cm, session, model = await self._connect(client, types, [model], api_version=api_version, secret=key)
                    finally:
                        self._reconnecting = False
                        state["last"], state["reconnecting"] = time.monotonic(), False
                    if self.web_audio_connected():
                        self._web_session_id = run_sid
                        await self._sync_output(self.fsm.epoch, self.fsm.turn_id, "reconnected", reset=False, authoritative=True)
                    next_st = VoiceState.THINKING if cut_off else VoiceState.LISTENING
                    self.fsm.transition(next_st, reason="reconnected", trace_fn=self._trace)
                    self.emit({"event": "live_start", "model": model, "origin": "reconnect", "turn_id": self.fsm.turn_id, "session_id": self.fsm.session_id, "epoch": self.fsm.epoch, "fsm_state": self.fsm.state.value})
                    if cut_off and not self.fsm.greeted_session:
                        state["opening"], state["done"] = True, False
                        await self._send_text(session, types, "[The connection dropped while you were speaking. Finish what you were saying, briefly"
                                              + (", without repeating what was already said.]" if self._handle else ".]"), state["send_lock"])
                    else:
                        state["opening"], state["done"] = False, True
            finally:
                cancel_tools()
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
        except Exception as e:  # noqa: BLE001
            log.exception("live session failed")
            if not isinstance(e, LiveError):
                self._drop_summary(
                    layer="upstream_gemini",
                    reason=str(e)[:160],
                    close_code=_extract_close_code(e),
                    turns_completed=self.turns,
                    consecutive_failures=reconnects,
                )
            self.emit({"event": "error", "message": f"Live voice stopped: {e}", "session_id": run_sid})
        finally:
            self._reconnecting = False
            if self._active_run_sid == run_sid:
                self._active_run_sid = None
            self._write_debug_wav()
            self._barge_cb = None
            drop_captions()
            if self._agent_mic_on:
                self._agent_mic_on = False
                try:
                    await self.call_agent("live_mic", {"on": False}, timeout=10)
                except Exception:  # noqa: BLE001 - agent may be gone
                    pass
            try:
                if self._web_ws is not None and self._web_session_id == run_sid and self.fsm.session_id == run_sid:
                    await self._push_web_json({"type": "stop", "reason": "session_end", "session_id": run_sid})
            except Exception:  # noqa: BLE001
                pass
            if live_notified:
                try:
                    await self.call_agent("voice_live_state", {"active": False}, timeout=5)
                except Exception:  # noqa: BLE001 - agent may be gone
                    pass
            try:
                await cm.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
            ended = watcher.result() if "watcher" in locals() and watcher.done() and not watcher.cancelled() else ("stopped" if self._stop.is_set() else "error")
            if slow is not None:
                ended = "too slow"
            self.fsm.transition(VoiceState.IDLE, reason=ended, trace_fn=self._trace)
            self.emit({"event": "live_end", "conversation_id": conv_id, "session_id": run_sid, "turn_id": self.fsm.turn_id, "epoch": self.fsm.epoch, "fsm_state": self.fsm.state.value})
            self._trace("live_session_end", reason=ended, reconnects=total_reconnects, turns=self.turns)
            log.info("live session closed", extra={"fields": {"reconnects": total_reconnects, "why": ended}})
            if slow is not None and self.on_slow:
                log.warning("live voice too slow on this connection: %s", slow)
                await self._flush_output("slow_line", self.fsm.epoch, self.fsm.turn_id)  # the half-arrived reply would only stutter on
                self.on_slow(str(slow), state["user"].strip() if not state["done"] else "", state["acted"], origin)
