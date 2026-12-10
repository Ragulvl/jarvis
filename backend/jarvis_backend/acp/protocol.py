"""ACP JSON-RPC wire constants and binary location (K2.1)."""
from __future__ import annotations
import os
import shutil
from pathlib import Path

# kiro-cli install paths in priority order (Windows)
_CANDIDATES = [
    os.path.join(os.environ.get("LOCALAPPDATA", ""), "Kiro-Cli", "kiro-cli.exe"),
    shutil.which("kiro-cli") or "",
]

KIRO_BINARY: str = next((p for p in _CANDIDATES if p and Path(p).is_file()), "kiro-cli")
ACP_ARGS = ["acp", "--agent-engine", "v3", "--auth-method", "cli"]

PROTOCOL_VERSION = 1
