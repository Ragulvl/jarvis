"""Phase 6 agent hardening tests: JARVIS_DATA_DIR, atomic file writes, and desktop SECRET_FIELD guard."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

from jarvis_agent import actions, docs, uictl  # noqa: E402


class DataDirAndAtomicWriteTests(unittest.TestCase):
    def test_backup_and_doc_store_honor_jarvis_data_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as sentinel_local:
            sample = Path(td) / "source.txt"
            sample.write_text("hello", encoding="utf-8")
            with mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td, "LOCALAPPDATA": sentinel_local}):
                backup_dir = actions._backups()
                backup_path = actions._backup(sample)
                store_dir = docs._store()

            self.assertEqual(backup_dir.resolve(), (Path(td) / "backups").resolve())
            self.assertIsNotNone(backup_path)
            self.assertTrue(Path(str(backup_path)).is_file())
            self.assertEqual(Path(str(backup_path)).parent.resolve(), backup_dir.resolve())
            self.assertEqual(store_dir.resolve(), (Path(td) / "files").resolve())
            # Zero JARVIS folders leaked into sentinel LOCALAPPDATA.
            self.assertFalse((Path(sentinel_local) / "JARVIS").exists())

    def test_write_file_and_edit_file_atomic_preserve_original_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as work_dir, \
                tempfile.TemporaryDirectory() as data_dir, \
                mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": data_dir}):
            target = Path(work_dir) / "notes.txt"
            res = actions.write_file({"path": str(target), "content": "line1\r\nline2\r\n"})
            self.assertTrue(res["created"])
            self.assertEqual(target.read_bytes(), b"line1\r\nline2\r\n")

            res_app = actions.write_file({"path": str(target), "content": "line3\r\n", "append": True})
            self.assertTrue(res_app["appended"])
            self.assertEqual(target.read_bytes(), b"line1\r\nline2\r\nline3\r\n")

            res_edit = actions.edit_file({"path": str(target), "old_text": "line2", "new_text": "LINE_TWO"})
            self.assertEqual(res_edit["replaced"], 1)
            self.assertIn("LINE_TWO", target.read_text(encoding="utf-8"))

            # Simulate crash/error during os.replace: original content stays untouched, zero .tmp leftovers.
            before_bytes = target.read_bytes()
            with mock.patch("jarvis_agent.actions.os.replace", side_effect=OSError("simulated crash")):
                with self.assertRaises(OSError):
                    actions.write_file({"path": str(target), "content": "corrupted"})
                with self.assertRaises(OSError):
                    actions.edit_file({"path": str(target), "old_text": "LINE_TWO", "new_text": "BAD"})

            self.assertEqual(target.read_bytes(), before_bytes)
            leftovers = [p for p in Path(work_dir).iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])


class DesktopSecretFieldGuardTests(unittest.TestCase):
    def test_type_into_refuses_sensitive_labels_without_touching_uia_or_keyboard(self) -> None:
        sensitive = ("Password", "Enter OTP", "Credit Card CVV", "Card Number", "UPI ID", "PIN")
        for label in sensitive:
            with self.subTest(label=label), \
                    mock.patch("jarvis_agent.uictl._target") as m_target, \
                    mock.patch("jarvis_agent.uictl._ps") as m_ps, \
                    mock.patch("jarvis_agent.actions.type_text") as m_type, \
                    mock.patch("jarvis_agent.uictl.win.press") as m_press:
                out = uictl.type_into({"label": label, "text": "secret123"})
                self.assertFalse(out.get("ok"))
                self.assertEqual(out.get("status"), "blocked")
                self.assertEqual(out.get("reason"), "secret_field")
                m_target.assert_not_called()
                m_ps.assert_not_called()
                m_type.assert_not_called()
                m_press.assert_not_called()

    def test_type_into_refuses_uia_is_password_or_sensitive_metadata_even_with_generic_label(self) -> None:
        win_obj = {"hwnd": 101, "title": "App Sign-In", "app": "app"}
        uia_responses = (
            {"done": "secret_field", "picked": {"name": "Input", "type": "Edit", "is_password": True, "automation_id": "fld1", "help_text": ""}},
            {"done": "focused", "picked": {"name": "Input", "type": "Edit", "is_password": True, "automation_id": "", "help_text": ""}},
            {"done": "focused", "picked": {"name": "Box", "type": "Edit", "is_password": False, "automation_id": "txtOtpCode", "help_text": ""}},
            {"done": "focused", "picked": {"name": "Box", "type": "Edit", "is_password": False, "automation_id": "", "help_text": "Enter CVV security code"}},
        )
        for uia_out in uia_responses:
            with self.subTest(uia_out=uia_out), \
                    mock.patch("jarvis_agent.uictl._target", return_value=win_obj), \
                    mock.patch("jarvis_agent.uictl._bring_up"), \
                    mock.patch("jarvis_agent.uictl._ps", return_value=uia_out), \
                    mock.patch("jarvis_agent.uictl._click_point") as m_click, \
                    mock.patch("jarvis_agent.actions.type_text") as m_type, \
                    mock.patch("jarvis_agent.uictl.win.press") as m_press:
                out = uictl.type_into({"label": "Input", "text": "9999"})
                self.assertFalse(out.get("ok"))
                self.assertEqual(out.get("status"), "blocked")
                self.assertEqual(out.get("reason"), "secret_field")
                m_click.assert_not_called()
                m_type.assert_not_called()
                m_press.assert_not_called()

    def test_type_into_allows_normal_fields(self) -> None:
        win_obj = {"hwnd": 202, "title": "Notepad", "app": "notepad"}
        uia_out = {
            "done": "focused",
            "picked": {
                "name": "Search",
                "type": "Edit",
                "is_password": False,
                "automation_id": "searchBox",
                "help_text": "Type search query",
            },
        }
        with mock.patch("jarvis_agent.uictl._target", return_value=win_obj), \
                mock.patch("jarvis_agent.uictl._bring_up"), \
                mock.patch("jarvis_agent.uictl._ps", return_value=uia_out), \
                mock.patch("jarvis_agent.uictl.win.press") as m_press, \
                mock.patch("jarvis_agent.actions.type_text") as m_type:
            out = uictl.type_into({"label": "Search", "text": "quarterly report", "submit": True})
            self.assertEqual(out["field"], "Search")
            self.assertEqual(out["how"], "typed")
            m_type.assert_called_once_with({"text": "quarterly report"})
            m_press.assert_any_call("ctrl", "a")
            m_press.assert_any_call("enter")


if __name__ == "__main__":
    unittest.main(verbosity=2)
