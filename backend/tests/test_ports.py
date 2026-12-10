"""Port-collision fallback: bind_port must skip occupied ports and scan up to the window end."""
from __future__ import annotations

import socket
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "common")]

# No JARVIS_DATA_DIR here: bind_port never touches the data dir, and setting it
# at import time would override the one test_api.py set for its in-process app.

from jarvis_backend.__main__ import PORT_FIRST, PORT_LAST, bind_port  # noqa: E402


def _hold(port: int) -> socket.socket | None:
    """Occupy a port; None when something else already holds it."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
    except OSError:
        s.close()
        return None
    s.listen(1)
    return s


class BindPortTests(unittest.TestCase):
    def test_skips_the_occupied_start_port(self):
        held = _hold(PORT_FIRST)  # None when a live backend already sits on 8765: same collision
        try:
            # When we hold 8765 and 8766 is bindable, 8766 is the deterministic answer.
            next_free = _hold(PORT_FIRST + 1)
            if next_free is not None:
                next_free.close()
            sock = bind_port("127.0.0.1", PORT_FIRST)
            try:
                got = sock.getsockname()[1]
                self.assertGreater(got, PORT_FIRST)
                self.assertLessEqual(got, PORT_LAST)
                if held is not None and next_free is not None:
                    self.assertEqual(got, PORT_FIRST + 1)
            finally:
                sock.close()
        finally:
            if held is not None:
                held.close()

    def test_ephemeral_window_fallback(self):
        # Independent of 8765: hold an ephemeral port, resolve a window starting there.
        probe = _hold(0) or _hold(0)
        assert probe is not None
        base = probe.getsockname()[1]
        try:
            sock = bind_port("127.0.0.1", base, last=base + 3)
            try:
                got = sock.getsockname()[1]
                self.assertGreater(got, base)
                self.assertLessEqual(got, base + 3)
            finally:
                sock.close()
        finally:
            probe.close()

    def test_exhausted_range_raises(self):
        probe = _hold(0)
        assert probe is not None
        base = probe.getsockname()[1]
        try:
            with self.assertRaises(OSError):
                bind_port("127.0.0.1", base, last=base)
        finally:
            probe.close()

    def test_port_outside_window_gets_no_fallback(self):
        # A deliberately chosen port outside 8765-8775 is attempted as-is (and may fail).
        probe = _hold(0)
        assert probe is not None
        base = probe.getsockname()[1]
        try:
            with self.assertRaises(OSError):
                bind_port("127.0.0.1", base)  # default last=8775, but start<PORT_FIRST pin: last=start
        finally:
            probe.close()


if __name__ == "__main__":
    unittest.main()
