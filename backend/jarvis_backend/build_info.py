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


def _repo_version() -> str:
    try:
        pkg = Path(__file__).resolve().parents[2] / "package.json"
        if pkg.is_file():
            data = json.loads(pkg.read_text(encoding="utf-8-sig"))
            ver = str(data.get("version") or "").strip()
            if ver:
                return ver
    except Exception:  # noqa: BLE001
        pass
    return ""


@lru_cache(maxsize=1)
def get_build_info() -> dict[str, Any]:
    """Return deterministic build SHA, UTC build time, app version, and frozen flag."""
    frozen = bool(getattr(sys, "frozen", False))
    if frozen:
        meta_path = _bundled_meta_path()
        if meta_path is not None:
            try:
                data = json.loads(meta_path.read_text(encoding="utf-8-sig"))
                sha = str(data.get("build_sha") or "").strip() or "unknown"
                ts = str(data.get("build_time") or "").strip() or "unknown"
                ver = str(data.get("version") or "").strip()
                out: dict[str, Any] = {"build_sha": sha, "build_time": ts, "frozen": True}
                if ver:
                    out["version"] = ver
                return out
            except (OSError, ValueError):
                pass
        return {"build_sha": "unknown", "build_time": "unknown", "frozen": True}
    out = {"build_sha": _git_short_sha(), "build_time": "dev", "frozen": False}
    repo_ver = _repo_version()
    if repo_ver:
        out["version"] = repo_ver
    return out


@lru_cache(maxsize=1)
def get_app_version(fallback: str = "0.2.1") -> str:
    """Resolve active JARVIS version from build metadata / package.json, with static fallback."""
    ver = str(get_build_info().get("version") or "").strip()
    return ver or fallback
