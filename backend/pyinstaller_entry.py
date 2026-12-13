"""PyInstaller entry wrapper for jarvis-backend (avoids relative-import issues when frozen)."""
from __future__ import annotations

import sys

if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "-m" and sys.argv[2] == "jarvis_backend.mcpbridge.server":
        import asyncio
        from jarvis_backend.mcpbridge.server import serve

        del sys.argv[1:3]
        asyncio.run(serve())
        sys.exit(0)
    from jarvis_backend.__main__ import main

    sys.exit(main())
