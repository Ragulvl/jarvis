"""Kiro CLI and ACP model discovery + caching."""
from __future__ import annotations

import asyncio
import logging
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .protocol import KIRO_BINARY

log = logging.getLogger("jarvis.acp.models")

DEFAULT_KIRO_MODELS: list[dict[str, Any]] = [
    {
        "id": "auto",
        "name": "Auto (Recommended — Free Tier)",
        "description": "Models chosen by task for optimal usage and consistent quality",
        "credits": "1.00x credits",
        "default": True,
    }
]

_CACHE_TTL_S = 300.0
_lock = threading.Lock()
_cached_models: list[dict[str, Any]] | None = None
_cached_at: float = 0.0

_UNAVAILABLE_WORDS = re.compile(r"\b(?:locked|unavailable|disabled|enterprise\s+only|not\s+available)\b", re.I)
_CLI_ROW = re.compile(r"^\s*(\*?)\s*([A-Za-z0-9][A-Za-z0-9._:/-]*)\s+([0-9]+(?:\.[0-9]+)?x\s+credits?)\s*(.*)$", re.I)
_CLI_BARE_ROW = re.compile(r"^\s*(\*?)\s*([A-Za-z0-9][A-Za-z0-9._:/-]*)(?:\s{2,}(.*))?$")


def _kiro_bin() -> str | None:
    p = Path(KIRO_BINARY)
    if p.is_file():
        return str(p)
    return shutil.which("kiro-cli")


def _normalize_auto(entry: dict[str, Any] | None = None) -> dict[str, Any]:
    base = dict(entry or {})
    return {
        "id": "auto",
        "name": "Auto (Recommended — Free Tier)",
        "description": str(base.get("description") or "Models chosen by task for optimal usage and consistent quality").strip(),
        "credits": str(base.get("credits") or "1.00x credits").strip(),
        "default": True,
    }


def _dedupe_and_order(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for row in rows:
        mid = str(row.get("id") or "").strip()
        if not mid:
            continue
        desc = str(row.get("description") or "").strip()
        cred = str(row.get("credits") or "").strip()
        if mid != "auto" and (_UNAVAILABLE_WORDS.search(desc) or _UNAVAILABLE_WORDS.search(cred) or _UNAVAILABLE_WORDS.search(mid)):
            continue
        if mid not in by_id:
            by_id[mid] = row
    auto_row = _normalize_auto(by_id.pop("auto", None))
    return [auto_row, *by_id.values()]


def parse_kiro_models_cli(output: str) -> list[dict[str, Any]]:
    """Parse `kiro-cli chat --list-models` output into structured model records."""
    rows: list[dict[str, Any]] = []
    for raw in (output or "").splitlines():
        line = raw.strip()
        if not line or line.lower().startswith("available models"):
            continue
        m = _CLI_ROW.match(raw)
        if m:
            star, mid, credits, desc = m.groups()
            rows.append({
                "id": mid.strip(),
                "name": mid.strip(),
                "description": desc.strip(),
                "credits": credits.strip(),
                "default": bool(star),
            })
            continue
        m2 = _CLI_BARE_ROW.match(raw)
        if m2:
            star, mid, desc = m2.groups()
            if mid.lower() in ("available", "models", "model", "name", "id"):
                continue
            rows.append({
                "id": mid.strip(),
                "name": mid.strip(),
                "description": (desc or "").strip(),
                "credits": "",
                "default": bool(star),
            })
    return _dedupe_and_order(rows)


def parse_acp_models_result(result: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """Extract (models, current_model_id) from ACP session/new or session/set_config_option result."""
    if not isinstance(result, dict):
        return [], ""
    current = ""
    rows: list[dict[str, Any]] = []

    for opt in result.get("configOptions") or []:
        if not isinstance(opt, dict):
            continue
        if opt.get("id") == "model" or opt.get("category") == "model":
            current = str(opt.get("currentValue") or "")
            for item in opt.get("options") or []:
                if not isinstance(item, dict):
                    continue
                mid = str(item.get("value") or item.get("id") or "").strip()
                if not mid:
                    continue
                kiro_meta = ((item.get("_meta") or {}).get("kiro") or {}) if isinstance(item.get("_meta"), dict) else {}
                mult = kiro_meta.get("rateMultiplier")
                unit = str(kiro_meta.get("rateUnit") or "credits").strip().lower()
                if unit == "credit" and mult != 1:
                    unit = "credits"
                credits = f"{float(mult):.2f}x {unit}" if isinstance(mult, (int, float)) else ""
                rows.append({
                    "id": mid,
                    "name": str(item.get("name") or mid).strip(),
                    "description": str(item.get("description") or "").strip(),
                    "credits": credits,
                    "default": mid == "auto",
                })

    if not rows:
        models_obj = result.get("models")
        avail = (models_obj.get("availableModels") if isinstance(models_obj, dict) else None) or result.get("availableModels") or []
        if isinstance(models_obj, dict) and not current:
            current = str(models_obj.get("currentModelId") or "")
        for item in avail:
            if not isinstance(item, dict):
                continue
            mid = str(item.get("modelId") or item.get("id") or item.get("value") or "").strip()
            if not mid:
                continue
            rows.append({
                "id": mid,
                "name": str(item.get("name") or mid).strip(),
                "description": str(item.get("description") or "").strip(),
                "credits": str(item.get("credits") or "").strip(),
                "default": mid == "auto",
            })

    if not rows:
        return [], current
    return _dedupe_and_order(rows), current


def update_kiro_models_cache(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ordered = _dedupe_and_order(models)
    with _lock:
        global _cached_models, _cached_at
        _cached_models = ordered
        _cached_at = time.monotonic()
    return [dict(m) for m in ordered]


def clear_kiro_models_cache() -> None:
    with _lock:
        global _cached_models, _cached_at
        _cached_models = None
        _cached_at = 0.0


def _discover_sync() -> list[dict[str, Any]]:
    kiro = _kiro_bin()
    if not kiro:
        return [dict(DEFAULT_KIRO_MODELS[0])]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        res = subprocess.run(
            [kiro, "chat", "--list-models"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=flags,
        )
        if res.returncode != 0:
            log.debug("kiro-cli --list-models exited %s: %s", res.returncode, (res.stderr or "")[:120])
            return [dict(DEFAULT_KIRO_MODELS[0])]
        parsed = parse_kiro_models_cli(res.stdout)
        return parsed or [dict(DEFAULT_KIRO_MODELS[0])]
    except Exception as e:  # noqa: BLE001
        log.debug("kiro-cli --list-models failed: %s", e)
        return [dict(DEFAULT_KIRO_MODELS[0])]


async def list_kiro_models(*, force_refresh: bool = False) -> list[dict[str, Any]]:
    """Return cached Kiro models (`auto` first), discovering via kiro-cli only when uncached or refreshed."""
    with _lock:
        if not force_refresh and _cached_models is not None and (time.monotonic() - _cached_at) < _CACHE_TTL_S:
            return [dict(m) for m in _cached_models]
    discovered = await asyncio.to_thread(_discover_sync)
    return update_kiro_models_cache(discovered)


__all__ = [
    "DEFAULT_KIRO_MODELS",
    "clear_kiro_models_cache",
    "list_kiro_models",
    "parse_acp_models_result",
    "parse_kiro_models_cli",
    "update_kiro_models_cache",
]
