"""FastAPI application: health, agent channel, and (later milestones) chat + memory."""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import psutil
from fastapi import Depends, FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from jarvis_common import logs, voice_trace
from jarvis_common.paths import data_dir, logs_dir, runtime_file

from . import __version__, gateway, live
from .build_info import get_build_info
from .api import Services, build_router
from .providers import PRESETS
from .bridge import AgentBridge, AgentError, AgentUnavailable, HEARTBEAT_TIMEOUT_S
from .db import DB
from .usage import QuotaTracker
from .llm import LLM
from .memory import MemoryStore
from .monitor import Monitor
from .connectors import Connectors
from .jobs import Jobs
from .skills import Skills
from .tasks import Tasks
from .reminders import Reminders
from .automations import Automations
from .backup import Backup
from .calendars import Calendar
from .heartbeat import Heartbeat
from .plugins import Plugins
from .agents import Agents
from .apps import Apps
from .workflows import Workflows
from . import a2a
from .settings import SettingsStore

log = logging.getLogger("jarvis.backend")


def _write_runtime(port: int, token: str) -> None:
    """Publish port/token/pid atomically so the shell (or a second launch) can find us."""
    target = runtime_file()
    # Stale-file detection: a leftover runtime.json must never block startup.
    # If another live process claims the file (and it isn't us), note it, then replace the entry.
    try:
        prev = json.loads(target.read_text(encoding="utf-8"))
        prev_pid = int(prev.get("pid") or 0)
    except (OSError, ValueError):
        prev_pid = 0
    if prev_pid and prev_pid != os.getpid() and psutil.pid_exists(prev_pid):
        log.warning("runtime.json is held by live pid %s; replacing it", prev_pid)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps({"port": port, "token": token, "pid": os.getpid()}), encoding="utf-8")
    os.replace(tmp, target)


def _remove_runtime() -> None:
    try:
        data = json.loads(runtime_file().read_text(encoding="utf-8"))
        if data.get("pid") == os.getpid():
            runtime_file().unlink()
    except (OSError, ValueError):
        pass


