import json
from pathlib import Path


def _resolve_agent_version(fallback: str = "0.2.1") -> str:
    try:
        pkg = Path(__file__).resolve().parents[2] / "package.json"
        if pkg.is_file():
            ver = str(json.loads(pkg.read_text(encoding="utf-8-sig")).get("version") or "").strip()
            if ver:
                return ver
    except Exception:  # noqa: BLE001
        pass
    return fallback


__version__ = _resolve_agent_version()
