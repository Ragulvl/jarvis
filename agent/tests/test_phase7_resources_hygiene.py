"""Phase 7 agent tests: consolidated JARVIS_DATA_DIR paths, perf Meter lifecycle, lightweight presence lookup, and DownloadWatcher pruning."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

from jarvis_agent import __main__ as agent_main, actions, extras, perf, voice, webdrive, win  # noqa: E402


class Phase7AgentResourceAndPathTests(unittest.TestCase):
    def test_voice_webdrive_and_actions_consolidate_onto_jarvis_data_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as sentinel_local:
            with mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td, "LOCALAPPDATA": sentinel_local}):
                vd = voice.voice_dir()
                bp = webdrive._profile()
                jd = actions._jarvis_dir()

            self.assertEqual(vd.resolve(), (Path(td) / "voice").resolve())
            self.assertEqual(bp.resolve(), (Path(td) / "browser-profile").resolve())
            self.assertEqual(jd.resolve(), Path(td).resolve())
            self.assertFalse((Path(sentinel_local) / "JARVIS").exists())

    def test_perf_meter_reads_and_closes_idempotently(self) -> None:
        m = perf.Meter()
        try:
            reading = m.read()
            self.assertIn("cpu_percent", reading)
            self.assertIn("disk_active_percent", reading)
            if reading["cpu_percent"] is not None:
                self.assertGreaterEqual(reading["cpu_percent"], 0.0)
                self.assertLessEqual(reading["cpu_percent"], 100.0)
        finally:
            m.close()
            m.close()  # idempotent
        self.assertIsNone(m._query)

    def test_presence_uses_top_foreground_app_without_inspecting_all_windows(self) -> None:
        fake_meter = mock.MagicMock(peak=mock.MagicMock(return_value=0.0))
        with mock.patch.object(agent_main, "_meter", fake_meter), \
                mock.patch("jarvis_agent.win.top_foreground_app", return_value={"front_app": "notepad", "front_title": "Notes"}) as m_top, \
                mock.patch("jarvis_agent.win.inspect_windows") as m_inspect:
            res = agent_main._presence()
        m_top.assert_called_once_with()
        m_inspect.assert_not_called()
        self.assertEqual(res.get("front_app"), "notepad")
        self.assertEqual(res.get("front_title"), "Notes")

    def test_download_watcher_caps_seen_set_and_reports_new_downloads(self) -> None:
        with tempfile.TemporaryDirectory() as d, mock.patch.object(extras, "_downloads_dir", lambda: Path(d)):
            reported: list[dict] = []
            w = extras.DownloadWatcher(reported.append)
            w._seen = {f"stale_{i}.zip" for i in range(2500)}
            p = Path(d) / "fresh.txt"
            p.write_bytes(b"abc")
            w.tick()
            # Pruned vanished names after exceeding bound, while keeping freshly present candidate out of _seen until settled
            self.assertLessEqual(len(w._seen), 10)
            w.tick()
            self.assertEqual([e["name"] for e in reported], ["fresh.txt"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
