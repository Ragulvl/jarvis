"""User settings, stored encrypted with Windows DPAPI (settings.dat).

Each AI provider keeps its own key, base URL and model choices, so switching
providers and back loses nothing.
"""
from __future__ import annotations

import copy
import json
import logging
import math
import os
import threading
import time
from pathlib import Path
from typing import Any

from jarvis_common import dpapi

from .providers import PRESETS

log = logging.getLogger("jarvis.settings")

VERSION = 2
SUPPORTED_LANGUAGES = ("en", "hi")
BARGE_IN_MODES = ("auto", "sensitive", "conservative", "manual")
LIVE_IDLE_TIMEOUT_MIN = 30
LIVE_IDLE_TIMEOUT_MAX = 1800
LIVE_IDLE_TIMEOUT_DEFAULT = 120
WAKE_THRESHOLD_MIN = 0.20
WAKE_THRESHOLD_MAX = 0.90
WAKE_THRESHOLD_DEFAULT = 0.35


def normalize_live_idle_timeout_s(value: Any) -> int:
    """Clamp Live idle auto-sleep timeout in seconds to 30..1800 (default 120)."""
    if isinstance(value, bool) or value is None:
        return LIVE_IDLE_TIMEOUT_DEFAULT
    try:
        secs = int(float(value))
    except (TypeError, ValueError):
        return LIVE_IDLE_TIMEOUT_DEFAULT
    return max(LIVE_IDLE_TIMEOUT_MIN, min(LIVE_IDLE_TIMEOUT_MAX, secs))


def normalize_wake_word_threshold(value: Any) -> float:
    """Clamp OpenWakeWord detection threshold to 0.20..0.90 (default 0.35)."""
    if isinstance(value, bool) or value is None:
        return WAKE_THRESHOLD_DEFAULT
    try:
        threshold = float(value)
    except (TypeError, ValueError):
        return WAKE_THRESHOLD_DEFAULT
    if not math.isfinite(threshold):
        return WAKE_THRESHOLD_DEFAULT
    return round(max(WAKE_THRESHOLD_MIN, min(WAKE_THRESHOLD_MAX, threshold)), 2)


def normalize_language(value: Any) -> str:
    """Return a supported language code, strictly defaulting empty or unknown values to 'en'."""
    lang = str(value or "").strip().lower()
    return lang if lang in SUPPORTED_LANGUAGES else "en"


def normalize_barge_in_mode(value: Any, *, fallback_enabled: bool = True) -> str:
    """Normalize voice interruption mode to one of auto|sensitive|conservative|manual."""
    mode = str(value or "").strip().lower()
    if mode in BARGE_IN_MODES:
        return mode
    return "auto" if fallback_enabled else "manual"


def normalize_embed_provider(value: Any) -> str:
    """Return a configured embedding-capable provider override, or '' for automatic/default behavior."""
    pid = str(value or "").strip().lower()
    return pid if pid in PRESETS and PRESETS[pid].get("embeddings") else ""


