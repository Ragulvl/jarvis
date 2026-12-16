"""Stage 2 (v0.2.0) backend tests: wake settings, download/status endpoints, restore logic, Live handoff & WebView attach."""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import types as pytypes
import unittest
from pathlib import Path
from unittest import mock

import httpx

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

from google.genai import types  # noqa: E402

from jarvis_backend import live, main  # noqa: E402
from jarvis_backend.settings import SettingsStore  # noqa: E402


class _FakeSession:
    def __init__(self, events=None) -> None:
        self._events = list(events or [])

    async def send_realtime_input(self, **_kw) -> None:
        return None

    async def send_tool_response(self, **_kw) -> None:
        return None

    async def send_client_content(self, **_kw) -> None:
        return None

    async def receive(self):
        for ev in self._events:
            yield ev
        await asyncio.sleep(3600)


class _FakeConnectCM:
    def __init__(self, session) -> None:
        self._session = session

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, *a) -> bool:
        return False


class TestV020WakeWordBackend(unittest.TestCase):
    def test_wake_settings_defaults_clamping_and_api_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            store = SettingsStore(Path(td) / "settings.dat")
            self.assertFalse(store.get("wake_word_enabled"))
            self.assertEqual(store.get("wake_word_threshold"), 0.35)

            store.update_profile({"wake_word_threshold": 0.05})
            self.assertEqual(store.get("wake_word_threshold"), 0.20)
            store.update_profile({"wake_word_threshold": 1.8})
            self.assertEqual(store.get("wake_word_threshold"), 0.90)
            store.update_profile({"wake_word_threshold": True})
            self.assertEqual(store.get("wake_word_threshold"), 0.35)
            store.update_profile({"wake_word_threshold": float("nan")})
            self.assertEqual(store.get("wake_word_threshold"), 0.35)

            app = main.create_app(0, token="tok")
            svc = app.state.services
            calls: list[tuple[str, dict]] = []

            async def fake_call(action: str, args=None, timeout: float = 20.0):
                calls.append((action, dict(args or {})))
                return {"ok": True}

            svc.bridge.call = fake_call
            svc.bridge.attach(mock.Mock(), {"version": "test"})

            async def _run() -> None:
                transport = httpx.ASGITransport(app=app)
                headers = {"Authorization": "Bearer tok"}
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1", headers=headers) as client:
                    res = await client.patch("/api/settings", json={"wake_word_enabled": True, "wake_word_threshold": 0.1})
                    self.assertEqual(res.status_code, 200)
                    body = res.json()
                    self.assertTrue(body["wake_word_enabled"])
                    self.assertEqual(body["wake_word_threshold"], 0.20)

                    res_get = await client.get("/api/settings")
                    self.assertEqual(res_get.status_code, 200)
                    self.assertTrue(res_get.json()["wake_word_enabled"])
                    self.assertEqual(res_get.json()["wake_word_threshold"], 0.20)

            try:
                asyncio.run(_run())
                self.assertIn(
                    ("voice_set", {"language": "en", "enabled": True, "mode": "live", "threshold": 0.20}),
                    calls,
                )
            finally:
                svc.bridge.detach(svc.bridge.ws)
                svc.db.close()

    def test_wake_status_and_download_routes_and_voice_status_enrichment(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            app = main.create_app(0, token="tok")
            svc = app.state.services
            calls: list[tuple[str, dict]] = []
            installed = {"done": False}

            async def fake_call(action: str, args=None, timeout: float = 20.0):
                calls.append((action, dict(args or {})))
                if action == "wake_status":
                    return {
                        "enabled": svc.settings.get("wake_word_enabled"),
                        "ready": installed["done"],
                        "models_installed": installed["done"],
                        "missing": [] if installed["done"] else ["hey_jarvis_v0.1.onnx"],
                        "downloading": False,
                        "error": None,
                        "threshold": svc.settings.get("wake_word_threshold"),
                        "live_active": False,
                        "mic_open": False,
                        "mic_error": "Invalid sample rate [PaErrorCode -9997]",
                    }
                if action == "voice_download_wake_models":
                    installed["done"] = True
                    return {
                        "enabled": True,
                        "ready": True,
                        "models_installed": True,
                        "missing": [],
                        "downloading": False,
                        "error": None,
                        "threshold": svc.settings.get("wake_word_threshold"),
                        "live_active": False,
                        "mic_open": False,
                        "mic_error": "Invalid sample rate [PaErrorCode -9997]",
                    }
                if action in ("voice_status", "voice_set"):
                    return {
                        "enabled": bool(args.get("enabled")) if action == "voice_set" else bool(svc.settings.get("wake_word_enabled")),
                        "ready": installed["done"],
                        "missing": [],
                        "wake_ready": installed["done"],
                        "wake_models_installed": installed["done"],
                        "wake_missing": [] if installed["done"] else ["hey_jarvis_v0.1.onnx"],
                        "wake_downloading": False,
                        "wake_error": None,
                        "wake_threshold": svc.settings.get("wake_word_threshold"),
                        "live_active": False,
                        "mic_open": installed["done"],
                        "mic_error": "",
                    }
                return {"ok": True}

            svc.bridge.call = fake_call
            svc.bridge.attach(mock.Mock(), {"version": "test"})
            svc.settings.update_profile({"wake_word_enabled": True, "wake_word_threshold": 0.35})

            async def _run() -> None:
                transport = httpx.ASGITransport(app=app)
                headers = {"Authorization": "Bearer tok"}
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1", headers=headers) as client:
                    st0 = await client.get("/api/voice/wake/status")
                    self.assertEqual(st0.status_code, 200)
                    self.assertFalse(st0.json()["models_installed"])
                    self.assertTrue(st0.json()["wake_word_enabled"])
                    self.assertEqual(st0.json()["wake_word_threshold"], 0.35)
                    self.assertFalse(st0.json()["mic_open"])
                    self.assertIn("-9997", st0.json()["mic_error"])

                    dl = await client.post("/api/voice/wake/download")
                    self.assertEqual(dl.status_code, 200)
                    self.assertTrue(dl.json()["models_installed"])
                    self.assertTrue(dl.json()["ready"])

                    vget = await client.get("/api/voice")
                    self.assertEqual(vget.status_code, 200)
                    self.assertTrue(vget.json()["wake_word_enabled"])
                    self.assertEqual(vget.json()["wake_word_threshold"], 0.35)
                    self.assertTrue(vget.json()["mic_open"])
                    self.assertEqual(vget.json()["mic_error"], "")

                    vpost = await client.post("/api/voice", json={"enabled": False})
                    self.assertEqual(vpost.status_code, 200)
                    self.assertFalse(vpost.json()["wake_word_enabled"])

            try:
                asyncio.run(_run())
                self.assertTrue(any(a == "voice_set" and c.get("enabled") is True and c.get("mode") == "live" for a, c in calls))
            finally:
                svc.bridge.detach(svc.bridge.ws)
                svc.db.close()

    def test_restore_voice_respects_wake_word_enabled_in_live_mode(self) -> None:
        from starlette.testclient import TestClient

        for enabled_flag in (False, True):
            with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
                app = main.create_app(0, token="tok")
                svc = app.state.services
                svc.settings.update_profile({"voice_mode": "live", "wake_word_enabled": enabled_flag, "wake_word_threshold": 0.65})
                seen_actions: list[tuple[str, dict]] = []

                with TestClient(app) as client:
                    with client.websocket_connect("/ws/agent", headers={"Authorization": "Bearer tok"}) as ws:
                        ws.send_json({"type": "hello", "info": {"pid": 1}})
                        # _restore_voice sleeps 1.0s then sends audio_config (and conditionally voice_set)
                        for _ in range(3):
                            try:
                                msg = ws.receive_json()
                            except Exception:
                                break
                            act = msg.get("action")
                            seen_actions.append((str(act), dict(msg.get("args") or {})))
                            ws.send_json({"type": "result", "id": msg["id"], "ok": True, "result": {"enabled": True}})
                            if act == "audio_config" and not enabled_flag:
                                # Give a moment for any stray voice_set that should NOT happen
                                break
                            if act == "voice_set":
                                break

                if enabled_flag:
                    self.assertTrue(
                        any(a == "voice_set" and arg.get("mode") == "live" and arg.get("enabled") is True and arg.get("threshold") == 0.65 for a, arg in seen_actions),
                        f"Expected voice_set restore when wake_word_enabled=True, saw {seen_actions}",
                    )
                else:
                    self.assertFalse(
                        any(a == "voice_set" for a, _ in seen_actions),
                        f"Did not expect voice_set when wake_word_enabled=False, saw {seen_actions}",
                    )

    def test_live_voice_notifies_agent_live_state_and_waits_web_attach_on_wake(self) -> None:
        async def _run() -> None:
            agent_calls: list[tuple[str, dict]] = []
            events: list[dict] = []
            saved: list[str] = []
            ticket_issued = {"at": 0.0}
            web_frames: list[dict] = []

            class _FakeWebWS:
                async def send_json(self, data: dict) -> None:
                    web_frames.append(dict(data))

                async def send_bytes(self, data: bytes) -> None:
                    return None

            async def push(_msg: dict) -> None:
                return None

            async def call(action: str, args=None, timeout: float = 10.0):
                agent_calls.append((action, dict(args or {})))
                return {"ok": True}

            lv = live.LiveVoice(
                api_key=lambda: "k",
                push_agent=push,
                call_agent=call,
                emit=events.append,
                system_prompt=lambda: "",
                tools=[],
                run_tool=None,
                save_turn=lambda _c, _u, r, label=None: saved.append(r) or "conv-1",
                web_audio_pending=lambda: bool(ticket_issued["at"]),
            )

            # Simulate UI attaching /ws/voice-audio shortly after live_connecting (as from tray hibernation)
            async def _delayed_ui_attach() -> None:
                for _ in range(40):
                    if any(e.get("event") == "live_connecting" for e in events):
                        await asyncio.sleep(0.05)
                        await lv.attach_web_audio(_FakeWebWS(), {"aec_route": "webrtc_loopback", "sample_rate": 48000})
                        return
                    await asyncio.sleep(0.01)

            session = _FakeSession([content(turn_complete=True)])
            client = pytypes.SimpleNamespace(
                aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=lambda model, config: _FakeConnectCM(session))),
                models=pytypes.SimpleNamespace(list=lambda: []),
            )

            attach_task = asyncio.create_task(_delayed_ui_attach())
            try:
                with mock.patch("google.genai.Client", return_value=client), mock.patch.object(live, "IDLE_S", 0.2):
                    await lv.start("wake", said="open spotify")
                    await asyncio.wait_for(lv._task, 10)
            finally:
                await attach_task

            live_state_calls = [arg["active"] for act, arg in agent_calls if act == "voice_live_state"]
            self.assertEqual(live_state_calls, [True, False])
            self.assertFalse(any(act == "live_mic" and arg.get("on") is True for act, arg in agent_calls))
            start_ev = next(e for e in events if e.get("event") == "live_start")
            self.assertEqual(start_ev["audio_transport"], "web")
            self.assertEqual(start_ev["origin"], "wake")

            # Error during connect must also clear voice_live_state(active=False)
            agent_calls.clear()
            bad_client = pytypes.SimpleNamespace(
                aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=mock.Mock(side_effect=RuntimeError("boom")))),
                models=pytypes.SimpleNamespace(list=lambda: []),
            )
            with mock.patch("google.genai.Client", return_value=bad_client):
                await lv.start("button")
                await asyncio.wait_for(lv._task, 10)
            self.assertEqual([arg["active"] for act, arg in agent_calls if act == "voice_live_state"], [True, False])

        asyncio.run(_run())

    def test_wake_event_uses_acknowledgement_opening_only_for_bare_wake_and_waits_for_attach(self) -> None:
        from starlette.testclient import TestClient

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            app = main.create_app(0, token="tok")
            svc = app.state.services
            svc.settings.update_profile({"voice_mode": "live", "wake_word_enabled": False, "address": "sir"})
            started_calls: list[tuple[str, str | None, str | None]] = []

            async def fake_start(origin: str, opening: str | None = None, label: str | None = None, wait: bool = False, said: str | None = None):
                started_calls.append((origin, opening, said))
                return {"live": True}

            svc.live.start = fake_start  # type: ignore[assignment]
            with TestClient(app) as client:
                with client.websocket_connect("/ws/agent", headers={"Authorization": "Bearer tok"}) as ws:
                    ws.send_json({"type": "hello", "info": {"pid": 1}})
                    # Drain audio_config from _restore_voice without failing
                    msg = ws.receive_json()
                    ws.send_json({"type": "result", "id": msg["id"], "ok": True, "result": {"ok": True}})

                    # Bare wake ("Hey JARVIS" with no trailing text) uses spoken wake-acknowledgement opening prompt
                    ws.send_json({"type": "voice", "event": "wake", "confidence": 0.41})
                    # Wake with trailing spoken text passes said without an opening prompt override
                    ws.send_json({"type": "voice", "event": "wake", "text": "open spotify"})
                    for _ in range(30):
                        if len(started_calls) >= 2:
                            break
                        import time as _t
                        _t.sleep(0.02)

            self.assertEqual(len(started_calls), 2)
            self.assertEqual(started_calls[0][0], "wake")
            self.assertIsNotNone(started_calls[0][1])
            self.assertIn("Yes, sir?", started_calls[0][1])
            self.assertIsNone(started_calls[0][2])
            self.assertEqual(started_calls[1], ("wake", None, "open spotify"))

        # Verify LiveVoice waits for _web_attached_ev + session_ready BEFORE sending wake opening prompt
        async def _verify_order() -> None:
            order: list[str] = []
            events: list[dict] = []

            class _FakeWebWS:
                async def send_json(self, data: dict) -> None:
                    if data.get("type") == "sync" and data.get("reason") == "session_ready":
                        order.append("session_ready")

                async def send_bytes(self, _data: bytes) -> None:
                    return None

            class _RecordingSession(_FakeSession):
                async def send_realtime_input(self, **kw) -> None:
                    if kw.get("text"):
                        order.append(f"opening:{kw['text'][:24]}")

            async def _push(_msg: dict) -> None:
                return None

            async def _call(_action: str, _args=None, timeout: float = 10.0):
                return {"ok": True}

            lv = live.LiveVoice(
                api_key=lambda: "k",
                push_agent=_push,
                call_agent=_call,
                emit=events.append,
                system_prompt=lambda: "",
                tools=[],
                run_tool=None,
                save_turn=lambda _c, _u, _r, label=None: "conv-w",
                web_audio_pending=lambda: True,
            )

            async def _attach_later() -> None:
                for _ in range(50):
                    if any(e.get("event") == "live_connecting" for e in events):
                        order.append("live_connecting")
                        await asyncio.sleep(0.06)
                        order.append("attach_web_audio")
                        await lv.attach_web_audio(_FakeWebWS(), {"aec_route": "webrtc_loopback", "sample_rate": 48000})
                        return
                    await asyncio.sleep(0.01)

            session = _RecordingSession([content(turn_complete=True)])
            client = pytypes.SimpleNamespace(
                aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=lambda model, config: _FakeConnectCM(session))),
                models=pytypes.SimpleNamespace(list=lambda: []),
            )
            t = asyncio.create_task(_attach_later())
            try:
                with mock.patch("google.genai.Client", return_value=client), mock.patch.object(live, "IDLE_S", 0.2):
                    await lv.start("wake", opening=live.WAKE_OPENING_PROMPT)
                    await asyncio.wait_for(lv._task, 10)
            finally:
                await t

            connecting_ev = next(e for e in events if e.get("event") == "live_connecting")
            self.assertEqual(connecting_ev["origin"], "wake")
            self.assertEqual(order[0], "live_connecting")
            self.assertLess(order.index("attach_web_audio"), order.index("session_ready"))
            self.assertLess(order.index("session_ready"), len(order) - 1 + 1)
            opening_idx = next(i for i, item in enumerate(order) if item.startswith("opening:"))
            self.assertLess(order.index("session_ready"), opening_idx)

        asyncio.run(_verify_order())

    def test_wake_enrollment_routes_and_verifier_status(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td}):
            app = main.create_app(0, token="tok")
            svc = app.state.services
            state = {"enrolled": False, "samples": 0, "pending": 0}

            async def fake_call(action: str, args=None, timeout: float = 20.0):
                if action == "voice_wake_enroll_sample":
                    state["pending"] += 1
                    return {"ok": True, "count": state["pending"], "target": 5, "stage1_score": 0.27, "rms": 1100.0}
                if action == "voice_wake_enroll_finish":
                    state["enrolled"] = True
                    state["samples"] = state["pending"] or 5
                    state["pending"] = 0
                    return {
                        "ok": True,
                        "enrolled": True,
                        "samples": state["samples"],
                        "ready": True,
                        "models_installed": True,
                        "missing": [],
                        "downloading": False,
                        "threshold": 0.35,
                        "live_active": False,
                        "verifier_enrolled": True,
                        "verifier_samples": state["samples"],
                        "pending_samples": 0,
                    }
                if action == "voice_wake_enroll_clear":
                    state.update({"enrolled": False, "samples": 0, "pending": 0})
                    return {
                        "ok": True,
                        "enrolled": False,
                        "samples": 0,
                        "ready": True,
                        "models_installed": True,
                        "missing": [],
                        "downloading": False,
                        "threshold": 0.35,
                        "live_active": False,
                        "verifier_enrolled": False,
                        "verifier_samples": 0,
                        "pending_samples": 0,
                    }
                if action in ("wake_status", "voice_status"):
                    return {
                        "enabled": True,
                        "ready": True,
                        "models_installed": True,
                        "missing": [],
                        "downloading": False,
                        "threshold": 0.35,
                        "live_active": False,
                        "mic_open": True,
                        "mic_error": "",
                        "verifier_enrolled": state["enrolled"],
                        "verifier_samples": state["samples"],
                        "pending_samples": state["pending"],
                    }
                return {"ok": True}

            svc.bridge.call = fake_call
            svc.bridge.attach(mock.Mock(), {"version": "test"})

            async def _run() -> None:
                transport = httpx.ASGITransport(app=app)
                headers = {"Authorization": "Bearer tok"}
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1", headers=headers) as client:
                    for i in range(1, 6):
                        rs = await client.post("/api/voice/wake/enroll/sample")
                        self.assertEqual(rs.status_code, 200)
                        self.assertEqual(rs.json()["count"], i)

                    rf = await client.post("/api/voice/wake/enroll/finish")
                    self.assertEqual(rf.status_code, 200)
                    self.assertTrue(rf.json()["verifier_enrolled"])
                    self.assertEqual(rf.json()["verifier_samples"], 5)

                    ws = await client.get("/api/voice/wake/status")
                    self.assertEqual(ws.status_code, 200)
                    self.assertTrue(ws.json()["verifier_enrolled"])
                    self.assertEqual(ws.json()["verifier_samples"], 5)

                    vs = await client.get("/api/voice")
                    self.assertEqual(vs.status_code, 200)
                    self.assertTrue(vs.json()["verifier_enrolled"])

                    rc = await client.delete("/api/voice/wake/enroll")
                    self.assertEqual(rc.status_code, 200)
                    self.assertFalse(rc.json()["verifier_enrolled"])
                    self.assertEqual(rc.json()["verifier_samples"], 0)

            try:
                asyncio.run(_run())
            finally:
                svc.bridge.detach(svc.bridge.ws)
                svc.db.close()


def content(**kw):
    return types.LiveServerMessage(server_content=types.LiveServerContent(**kw))


if __name__ == "__main__":
    unittest.main()
