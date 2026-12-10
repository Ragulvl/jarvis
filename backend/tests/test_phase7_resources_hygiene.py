"""Phase 7 backend tests: Windows-safe process-scoped logging, concurrent rollover, merged log resolution, and hygiene."""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

from jarvis_common import logs  # noqa: E402


class ConcurrentLoggingAndHygieneTests(unittest.TestCase):
    def tearDown(self) -> None:
        logs._clear_handlers(logging.getLogger())
        logs._clear_handlers(logging.getLogger("jarvis.automation"))

    def test_backend_and_agent_concurrent_rollover_has_no_permission_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = {
                **os.environ,
                "JARVIS_DATA_DIR": td,
                "PYTHONPATH": f"{Path(__file__).resolve().parents[1]};{Path(__file__).resolve().parents[2] / 'common'}",
            }
            worker_code = "\n".join([
                "import sys, logging",
                "from jarvis_common import logs",
                "comp = sys.argv[1]",
                "def small(name, level=logging.DEBUG):",
                "    h = logs._SafeRotatingFileHandler(logs.logs_dir() / f'{name}.log', maxBytes=300, backupCount=2, encoding='utf-8')",
                "    h.setLevel(level)",
                "    h.setFormatter(logs.JsonFormatter())",
                "    return h",
                "logs._file_handler = small",
                "lg = logs.setup(comp)",
                "au = logging.getLogger('jarvis.automation')",
                "for i in range(25):",
                "    lg.error('err %d ' + 'x' * 80, i)",
                "    au.info('act %d ' + 'y' * 80, i)",
            ])
            p1 = subprocess.Popen(
                [sys.executable, "-c", worker_code, "backend"],
                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            )
            p2 = subprocess.Popen(
                [sys.executable, "-c", worker_code, "agent"],
                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            )
            _, err1 = p1.communicate(timeout=20)
            _, err2 = p2.communicate(timeout=20)

            self.assertEqual(p1.returncode, 0, err1)
            self.assertEqual(p2.returncode, 0, err2)
            self.assertNotIn("PermissionError", err1)
            self.assertNotIn("PermissionError", err2)

            log_dir = Path(td) / "logs"
            self.assertTrue((log_dir / "backend.log").is_file())
            self.assertTrue((log_dir / "agent.log").is_file())
            self.assertTrue((log_dir / "backend-error.log").is_file())
            self.assertTrue((log_dir / "agent-error.log").is_file())
            self.assertTrue((log_dir / "backend-automation.log").is_file())
            self.assertTrue((log_dir / "agent-automation.log").is_file())

            with mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
                err_paths = logs.resolve_log_paths("error")
                auto_paths = logs.resolve_log_paths("automation")
                self.assertEqual({p.name for p in err_paths}, {"backend-error.log", "agent-error.log"})
                self.assertEqual({p.name for p in auto_paths}, {"backend-automation.log", "agent-automation.log"})

    def test_safe_rotating_handler_survives_external_rollover_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "locked.log"
            h = logs._SafeRotatingFileHandler(p, maxBytes=50, backupCount=1, encoding="utf-8")
            try:
                with mock.patch.object(logging.handlers.RotatingFileHandler, "doRollover", side_effect=PermissionError("locked")):
                    h.doRollover()  # must never raise into caller threads
                    rec = logging.LogRecord("t", logging.ERROR, __file__, 1, "still logs", (), None)
                    h.emit(rec)
            finally:
                h.close()
            self.assertIn("still logs", p.read_text(encoding="utf-8"))

    def test_docker_requirements_contains_tzdata(self) -> None:
        req = (Path(__file__).resolve().parents[2] / "deploy" / "docker" / "requirements.txt").read_text(encoding="utf-8")
        lines = {ln.strip().lower() for ln in req.splitlines() if ln.strip() and not ln.strip().startswith("#")}
        self.assertIn("tzdata", lines)

    def test_api_logs_merges_process_scoped_error_logs_sorted_by_ts(self) -> None:
        from fastapi.testclient import TestClient
        from jarvis_backend.main import create_app

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            log_dir = Path(td) / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            (log_dir / "backend-error.log").write_text(
                '{"ts": "2026-01-01T00:00:01Z", "level": "ERROR", "msg": "backend one"}\n',
                encoding="utf-8",
            )
            (log_dir / "agent-error.log").write_text(
                '{"ts": "2026-01-01T00:00:02Z", "level": "ERROR", "msg": "agent two"}\n',
                encoding="utf-8",
            )
            app = create_app(8799, "tok-logs")
            with TestClient(app) as c:
                r = c.get("/api/logs?file=error&n=10", headers={"Authorization": "Bearer tok-logs"})
                self.assertEqual(r.status_code, 200)
                msgs = [x["msg"] for x in r.json()["lines"]]
                self.assertEqual(msgs, ["backend one", "agent two"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
