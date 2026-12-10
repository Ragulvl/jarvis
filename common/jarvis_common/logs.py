"""Structured logging into <data>/logs: process-scoped files so backend and agent never contend on Windows."""
from __future__ import annotations

import json
import logging
import logging.handlers
import sys
from datetime import datetime, timezone
from pathlib import Path

from jarvis_common.paths import logs_dir


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        extra = getattr(record, "fields", None)
        if extra:
            entry.update(extra)
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False)


class _SafeRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler that never crashes caller threads on transient Windows file locks."""

    def doRollover(self) -> None:
        try:
            super().doRollover()
        except (PermissionError, OSError):
            if self.stream is None or getattr(self.stream, "closed", False):
                self.stream = self._open()


def _file_handler(name: str, level: int = logging.DEBUG) -> logging.Handler:
    handler = _SafeRotatingFileHandler(
        logs_dir() / f"{name}.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8"
    )
    handler.setLevel(level)
    handler.setFormatter(JsonFormatter())
    return handler


def _clear_handlers(logger: logging.Logger) -> None:
    for h in list(logger.handlers):
        logger.removeHandler(h)
        try:
            h.close()
        except Exception:  # noqa: BLE001
            pass


def resolve_log_paths(name: str) -> list[Path]:
    """Return matching log file(s) for UI/API log view ('backend', 'agent', 'error', 'automation', 'voice_trace')."""
    base = logs_dir()
    if name == "voice_trace":
        candidates = (base / "backend-voice-trace.jsonl", base / "agent-voice-trace.jsonl")
        return [p for p in candidates if p.exists()]
    if name in ("error", "automation"):
        candidates = (base / f"backend-{name}.log", base / f"agent-{name}.log", base / f"{name}.log")
        return [p for p in candidates if p.exists()]
    p = base / f"{name}.log"
    return [p] if p.exists() else []


def setup(component: str) -> logging.Logger:
    """Configure logging for `component` ("backend" or "agent") with process-scoped files."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    _clear_handlers(root)
    root.addHandler(_file_handler(component))
    root.addHandler(_file_handler(f"{component}-error", logging.ERROR))
    # The shell polls /health every second; per-request access lines would drown the log.
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    if sys.stderr is not None:
        console = logging.StreamHandler(sys.stderr)
        console.setFormatter(JsonFormatter())
        root.addHandler(console)
    # Automation actions get a per-process audit file to avoid concurrent rollover contention.
    audit = logging.getLogger("jarvis.automation")
    _clear_handlers(audit)
    audit.addHandler(_file_handler(f"{component}-automation"))
    return logging.getLogger(f"jarvis.{component}")