def create_app(port: int, token: str | None = None) -> FastAPI:
    token = token or secrets.token_urlsafe(32)
    bridge = AgentBridge()
    started = time.monotonic()
    ui_seen: dict[str, float] = {"at": 0.0}  # when the window last checked in (POST /ui/alive)
    parent_pid = int(os.environ.get("JARVIS_PARENT_PID", "0") or 0)

    async def watch_parent(app: FastAPI) -> None:
        """Exit when the shell that launched us is gone, so nothing is left running."""
        if not parent_pid:
            return
        while True:
            await asyncio.sleep(2)
            try:
                alive = psutil.Process(parent_pid).is_running()
            except psutil.Error:
                alive = False
            if not alive:
                log.warning("shell process %s is gone; shutting down", parent_pid)
                app.state.server.should_exit = True
                return

    settings = SettingsStore(data_dir() / "settings.dat")
    llm = LLM(settings)
    db = DB(data_dir() / "jarvis.db")
    llm.usage = QuotaTracker(db)
    llm.usage.prune()
    services = Services(settings=settings, llm=llm, db=db, memory=MemoryStore(db, llm), bridge=bridge, reminders=Reminders(db, bridge),
                        monitor=Monitor(bridge, settings), tasks=Tasks(db), skills=Skills(db),
                        connectors=Connectors(settings), token=token,
                        automations=Automations(db), calendar=Calendar(db, settings, bridge))
    services.monitor.busy = lambda: bool(services.live and services.live.active)
    services.plugins = Plugins(db, services.skills, settings)
    services.heartbeat = Heartbeat(settings, db, away=lambda: bool(services.initiative and services.initiative.state == "away"),
                                   busy=lambda: bool(services.live and services.live.active) or services.tasks.current is not None)
    services.apps = Apps(settings)
    services.agents = Agents(db, busy=lambda: bool(services.live and services.live.active) or services.tasks.current is not None)
    services.workflows = Workflows(db, llm)
    services.backup = Backup(settings=settings, db=db, memory=services.memory, skills=services.skills, automations=services.automations,
                             calendar=services.calendar, plugins=services.plugins)

    # Housekeeping waits until the user isn't using the PC (jobs.py).
    jobs = Jobs(db, stats=lambda: bridge.stats if bridge.connected else {},
                presence=lambda: services.initiative.state if services.initiative else "active")

    async def memory_upkeep() -> Any:
        return services.memory.maintenance()

    async def memory_summaries() -> Any:
        return await services.memory.maybe_summarize()

    async def usage_cleanup() -> Any:
        if llm.usage:
            llm.usage.prune()

    jobs.add("memory upkeep", 24 * 3600, memory_upkeep)
    jobs.add("memory summaries", 6 * 3600, memory_summaries)
    jobs.add("usage cleanup", 24 * 3600, usage_cleanup)
    services.jobs = jobs

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        _write_runtime(port, token)
        meta = get_build_info()
        log.info("backend ready", extra={"fields": {"port": port, "pid": os.getpid(), "version": __version__, **meta}})
        watcher = asyncio.create_task(watch_parent(app))
        maintenance = asyncio.create_task(jobs.run())
        reminders = asyncio.create_task(services.reminders.run())
        monitor = asyncio.create_task(services.monitor.run())
        automations = asyncio.create_task(services.automations.run())
        heartbeat = asyncio.create_task(services.heartbeat.run())
        sync = asyncio.create_task(services.backup.run())
        agents = asyncio.create_task(services.agents.run())
        initiative = asyncio.create_task(services.initiative.run()) if services.initiative else None
        if services.settings.provider == "gateway" and gateway.installed():  # the chosen AI needs it: warm it up now
            gateway.start_soon((services.settings.provider_cfg("gateway").get("base_url") or PRESETS["gateway"]["base_url"]).strip())
        try:
            yield
        finally:
            watcher.cancel()
            maintenance.cancel()
            reminders.cancel()
            monitor.cancel()
            automations.cancel()
            heartbeat.cancel()
            sync.cancel()
            agents.cancel()
            if initiative:
                initiative.cancel()
            await services.connectors.close()
            db.close()
            _remove_runtime()
            log.info("backend stopped")

    app = FastAPI(title="JARVIS backend", version=__version__, lifespan=lifespan,
                  # The schema/docs pages would be served to anyone without a token; nothing uses them.
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.token = token
    app.state.port = port
    app.state.bridge = bridge
    app.state.server = None  # set by __main__ once uvicorn.Server exists
    services.port = port
    app.state.services = services  # for the in-process API tests

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://tauri.localhost",
            "https://tauri.localhost",
            "tauri://localhost",
            "http://localhost:1420",
        ],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    def require_auth(authorization: str | None = Header(default=None)) -> None:
        supplied = (authorization or "").removeprefix("Bearer ").strip()
        if not supplied or not hmac.compare_digest(supplied, token):
            raise HTTPException(status_code=401, detail="Missing or invalid token.")

    app.include_router(build_router(services, require_auth))

    @app.exception_handler(AgentUnavailable)
    async def _agent_unavailable(_, exc: AgentUnavailable):
        return JSONResponse(status_code=503, content={"ok": False, "error": "agent_unavailable", "message": str(exc)})

    @app.exception_handler(AgentError)
    async def _agent_error(_, exc: AgentError):
        return JSONResponse(status_code=422, content={"ok": False, "error": "action_failed", "message": str(exc)})

    def _a2a_on() -> None:
        if not settings.get("a2a_server"):
            raise HTTPException(status_code=404, detail="Not found.")

    @app.get("/.well-known/agent-card.json")
    @app.get("/.well-known/agent.json")
    async def agent_card() -> dict[str, Any]:
        _a2a_on()
        return a2a.card(f"http://127.0.0.1:{port}")

    @app.post("/a2a")
    async def a2a_call(body: dict[str, Any], authorization: str | None = Header(default=None)) -> dict[str, Any]:
        """Another agent asking JARVIS for something: its own key, then the same permissions as chat."""
        _a2a_on()
        key, supplied = a2a.get_key(settings), (authorization or "").removeprefix("Bearer ").strip()
        if not key or not supplied or not hmac.compare_digest(supplied, key):
            raise HTTPException(status_code=401, detail="Missing or invalid key.")
        rid = body.get("id")
        if body.get("method") != "message/send":
            return a2a.error(rid, -32601, "Only message/send is supported.")
        text = a2a.text_of((body.get("params") or {}).get("message") or {})
        if not text:
            return a2a.error(rid, -32602, "The message has no text.")
        out = await services.run_outside(a2a.OUTSIDE + text)
        return a2a.reply(rid, str(out.get("result") or ""), out.get("status") != "failed")

    @app.get("/health")
    async def health() -> dict[str, Any]:
        meta = get_build_info()
        return {
            "service": "jarvis-backend",
            "status": "ok",
            "version": meta.get("version") or __version__,
            "build_sha": meta["build_sha"],
            "build_time": meta["build_time"],
            "frozen": meta["frozen"],
            "pid": os.getpid(),
            "uptime_s": round(time.monotonic() - started, 1),
            "agent_connected": bridge.connected,
            "agent_heartbeat_age_s": bridge.heartbeat_age,
            # How long since the window last checked in; the shell reloads a window that stays silent.
            "ui_age_s": round(time.monotonic() - ui_seen["at"], 1) if ui_seen["at"] else None,
        }

    @app.get("/api/health", dependencies=[Depends(require_auth)])
    async def api_health() -> dict[str, Any]:
        return await health()

    @app.post("/ui/alive", dependencies=[Depends(require_auth)])
    async def ui_alive() -> dict[str, bool]:
        ui_seen["at"] = time.monotonic()
        return {"ok": True}

    @app.post("/ui/error", dependencies=[Depends(require_auth)])
    async def ui_error(body: dict[str, Any]) -> dict[str, bool]:
        """A page error in the window: written to logs/crash.log (keys never reach the window, so none can leak here)."""
        line = json.dumps({"at": datetime.now().isoformat(timespec="seconds"), "message": str(body.get("message", ""))[:500],
                           "stack": str(body.get("stack", ""))[:2000], "where": str(body.get("where", ""))[:100]})
        with open(logs_dir() / "crash.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
        log.error("window error: %s", str(body.get("message", ""))[:200])
        return {"ok": True}

    @app.post("/shutdown", dependencies=[Depends(require_auth)])
    async def shutdown() -> dict[str, bool]:
        log.info("shutdown requested over HTTP")
        if app.state.server is not None:
            app.state.server.should_exit = True
        return {"ok": True}

    @app.get("/api/agent", dependencies=[Depends(require_auth)])
    async def agent_info() -> dict[str, Any]:
        return {"connected": bridge.connected, "info": bridge.info, "stats": bridge.stats, "heartbeat_age_s": bridge.heartbeat_age}

    @app.get("/api/logs", dependencies=[Depends(require_auth)])
    async def logs_tail(file: str = "backend", n: int = 40) -> dict[str, Any]:
        if file not in {"backend", "agent", "error", "automation", "voice_trace"}:
            raise HTTPException(status_code=400, detail="Unknown log file.")
        n = max(1, min(n, 200))
        if file == "voice_trace":
            events = voice_trace.read_voice_trace(n)
            lines = [
                {
                    "ts": e.get("ts_utc", ""),
                    "level": str(e.get("component", "")).upper() or "INFO",
                    "msg": f"[{e.get('stage')}] turn={e.get('turn_id', 0)} {json.dumps(e.get('data') or {}, ensure_ascii=False)}",
                    **e,
                }
                for e in events
            ]
            return {"file": file, "lines": lines, "events": events}
        paths = logs.resolve_log_paths(file)
        if not paths:
            return {"file": file, "lines": []}
        out: list[dict[str, str]] = []
        for path in paths:
            with path.open("rb") as f:
                size = f.seek(0, 2)
                f.seek(max(0, size - 65536))
                text = f.read().decode("utf-8", "replace")
            for line in [ln for ln in text.splitlines() if ln.strip()][-n:]:
                try:
                    j = json.loads(line)
                    out.append({"ts": j.get("ts", ""), "level": j.get("level", "INFO"), "msg": j.get("msg", "")})
                except ValueError:
                    out.append({"ts": "", "level": "INFO", "msg": line})
        if len(paths) > 1:
            out.sort(key=lambda r: r.get("ts", ""))
        return {"file": file, "lines": out[-n:]}

    @app.get("/api/voice/trace", dependencies=[Depends(require_auth)])
    async def voice_trace_tail(n: int = 100) -> dict[str, Any]:
        return await logs_tail(file="voice_trace", n=n)

    @app.post("/api/agent/ping", dependencies=[Depends(require_auth)])
    async def agent_ping() -> dict[str, Any]:
        """Round-trips a real request through the agent; proves the channel works both ways."""
        t0 = time.perf_counter()
        result = await bridge.call("ping", timeout=5)
        return {"ok": True, "round_trip_ms": round((time.perf_counter() - t0) * 1000, 1), "agent": result}

    async def _start_live(origin: str, said: str | None = None, opening: str | None = None) -> None:
        try:
            await services.live.start(origin, opening=opening, said=said)
        except Exception as e:  # noqa: BLE001
            bridge.voice_event({"type": "voice", "event": "error", "message": str(e)})

    async def _sync_audio_cfg() -> None:
        try:
            raw_barge = settings.get("voice_barge_in")
            await bridge.call("audio_config", {
                "barge_in": True if raw_barge is None else bool(raw_barge),
                "barge_in_mode": str(settings.get("barge_in_mode") or "auto"),
                "input_device": str(settings.get("audio_input_device") or ""),
                "output_device": str(settings.get("audio_output_device") or ""),
            }, timeout=10)
        except Exception:  # noqa: BLE001 - optional
            pass

    async def _restore_voice() -> None:
        """A restarted agent forgets voice settings and wake state; sync them cleanly."""
        await asyncio.sleep(1.0)
        await _sync_audio_cfg()
        if services.live and services.live.active:
            try:
                await bridge.call("voice_live_state", {"active": True}, timeout=5)
            except Exception:  # noqa: BLE001
                pass
        mode = services.voice_mode()
        wanted = bool(settings.get("wake_word_enabled")) if mode == "live" else bool(settings.get("voice_enabled"))
        if not wanted:
            return
        try:
            state = await bridge.call(
                "voice_set",
                {
                    "language": settings.get("language"),
                    "enabled": True,
                    "mode": mode,
                    "threshold": settings.get("wake_word_threshold"),
                },
                timeout=30,
            )
            log.info("voice restored", extra={"fields": {"enabled": state.get("enabled"), "missing": state.get("missing")}})
        except Exception as e:  # noqa: BLE001
            log.warning("could not restore voice: %s", e)

    @app.websocket("/ws/agent")
    async def agent_socket(ws: WebSocket) -> None:
        supplied = (ws.headers.get("authorization") or "").removeprefix("Bearer ").strip()
        if not supplied or not hmac.compare_digest(supplied, token):
            await ws.close(code=4401)
            return
        await ws.accept()
        try:
            hello = await asyncio.wait_for(ws.receive_json(), timeout=10)
        except (asyncio.TimeoutError, WebSocketDisconnect, ValueError):
            await ws.close(code=4400)
            return
        if hello.get("type") != "hello":
            await ws.close(code=4400)
            return
        old = bridge.ws
        bridge.attach(ws, hello.get("info", {}))
        if old is not None:
            try:
                await old.close(code=4000)
            except Exception:  # noqa: BLE001 - old socket may already be dead
                pass
        log.info("agent connected", extra={"fields": {"agent": bridge.info}})
        asyncio.create_task(_restore_voice())
        try:
            while True:
                msg = await asyncio.wait_for(ws.receive_json(), timeout=HEARTBEAT_TIMEOUT_S)
                kind = msg.get("type")
                if kind == "heartbeat":
                    bridge.heartbeat(msg.get("stats"))
                elif kind == "result":
                    bridge.resolve(msg)
                elif kind == "mic":
                    if services.live:
                        services.live.feed(msg.get("pcm", ""))
                elif kind == "event":  # something the agent noticed on its own (a finished download, ...)
                    if msg.get("event") == "emergency_stop" and services.emergency_stop:
                        asyncio.create_task(services.emergency_stop())
                    elif services.agent_event:
                        services.agent_event(msg)
                elif kind == "voice":
                    bridge.voice_event(msg)
                    if msg.get("event") == "wake" and services.live and services.voice_mode() == "live":
                        said_text = (msg.get("text") or "").strip() or None
                        wake_opening = None if said_text else live.wake_opening_prompt(str(settings.get("address") or "sir"))
                        asyncio.create_task(_start_live("wake", said=said_text, opening=wake_opening))
                    elif msg.get("event") == "barge" and services.live:
                        src = str(msg.get("source") or "agent_barge_in")
                        asyncio.create_task(services.live.barge(source=src))
        except asyncio.TimeoutError:
            log.warning("agent heartbeat timed out; dropping connection")
        except WebSocketDisconnect:
            log.info("agent disconnected")
        finally:
            bridge.detach(ws)
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                pass

    @app.websocket("/ws/voice-audio")
    async def voice_audio_socket(ws: WebSocket) -> None:
        supplied = (ws.headers.get("authorization") or "").removeprefix("Bearer ").strip()
        bearer_ok = bool(supplied and hmac.compare_digest(supplied, token))
        proto_header = ws.headers.get("sec-websocket-protocol") or ""
        protos = [p.strip() for p in proto_header.split(",") if p.strip()]
        ticket_ok = (
            len(protos) >= 2
            and protos[0] == "jarvis-audio"
            and services.consume_audio_ticket(protos[1])
        )
        if not (bearer_ok or ticket_ok):
            await ws.close(code=4401)
            return
        if ticket_ok:
            await ws.accept(subprotocol="jarvis-audio")
        else:
            await ws.accept()
        detach_reason = "ws_closed"
        ping_stop = asyncio.Event()

        async def _ws_heartbeat() -> None:
            while not ping_stop.is_set():
                try:
                    await asyncio.wait_for(ping_stop.wait(), timeout=5.0)
                    break
                except asyncio.TimeoutError:
                    try:
                        await ws.send_json({"type": "ping", "ts": time.monotonic()})
                    except Exception:  # noqa: BLE001
                        break

        hb_task = asyncio.create_task(_ws_heartbeat())
        try:
            while True:
                raw = await ws.receive()
                if raw.get("type") == "websocket.disconnect":
                    code = raw.get("code")
                    detach_reason = f"ws_disconnect_{code}" if code is not None else "ws_disconnect"
                    break
                pcm = raw.get("bytes")
                if pcm:
                    if services.live and services.live.active:
                        services.live.feed_pcm(pcm)
                    continue
                txt = raw.get("text")
                if not txt:
                    continue
                try:
                    msg = json.loads(txt)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                kind = msg.get("type")
                if kind == "ready":
                    if services.live:
                        await services.live.attach_web_audio(ws, msg)
                elif kind == "ping":
                    try:
                        await ws.send_json({"type": "pong", "ts": msg.get("ts")})
                    except Exception:  # noqa: BLE001
                        break
                elif kind == "pong":
                    continue
                elif kind == "metrics":
                    live_svc = services.live
                    if live_svc:
                        live_svc.note_web_metrics(msg)
                    voice_trace.trace_event(
                        "backend",
                        "web_audio_metrics",
                        session_id=live_svc.fsm.session_id if live_svc else "",
                        turn_id=live_svc.fsm.turn_id if live_svc else 0,
                        epoch=live_svc.fsm.epoch if live_svc else 0,
                        fsm_state=live_svc.fsm.state.value if live_svc else "IDLE",
                        data={
                            "aec_route": str(msg.get("aec_route") or ""),
                            "speaking": bool(msg.get("speaking")),
                            "mic_rms": msg.get("mic_rms"),
                            "peak_rms": msg.get("peak_rms"),
                            "playback_mic_rms": msg.get("playback_mic_rms"),
                            "silence_mic_rms": msg.get("silence_mic_rms"),
                            "frames": msg.get("frames"),
                            "ctx_state": msg.get("ctx_state"),
                            "sink_paused": msg.get("sink_paused"),
                            "ice_state": msg.get("ice_state"),
                            "rx_audio_bytes": msg.get("rx_audio_bytes"),
                            "samples_played": msg.get("samples_played"),
                            "dropped_audio_packets": msg.get("dropped_audio_packets"),
                            "sink_error": msg.get("sink_error"),
                        },
                    )
                elif kind == "aec_route":
                    live_svc = services.live
                    aec_route = str(msg.get("aec_route") or "")[:60]
                    reason = str(msg.get("reason") or "")[:200]
                    if live_svc and aec_route:
                        live_svc.note_web_metrics({"aec_route": aec_route})
                    voice_trace.trace_event(
                        "backend",
                        "web_audio_aec_route",
                        session_id=live_svc.fsm.session_id if live_svc else "",
                        turn_id=live_svc.fsm.turn_id if live_svc else 0,
                        epoch=live_svc.fsm.epoch if live_svc else 0,
                        fsm_state=live_svc.fsm.state.value if live_svc else "IDLE",
                        data={"aec_route": aec_route, "reason": reason},
                    )
                elif kind == "sink_error":
                    live_svc = services.live
                    reason = str(msg.get("reason") or "sink_error")[:200]
                    aec_route = str(msg.get("aec_route") or "")[:60]
                    if live_svc and aec_route:
                        live_svc.note_web_metrics({"aec_route": aec_route, "sink_error": reason})
                    voice_trace.trace_event(
                        "backend",
                        "web_audio_sink_error",
                        session_id=live_svc.fsm.session_id if live_svc else "",
                        turn_id=live_svc.fsm.turn_id if live_svc else 0,
                        epoch=live_svc.fsm.epoch if live_svc else 0,
                        fsm_state=live_svc.fsm.state.value if live_svc else "IDLE",
                        data={"reason": reason, "aec_route": aec_route},
                    )
                    if live_svc:
                        live_svc._drop_summary(
                            layer="local_web_audio",
                            reason=f"sink_error:{reason}",
                            turns_completed=live_svc.turns,
                            consecutive_failures=0,
                        )
                        live_svc.emit({
                            "event": "sink_error",
                            "session_id": live_svc.fsm.session_id,
                            "turn_id": live_svc.fsm.turn_id,
                            "epoch": live_svc.fsm.epoch,
                            "aec_route": aec_route,
                            "message": f"Audio playback recovery ({reason})",
                        })
                elif kind == "barge":
                    if services.live and services.live.active:
                        asyncio.create_task(services.live.barge(source=str(msg.get("source") or "ui_interrupt")))
                elif kind == "stop":
                    detach_reason = "client_stop"
                    break
        except WebSocketDisconnect as exc:
            code = getattr(exc, "code", None)
            detach_reason = f"ws_disconnect_{code}" if code is not None else "ws_disconnect"
        finally:
            ping_stop.set()
            hb_task.cancel()
            try:
                await hb_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            if services.live:
                services.live.detach_web_audio(ws, reason=detach_reason)
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                pass

    return app
