"""Phase 13 tests: Gmail SMTP/IMAP email transport, anti-lie contract, task-scoped grants, and garbled delete guard."""
from __future__ import annotations

import asyncio
from datetime import datetime
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

from jarvis_common import voice_trace  # noqa: E402
from jarvis_backend import briefing, live, permissions, tools  # noqa: E402
from jarvis_backend.api import SPOKEN_NO, SPOKEN_YES, classify_spoken_confirmation  # noqa: E402
from jarvis_backend.main import create_app  # noqa: E402


class EmailTransportAndAntiLieTests(unittest.IsolatedAsyncioTestCase):
    async def test_send_email_smtp_direct_and_secret_scrubbing(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict("os.environ", {"JARVIS_DATA_DIR": td}):
            app = create_app(port=8765, token="test-email-tok")
            svc = app.state.services
            secret_pw = "abcd efgh ijkl mnop"
            agent_calls: list[tuple[str, dict]] = []

            async def fake_call(action: str, args: dict | None = None, timeout: float = 20.0):
                agent_calls.append((action, dict(args or {})))
                return {"ok": True}

            svc.bridge.call = fake_call  # type: ignore[assignment]
            sent_messages: list[object] = []

            class _FakeSMTP:
                def __init__(self, host: str, port: int, timeout: float = 15.0) -> None:
                    self.host = host
                    self.port = port

                def login(self, user: str, pw: str) -> None:
                    self.user = user
                    self.pw = pw

                def send_message(self, msg):
                    sent_messages.append(msg)
                    return {}

                def noop(self):
                    return (250, b"OK")

                def quit(self) -> None:
                    return None

            transport = httpx.ASGITransport(app=app)
            auth = {"Authorization": "Bearer test-email-tok"}
            try:
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                    r_put = await client.put(
                        "/api/settings",
                        headers=auth,
                        json={"gmail_address": "owner@gmail.com", "gmail_app_password": secret_pw},
                    )
                    self.assertEqual(r_put.status_code, 200)
                    pub = r_put.json()
                    self.assertEqual(pub["gmail_address"], "owner@gmail.com")
                    self.assertTrue(pub["has_gmail_app_password"])
                    self.assertNotIn("abcdefghijklmnop", json.dumps(pub))
                    self.assertNotIn(secret_pw, json.dumps(pub))

                    with mock.patch("smtplib.SMTP_SSL", _FakeSMTP), mock.patch("imaplib.IMAP4_SSL") as mock_imap:
                        mock_imap.return_value.login.return_value = ("OK", [])
                        mock_imap.return_value.list.return_value = ("OK", [b'(\\HasNoChildren \\Sent) "/" "[Gmail]/Sent Mail"'])
                        mock_imap.return_value.select.return_value = ("OK", [b"1"])
                        mock_imap.return_value.noop.return_value = ("OK", [])
                        r_test = await client.post("/api/email/test", headers=auth, json={})
                        self.assertEqual(r_test.status_code, 200)
                        self.assertTrue(r_test.json()["ok"])
                        self.assertTrue(r_test.json()["smtp_ok"])
                        self.assertTrue(r_test.json()["imap_ok"])

                # Approve send_email via spoken "Yeah, do it" -> executes SMTP directly with ZERO browsers opened
                svc.live.turns = 1
                svc.live.heard = "send a gmail to KIT27.AD43@gmail.com saying hi"
                svc.live.fsm.note_user_transcript(svc.live.heard)
                res1 = await svc.live.run_tool("send_email", {"to": "KIT27.AD43@gmail.com", "subject": "Hi", "body": "Hello from Jarvis"})
                self.assertFalse(res1["ok"])
                self.assertTrue(res1.get("needs_confirmation"))

                svc.live.turns = 2
                svc.live.heard = "Yeah, do it."
                svc.live.fsm.note_user_transcript(svc.live.heard)
                with mock.patch("smtplib.SMTP_SSL", _FakeSMTP):
                    res2 = await svc.live.run_tool("send_email", {"to": "KIT27.AD43@gmail.com", "subject": "Hi", "body": "Hello from Jarvis"})
                self.assertTrue(res2["ok"])
                payload = res2["result"]
                self.assertTrue(payload["sent"])
                self.assertEqual(payload["transport"], "gmail_smtp")
                self.assertTrue(payload["message_id"])
                self.assertEqual(len(sent_messages), 1)
                self.assertEqual(agent_calls, [])  # Never opened Outlook, Chrome, or Playwright

                # Check IMAP Sent folder cleanly
                raw_hdr = b"From: owner@gmail.com\r\nTo: KIT27.AD43@gmail.com\r\nSubject: Hi\r\nDate: Mon, 14 Dec 2026 10:00:00 +0530\r\nMessage-ID: <1@gmail.com>\r\n\r\n"

                class _FakeIMAP:
                    def __init__(self, *a, **kw) -> None:
                        pass

                    def login(self, *a) -> None:
                        return None

                    def list(self):
                        return ("OK", [b'(\\HasNoChildren \\Sent) "/" "[Gmail]/Sent Mail"'])

                    def select(self, *_a, **_kw):
                        return ("OK", [b"1"])

                    def search(self, *_a):
                        return ("OK", [b"1"])

                    def fetch(self, *_a):
                        return ("OK", [(b"1 (BODY[HEADER] {10})", raw_hdr)])

                    def logout(self) -> None:
                        return None

                with mock.patch("imaplib.IMAP4_SSL", _FakeIMAP):
                    sent_res = await svc.live.run_tool("check_sent_email", {"limit": 5})
                self.assertTrue(sent_res["ok"])
                raw_tagged = str(sent_res["result"])
                self.assertIn("[DATA from gmail", raw_tagged)
                json_line = raw_tagged.splitlines()[1]
                sent_payload = json.loads(json_line)
                self.assertEqual(sent_payload["count"], 1)
                self.assertEqual(sent_payload["messages"][0]["to"], "KIT27.AD43@gmail.com")
            finally:
                svc.db.close()
                voice_trace.close_trace_handlers()

    async def test_send_email_without_smtp_opens_single_gmail_draft_and_never_lies(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict("os.environ", {"JARVIS_DATA_DIR": td}):
            app = create_app(port=8765, token="test-draft-tok")
            svc = app.state.services
            agent_calls: list[tuple[str, dict]] = []

            async def fake_call(action: str, args: dict | None = None, timeout: float = 20.0):
                agent_calls.append((action, dict(args or {})))
                return {"opened": args.get("url") if args else "", "in": "default browser"}

            svc.bridge.call = fake_call  # type: ignore[assignment]
            try:
                svc.live.turns = 1
                svc.live.heard = "send a gmail to KIT27.AD43@gmail.com"
                svc.live.fsm.note_user_transcript(svc.live.heard)
                r1 = await svc.live.run_tool("send_email", {"to": "KIT27.AD43@gmail.com", "subject": "Test", "body": "Hi"})
                self.assertTrue(r1.get("needs_confirmation"))

                svc.live.turns = 2
                svc.live.heard = "Go ahead"
                svc.live.fsm.note_user_transcript(svc.live.heard)
                r2 = await svc.live.run_tool("send_email", {"to": "KIT27.AD43@gmail.com", "subject": "Test", "body": "Hi"})
                self.assertTrue(r2["ok"])
                payload = r2["result"]
                self.assertFalse(payload["sent"])
                self.assertEqual(payload["status"], "draft_opened_in_browser")
                self.assertTrue(payload["needs_user_click_send"])
                self.assertEqual(len(agent_calls), 1)
                self.assertEqual(agent_calls[0][0], "open_url")
                self.assertIn("https://mail.google.com/mail/?view=cm", agent_calls[0][1]["url"])
                self.assertNotIn("mailto:", agent_calls[0][1]["url"].lower())
            finally:
                svc.db.close()
                voice_trace.close_trace_handlers()


class AutonomyAndConfirmationGuardTests(unittest.IsolatedAsyncioTestCase):
    def test_routine_navigation_auto_and_destructive_gated(self) -> None:
        for t in ("open_app", "open_url", "web_navigate", "web_reload", "list_folder", "open_path", "check_sent_email"):
            dec, _cap = permissions.decide(tools.BY_NAME[t], {}, None, False, read_private=False, autonomy="standard")
            self.assertEqual(dec, "allow", f"{t} must run without confirmation in standard mode")
        for t in ("send_email", "delete_path", "empty_recycle_bin"):
            dec, _cap = permissions.decide(tools.BY_NAME[t], {"path": "x", "to": "a@b.com"}, None, False, autonomy="standard")
            self.assertEqual(dec, "ask", f"{t} must require confirmation")

    def test_spoken_classifier_accepts_natural_yes_and_rejects_garble(self) -> None:
        for y in ("Yeah", "yep", "Do it.", "Go ahead", "Sure, send it", "Delete it", "Remove it", "Both"):
            self.assertEqual(classify_spoken_confirmation(y), "yes", y)
            self.assertTrue(SPOKEN_YES.search(y), y)
        for n in ("No", "Nope", "Wait", "Cancel", "Skip it", "Don't delete that"):
            self.assertEqual(classify_spoken_confirmation(n), "no", n)
            self.assertTrue(SPOKEN_NO.search(n), n)
        for u in ("a libra", "2 8 2 8", "음", "오케이", "Evet", ""):
            self.assertEqual(classify_spoken_confirmation(u), "unclear", u)

    async def test_a_libra_blocks_pending_and_ungated_delete_of_hermes_setup(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict("os.environ", {"JARVIS_DATA_DIR": td}):
            app = create_app(port=8765, token="test-del-tok")
            svc = app.state.services
            deleted_paths: list[str] = []

            async def fake_call(action: str, args: dict | None = None, timeout: float = 20.0):
                if action == "delete_path":
                    deleted_paths.append(str((args or {}).get("path")))
                    return {"moved_to_recycle_bin": (args or {}).get("path")}
                return {"ok": True}

            svc.bridge.call = fake_call  # type: ignore[assignment]
            try:
                target = r"C:\Users\demo\Downloads\Hermes-Setup.exe"
                svc.live.turns = 1
                svc.live.heard = "delete Hermes-Setup.exe"
                svc.live.fsm.note_user_transcript(svc.live.heard)
                ask_res = await svc.live.run_tool("delete_path", {"path": target})
                self.assertFalse(ask_res["ok"])
                self.assertTrue(ask_res.get("needs_confirmation"))

                # Garbled transcript "a libra" must NEVER approve deletion
                svc.live.turns = 2
                svc.live.heard = "a libra"
                svc.live.fsm.note_user_transcript("a libra")
                svc.live.fsm.awaiting_confirm = True
                libra_res = await svc.live.run_tool("delete_path", {"path": target})
                self.assertFalse(libra_res["ok"])
                self.assertTrue(libra_res.get("needs_clarification"))
                self.assertFalse(libra_res.get("deleted", False))
                self.assertEqual(deleted_paths, [])

                # Also verify ungrounded "a libra" is blocked even if full_control=True
                svc.settings.update_profile({"full_control": True})
                svc.live._on_interrupt = None
                svc.bridge.voice_events.clear()
                svc.live.turns = 3
                svc.live.fsm.awaiting_confirm = False
                blk = live.check_live_tool_grounding("delete_path", {"path": target}, "a libra", ["a libra"], awaiting_confirm=False)
                self.assertIsNotNone(blk)
                self.assertEqual(blk["reason"], "ungrounded_delete")

                # Clear "Yeah" on the real pending prompt deletes cleanly
                svc.settings.update_profile({"full_control": False})
                svc.live.fsm.awaiting_confirm = True
                svc.live.turns = 4
                svc.live.heard = "Yeah"
                svc.live.fsm.note_user_transcript("Yeah")
                ok_res = await svc.live.run_tool("delete_path", {"path": target})
                self.assertTrue(ok_res["ok"], f"Expected 'Yeah' to confirm delete_path cleanly, got {ok_res}")
                self.assertEqual(deleted_paths, [target])
            finally:
                svc.db.close()
                voice_trace.close_trace_handlers()

    async def test_task_scoped_batch_grant_avoids_repeated_prompts(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict("os.environ", {"JARVIS_DATA_DIR": td}):
            app = create_app(port=8765, token="test-batch-tok")
            svc = app.state.services
            deleted: list[str] = []

            async def fake_call(action: str, args: dict | None = None, timeout: float = 20.0):
                if action == "delete_path":
                    deleted.append(str((args or {}).get("path")))
                    return {"moved_to_recycle_bin": (args or {}).get("path")}
                return {"ok": True}

            svc.bridge.call = fake_call  # type: ignore[assignment]
            try:
                p1 = r"C:\Users\demo\Downloads\a-setup.exe"
                p2 = r"C:\Users\demo\Downloads\b-setup.exe"
                svc.live.turns = 1
                svc.live.heard = "delete those installers in Downloads"
                svc.live.fsm.note_user_transcript(svc.live.heard)
                r1 = await svc.live.run_tool("delete_path", {"path": p1})
                self.assertTrue(r1.get("needs_confirmation"))

                svc.live.turns = 2
                svc.live.heard = "Yes, delete all of them"
                svc.live.fsm.note_user_transcript(svc.live.heard)
                r2 = await svc.live.run_tool("delete_path", {"path": p1})
                self.assertTrue(r2["ok"])

                # Same folder batch item #2 executes immediately within the 60s task grant without re-prompting
                r3 = await svc.live.run_tool("delete_path", {"path": p2})
                self.assertTrue(r3["ok"], f"Expected batch task grant to skip re-prompting, got {r3}")
                self.assertEqual(deleted, [p1, p2])
            finally:
                svc.db.close()
                voice_trace.close_trace_handlers()

    def test_gmail_request_blocks_outlook_launch(self) -> None:
        blk = live.check_live_tool_grounding("open_app", {"name": "outlook"}, "send a gmail to friend", [])
        self.assertIsNotNone(blk)
        self.assertEqual(blk["reason"], "ungrounded_target")

    def test_briefing_excludes_jarvis_ui_and_empty_reminders(self) -> None:
        status = {
            "cpu_percent": 15.0,
            "cpu_cores": 8,
            "process_count": 120,
            "memory": {"used_percent": 65.0, "used_gb": 10.4, "total_gb": 16.0},
            "disks": [{"drive": "C:\\", "used_percent": 50.0, "free_gb": 200.0}],
            "open_apps": [{"name": "chrome", "windows": 1, "memory_mb": 400}],
            "top_cpu": [{"name": "JARVIS UI (WebView2)", "cpu_percent": 9.0}, {"name": "chrome.exe", "cpu_percent": 5.0}],
            "top_memory": [{"name": "JARVIS UI (WebView2)", "memory_mb": 900}, {"name": "chrome.exe", "memory_mb": 400}],
            "flags": [],
        }
        report = briefing.facts(status, [], [], None, None, datetime(2026, 12, 14, 9, 0))
        self.assertNotIn("JARVIS UI", report)
        self.assertNotIn("No pending reminders", report)
        prompt = briefing.opening_prompt(report, "sir", datetime(2026, 12, 14, 9, 0))
        self.assertNotIn("JARVIS UI (WebView2) 900", prompt)

    def test_self_knowledge_and_real_browser_distinction_in_live_instructions(self) -> None:
        from jarvis_backend import persona

        base = persona.build_system_prompt({"address": "sir", "language": "en"}, [], [], tools_enabled=True)
        inst = live.format_live_instruction(base, "en", greeted=True)
        # Idempotent on repeated calls
        self.assertEqual(live.format_live_instruction(inst, "en", greeted=True), inst)

        for out in (inst, live.format_live_instruction("", "en")):
            low = out.lower()
            # Settings UI self-knowledge
            self.assertIn("Settings -> General -> Email (Gmail)", out)
            self.assertIn("Test connection", out)
            self.assertIn("Settings -> Voice", out)
            self.assertIn("Settings -> AI & models", out)
            self.assertIn("myaccount.google.com/apppasswords", out)
            self.assertIn("never tell the user to paste their gmail app password into an external app", low)

            # Real browser vs separate unsigned background Playwright browser
            self.assertIn("open_url", out)
            self.assertIn("never say the user is signed out of chrome", low)
            self.assertIn("separate unsigned background browser", low)
            self.assertIn("returned ok=true", low)


if __name__ == "__main__":
    unittest.main(verbosity=2)
