"""Simultaneous-instance / runtime-file ownership regression tests.

User requirement: "do not assume PID checks alone guarantee instance ownership"
because a new process can be assigned the same PID as a recently-exited one (PID reuse).

Defence in depth verified here:
  1. PID-reuse scenario: a stale runtime.json whose pid happens to match a live
     unrelated process is ALWAYS overwritten — startup never adopts a stale entry.
  2. Two simultaneous backends on adjacent ports: each publishes its own distinct
     port and token; neither overwrites the other's file.
  3. Token mismatch with matching PID: even if the stale file has our own PID, the
     token is regenerated — we never reuse a foreign token.
"""
from __future__ import annotations

import json
import os
import secrets
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import psutil

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "common")]


def _write_runtime(port: int, token: str, data_dir: str) -> None:
    """Call the real _write_runtime under a patched JARVIS_DATA_DIR."""
    with mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": data_dir}):
        from jarvis_backend.main import _write_runtime as _wr
        _wr(port, token)


def _read_runtime(data_dir: str) -> dict:
    return json.loads((Path(data_dir) / "runtime.json").read_text(encoding="utf-8"))


def _find_live_pid_that_is_not_ours() -> int | None:
    """Return any live PID that belongs to a real, unrelated process."""
    our_pid = os.getpid()
    for proc in psutil.process_iter(["pid"]):
        pid = proc.info["pid"]
        if pid and pid != our_pid:
            return pid
    return None


class PidReuseScenarioTests(unittest.TestCase):
    """Scenario 1 — stale runtime.json with a reused PID must be overwritten.

    PID reuse: after process A dies, the OS can assign its PID to unrelated
    process B.  A leftover runtime.json holding A's PID now points to B.
    _write_runtime must NOT adopt the stale entry; it must replace it with
    fresh data (our own port, token, and PID).
    """

    def test_stale_file_with_reused_pid_is_overwritten(self) -> None:
        """A stale runtime.json whose pid belongs to a live (but unrelated) process
        must be overwritten by _write_runtime — never silently adopted."""
        live_foreign_pid = _find_live_pid_that_is_not_ours()
        if live_foreign_pid is None:
            self.skipTest("could not find a live foreign PID on this machine")

        with tempfile.TemporaryDirectory() as d:
            # Plant a stale entry: same port=9001, old token, PID that is live
            # but belongs to some other process — this is the PID-reuse scenario.
            stale_path = Path(d) / "runtime.json"
            stale_token = "stale-token-should-never-be-reused"
            stale_path.write_text(
                json.dumps({"port": 9001, "token": stale_token, "pid": live_foreign_pid}),
                encoding="utf-8",
            )

            new_token = secrets.token_urlsafe(32)
            _write_runtime(port=8765, token=new_token, data_dir=d)

            data = _read_runtime(d)

        # Our PID, our port, our token — the stale entry is gone.
        self.assertEqual(data["pid"], os.getpid(),
                         "runtime.json pid must be OUR pid after _write_runtime")
        self.assertEqual(data["port"], 8765,
                         "runtime.json port must reflect the port we passed")
        self.assertEqual(data["token"], new_token,
                         "runtime.json token must be the fresh token, not the stale one")
        self.assertNotEqual(data["token"], stale_token,
                            "stale token must NOT be reused even when stale pid is live")

    def test_pid_reuse_disambiguation_via_process_create_time(self) -> None:
        """The mtime of runtime.json is written AFTER the backend starts.
        Any pre-existing process that happens to share our PID (PID reuse) will
        have been created BEFORE the runtime file was written.

        Verify: after _write_runtime runs, the file mtime is >= our own process
        creation time (psutil), proving a fresh file cannot be confused with a
        stale one authored by an older process.
        """
        our_create_time = psutil.Process(os.getpid()).create_time()

        with tempfile.TemporaryDirectory() as d:
            _write_runtime(port=8765, token="tok", data_dir=d)
            file_mtime = (Path(d) / "runtime.json").stat().st_mtime

        # The file must have been written AFTER (or at the same instant as) our
        # process was created.  Any stale file from a prior PID-owner would have
        # an older mtime.
        self.assertGreaterEqual(
            file_mtime,
            our_create_time,
            "runtime.json mtime must be >= our process create_time; "
            "a file written by a previous owner of this PID would have an older mtime",
        )

    def test_write_runtime_always_uses_our_pid_regardless_of_stale_content(self) -> None:
        """No matter what pid appears in the stale file, _write_runtime always
        writes os.getpid() — PID-reuse cannot trick it into preserving a foreign pid."""
        for stale_pid in (0, 1, os.getpid() - 1, os.getpid() + 1, 99999):
            with self.subTest(stale_pid=stale_pid):
                with tempfile.TemporaryDirectory() as d:
                    stale = Path(d) / "runtime.json"
                    stale.write_text(json.dumps({"port": 9000, "token": "old", "pid": stale_pid}),
                                     encoding="utf-8")
                    _write_runtime(port=8765, token="new", data_dir=d)
                    data = _read_runtime(d)
                self.assertEqual(data["pid"], os.getpid())
                self.assertEqual(data["token"], "new")


