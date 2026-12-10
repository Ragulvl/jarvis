"""runtime.json publication: atomic write, pid inclusion, stale-file overwrite."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock


class RuntimeWriteTests(unittest.TestCase):
    def _write(self, port, token):
        from jarvis_backend.main import _write_runtime
        _write_runtime(port, token)

    def test_writes_port_token_pid(self) -> None:
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": d}):
            self._write(8123, "secret-token")
            data = json.loads((Path(d) / "runtime.json").read_text(encoding="utf-8"))
            self.assertEqual(data["port"], 8123)
            self.assertEqual(data["token"], "secret-token")
            self.assertEqual(data["pid"], os.getpid())

    def test_no_tmp_left_behind(self) -> None:
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": d}):
            self._write(8124, "t")
            files = sorted(p.name for p in Path(d).iterdir())
            self.assertEqual(files, ["runtime.json"])

    def test_stale_runtime_with_dead_pid_is_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": d}):
            stale = Path(d) / "runtime.json"
            # A pid that no live process has (pid 0 can never exist).
            stale.write_text(json.dumps({"port": 9999, "token": "old", "pid": 0}), encoding="utf-8")
            self._write(8125, "new-token")
            data = json.loads(stale.read_text(encoding="utf-8"))
            self.assertEqual(data["port"], 8125)
            self.assertEqual(data["token"], "new-token")
            self.assertEqual(data["pid"], os.getpid())

    def test_corrupt_runtime_is_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": d}):
            stale = Path(d) / "runtime.json"
            stale.write_text("not json at all", encoding="utf-8")
            self._write(8126, "t2")
            data = json.loads(stale.read_text(encoding="utf-8"))
            self.assertEqual(data["port"], 8126)
            self.assertEqual(data["pid"], os.getpid())

    def test_existing_dead_pid_number_is_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": d}):
            import psutil
            dead = max(
                (p for p in range(1, 200) if not psutil.pid_exists(p)),
                default=None,
            )
            if dead is None:
                self.skipTest("no dead pid found in low range")
            stale = Path(d) / "runtime.json"
            stale.write_text(json.dumps({"port": 9998, "token": "old", "pid": dead}), encoding="utf-8")
            self._write(8127, "t3")
            data = json.loads(stale.read_text(encoding="utf-8"))
            self.assertEqual(data["port"], 8127)
            self.assertEqual(data["pid"], os.getpid())

    def test_remove_runtime_only_removes_own_entry(self) -> None:
        from jarvis_backend.main import _remove_runtime
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": d}):
            target = Path(d) / "runtime.json"
            target.write_text(json.dumps({"port": 1, "token": "t", "pid": 999999}), encoding="utf-8")
            _remove_runtime()
            self.assertTrue(target.exists())
            target.write_text(json.dumps({"port": 1, "token": "t", "pid": os.getpid()}), encoding="utf-8")
            _remove_runtime()
            self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
