"""Process-safe structured JSONL voice pipeline trace logger for agent & backend."""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from jarvis_common.logs import _SafeRotatingFileHandler
from jarvis_common.paths import logs_dir

TRACE_MAX_BYTES = 5_000_000
TRACE_BACKUPS = 3

_SECRET_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"\bsk-[0-9A-Za-z_-]{16,}"),
    re.compile(r"\bgh[pousr]_[0-9A-Za-z]{20,}"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._-]{12,}"),
)
_B64_BLOB_RE = re.compile(r"^[A-Za-z0-9+/=_-]{160,}$")

_LOCK = threading.RLock()
_HANDLERS: dict[tuple[str, str], _SafeRotatingFileHandler] = {}


def _scrub_value(val: Any, secrets: tuple[str, ...]) -> Any:
    if isinstance(val, (bytes, bytearray, memoryview)):
        return f"<pcm:{len(val)}B>"
    if isinstance(val, str):
        out = val
        for s in secrets:
            if s and len(s) >= 6 and s in out:
                out = out.replace(s, "[hidden]")
        for pat in _SECRET_PATTERNS:
            out = pat.sub("[hidden]", out)
        stripped = out.strip()
        if _B64_BLOB_RE.match(stripped):
            return f"<blob:{len(stripped)}ch>"
        if len(out) > 400:
            return out[:400] + "…"
        return out
    if isinstance(val, dict):
        clean: dict[str, Any] = {}
        for k, v in val.items():
            ks = str(k)
            clean_k = _scrub_value(ks, secrets)
            if ks.lower() in {"pcm", "audio", "raw", "b64", "api_key", "token", "secret", "password"} and isinstance(v, (str, bytes, bytearray)):
                clean[clean_k] = f"<redacted:{len(v)}>"
            else:
                clean[clean_k] = _scrub_value(v, secrets)
        return clean
    if isinstance(val, (list, tuple)):
        return [_scrub_value(x, secrets) for x in val[:20]]
    return val


def trace_path(component: str) -> Path:
    """Return process-scoped trace file path under the active JARVIS logs directory."""
    comp = "backend" if str(component).strip().lower() == "backend" else "agent"
    return logs_dir() / f"{comp}-voice-trace.jsonl"


def _get_handler(component: str) -> _SafeRotatingFileHandler:
    path = trace_path(component)
    key = (component, str(path))
    h = _HANDLERS.get(key)
    if h is None:
        h = _SafeRotatingFileHandler(path, maxBytes=TRACE_MAX_BYTES, backupCount=TRACE_BACKUPS, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(message)s"))
        _HANDLERS[key] = h
    return h


def close_trace_handlers() -> None:
    """Flush and close cached trace file handlers (safe for tests/shutdown)."""
    with _LOCK:
        for h in _HANDLERS.values():
            try:
                h.flush()
                h.close()
            except Exception:  # noqa: BLE001
                pass
        _HANDLERS.clear()


def trace_event(
    component: str,
    stage: str,
    *,
    session_id: str = "",
    turn_id: int = 0,
    epoch: int | None = None,
    fsm_state: str = "",
    data: dict[str, Any] | None = None,
    secrets: Iterable[str] = (),
) -> dict[str, Any]:
    """Append a single scrubbed JSONL voice trace record atomically under lock."""
    comp = "backend" if str(component).strip().lower() == "backend" else "agent"
    sec = tuple(str(s) for s in secrets if s)
    entry: dict[str, Any] = {
        "ts_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
        "mono_ms": int(time.monotonic() * 1000),
        "component": comp,
        "session_id": str(session_id or "")[:64],
        "turn_id": int(turn_id or 0),
        "stage": str(stage),
        "data": _scrub_value(dict(data or {}), sec),
    }
    if epoch is not None:
        entry["epoch"] = int(epoch)
    if fsm_state:
        entry["fsm_state"] = str(fsm_state)
    line = json.dumps(entry, ensure_ascii=False, default=str)
    with _LOCK:
        try:
            h = _get_handler(comp)
            h.emit(logging.makeLogRecord({"msg": line}))
        except Exception:  # noqa: BLE001 - tracing must never crash real-time audio paths
            pass
    return entry


def read_voice_trace(n: int = 100) -> list[dict[str, Any]]:
    """Read and timestamp-sort recent JSONL trace entries across backend and agent traces."""
    limit = max(1, min(int(n or 100), 500))
    entries: list[dict[str, Any]] = []
    for comp in ("backend", "agent"):
        p = trace_path(comp)
        if not p.is_file():
            continue
        try:
            with p.open("rb") as f:
                size = f.seek(0, 2)
                f.seek(max(0, size - 262144))
                raw = f.read().decode("utf-8", "replace")
            for ln in raw.splitlines()[-limit:]:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    item = json.loads(ln)
                    if isinstance(item, dict) and "stage" in item:
                        entries.append(item)
                except ValueError:
                    continue
        except OSError:
            continue
    entries.sort(key=lambda r: (str(r.get("ts_utc", "")), int(r.get("mono_ms") or 0)))
    return entries[-limit:]