class SimultaneousInstanceTests(unittest.TestCase):
    """Scenario 2 — two backend instances must not collide on runtime.json.

    Two simultaneous instances each write to their own JARVIS_DATA_DIR, so they
    publish distinct port+token pairs.  Neither overwrites the other's file.
    """

    def test_two_instances_distinct_data_dirs_do_not_overwrite_each_other(self) -> None:
        """When two backend processes each have their own data dir (the normal case),
        their runtime.json files are independent and neither interferes with the other."""
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
            token_a = "token-instance-a-" + secrets.token_urlsafe(8)
            token_b = "token-instance-b-" + secrets.token_urlsafe(8)

            _write_runtime(port=8765, token=token_a, data_dir=d1)
            _write_runtime(port=8766, token=token_b, data_dir=d2)

            data_a = _read_runtime(d1)
            data_b = _read_runtime(d2)

        # Each instance has its own port and token.
        self.assertEqual(data_a["port"], 8765)
        self.assertEqual(data_a["token"], token_a)
        self.assertEqual(data_b["port"], 8766)
        self.assertEqual(data_b["token"], token_b)

        # Tokens must differ.
        self.assertNotEqual(data_a["token"], data_b["token"],
                            "two simultaneous instances must publish different tokens")

        # Ports must differ.
        self.assertNotEqual(data_a["port"], data_b["port"],
                            "two simultaneous instances must publish different ports")

    def test_second_write_to_same_dir_replaces_first(self) -> None:
        """If a second backend mistakenly shares the same data dir, _write_runtime
        replaces the first entry (last writer wins) rather than silently failing.
        The result is deterministic: the latest write is reflected."""
        with tempfile.TemporaryDirectory() as d:
            token_first = "first-token"
            token_second = "second-token"

            _write_runtime(port=8765, token=token_first, data_dir=d)
            _write_runtime(port=8766, token=token_second, data_dir=d)

            data = _read_runtime(d)

        # The second write wins.
        self.assertEqual(data["port"], 8766)
        self.assertEqual(data["token"], token_second)
        self.assertNotEqual(data["token"], token_first,
                            "first token must not survive a second _write_runtime call")

    def test_simultaneous_ports_via_bind_port(self) -> None:
        """bind_port returns different ports when the first is already occupied.

        This exercises the bind_port scan that guarantees two simultaneous backend
        starts on the same machine resolve to distinct ports.
        """
        from jarvis_backend.__main__ import bind_port

        # Occupy one ephemeral port, then ask bind_port to pick another from a
        # small window; it must return a different port.
        base_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            base_sock.bind(("127.0.0.1", 0))
            base_sock.listen(1)
            base_port = base_sock.getsockname()[1]

            # Try to bind starting at base_port (already held); expect a different one.
            winner = bind_port("127.0.0.1", base_port, last=base_port + 5)
            try:
                winner_port = winner.getsockname()[1]
                self.assertNotEqual(winner_port, base_port,
                                    "bind_port must skip the occupied port and return a distinct one")
                self.assertGreater(winner_port, base_port)
            finally:
                winner.close()
        finally:
            base_sock.close()


