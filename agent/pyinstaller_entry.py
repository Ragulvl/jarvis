"""PyInstaller entry wrapper for jarvis-agent (avoids relative-import issues when frozen)."""
from __future__ import annotations

import sys

from jarvis_agent.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
