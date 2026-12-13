"""Single-instance lock regression + characterization tests for JARVIS.

ORGANIZATION (see user review, check 3):
  Part 1  Rust InstanceLock semantics, mirrored at the OS level
          (msvcrt / fcntl) — the primitive fs2 uses.
  Part 2  Python bind_port() port-collision scan.
  Part 3  REGRESSION TESTS — deterministic, must always pass.
          Single backend per data dir: runtime.json ownership, /health
          agreement, cleanup on exit, no orphan process. Plus: two backends
          in DIFFERENT data dirs coexist.
  Part 4  CHARACTERIZATION TEST — documents what happens when the Rust
          supervisor lock is BYPASSED (backends launched directly). This is
          the BEFORE-fix race: it always PASSES; it records which outcome
          the platform produced and asserts only invariants that hold in
          every outcome. It is NOT a pass/fail regression of the fix; the
          fix itself is enforced and tested in Rust (supervisor.rs, 11 tests).

The full supervisor flow (Rust InstanceLock -> port pick -> backend spawn)
is exercised by the Rust tests; these Python tests cover the Python side.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "common")]

BACKEND_DIR = ROOT / "backend"
PORT_START = 8765
SETTLE_S = 8
_SCAN_CURSOR = 18765 + (os.getpid() % 400) * 16


def _free_port_block(span: int = 12) -> int:
    """Return the base port of `span` consecutive free loopback ports (never collides with live 8765)."""
    global _SCAN_CURSOR
    for base in range(_SCAN_CURSOR, 58000 - span, span):
        sockets: list[socket.socket] = []
        ok = True
        for offset in range(span):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                s.bind(("127.0.0.1", base + offset))
                sockets.append(s)
            except OSError:
                s.close()
                ok = False
                break
        for s in sockets:
            s.close()
        if ok:
            _SCAN_CURSOR = base + span
            return base
    raise RuntimeError(f"Could not find a free {span}-port block on 127.0.0.1")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _is_listening(port: int) -> bool:
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=1)
        s.close()
        return True
    except OSError:
        return False


def _health(port: int) -> dict | None:
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
            return json.loads(r.read())
    except Exception:
        return None


def _build_env(data_dir: str, port: int) -> dict:
    env = dict(os.environ)
    env["JARVIS_DATA_DIR"] = data_dir
    env["JARVIS_PORT"] = str(port)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONUTF8"] = "1"
    common_path = str(ROOT / "common")
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = common_path + (os.pathsep + existing_pp if existing_pp else "")
    return env


def _proc_pids(proc: subprocess.Popen) -> set[int]:
    """Return `proc.pid` plus descendant Python PIDs (Windows 3.12 venvlauncher wraps a child)."""
    pids = {proc.pid}
    try:
        import psutil

        p = psutil.Process(proc.pid)
        for child in p.children(recursive=True):
            pids.add(child.pid)
    except Exception:  # noqa: BLE001
        pass
    return pids


def _kill_proc_tree(proc: subprocess.Popen, *, hard: bool = False, timeout: float = 8.0) -> None:
    targets: list = []
    try:
        import psutil

        p = psutil.Process(proc.pid)
        targets.extend(p.children(recursive=True))
        targets.append(p)
    except Exception:  # noqa: BLE001
        targets = []
    for t in targets:
        try:
            t.kill() if hard else t.terminate()
        except Exception:  # noqa: BLE001
            pass
    if proc.poll() is None:
        try:
            proc.kill() if hard else proc.terminate()
        except Exception:  # noqa: BLE001
            pass
    deadline = time.monotonic() + timeout
    for t in targets:
        rem = max(0.1, deadline - time.monotonic())
        try:
            t.wait(timeout=rem)
        except Exception:  # noqa: BLE001
            try:
                t.kill()
                t.wait(timeout=1.0)
            except Exception:  # noqa: BLE001
                pass
    try:
        proc.wait(timeout=max(0.1, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _kill_wait(procs: list[subprocess.Popen], timeout: float = 8.0) -> None:
    for p in procs:
        _kill_proc_tree(p, hard=False, timeout=timeout)


def _rmtree_with_retry(path: str, attempts: int = 10, delay: float = 0.5) -> None:
    """Remove a tree, retrying so Windows file handles held by just-killed
    children (sqlite, log files) have time to close. Falls back to a final
    ignore-errors pass: a failed attempt NEVER leaves the test failing, but
    a clean attempt leaves no garbage in %TEMP%."""
    import shutil
    for _ in range(attempts):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(delay)
    shutil.rmtree(path, ignore_errors=True)


def _rmtree_ignore_busy(path: str) -> None:
    _rmtree_with_retry(path)


def _acquire_lock_exclusive(path: Path):
    """Mirror of Rust fs2::FileExt::try_lock_exclusive (non-blocking, exclusive).

    Opens WITHOUT truncating (the lock file is persistent) and locks byte 0
    explicitly: msvcrt.locking operates on the CURRENT file position, so both
    this helper and the child holder must seek(0) to always contend for the
    same byte region.
    """
    if sys.platform == "win32":
        import msvcrt
        f = open(path, "r+")   # no truncate; file must already exist or be touched
        try:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)  # byte 0, 1 byte
        except OSError:
            f.close()
            raise
        return f
    else:
        import fcntl
        f = open(path, "r+")
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            raise
        return f


def _release_lock(f) -> None:
    if sys.platform == "win32":
        import msvcrt
        try:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)  # unlock byte 0
        except OSError:
            pass
    else:
        import fcntl
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
    f.close()


@contextmanager
def _tmpdir():
    path = tempfile.mkdtemp()
    try:
        yield path
    finally:
        _rmtree_ignore_busy(path)


class _BackendHarness(unittest.TestCase):
    """Shared plumbing: launches real backend subprocesses, cleans up."""

    def setUp(self):
        self._procs: list[subprocess.Popen] = []
        self._data_dirs: list[str] = []

    def tearDown(self):
        _kill_wait(self._procs)
        for d in self._data_dirs:
            _rmtree_with_retry(d)

    def _new_data_dir(self) -> str:
        d = tempfile.mkdtemp()
        self._data_dirs.append(d)
        return d

    def _launch(self, data_dir: str, port: int) -> subprocess.Popen:
        env = _build_env(data_dir, port)
        proc = subprocess.Popen(
            [sys.executable, "-m", "jarvis_backend"],
            cwd=str(BACKEND_DIR),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        self._procs.append(proc)
        return proc


# ---------------------------------------------------------------------------
# Part 1 — instance lock OS semantics (mirror of Rust fs2 / InstanceLock)
# ---------------------------------------------------------------------------

class InstanceLockSemanticTests(unittest.TestCase):

    def test_exclusive_lock_prevents_second_acquisition(self):
        with _tmpdir() as d:
            lock_path = Path(d) / "instance.lock"
            lock_path.touch()
            f_a = _acquire_lock_exclusive(lock_path)
            try:
                with self.assertRaises(OSError):
                    _acquire_lock_exclusive(lock_path)
            finally:
                _release_lock(f_a)

    def test_lock_released_on_close(self):
        with _tmpdir() as d:
            lock_path = Path(d) / "instance.lock"
            lock_path.touch()
            f_a = _acquire_lock_exclusive(lock_path)
            _release_lock(f_a)
            f_b = _acquire_lock_exclusive(lock_path)
            _release_lock(f_b)

    def test_locks_on_different_dirs_do_not_conflict(self):
        with _tmpdir() as d1, _tmpdir() as d2:
            path_a = Path(d1) / "instance.lock"
            path_b = Path(d2) / "instance.lock"
            path_a.touch()
            path_b.touch()
            f_a = _acquire_lock_exclusive(path_a)
            f_b = _acquire_lock_exclusive(path_b)
            _release_lock(f_a)
            _release_lock(f_b)


# ---------------------------------------------------------------------------
# Part 2 — Python bind_port() port-collision scan
# ---------------------------------------------------------------------------

class BindPortPortCollisionTests(unittest.TestCase):

    def test_skips_occupied_port_and_binds_next(self):
        from jarvis_backend.__main__ import bind_port
        base = _free_port_block(6)
        held = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            held.bind(("127.0.0.1", base))
            held.listen(1)
            sock = bind_port("127.0.0.1", base, last=base + 5)
            try:
                got = sock.getsockname()[1]
                self.assertGreater(got, base)
                self.assertLessEqual(got, base + 5)
            finally:
                sock.close()
        finally:
            held.close()

    def test_raises_when_full_range_occupied(self):
        from jarvis_backend.__main__ import bind_port
        held = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        held.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        held.bind(("127.0.0.1", 0))
        held.listen(1)
        try:
            base = held.getsockname()[1]
            with self.assertRaises(OSError):
                bind_port("127.0.0.1", base, last=base)
        finally:
            held.close()


# ---------------------------------------------------------------------------
# Part 3 — REGRESSION TESTS (deterministic; the fix's guarantees)
# ---------------------------------------------------------------------------

class SingleBackendOwnershipTests(_BackendHarness):
    """A single backend (what the Rust lock guarantees is the ONLY one) must
    own its runtime.json, agree with /health, and clean up on exit."""

    def test_backend_owns_runtime_and_cleans_up(self):
        port = _free_port_block(12)
        data_dir = self._new_data_dir()
        proc = self._launch(data_dir, port=port)
        time.sleep(SETTLE_S)

        self.assertIsNone(proc.poll(), f"backend must stay alive; exited {proc.poll()}")

        runtime_path = Path(data_dir) / "runtime.json"
        self.assertTrue(runtime_path.exists(), "runtime.json must exist")
        runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
        self.assertIn(runtime["pid"], _proc_pids(proc),
                      "runtime.json pid must belong to the launched backend process tree")
        self.assertEqual(runtime["port"], port,
                         "runtime.json port must be the bound port")

        health = _health(port)
        self.assertIsNotNone(health, "backend must answer /health")
        self.assertEqual(health["pid"], runtime["pid"],
                        "/health pid must match runtime.json pid")
        self.assertTrue(_is_listening(port), "backend must be listening")

        # Graceful shutdown: the production path is HTTP POST /shutdown with
        # the token from runtime.json (exactly what Supervisor::kill_backend
        # does). SIGTERM/terminate() on Windows is a hard TerminateProcess —
        # the crash path — covered by the hard-kill test below.
        import urllib.request
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/shutdown",
            method="POST",
            headers={"Authorization": f"Bearer {runtime['token']}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _kill_proc_tree(proc, hard=True, timeout=5)
        time.sleep(1.5)
        self.assertFalse(runtime_path.exists(),
                         "runtime.json must be removed on graceful /shutdown exit")

    def test_hard_kill_leaves_stale_file_and_next_backend_overwrites(self):
        """Crash path: TerminateProcess (like terminate()) leaves runtime.json
        behind. A fresh backend must overwrite the stale entry and publish its
        own pid — this is the stale-file tolerance that makes the leftover
        harmless (also covered by test_runtime.py / test_instance_ownership.py).
        """
        port = _free_port_block(12)
        data_dir = self._new_data_dir()
        first = self._launch(data_dir, port=port)
        time.sleep(SETTLE_S)
        self.assertIsNone(first.poll())

        _kill_proc_tree(first, hard=True, timeout=10)  # hard kill: no lifespan cleanup
        time.sleep(1)

        runtime_path = Path(data_dir) / "runtime.json"
        self.assertTrue(runtime_path.exists(),
                        "hard kill leaves a stale runtime.json (expected)")

        second = self._launch(data_dir, port=port)
        time.sleep(SETTLE_S)
        self.assertIsNone(second.poll(), "fresh backend must start despite stale file")

        runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
        self.assertIn(runtime["pid"], _proc_pids(second),
                      "fresh backend must overwrite the stale runtime.json entry")
        h = _health(runtime["port"])
        self.assertIsNotNone(h)
        self.assertEqual(h["pid"], runtime["pid"])
    def test_no_orphan_process_after_termination(self):
        import psutil
        port = _free_port_block(12)
        data_dir = self._new_data_dir()
        proc = self._launch(data_dir, port=port)
        time.sleep(SETTLE_S)
        self.assertIsNone(proc.poll())
        family = _proc_pids(proc)

        _kill_proc_tree(proc, hard=False, timeout=10)
        time.sleep(1.5)
        self.assertFalse(any(psutil.pid_exists(pid) for pid in family),
                          "no orphan backend process may remain")


class DifferentDataDirTests(_BackendHarness):
    """Requirement 7: different data directories must run independently."""

    def test_two_backends_different_dirs_coexist(self):
        base = _free_port_block(12)
        d1 = self._new_data_dir()
        d2 = self._new_data_dir()
        a = self._launch(d1, port=base)
        time.sleep(1)
        b = self._launch(d2, port=base + 1)
        time.sleep(SETTLE_S)

        self.assertIsNone(a.poll(), f"backend A alive; exit {a.poll()}")
        self.assertIsNone(b.poll(), f"backend B alive; exit {b.poll()}")

        rt_a = json.loads((Path(d1) / "runtime.json").read_text(encoding="utf-8"))
        rt_b = json.loads((Path(d2) / "runtime.json").read_text(encoding="utf-8"))
        self.assertIn(rt_a["pid"], _proc_pids(a))
        self.assertIn(rt_b["pid"], _proc_pids(b))
        self.assertNotEqual(rt_a["token"], rt_b["token"])
        self.assertNotEqual(rt_a["port"], rt_b["port"])

        # Each answers /health on its own port.
        ha, hb = _health(rt_a["port"]), _health(rt_b["port"])
        self.assertIsNotNone(ha)
        self.assertIsNotNone(hb)
        self.assertEqual(ha["pid"], rt_a["pid"])
        self.assertEqual(hb["pid"], rt_b["pid"])


# ---------------------------------------------------------------------------
# Part 3b — lock release across process lifetime (check 5)
# ---------------------------------------------------------------------------

class LockReleaseAcrossProcessTests(unittest.TestCase):
    """Requirement 5: the OS must release the lock on BOTH normal exit and
    hard termination of the owning process. Uses a real child process
    (tests/_lock_holder.py) holding an msvcrt/fcntl lock, mirroring the Rust
    InstanceLock file handle.
    """

    def _holder(self, lock_path: Path, mode: str) -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).parent / "_lock_holder.py"), str(lock_path), mode],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        self.addCleanup(_kill_proc_tree, proc, hard=True, timeout=5)
        return proc

    def test_lock_released_on_normal_exit_and_file_persists(self):
        with _tmpdir() as d:
            lock_path = Path(d) / "instance.lock"
            lock_path.touch()
            child = self._holder(lock_path, "release")
            out, _ = child.communicate(timeout=10)
            self.assertIn("locked", out)
            self.assertEqual(child.returncode, 0, "normal exit")
            # The lock FILE must survive normal shutdown: it is never deleted.
            self.assertTrue(lock_path.exists(),
                            "instance.lock must persist after normal owner exit")
            # Parent must now be able to acquire the SAME (existing) file.
            f = _acquire_lock_exclusive(lock_path)
            _release_lock(f)
            self.assertTrue(lock_path.exists(),
                            "instance.lock must persist after re-acquire and release")

    def test_lock_released_on_hard_termination_and_file_persists(self):
        with _tmpdir() as d:
            lock_path = Path(d) / "instance.lock"
            lock_path.touch()
            child = self._holder(lock_path, "hold")
            # Wait until the child actually holds the lock.
            line = child.stdout.readline()
            self.assertIn("locked", line)

            # Prove the lock is genuinely held before killing.
            with self.assertRaises(OSError):
                _acquire_lock_exclusive(lock_path)

            _kill_proc_tree(child, hard=True, timeout=10)  # TerminateProcess: no cleanup code runs
            child.wait(timeout=10)

            # The OS must have released the lock on process death...
            f = _acquire_lock_exclusive(lock_path)
            _release_lock(f)
            # ...and the lock FILE must still exist (persistent, never deleted).
            self.assertTrue(lock_path.exists(),
                            "instance.lock must persist even after hard termination of the owner")

    def test_second_distinct_handle_same_path_rejected(self):
        # Two DIFFERENT file objects (separate opens) on the same lock path:
        # the OS must reject the second exclusive lock. This is the guard
        # against the inode-replacement race (a fresh file would be a
        # different inode and both could "win").
        with _tmpdir() as d:
            lock_path = Path(d) / "instance.lock"
            lock_path.touch()

            f_a = open(lock_path, "a")   # file object 1
            f_b = open(lock_path, "a")   # file object 2, same inode
            if sys.platform == "win32":
                import msvcrt
                msvcrt.locking(f_a.fileno(), msvcrt.LK_NBLCK, 1)
                try:
                    msvcrt.locking(f_b.fileno(), msvcrt.LK_NBLCK, 1)
                    self.fail("second distinct handle must NOT get the exclusive lock")
                except OSError:
                    pass  # expected
                msvcrt.locking(f_a.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(f_a.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    fcntl.flock(f_b.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.fail("second distinct handle must NOT get the exclusive lock")
                except OSError:
                    pass  # expected
                fcntl.flock(f_a.fileno(), fcntl.LOCK_UN)
            f_a.close()
            f_b.close()
            self.assertTrue(lock_path.exists(), "lock file persists")
# ---------------------------------------------------------------------------
# Part 4 — CHARACTERIZATION TEST (documents the pre-fix race; always passes)
# ---------------------------------------------------------------------------

class CharacterizationPythonLayerWithoutRustLock(_BackendHarness):
    """WHAT THIS IS: a record of what the PYTHON layer alone does when two
    backends are launched directly into the SAME data directory — i.e. with
    the Rust supervisor InstanceLock deliberately bypassed.

    Observed outcomes (both occur, timing-dependent):
      A. Both backends stay alive on adjacent ports (8765 / 8766), the later
         one owning runtime.json  — the original race condition.
      B. One survives; the other exits after its lifespan write collides
         (PermissionError on runtime.tmp under Windows).

    WHY IT ALWAYS PASSES: it asserts only invariants true in BOTH outcomes.
    It is NOT evidence the fix works — the fix is the Rust InstanceLock,
    proven by supervisor.rs tests (11 passing). It exists so that if the
    Python layer ever gains its own mutual exclusion, this test will show
    a changed outcome.
    """

    def test_same_dir_direct_launch_outcome(self):
        base = _free_port_block(12)
        data_dir = self._new_data_dir()
        a = self._launch(data_dir, port=base)
        b = self._launch(data_dir, port=base)
        time.sleep(SETTLE_S)

        pids_a = _proc_pids(a)
        pids_b = _proc_pids(b)
        time.sleep(0.0)
        a_alive = a.poll() is None
        b_alive = b.poll() is None

        # Invariant 1: at least one backend survived.
        self.assertTrue(a_alive or b_alive, "at least one backend must survive")

        # Invariant 2: runtime.json exists and belongs to one of the two.
        runtime_path = Path(data_dir) / "runtime.json"
        self.assertTrue(runtime_path.exists(), "runtime.json must exist")
        runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
        self.assertIn(runtime["pid"], pids_a | pids_b,
                      "runtime.json must be owned by one of the launched backends")

        outcome = "both_alive" if (a_alive and b_alive) else "one_survived"
        if a_alive and b_alive:
            # Outcome A: the documented race. Both listen somewhere in the
            # window; runtime.json is last-writer-wins.
            ports = [p for p in range(base, base + 11) if _is_listening(p)]
            self.assertGreaterEqual(len(ports), 2,
                                    "race outcome A: two backends listening")
            print(f"\n  [characterization] OUTCOME A (race): both alive, "
                  f"ports={ports}, runtime.json pid={runtime['pid']} (last writer)")
        else:
            # Outcome B: bind collision path. The survivor owns runtime.json.
            survivor = a if a_alive else b
            surv_pids = pids_a if a_alive else pids_b
            self.assertIn(runtime["pid"], surv_pids,
                          "outcome B: survivor must own runtime.json")
            print(f"\n  [characterization] OUTCOME B: one backend survived "
                  f"(pid={runtime['pid']}, wrapper={survivor.pid}, port={runtime['port']}); the other exited")

        # Invariant 3: whoever owns runtime.json answers /health with that pid.
        h = _health(runtime["port"])
        if h is not None:
            self.assertEqual(h["pid"], runtime["pid"],
                             "/health pid must match runtime.json owner")


if __name__ == "__main__":
    unittest.main(verbosity=2)