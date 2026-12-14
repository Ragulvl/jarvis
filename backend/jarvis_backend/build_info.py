"""Build metadata helpers for dev vs. PyInstaller-frozen JARVIS backend binaries."""
from __future__ import annotations

import json
import subprocess
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any


def _git_short_sha() -> str:
    try:
        repo = Path(__file__).resolve().parents[2]
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(repo),
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            timeout=1.5,
            text=True,
        )
        sha = out.strip()
        return sha or "dev"
    except Exception:  # noqa: BLE001
        return "dev"


def _bundled_meta_path() -> Path | None:
    meipass = getattr(sys, "_MEIPASS", None)
    candidates = []
    if meipass:
        candidates.append(Path(meipass) / "jarvis_backend" / "build_meta.json")
    candidates.append(Path(__file__).with_name("build_meta.json"))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


@lru_cache(maxsize=1)
def get_build_info() -> dict[str, Any]:
    """Return deterministic build SHA, UTC build time, and frozen packaging flag."""
    frozen = bool(getattr(sys, "frozen", False))
    if frozen:
        meta_path = _bundled_meta_path()
        if meta_path is not None:
            try:
                data = json.loads(meta_path.read_text(encoding="utf-8-sig"))
                sha = str(data.get("build_sha") or "").strip() or "unknown"
                ts = str(data.get("build_time") or "").strip() or "unknown"
                return {"build_sha": sha, "build_time": ts, "frozen": True}
            except (OSError, ValueError):
                pass
        return {"build_sha": "unknown", "build_time": "unknown", "frozen": True}
    return {"build_sha": _git_short_sha(), "build_time": "dev", "frozen": False}