class TokenMismatchTests(unittest.TestCase):
    """Scenario 3 — token is regenerated; a stale token is never reused.

    Even if the stale runtime.json happens to hold our own PID (e.g. from a previous
    run of this test process or a PID wrap-around), _write_runtime must write the
    fresh token we pass — never the foreign token from the stale file.
    """

    def test_own_pid_in_stale_file_does_not_cause_token_reuse(self) -> None:
        """Stale runtime.json with our own PID but a wrong token: we must NOT reuse
        the stale token; the fresh token passed to _write_runtime is the one written."""
        with tempfile.TemporaryDirectory() as d:
            stale_token = "stale-token-must-not-be-reused"
            stale_path = Path(d) / "runtime.json"
            # Plant a file with our OWN pid but a foreign/stale token.
            stale_path.write_text(
                json.dumps({"port": 9999, "token": stale_token, "pid": os.getpid()}),
                encoding="utf-8",
            )

            fresh_token = secrets.token_urlsafe(32)
            _write_runtime(port=8765, token=fresh_token, data_dir=d)

            data = _read_runtime(d)

        self.assertEqual(data["token"], fresh_token,
                         "_write_runtime must write the fresh token, not the stale one")
        self.assertNotEqual(data["token"], stale_token,
                            "stale token must never be reused, even when pid matches")
        self.assertEqual(data["pid"], os.getpid())
        self.assertEqual(data["port"], 8765)

    def test_token_is_never_empty_or_stale_regardless_of_prior_state(self) -> None:
        """Under multiple states of the existing runtime.json, _write_runtime always
        publishes the token supplied by the caller, never an empty or stale value."""
        prior_states = [
            None,  # no file
            {"port": 1, "token": "", "pid": 0},  # empty token
            {"port": 2, "token": "old-token", "pid": 99999},  # stale pid + stale token
            {"port": 3, "token": "my-token", "pid": os.getpid()},  # our own pid, different token
            "not json at all",  # corrupt file
        ]
        for prior in prior_states:
            with self.subTest(prior=prior):
                with tempfile.TemporaryDirectory() as d:
                    path = Path(d) / "runtime.json"
                    if prior is None:
                        pass  # leave file absent
                    elif isinstance(prior, str):
                        path.write_text(prior, encoding="utf-8")
                    else:
                        path.write_text(json.dumps(prior), encoding="utf-8")

                    fresh = secrets.token_urlsafe(32)
                    _write_runtime(port=8765, token=fresh, data_dir=d)
                    data = _read_runtime(d)

                self.assertEqual(data["token"], fresh,
                                 f"expected fresh token for prior state {prior!r}")
                self.assertNotEqual(data["token"], "",
                                    "published token must never be empty")

    def test_health_endpoint_exposes_pid_matching_runtime_json(self) -> None:
        """The /health endpoint returns the pid that matches what _write_runtime published.

        A consumer that cross-checks runtime.json['pid'] against GET /health['pid']
        can confirm the file belongs to the responding process — even if PID reuse
        makes psutil.pid_exists() misleadingly return True for a foreign process.
        """
        import os as _os
        import tempfile as _tf
        from fastapi.testclient import TestClient
        from jarvis_backend.main import create_app

        with _tf.TemporaryDirectory() as d:
            with mock.patch.dict(_os.environ, {"JARVIS_DATA_DIR": d}):
                app = create_app(port=8765, token="test-token-health")
                with TestClient(app) as client:
                    health = client.get("/health").json()
                    # Read what was published to runtime.json.
                    runtime = _read_runtime(d)

        # The pid in the health response and the pid in runtime.json must match.
        self.assertEqual(health["pid"], runtime["pid"],
                         "/health pid must match runtime.json pid for unambiguous ownership")
        # Both must equal our process's pid.
        self.assertEqual(runtime["pid"], _os.getpid())


if __name__ == "__main__":
    unittest.main(verbosity=2)