DEFAULTS: dict[str, Any] = {
    "version": VERSION,
    "user_name": "",
    "address": "sir",
    "proactive_alerts": True,
    "voice_enabled": True,
    "startup_briefing": True,  # JARVIS speaks first on launch: system health, open apps and processes
    "onboarded": False,  # the first-run setup was finished (or skipped); existing installs with a key count as done
    "connectors": [],  # MCP servers: {name, kind: local|web, command, args, url, enabled}; their secrets live in secrets
    "presence_greetings": True,  # welcome the user back after they have been away a while
    "followups": True,  # follow up on its own on a conversation left hanging (initiative.py)
    "permissions": {},  # capability -> allow | ask | block (permissions.py); unset ones follow full_control
    "full_control": False,  # the owner's own PC: changes run without asking; only destructive steps ask. Off for everyone else.
    "autonomy_level": "standard",  # supervised | standard | full (Task 30): how much JARVIS does without asking. User-only: never shown to or changed by the model.
    "voice_mode": "live",
    "voice_barge_in": True,
    "barge_in_mode": "auto",  # auto | sensitive | conservative | manual
    "live_idle_timeout_s": LIVE_IDLE_TIMEOUT_DEFAULT,  # auto-sleep seconds when Live session is silent (30..1800)
    "wake_word_enabled": False,  # offline OpenWakeWord 'Hey JARVIS' listener while in live mode
    "wake_word_threshold": WAKE_THRESHOLD_DEFAULT,  # 0.20..0.90 OpenWakeWord trigger threshold
    "audio_input_device": "",
    "audio_output_device": "",
    "instructions": "",  # Customize > Instructions: how the user wants JARVIS to behave, in their own words  # live: Gemini Live speech-to-speech; local: wake word + Whisper + Piper, offline
    "language": "en",  # en | hi: the interface, JARVIS's replies and the offline voice
    "theme": "scifi",  # scifi | dark | light: the look around the core, on this PC (not synced)
    "reduced_effects": False,  # freeze Arc Reactor and background CSS animations for low CPU/battery use
    "close_to_tray": False,  # hide main window to system tray instead of exiting when clicking X
    "minimize_to_tray": False,  # hide main window to system tray when minimized
    "start_minimized": False,  # launch hidden in system tray on boot
    "calendars": [],  # calendars linked by their private address: {name}; the address itself is a secret (calendars.py)
    "calendar_outlook": False,  # also read and add events in classic Outlook on this PC
    "gmail_address": "",
    "smtp_host": "smtp.gmail.com",
    "smtp_port": 465,
    "imap_host": "imap.gmail.com",
    "imap_port": 993,
    "heartbeat": {},  # {enabled, every_min, checks: [...], quiet_from, quiet_to} (heartbeat.py)
    "sync": {},  # {enabled, folder, include_secrets}: encrypted backup and sync between PCs (backup.py)
    "apps": {},  # built-in app connections: app -> its plain settings (apps.py); tokens live in secrets
    "a2a_server": False,  # other agents on this PC may ask JARVIS for things (a2a.py)
    "provider": "gemini",
    "embed_provider": "",  # optional override ('gemini', 'openai', ...) when active provider lacks embeddings (e.g. 'kiro')
    "smart_routing": True,  # Auto: Gemini + Kiro dual-provider workload routing
    "coding_provider": "kiro",
    "general_provider": "gemini",
    "gemini_free_tier_only": True,  # list/auto-pick working Free-Tier Gemini models unless billing is enabled
    "kiro_model": "auto",  # Kiro ACP coding model ('auto' or specific model ID from kiro-cli)
    "provider_config": {},
    "secrets": {},
    "key_binding": {},  # provider -> {url: the base URL its key was entered for, at: when}
}
PROFILE_FIELDS = ("user_name", "address", "proactive_alerts", "voice_enabled", "voice_mode", "voice_barge_in", "barge_in_mode",
                  "live_idle_timeout_s", "wake_word_enabled", "wake_word_threshold", "audio_input_device", "audio_output_device", "startup_briefing",
                  "full_control", "autonomy_level", "permissions", "presence_greetings", "followups", "onboarded", "instructions",
                  "language", "embed_provider", "smart_routing", "coding_provider", "general_provider",
                  "gemini_free_tier_only", "kiro_model", "calendars", "calendar_outlook", "gmail_address", "smtp_host", "smtp_port",
                  "imap_host", "imap_port", "heartbeat", "sync", "apps", "a2a_server", "theme", "reduced_effects",
                  "close_to_tray", "minimize_to_tray", "start_minimized")
PROVIDER_FIELDS = ("chat_model", "embed_model", "base_url")

# A key entered together with a new provider address (one save) stays bound to the new address;
# an older key is not silently reused after the address changes (Requirement 14.3).
KEY_REBIND_S = 5.0


def redact_key(value: str) -> str:
    """Only the last four characters of a key are ever shown or logged."""
    return f"…{value[-4:]}" if len(value) > 8 else "…"


def _migrate(stored: dict[str, Any]) -> dict[str, Any]:
    """v1 stored a single Gemini key and models at the top level."""
    if stored.get("version", 1) >= VERSION:
        return stored
    secrets = stored.get("secrets", {})
    if "gemini_api_key" in secrets:
        secrets["api_key:gemini"] = secrets.pop("gemini_api_key")
    stored["provider_config"] = {
        "gemini": {"chat_model": stored.pop("chat_model", ""), "embed_model": stored.pop("embed_model", ""), "base_url": ""}
    }
    stored["provider"] = "gemini"
    stored["version"] = VERSION
    return stored


class SettingsStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self.load_error: str | None = None
        self._data = self._load()

    def _load(self) -> dict[str, Any]:
        data = copy.deepcopy(DEFAULTS)
        if not self.path.exists():
            return data
        try:
            stored = _migrate(json.loads(dpapi.unprotect(self.path.read_bytes()).decode("utf-8")))
            data.update({k: v for k, v in stored.items() if k in DEFAULTS})
        except Exception as e:  # noqa: BLE001 - keep running, but say exactly what happened
            backup = self.path.with_suffix(".unreadable")
            os.replace(self.path, backup)
            self.load_error = f"Saved settings could not be decrypted ({e}); they were moved to {backup.name}."
            log.error(self.load_error)
        if data.get("provider") not in PRESETS:
            data["provider"] = "gemini"
        data["language"] = normalize_language(data.get("language"))
        data["embed_provider"] = normalize_embed_provider(data.get("embed_provider"))
        self._adopt_legacy_keys(data)
        return data

    @staticmethod
    def _adopt_legacy_keys(data: dict[str, Any]) -> None:
        """Keys saved before address binding existed get a binding to the address they were used at,
        so the first address change after an upgrade asks for the key again instead of reusing it."""
        binding = data.setdefault("key_binding", {})
        for name in list(data.get("secrets", {})):
            if name.startswith("api_key:"):
                pid = name.split(":", 1)[1]
                if pid not in binding:
                    cfg = data.get("provider_config", {}).get(pid, {})
                    binding[pid] = {"url": (cfg.get("base_url") or PRESETS.get(pid, {}).get("base_url") or "").strip(), "at": 0.0}

    def _effective_base(self, provider_id: str) -> str:
        """The URL a provider is actually reached at: the saved one, or the preset's default."""
        cfg = self._data["provider_config"].get(provider_id, {})
        return (cfg.get("base_url") or PRESETS.get(provider_id, {}).get("base_url") or "").strip()

    def _save(self) -> None:
        raw = dpapi.protect(json.dumps(self._data).encode("utf-8"))
        tmp = self.path.with_suffix(".tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, self.path)

    # ---------- profile ----------

    def get(self, key: str) -> Any:
        with self._lock:
            val = copy.deepcopy(self._data.get(key, DEFAULTS.get(key)))
            if key == "language":
                return normalize_language(val)
            if key == "embed_provider":
                return normalize_embed_provider(val)
            if key == "live_idle_timeout_s":
                return normalize_live_idle_timeout_s(val)
            if key == "wake_word_threshold":
                return normalize_wake_word_threshold(val)
            if key in ("close_to_tray", "minimize_to_tray", "start_minimized", "wake_word_enabled", "smart_routing", "gemini_free_tier_only"):
                return bool(val)
            if key == "kiro_model":
                return str(val or "auto").strip() or "auto"
            if key == "coding_provider":
                pid = str(val or "").strip().lower()
                return pid if pid in PRESETS else "kiro"
            if key == "general_provider":
                pid = str(val or "").strip().lower()
                return pid if pid in PRESETS else "gemini"
            if key == "barge_in_mode":
                barge_bool = bool(self._data.get("voice_barge_in", True))
                if val is None or str(val).strip().lower() not in BARGE_IN_MODES:
                    return "auto" if barge_bool else "manual"
                return normalize_barge_in_mode(val, fallback_enabled=barge_bool)
            if key == "voice_barge_in":
                raw_mode = self._data.get("barge_in_mode")
                if str(raw_mode or "").strip().lower() in BARGE_IN_MODES:
                    return str(raw_mode).strip().lower() != "manual"
                return bool(val)
            return val

    def update_profile(self, values: dict[str, Any]) -> None:
        with self._lock:
            if "barge_in_mode" in values:
                mode = normalize_barge_in_mode(values["barge_in_mode"])
                self._data["barge_in_mode"] = mode
                self._data["voice_barge_in"] = mode != "manual"
            elif "voice_barge_in" in values:
                enabled = bool(values["voice_barge_in"])
                self._data["voice_barge_in"] = enabled
                cur_mode = normalize_barge_in_mode(self._data.get("barge_in_mode"), fallback_enabled=enabled)
                self._data["barge_in_mode"] = ("auto" if cur_mode == "manual" else cur_mode) if enabled else "manual"
            for k, v in values.items():
                if k in PROFILE_FIELDS and k not in ("barge_in_mode", "voice_barge_in"):
                    if k == "language":
                        self._data[k] = normalize_language(v)
                    elif k == "embed_provider":
                        self._data[k] = normalize_embed_provider(v)
                    elif k == "live_idle_timeout_s":
                        self._data[k] = normalize_live_idle_timeout_s(v)
                    elif k == "wake_word_threshold":
                        self._data[k] = normalize_wake_word_threshold(v)
                    elif k in ("close_to_tray", "minimize_to_tray", "start_minimized", "wake_word_enabled", "smart_routing", "gemini_free_tier_only"):
                        self._data[k] = bool(v)
                    elif k == "kiro_model":
                        self._data[k] = str(v or "auto").strip() or "auto"
                    elif k == "coding_provider":
                        cp = str(v or "").strip().lower()
                        self._data[k] = cp if cp in PRESETS else "kiro"
                    elif k == "general_provider":
                        gp = str(v or "").strip().lower()
                        self._data[k] = gp if gp in PRESETS else "gemini"
                    else:
                        self._data[k] = v
            self._save()

    # ---------- providers ----------

    @property
    def provider(self) -> str:
        with self._lock:
            return self._data["provider"]

    def set_provider(self, provider_id: str) -> None:
        if provider_id not in PRESETS:
            raise ValueError(f"Unknown provider '{provider_id}'.")
        with self._lock:
            self._data["provider"] = provider_id
            self._save()

    def provider_cfg(self, provider_id: str | None = None) -> dict[str, str]:
        with self._lock:
            pid = provider_id or self._data["provider"]
            cfg = {"chat_model": "", "embed_model": "", "base_url": ""}
            cfg.update(self._data["provider_config"].get(pid, {}))
            if not cfg["base_url"]:
                cfg["base_url"] = PRESETS[pid]["base_url"]
            return cfg

    def set_provider_cfg(self, provider_id: str, **fields: str) -> None:
        with self._lock:
            if "base_url" in fields:
                old = self._effective_base(provider_id)
                new = (fields["base_url"] or PRESETS.get(provider_id, {}).get("base_url") or "").strip()
                if new != old:
                    bind = self._data.get("key_binding", {}).get(provider_id)
                    if bind and time.time() - bind.get("at", 0.0) < KEY_REBIND_S:
                        bind["url"] = new  # the key was entered together with this new address
            cfg = self._data["provider_config"].setdefault(provider_id, {})
            for k, v in fields.items():
                if k in PROVIDER_FIELDS:
                    cfg[k] = v
            self._save()

    def api_key(self, provider_id: str | None = None) -> str:
        """The key for this provider, or "" when it was entered for a different address and must
        be re-entered (Requirement 14.3)."""
        with self._lock:
            pid = provider_id or self._data["provider"]
            key = self._data["secrets"].get(f"api_key:{pid}", "")
            if not key:
                return ""
            bind = self._data.get("key_binding", {}).get(pid)
            if not bind:  # e.g. restored from an encrypted backup: not bound to any address
                return key
            return key if bind.get("url", "") == self._effective_base(pid) else ""

    def set_api_key(self, provider_id: str, value: str) -> None:
        with self._lock:
            name = f"api_key:{provider_id}"
            if value:
                self._data["secrets"][name] = value
                self._data["key_binding"][provider_id] = {"url": self._effective_base(provider_id), "at": time.time()}
            else:
                self._data["secrets"].pop(name, None)
                self._data["key_binding"].pop(provider_id, None)
            self._save()

    # Keys for public APIs (weather, news, ...), kept apart from AI provider keys and never shown to the model.
    def service_key(self, service: str) -> str:
        with self._lock:
            return self._data["secrets"].get(f"service_key:{service.strip().lower()}", "")

    def set_service_key(self, service: str, value: str) -> None:
        with self._lock:
            name = f"service_key:{service.strip().lower()}"
            if value:
                self._data["secrets"][name] = value
            else:
                self._data["secrets"].pop(name, None)
            self._save()

    def gmail_app_password(self) -> str:
        with self._lock:
            return self._data["secrets"].get("email:gmail_app_password", "")

    def set_gmail_app_password(self, value: str) -> None:
        cleaned = re.sub(r"\s+", "", str(value or "")) if False else "".join(str(value or "").split())
        with self._lock:
            name = "email:gmail_app_password"
            if cleaned:
                self._data["secrets"][name] = cleaned
            else:
                self._data["secrets"].pop(name, None)
            self._save()

    def gmail_credentials(self) -> dict[str, Any]:
        with self._lock:
            return {
                "address": str(self._data.get("gmail_address") or "").strip(),
                "app_password": self._data["secrets"].get("email:gmail_app_password", ""),
                "smtp_host": str(self._data.get("smtp_host") or "smtp.gmail.com").strip() or "smtp.gmail.com",
                "smtp_port": int(self._data.get("smtp_port") or 465),
                "imap_host": str(self._data.get("imap_host") or "imap.gmail.com").strip() or "imap.gmail.com",
                "imap_port": int(self._data.get("imap_port") or 993),
            }

    def service_keys(self) -> list[str]:
        """Names of the public APIs that have a saved key (not the keys)."""
        with self._lock:
            # names with a colon are JARVIS's own (connector:...), not public APIs
            return sorted(k.split(":", 1)[1] for k in self._data["secrets"] if k.startswith("service_key:") and ":" not in k.split(":", 1)[1])

    def secret_values(self) -> list[str]:
        """Every saved key, token and connector secret, longest first, so tool output can be scrubbed of them."""
        with self._lock:
            found: set[str] = set()
            for name, value in self._data["secrets"].items():
                if name.startswith("service_key:connector:"):
                    try:
                        saved = json.loads(value or "{}")
                    except ValueError:
                        saved = {}
                    found.update([str(saved.get("token") or ""), *(str(v) for v in (saved.get("env") or {}).values())])
                else:
                    found.add(str(value))
        return sorted((s for s in found if len(s) >= 8), key=len, reverse=True)

    def all_secrets(self) -> dict[str, str]:
        """Every saved key and token by name, for an encrypted backup only."""
        with self._lock:
            return dict(self._data["secrets"])

    def merge_secrets(self, items: dict[str, str]) -> int:
        """Bring in keys and tokens from an encrypted backup; returns how many were new or changed."""
        with self._lock:
            changed = {k: str(v) for k, v in items.items() if isinstance(k, str) and ":" in k and v and self._data["secrets"].get(k) != v}
            self._data["secrets"].update(changed)
            if changed:
                self._save()
            return len(changed)

    def set_connectors(self, items: list[dict[str, Any]]) -> None:
        with self._lock:
            self._data["connectors"] = items
            self._save()

    def public(self) -> dict[str, Any]:
        pid = self.provider
        cfg = self.provider_cfg(pid)
        key = self.api_key(pid)
        with self._lock:
            keyed = sorted(k.split(":", 1)[1] for k in self._data["secrets"] if k.startswith("api_key:"))
            profile = {k: self._data.get(k, DEFAULTS.get(k)) for k in PROFILE_FIELDS}
            gmail_pw = self._data["secrets"].get("email:gmail_app_password", "")
        profile["language"] = normalize_language(profile.get("language"))
        profile["embed_provider"] = normalize_embed_provider(profile.get("embed_provider"))
        profile["live_idle_timeout_s"] = normalize_live_idle_timeout_s(profile.get("live_idle_timeout_s"))
        profile["wake_word_threshold"] = normalize_wake_word_threshold(profile.get("wake_word_threshold"))
        for tray_key in ("close_to_tray", "minimize_to_tray", "start_minimized", "wake_word_enabled", "smart_routing", "gemini_free_tier_only"):
            profile[tray_key] = bool(profile.get(tray_key, DEFAULTS.get(tray_key, False)))
        profile["kiro_model"] = str(profile.get("kiro_model") or "auto").strip() or "auto"
        cp = str(profile.get("coding_provider") or "kiro").strip().lower()
        profile["coding_provider"] = cp if cp in PRESETS else "kiro"
        gp = str(profile.get("general_provider") or "gemini").strip().lower()
        profile["general_provider"] = gp if gp in PRESETS else "gemini"
        raw_barge = profile.get("voice_barge_in", True)
        if profile.get("barge_in_mode") in BARGE_IN_MODES:
            mode = str(profile["barge_in_mode"])
        else:
            mode = "auto" if raw_barge else "manual"
        profile["barge_in_mode"] = mode
        profile["voice_barge_in"] = mode != "manual"
        profile["onboarded"] = bool(profile.get("onboarded")) or bool(keyed) or bool(cfg["chat_model"])
        return {
            **profile,
            "provider": pid,
            "base_url": cfg["base_url"],
            "chat_model": cfg["chat_model"],
            "embed_model": cfg["embed_model"],
            "has_api_key": bool(key),
            "has_gmail_app_password": bool(gmail_pw),
            "gmail_app_password_hint": f"…{gmail_pw[-4:]}" if len(gmail_pw) >= 8 else "",
            # Gateways and local servers (self-hosted gateways, Ollama) work without a key.
            "ready": (bool(key) or not PRESETS[pid]["needs_key"]) and bool(cfg["chat_model"]),
            "api_key_hint": f"…{key[-4:]}" if len(key) >= 8 else "",
            "providers_with_keys": keyed,
            "load_error": self.load_error,
        }
