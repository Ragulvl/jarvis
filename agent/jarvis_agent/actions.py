"""Actions the backend can ask the agent to run on this PC.

Each action returns a JSON-serialisable result describing exactly what happened,
or raises ActionError with the real reason it failed. Nothing here reports
success without having done the thing.
"""
from __future__ import annotations

import datetime as dt
import difflib
import getpass
import json
import mimetypes
import os
import platform
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import winreg
from pathlib import Path
from typing import Any, Callable

import psutil

from . import __version__, live_audio, mailchat, voice, webdrive, win
from .perf import Meter


class ActionError(Exception):
    """Raised with a human-readable, truthful failure reason."""


REGISTRY: dict[str, Callable[[dict[str, Any]], Any]] = {}


def action(fn: Callable[[dict[str, Any]], Any]) -> Callable[[dict[str, Any]], Any]:
    REGISTRY[fn.__name__] = fn
    return fn


def run(name: str, args: dict[str, Any]) -> Any:
    fn = REGISTRY.get(name)
    if fn is None:
        raise ActionError(f"Unknown action '{name}'.")
    try:
        return fn(args)
    except (win.WinError, webdrive.WebError) as e:
        raise ActionError(str(e)) from e
    except subprocess.TimeoutExpired as e:
        raise ActionError(f"Windows did not respond in time ({e.timeout:.0f}s).") from e
    except PermissionError as e:
        raise ActionError(f"Access denied: {e.filename or e}") from e
    except FileNotFoundError as e:
        raise ActionError(f"Not found: {e.filename or e}") from e


def _str(args: dict[str, Any], key: str, required: bool = True) -> str:
    v = args.get(key)
    if v is None or (isinstance(v, str) and not v.strip()):
        if required:
            raise ActionError(f"Missing '{key}'.")
        return ""
    return str(v).strip()


@action
def ping(_: dict[str, Any]) -> dict[str, Any]:
    return {"pong": True, "agent_version": __version__, "pid": os.getpid(), "user": getpass.getuser(),
            "host": platform.node(), "os": platform.platform(), "time": time.time()}


# ======================= system =======================

_meter_for_status: Meter | None = None


def _status_meter() -> Meter:
    global _meter_for_status
    if _meter_for_status is None:
        _meter_for_status = Meter(processes=True)
    return _meter_for_status


@action
def system_status(_: dict[str, Any]) -> dict[str, Any]:
    net0 = psutil.net_io_counters()
    meter = _status_meter()
    running = [] if meter.has_processes else [p for p in psutil.process_iter() if p.pid]  # psutil only as a fallback: it's slow
    for p in running:  # pid 0 ("System Idle Process") is idle time, not a program
        try:
            p.cpu_percent(None)
        except psutil.Error:
            pass
    psutil.cpu_percent(None)
    now = meter.fresh(1.5)  # waits 1.5 s: per-program CPU below is measured over the same span
    cpu = now["cpu_percent"] if now["cpu_percent"] is not None else psutil.cpu_percent(None)
    top = meter.processes()
    net1 = psutil.net_io_counters()
    vm = psutil.virtual_memory()
    procs = []
    for p in running:
        try:
            procs.append((p.cpu_percent(None) / psutil.cpu_count(), p.memory_info().rss, p.name()))
        except psutil.Error:
            pass
    disks = []
    for part in psutil.disk_partitions(all=False):
        if "fixed" not in part.opts and part.fstype == "":
            continue
        try:
            u = psutil.disk_usage(part.mountpoint)
            disks.append({"drive": part.mountpoint, "used_percent": u.percent, "free_gb": round(u.free / 1024**3, 1)})
        except OSError:
            pass
    bat = psutil.sensors_battery()
    battery = None if bat is None else {
        "percent": round(bat.percent), "charging": bat.power_plugged,
        "minutes_left": None if bat.secsleft in (psutil.POWER_TIME_UNLIMITED, psutil.POWER_TIME_UNKNOWN) else round(bat.secsleft / 60),
    }
    flags = []
    if cpu > 90:
        flags.append(f"CPU is high at {cpu:.0f}%.")
    if vm.percent >= 96:
        flags.append(f"Memory is high at {vm.percent:.0f}%.")
    flags += [f"Drive {d['drive']} is {d['used_percent']:.0f}% full." for d in disks if d["used_percent"] > 90]
    if battery and battery["percent"] < 20 and not battery["charging"]:
        flags.append(f"Battery is low at {battery['percent']}% and not charging.")
    return {
        "measured_at": dt.datetime.now().strftime("%H:%M:%S"),
        "averaged_over_s": 1.5,
        "cpu_percent": cpu,
        "disk_active_percent": now["disk_active_percent"],  # how busy the disks are (Task Manager's Disk column)
        "cpu_cores": psutil.cpu_count(),
        "process_count": len(psutil.pids()),
        "open_apps": _open_apps(),
        "memory": {"used_percent": vm.percent, "used_gb": round(vm.used / 1024**3, 1), "total_gb": round(vm.total / 1024**3, 1)},
        "disks": disks,
        "battery": battery,
        "network_kb_per_s": {"down": round((net1.bytes_recv - net0.bytes_recv) / 1024, 1), "up": round((net1.bytes_sent - net0.bytes_sent) / 1024, 1)},
        "uptime_hours": round((time.time() - psutil.boot_time()) / 3600, 1),
        **(top or {  # Task Manager's per-program figures; psutil's when the counters aren't available
            "top_cpu": [{"name": n, "cpu_percent": round(c, 1)} for c, _, n in sorted(procs, reverse=True)[:5]],
            "top_memory": [{"name": n, "memory_mb": round(m / 1024**2)} for _, m, n in sorted(procs, key=lambda x: x[1], reverse=True)[:5]],
        }),
        "flags": flags,
    }


_SHELL_WINDOWS = {"program manager", "windows input experience", "settings", "microsoft text input application", "nvidia geforce overlay"}


def _open_apps() -> list[dict[str, Any]]:
    """The apps with a visible window, by name, with their window count and memory use."""
    apps: dict[str, dict[str, Any]] = {}
    for pid, title in win.titled_windows():
        if title.strip().lower() in _SHELL_WINDOWS:
            continue
        try:
            proc = psutil.Process(pid)
            name = proc.name().removesuffix(".exe")
            mem = proc.memory_info().rss
        except psutil.Error:
            continue
        if name.lower() in {"jarvis", "textinputhost", "applicationframehost", "systemsettings", "shellexperiencehost"}:
            continue
        app = apps.setdefault(name, {"name": name, "windows": 0, "memory_mb": round(mem / 1024**2)})
        app["windows"] += 1
    return sorted(apps.values(), key=lambda a: a["memory_mb"], reverse=True)[:12]


# ======================= apps =======================

_APPS: tuple[float, list[dict[str, str]]] = (0.0, [])
_ALIASES = {
    "chrome": "google chrome", "vs code": "visual studio code", "vscode": "visual studio code", "code": "visual studio code",
    "edge": "microsoft edge", "explorer": "file explorer", "files": "file explorer", "word": "word", "excel": "excel",
    "powerpoint": "powerpoint", "cmd": "command prompt", "terminal": "terminal", "spotify": "spotify",
    "calc": "calculator", "settings": "settings", "store": "microsoft store", "teams": "microsoft teams",
}


def _apps() -> list[dict[str, str]]:
    global _APPS
    if time.time() - _APPS[0] < 600 and _APPS[1]:
        return _APPS[1]
    raw = win.powershell("Get-StartApps | Select-Object Name, AppID | ConvertTo-Json -Compress", timeout=30)
    data = json.loads(raw or "[]")
    apps = [{"name": a["Name"], "id": a["AppID"]} for a in (data if isinstance(data, list) else [data]) if a.get("Name")]
    _APPS = (time.time(), apps)
    return apps


def _match_apps(query: str) -> list[tuple[float, dict[str, str]]]:
    q = _ALIASES.get(query.lower().strip(), query.lower().strip())
    scored = []
    for a in _apps():
        n = a["name"].lower()
        if n == q:
            s = 1.0
        elif n.startswith(q):
            s = 0.92
        elif re.search(rf"\b{re.escape(q)}\b", n):
            s = 0.85
        elif q in n:
            s = 0.75
        else:
            s = difflib.SequenceMatcher(None, q, n).ratio() * 0.8
        # uninstallers and helpers are rarely what anyone means
        if re.search(r"uninstall|readme|help|documentation|release notes", n):
            s -= 0.3
        scored.append((s, a))
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored


@action
def find_apps(args: dict[str, Any]) -> dict[str, Any]:
    q = _str(args, "query")
    return {"matches": [{"name": a["name"], "score": round(s, 2)} for s, a in _match_apps(q)[:8] if s > 0.4]}


APP_PROCESS = {"calculator": "calculatorapp", "calc": "calculatorapp", "settings": "systemsettings", "photos": "photos",
               "camera": "windowscamera", "clock": "time", "alarms": "time", "snipping tool": "snippingtool", "paint": "mspaint",
               "word": "winword", "powerpoint": "powerpnt", "edge": "msedge", "microsoft edge": "msedge",
               "vs code": "code", "vscode": "code", "visual studio code": "code", "google chrome": "chrome"}

_PROTECTED_PROCESSES = frozenset({
    "explorer", "winlogon", "csrss", "lsass", "services", "svchost", "system", "dwm", "jarvis", "python", "pythonw",
    # hosts shared by many windows: ending one terminates Store apps, the Start menu, or the taskbar
    "applicationframehost", "shellexperiencehost", "startmenuexperiencehost", "searchhost", "sihost", "runtimebroker",
    "textinputhost", "ctfmon", "fontdrvhost", "lockapp",
})

_GENERIC_APP_WORDS = frozenset({"app", "for", "the", "and", "windows", "microsoft"})


def _app_match_terms(requested: str, display_name: str = "") -> set[str]:
    raw = requested.lower().strip().removesuffix(".exe")
    alias = _ALIASES.get(raw, "")
    terms = {t for t in (raw, APP_PROCESS.get(raw, ""), alias, APP_PROCESS.get(alias, "")) if t}
    for source in (raw, display_name.lower().removesuffix(".exe")):
        if source:
            terms.add(source)
            for word in re.findall(r"[a-z0-9]+", source):
                if len(word) >= 3 and word not in _GENERIC_APP_WORDS:
                    terms.add(word)
    return terms


def _window_matches_terms(w: dict[str, Any], terms: set[str], launch_pid: int | None = None) -> bool:
    if launch_pid and w.get("pid") == launch_pid:
        return True
    proc_stem = str(w.get("app") or "").lower().removesuffix(".exe")
    pname_stem = str(w.get("process_name") or "").lower().removesuffix(".exe")
    title = str(w.get("title") or "").lower()
    for t in terms:
        if t in (proc_stem, pname_stem):
            return True
        if len(t) >= 3 and proc_stem and (proc_stem.startswith(t) or (len(proc_stem) >= 3 and t.startswith(proc_stem))):
            return True
        if len(t) >= 4 and title and re.search(rf"\b{re.escape(t)}\b", title):
            return True
    return False


def _same_app_window(a: dict[str, Any], b: dict[str, Any]) -> bool:
    pa = str(a.get("process_name") or "").lower()
    pb = str(b.get("process_name") or "").lower()
    if pa and pb and pa == pb:
        return True
    aa = str(a.get("app") or "").lower()
    ab = str(b.get("app") or "").lower()
    return bool(aa and ab and aa == ab)


_BROWSER_SUFFIX_STRIP_RE = re.compile(
    r"\s*(?:-|—|\|)\s*(?:brave|google chrome|microsoft edge|mozilla firefox|opera|vivaldi|arc)(?:\s+and\s+\d+\s+more\s+pages?)?\s*$",
    re.I,
)

_FOCUS_FIRST_APPS = frozenset({
    "chrome", "google chrome", "edge", "microsoft edge", "msedge",
    "brave", "firefox", "opera", "vivaldi", "arc",
    "spotify", "whatsapp", "discord", "slack", "telegram", "teams", "microsoft teams",
    "outlook", "mail", "calculator", "calculatorapp", "calc", "settings", "systemsettings",
    "photos", "store", "microsoft store",
})


def _narrow_exact_title(candidates: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    q = (query or "").strip().lower()
    if not q or len(candidates) <= 1:
        return candidates
    exact = [w for w in candidates if str(w.get("title") or "").strip().lower() == q]
    if len(exact) == 1:
        return exact
    stripped = [
        w for w in candidates
        if _BROWSER_SUFFIX_STRIP_RE.sub("", str(w.get("title") or "")).strip().lower() == q
    ]
    if len(stripped) == 1:
        return stripped
    return candidates


def _window_summary(w: dict[str, Any]) -> dict[str, Any]:
    return {
        "hwnd": w["hwnd"],
        "pid": w.get("pid", 0),
        "process_name": w.get("process_name", ""),
        "app": w.get("app", ""),
        "title": w.get("title", ""),
        "class_name": w.get("class_name", ""),
        "state": w.get("state", "minimized" if w.get("minimized") else "normal"),
        "is_fullscreen": bool(w.get("is_fullscreen")),
        "launched_by_jarvis": bool(w.get("launched_by_jarvis")),
        "opened_at": w.get("opened_at"),
    }


def resolve_window_candidates(
    windows: list[dict[str, Any]],
    *,
    name: str = "",
    window: str = "",
    hwnd: int | None = None,
    title: str = "",
    only_jarvis_opened: bool = False,
    latest: bool = False,
) -> tuple[list[dict[str, Any]], str]:
    """Resolve candidate visible windows deterministically before any window-closing action."""
    query_label = title or window or name or (f"hwnd:{hwnd}" if hwnd is not None else "window")
    if hwnd is not None:
        hwnd_int = int(hwnd)
        candidates = [w for w in windows if w["hwnd"] == hwnd_int]
    elif name:
        raw = name.lower().strip().removesuffix(".exe")
        norm = APP_PROCESS.get(raw, raw)
        alias = _ALIASES.get(raw, "")
        alias_proc = APP_PROCESS.get(alias, "") if alias else ""
        stems = {s for s in (raw, norm, alias, alias_proc) if s}
        candidates = [
            w for w in windows
            if str(w.get("app") or "").lower() in stems
            or str(w.get("process_name") or "").lower().removesuffix(".exe") in stems
        ]
        if not candidates and raw != "applicationframehost":
            candidates = [
                w for w in windows
                if str(w.get("app") or "").lower() == "applicationframehost"
                and (raw in str(w.get("title") or "").lower() or norm in str(w.get("title") or "").lower())
            ]
    elif window:
        wq = window.lower().strip()
        norm = APP_PROCESS.get(wq, wq)
        alias = _ALIASES.get(wq, "")
        alias_proc = APP_PROCESS.get(alias, "") if alias else ""
        candidates = [
            w for w in windows
            if wq in str(w.get("title") or "").lower()
            or wq in str(w.get("app") or "").lower()
            or wq in str(w.get("process_name") or "").lower()
            or (norm and norm != wq and (norm == str(w.get("app") or "").lower() or norm in str(w.get("title") or "").lower()))
            or (alias_proc and alias_proc == str(w.get("app") or "").lower())
        ]
        if len(candidates) > 1:
            candidates = _narrow_exact_title(candidates, wq)
    elif title or only_jarvis_opened:
        candidates = list(windows)
    else:
        raise ActionError("Specify an app name, window title, hwnd, or only_jarvis_opened=true.")

    if title:
        tq = title.lower().strip()
        sub = [w for w in candidates if tq in str(w.get("title") or "").lower()]
        candidates = _narrow_exact_title(sub, tq)

    if only_jarvis_opened:
        pre_existing = [w for w in candidates if not w.get("launched_by_jarvis")]
        candidates = [w for w in candidates if w.get("launched_by_jarvis")]
        if not candidates:
            if pre_existing:
                titles = ", ".join(f"'{w['title'][:40]}'" for w in pre_existing[:4])
                raise ActionError(
                    f"JARVIS has not launched any open window matching '{query_label}' "
                    f"({len(pre_existing)} pre-existing user window(s) left untouched: {titles})."
                )
            raise ActionError(f"No open window launched by JARVIS matches '{query_label}'.")

    if len(candidates) > 1 and latest and all(w.get("launched_by_jarvis") for w in candidates):
        candidates = [max(candidates, key=lambda w: w.get("opened_at") or 0.0)]

    return candidates, query_label


def close_resolved_windows(
    candidates: list[dict[str, Any]],
    all_windows: list[dict[str, Any]],
    query_label: str,
    *,
    close_timeout: float = 3.5,
) -> dict[str, Any]:
    """Safely close a single uniquely resolved window via WM_CLOSE and verify disappearance."""
    if not candidates:
        raise ActionError(f"No open window matches '{query_label}'.")

    if len(candidates) > 1:
        return {
            "ok": False,
            "verified": False,
            "status": "ambiguous",
            "closed": False,
            "name": query_label,
            "match_count": len(candidates),
            "candidates": [_window_summary(w) for w in candidates],
            "message": (
                f"Multiple open windows match '{query_label}' ({len(candidates)}). "
                "Refusing to close blindly; ask the user which window to close, or pass hwnd, title, or only_jarvis_opened=true."
            ),
        }

    target = candidates[0]
    hwnd = int(target["hwnd"])
    siblings = [w for w in all_windows if w["hwnd"] != hwnd and _same_app_window(w, target)]

    if not win.post_wm_close(hwnd):
        raise ActionError(f"Could not send WM_CLOSE to '{target.get('title') or query_label}' (hwnd={hwnd}).")

    deadline = time.monotonic() + max(0.05, min(float(close_timeout), 10.0))
    while win.is_window_alive(hwnd) and time.monotonic() < deadline:
        time.sleep(0.15)

    if win.is_window_alive(hwnd):
        return {
            "ok": False,
            "verified": False,
            "status": "still_open",
            "closed": False,
            "still_open": True,
            "name": query_label or target.get("app", ""),
            "window": target.get("title", ""),
            "app": target.get("app", ""),
            "hwnd": hwnd,
            "pid": target.get("pid", 0),
            "process_name": target.get("process_name", ""),
            "launched_by_jarvis": bool(target.get("launched_by_jarvis")),
            "error": f"Window '{target.get('title') or query_label}' stayed open after WM_CLOSE.",
            "note": "The window remained open after WM_CLOSE (it may be asking to save or showing a dialog); process was not force-killed.",
        }

    win.TRACKER.forget(hwnd)
    win.TRACKER.prune()
    remaining = [_window_summary(s) for s in siblings if win.is_window_alive(int(s["hwnd"]))]
    return {
        "ok": True,
        "verified": True,
        "status": "closed",
        "closed": True,
        "still_open": False,
        "name": query_label or target.get("app", ""),
        "window": target.get("title", ""),
        "app": target.get("app", ""),
        "hwnd": hwnd,
        "pid": target.get("pid", 0),
        "process_name": target.get("process_name", ""),
        "launched_by_jarvis": bool(target.get("launched_by_jarvis")),
        "remaining_windows": remaining,
        "remaining_count": len(remaining),
    }


@action
def open_app(args: dict[str, Any]) -> dict[str, Any]:
    name = _str(args, "name")
    new_window = bool(args.get("new_window"))
    wait_s = max(0.0, min(float(args["wait_seconds"]) if args.get("wait_seconds") is not None else 4.0, 15.0))
    ranked = _match_apps(name)
    matched_app = ranked[0][1] if (ranked and ranked[0][0] >= 0.6) else None
    exe = None if matched_app else (shutil.which(name) or shutil.which(name + ".exe"))
    if not matched_app and not exe:
        close = [a["name"] for s, a in ranked[:5] if s > 0.35]
        raise ActionError(f"No installed app matches '{name}'." + (f" Closest: {', '.join(close)}." if close else ""))

    before_list = win.inspect_windows(include_jarvis=False)
    before_hwnds = {w["hwnd"] for w in before_list}
    prev_fg = win.get_foreground_window_info(before_list)
    prev_info = {
        "previous_hwnd": prev_fg["hwnd"] if prev_fg else None,
        "previous_title": prev_fg["title"] if prev_fg else "",
        "previous_process": prev_fg["process_name"] if prev_fg else "",
    }

    opened_label = matched_app["name"] if matched_app else str(exe)
    others = [a["name"] for s, a in ranked[1:4] if s >= 0.6] if matched_app else []
    app_display = matched_app["name"] if matched_app else Path(str(exe)).stem
    terms = _app_match_terms(name, app_display)

    focus_first = bool(terms & _FOCUS_FIRST_APPS) and not new_window
    if focus_first:
        existing = [w for w in before_list if _window_matches_terms(w, terms)]
        if existing:
            focused = next(
                (w for w in existing if w.get("active")),
                next((w for w in existing if not w.get("minimized")), existing[0]),
            )
            focused_ok = win.focus_window(int(focused["hwnd"]), timeout=min(max(wait_s, 0.4), 1.5))
            win.JOURNAL.record(
                "open_app",
                target=app_display,
                before=prev_info,
                after={"hwnd": focused["hwnd"], "title": focused.get("title", ""), "launched_by_jarvis": bool(focused.get("launched_by_jarvis"))},
                verified=bool(focused_ok),
                status="focused_existing" if focused_ok else "focus_failed",
            )
            return {
                "opened": opened_label,
                "requested": name,
                **({"other_close_matches": others} if others else {}),
                "hwnd": focused["hwnd"],
                "pid": focused.get("pid"),
                "process_name": focused.get("process_name", ""),
                "title": focused.get("title", ""),
                "launched_by_jarvis": bool(focused.get("launched_by_jarvis")),
                "new_window_detected": False,
                "focused_existing": True,
                "verified": bool(focused_ok),
                **prev_info,
                "opened_windows": [],
            }

    if matched_app:
        subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{matched_app['id']}"], creationflags=win.CREATE_NO_WINDOW)
        launch_pid: int | None = None
    else:
        assert exe is not None
        proc = subprocess.Popen([exe], creationflags=subprocess.DETACHED_PROCESS)
        launch_pid = getattr(proc, "pid", None)
    deadline = time.monotonic() + wait_s
    opened_windows: list[dict[str, Any]] = []
    now_list = before_list

    while True:
        now_list = win.inspect_windows(include_jarvis=False)
        new_windows = [w for w in now_list if w["hwnd"] not in before_hwnds]
        matched_new = [w for w in new_windows if _window_matches_terms(w, terms, launch_pid)]
        if matched_new:
            opened_windows = matched_new
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.15)

    if opened_windows:
        recorded: list[dict[str, Any]] = []
        now_ts = time.time()
        for idx, w in enumerate(opened_windows):
            win.TRACKER.record(
                w["hwnd"],
                pid=w.get("pid", 0),
                app_name=app_display or w.get("app", ""),
                process_name=w.get("process_name", ""),
                title=w.get("title", ""),
                opened_at=now_ts + idx * 0.001,
            )
            recorded.append({**_window_summary(w), "launched_by_jarvis": True, "opened_at": now_ts + idx * 0.001})
        primary = recorded[0]
        if (terms & {"explorer", "file"}) or str(primary.get("app") or "").lower() == "explorer":
            try:
                win.focus_window(int(primary["hwnd"]), timeout=0.6)
            except Exception:  # noqa: BLE001
                pass
        win.JOURNAL.record(
            "open_app",
            target=app_display,
            before=prev_info,
            after={"hwnd": primary["hwnd"], "title": primary["title"], "launched_by_jarvis": True},
            verified=True,
            status="opened",
        )
        return {
            "opened": opened_label,
            "requested": name,
            **({"other_close_matches": others} if others else {}),
            "hwnd": primary["hwnd"],
            "pid": primary["pid"],
            "process_name": primary["process_name"],
            "title": primary["title"],
            "launched_by_jarvis": True,
            "new_window_detected": True,
            "focused_existing": False,
            "verified": True,
            **prev_info,
            "opened_windows": recorded,
        }

    existing = [w for w in now_list if _window_matches_terms(w, terms)]
    focused = next((w for w in existing if w.get("active")), existing[0] if existing else None)
    if focused and (terms & {"explorer", "file"}) and not focused.get("active"):
        try:
            win.focus_window(int(focused["hwnd"]), timeout=0.6)
        except Exception:  # noqa: BLE001
            pass
    if focused:
        win.JOURNAL.record(
            "open_app",
            target=app_display,
            before=prev_info,
            after={"hwnd": focused["hwnd"], "title": focused.get("title", ""), "launched_by_jarvis": bool(focused.get("launched_by_jarvis"))},
            verified=True,
            status="focused_existing",
        )
    return {
        "opened": opened_label,
        "requested": name,
        **({"other_close_matches": others} if others else {}),
        "hwnd": focused["hwnd"] if focused else None,
        "pid": focused.get("pid") if focused else None,
        "process_name": focused.get("process_name", "") if focused else "",
        "title": focused.get("title", "") if focused else "",
        "launched_by_jarvis": bool(focused and focused.get("launched_by_jarvis")),
        "new_window_detected": False,
        "focused_existing": bool(focused),
        "verified": bool(focused),
        **prev_info,
        "opened_windows": [],
    }


@action
def close_app(args: dict[str, Any]) -> dict[str, Any]:
    """Safely close a specific visible application window via WM_CLOSE with ambiguity and postcondition checks."""
    raw_name = _str(args, "name", False)
    title = _str(args, "title", False)
    hwnd_arg = args.get("hwnd")
    only_jarvis_opened = bool(args.get("only_jarvis_opened") or args.get("newly_opened"))
    latest = bool(args.get("latest") or args.get("most_recent"))
    close_timeout = float(args["timeout"]) if args.get("timeout") is not None else 3.5

    if raw_name:
        proc_key = raw_name.lower().removesuffix(".exe")
        norm = APP_PROCESS.get(proc_key, proc_key)
        if proc_key in _PROTECTED_PROCESSES or norm in _PROTECTED_PROCESSES:
            raise ActionError(
                f"Closing '{norm}' could destabilise Windows or JARVIS itself, so I won't. "
                "To close one app window, use window_control with action close and its title or hwnd."
            )

    all_windows = win.inspect_windows(include_jarvis=False)
    candidates, query_label = resolve_window_candidates(
        all_windows,
        name=raw_name,
        hwnd=int(hwnd_arg) if hwnd_arg is not None else None,
        title=title,
        only_jarvis_opened=only_jarvis_opened,
        latest=latest,
    )
    if candidates and hwnd_arg is not None and not raw_name:
        for w in candidates:
            stem = str(w.get("app") or "").lower().removesuffix(".exe")
            if w.get("jarvis") or stem in (_PROTECTED_PROCESSES - {"applicationframehost", "explorer"}):
                raise ActionError(f"Closing '{stem}' could destabilise Windows or JARVIS itself, so I won't.")

    return close_resolved_windows(candidates, all_windows, query_label, close_timeout=close_timeout)


# ======================= web =======================

_SEARCH = {
    "google": "https://www.google.com/search?q={}",
    "bing": "https://www.bing.com/search?q={}",
    "duckduckgo": "https://duckduckgo.com/?q={}",
    "youtube": "https://www.youtube.com/results?search_query={}",
    "github": "https://github.com/search?q={}",
    "wikipedia": "https://en.wikipedia.org/w/index.php?search={}",
    "amazon": "https://www.amazon.com/s?k={}",
    "maps": "https://www.google.com/maps/search/{}",
}
_BROWSERS = {"chrome": "chrome.exe", "edge": "msedge.exe", "firefox": "firefox.exe", "brave": "brave.exe", "opera": "opera.exe"}


def _browser_exe(browser: str) -> str:
    exe = _BROWSERS.get(browser.lower())
    if not exe:
        raise ActionError(f"Unknown browser '{browser}'. Known: {', '.join(_BROWSERS)}.")
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{exe}") as k:
                path = winreg.QueryValue(k, None)
                if path and Path(path.strip('"')).exists():
                    return path.strip('"')
        except OSError:
            continue
    raise ActionError(f"{browser.capitalize()} does not appear to be installed.")


def _open_url(url: str, browser: str = "") -> str:
    if browser:
        subprocess.Popen([_browser_exe(browser), url], creationflags=subprocess.DETACHED_PROCESS)
        return browser
    os.startfile(url)  # default browser
    return "default browser"


def _matching_browser_windows(windows: list[dict[str, Any]], browser: str = "") -> list[dict[str, Any]]:
    stems = {"chrome", "msedge", "edge", "firefox", "brave", "opera"}
    if browser:
        b = _BROWSERS.get(browser.lower(), browser.lower()).removesuffix(".exe")
        stems = {"msedge", "edge"} if b in ("msedge", "edge") else {b}
    out: list[dict[str, Any]] = []
    for w in windows:
        if w.get("jarvis"):
            continue
        app_stem = str(w.get("app") or "").lower().removesuffix(".exe")
        proc_stem = str(w.get("process_name") or "").lower().removesuffix(".exe")
        if app_stem in stems or proc_stem in stems:
            out.append(w)
    return out


def _open_url_with_reuse(url: str, browser: str = "", *, reuse_existing: bool = True, new_tab: bool = False) -> dict[str, Any]:
    if reuse_existing and not new_tab:
        from . import uictl

        hit = uictl.find_or_focus_browser_tab(url, browser=browser)
        if hit is not None:
            return {
                "ok": True,
                "opened": url,
                "in": hit.get("app") or browser or "browser",
                "reused_existing_tab": True,
                "hwnd": hit["hwnd"],
                "title": hit.get("title", ""),
                "matched_by": hit.get("matched_by", "tab"),
                "focused": bool(hit.get("focused")),
            }
    before_wins = _matching_browser_windows(win.inspect_windows(include_jarvis=False), browser)
    before_hwnds = {int(w["hwnd"]) for w in before_wins}
    used = _open_url(url, browser)
    after_wins = _matching_browser_windows(win.inspect_windows(include_jarvis=False), browser)
    if not before_wins and not after_wins:
        for _ in range(3):
            time.sleep(0.05)
            after_wins = _matching_browser_windows(win.inspect_windows(include_jarvis=False), browser)
            if after_wins:
                break
    new_wins = [w for w in after_wins if int(w["hwnd"]) not in before_hwnds]
    target = (
        new_wins[0]
        if new_wins
        else next(
            (w for w in after_wins if w.get("active")),
            next((w for w in after_wins if not w.get("minimized")), after_wins[0] if after_wins else None),
        )
    )
    out: dict[str, Any] = {
        "ok": True,
        "opened": url,
        "in": used,
        "reused_existing_tab": False,
        "new_tab": new_tab,
    }
    if target is not None:
        focused = win.focus_window(int(target["hwnd"]), timeout=0.4)
        out["hwnd"] = int(target["hwnd"])
        out["title"] = target.get("title", "")
        out["focused"] = bool(focused)
    else:
        out["focused"] = False
    return out


@action
def open_url(args: dict[str, Any]) -> dict[str, Any]:
    url = _str(args, "url")
    if not re.match(r"^https?://", url, re.I):
        if re.match(r"^[\w-]+(\.[\w-]+)+(/.*)?$", url):
            url = "https://" + url
        else:
            raise ActionError(f"'{url}' is not a web address.")
    browser = _str(args, "browser", False)
    new_tab = bool(args.get("new_tab"))
    reuse_existing = True if args.get("reuse_existing") is None else bool(args.get("reuse_existing"))
    return _open_url_with_reuse(url, browser, reuse_existing=reuse_existing, new_tab=new_tab)


@action
def web_search(args: dict[str, Any]) -> dict[str, Any]:
    query = _str(args, "query")
    engine = (_str(args, "engine", False) or "google").lower()
    if engine not in _SEARCH:
        raise ActionError(f"Unknown search engine '{engine}'. Known: {', '.join(_SEARCH)}.")
    url = _SEARCH[engine].format(urllib.parse.quote_plus(query))
    browser = _str(args, "browser", False)
    new_tab = bool(args.get("new_tab"))
    reuse_existing = True if args.get("reuse_existing") is None else bool(args.get("reuse_existing"))
    res = _open_url_with_reuse(url, browser, reuse_existing=reuse_existing, new_tab=new_tab)
    return {"searched": query, "engine": engine, "url": url, **res}


# ======================= shopping browser =======================
# Paying stays with the user: webdrive refuses pay/place-order controls and secret fields in code.

def _num(args: dict[str, Any], key: str) -> int:
    try:
        return int(args.get(key))
    except (TypeError, ValueError) as e:
        raise ActionError(f"'{key}' must be a control number from web_read.") from e


@action
def web_open(args: dict[str, Any]) -> dict[str, Any]:
    url = _str(args, "url")
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    reuse_existing = True if args.get("reuse_existing") is None else bool(args.get("reuse_existing"))
    new_tab = bool(args.get("new_tab"))
    return webdrive.open_page(url, reuse_existing=reuse_existing, new_tab=new_tab)


@action
def web_show(_: dict[str, Any]) -> dict[str, Any]:
    """The app opens its browser panel on this tool's success; here the hidden browser is made sure to be running."""
    return webdrive.show_info()


@action
def web_hide(_: dict[str, Any]) -> dict[str, Any]:
    """The app closes its browser panel; the browser keeps working in the background."""
    return {"hidden": True}


@action
def web_read(args: dict[str, Any]) -> dict[str, Any]:
    return webdrive.read_page(_str(args, "find", False), int(args.get("offset") or 0))


@action
def web_click(args: dict[str, Any]) -> dict[str, Any]:
    return webdrive.click(_num(args, "n"))


@action
def web_type(args: dict[str, Any]) -> dict[str, Any]:
    return webdrive.type_into(_num(args, "n"), _str(args, "text"), bool(args.get("submit")))


@action
def web_navigate(args: dict[str, Any]) -> dict[str, Any]:
    url = _str(args, "url")
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    return webdrive.navigate_page(url)


@action
def web_reload(args: dict[str, Any]) -> dict[str, Any]:
    url = _str(args, "url", False)
    if url and not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    return webdrive.reload_page(url=url)


# ======================= Gmail and WhatsApp (read-only) =======================

@action
def gmail_list(args: dict[str, Any]) -> dict[str, Any]:
    return mailchat.gmail_list(_str(args, "query", False), int(args.get("limit") or 15))


@action
def gmail_open(args: dict[str, Any]) -> dict[str, Any]:
    return mailchat.gmail_open(_num(args, "n"))


@action
def whatsapp_chats(args: dict[str, Any]) -> dict[str, Any]:
    return mailchat.whatsapp_chats(bool(args.get("unread_only")), int(args.get("limit") or 15))


@action
def whatsapp_read(args: dict[str, Any]) -> dict[str, Any]:
    return mailchat.whatsapp_read(_str(args, "chat"), int(args.get("limit") or 20))


# ======================= downloads =======================

# Never fetched: things that run code when opened. Everything downloaded is marked as coming from the
# internet, so Windows SmartScreen and Office's Protected View still apply to what is allowed.
_RUNNABLE = {"exe", "msi", "msix", "appx", "bat", "cmd", "com", "scr", "pif", "ps1", "psm1", "vbs", "vbe", "js", "jse", "wsf",
             "wsh", "hta", "jar", "lnk", "reg", "cpl", "msc", "dll", "sys", "iso", "img", "vhd", "vhdx", "url", "scf", "inf", "application"}
MAX_DOWNLOAD = 1024 * 1024 * 1024  # 1 GB


def _download_name(url: str, disposition: str) -> str:
    m = re.search(r"filename\*=UTF-8''([^;]+)|filename=\"?([^\";]+)\"?", disposition or "", re.I)
    name = urllib.parse.unquote((m.group(1) or m.group(2)) if m else Path(urllib.parse.urlparse(url).path).name)
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", name).strip(" .") or "download"
    return name[:150]


@action
def download_file(args: dict[str, Any]) -> dict[str, Any]:
    """Download a document, image, video or audio file into Downloads\\JARVIS and (by default) open it."""
    url = _str(args, "url")
    if not re.match(r"^https?://", url, re.I):
        raise ActionError(f"'{url}' is not a web address.")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) JARVIS"})
    try:
        resp = urllib.request.urlopen(req, timeout=30)
    except (urllib.error.URLError, OSError) as e:
        raise ActionError(f"Could not download {url}: {e}") from e
    with resp:
        name = _download_name(resp.geturl(), resp.headers.get("Content-Disposition", ""))
        ctype = (resp.headers.get_content_type() or "").lower()
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if not ext:
            guess = mimetypes.guess_extension(ctype) or ""
            ext = guess.lstrip(".")
            name = name + guess
        if ext in _RUNNABLE or ctype in ("application/x-msdownload", "application/x-msdos-program", "application/x-ms-installer"):
            raise ActionError(f"'{name}' is a program or script. JARVIS does not download things that run code; the user can do that themselves.")
        if ctype == "text/html" and ext in ("", "htm", "html"):
            raise ActionError("That address is a web page, not a file. Use open_url to show it, or find the file's direct link.")
        size = int(resp.headers.get("Content-Length") or 0)
        if size > MAX_DOWNLOAD:
            raise ActionError(f"'{name}' is {size / 1024**3:.1f} GB; JARVIS downloads files up to 1 GB.")
        folder = Path.home() / "Downloads" / "JARVIS"
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / name
        stem, suffix, i = target.stem, target.suffix, 1
        while target.exists():
            target = folder / f"{stem} ({i}){suffix}"
            i += 1
        part = target.with_name(target.name + ".part")
        done = 0
        try:
            with part.open("wb") as f:
                while chunk := resp.read(256 * 1024):
                    done += len(chunk)
                    if done > MAX_DOWNLOAD:
                        raise ActionError(f"'{name}' is over 1 GB; stopped.")
                    f.write(chunk)
            part.replace(target)
        finally:
            part.unlink(missing_ok=True)
    try:  # Mark of the Web: Windows treats it as from the internet (SmartScreen, Protected View)
        with open(str(target) + ":Zone.Identifier", "w", encoding="ascii") as z:
            z.write(f"[ZoneTransfer]\nZoneId=3\nHostUrl={url.split('?')[0]}\n")
    except OSError:
        pass
    opened = args.get("open", True) is not False
    if opened:
        os.startfile(str(target))
    return {"saved": str(target), "size_mb": round(done / 1024**2, 2), "type": ctype, "opened": opened}


# ======================= voice =======================

@action
def voice_enroll(args: dict[str, Any]) -> dict[str, Any]:
    try:
        return voice.instance().enroll(float(args.get("seconds") or 15))
    except (RuntimeError, ValueError) as e:
        raise ActionError(str(e)) from e


@action
def voice_forget(_: dict[str, Any]) -> dict[str, Any]:
    from . import speaker

    v = speaker.verifier()
    if v:
        v.forget()
    return {"enrolled": False}


@action
def voice_set(args: dict[str, Any]) -> dict[str, Any]:
    return voice.instance().set_enabled(
        bool(args.get("enabled")),
        args.get("mode"),
        args.get("language"),
        args.get("threshold"),
    )


@action
def voice_live_state(args: dict[str, Any]) -> dict[str, Any]:
    return voice.instance().set_live_active(bool(args.get("active")))


@action
def wake_status(_: dict[str, Any]) -> dict[str, Any]:
    return voice.instance().wake_status()


@action
def voice_download_wake_models(_: dict[str, Any]) -> dict[str, Any]:
    res = voice.download_wake_models()
    v = voice.instance()
    return {**v.wake_status(), **res}


@action
def voice_wake_enroll_sample(args: dict[str, Any]) -> dict[str, Any]:
    try:
        return voice.instance().record_wake_sample(float(args.get("duration_s") or 2.2))
    except RuntimeError as e:
        raise ActionError(str(e)) from e


@action
def voice_wake_enroll_finish(_: dict[str, Any]) -> dict[str, Any]:
    return voice.instance().finish_wake_enrollment()


@action
def voice_wake_enroll_clear(_: dict[str, Any]) -> dict[str, Any]:
    return voice.instance().clear_wake_enrollment()


_LIVE: live_audio.LiveAudio | None = None


def attach_live(send: Any) -> live_audio.LiveAudio:
    global _LIVE
    _LIVE = live_audio.LiveAudio(send, voice.instance().levels)
    voice.instance().live_busy = lambda: _LIVE.mic_on if _LIVE else False
    voice.instance().live_talking = lambda: _LIVE.talking if _LIVE else False
    voice.instance().on_barge = lambda: _LIVE.flush() if _LIVE else None
    return _LIVE


@action
def live_mic(args: dict[str, Any]) -> dict[str, Any]:
    if _LIVE is None:
        raise ActionError("Live audio is not ready.")
    try:
        ep = args.get("epoch")
        _LIVE.set_mic(
            bool(args.get("on")),
            session_id=str(args.get("session_id") or ""),
            epoch=int(ep) if ep is not None else None,
        )
    except RuntimeError as e:
        raise ActionError(str(e)) from e
    return {"mic": _LIVE.mic_on}


@action
def audio_devices(_: dict[str, Any]) -> dict[str, Any]:
    from . import speech

    return speech.list_devices()


@action
def audio_config(args: dict[str, Any]) -> dict[str, Any]:
    from . import speech
    from .audio_dsp import normalize_barge_mode

    if "input_device" in args or "output_device" in args:
        speech.set_devices(
            str(args.get("input_device", speech._INPUT_DEVICE) or ""),
            str(args.get("output_device", speech._OUTPUT_DEVICE) or ""),
        )
    if _LIVE is not None and ("barge_in_mode" in args or "barge_in" in args):
        mode_arg = args.get("barge_in_mode")
        enabled_arg = args.get("barge_in") if "barge_in" in args else None
        if mode_arg is not None:
            _LIVE.set_barge_mode(str(mode_arg), enabled=(str(mode_arg).strip().lower() != "manual"))
        else:
            _LIVE.set_barge_mode("auto" if bool(enabled_arg) else "manual", enabled=bool(enabled_arg))
    cur_mode = (
        _LIVE.barge_in_mode
        if _LIVE
        else normalize_barge_mode(args.get("barge_in_mode"), barge_enabled=bool(args.get("barge_in", True)))
    )
    return {
        "barge_in": _LIVE.barge_in if _LIVE else (cur_mode != "manual"),
        "barge_in_mode": cur_mode,
        "input_device": speech._INPUT_DEVICE,
        "output_device": speech._OUTPUT_DEVICE,
    }


@action
def voice_status(_: dict[str, Any]) -> dict[str, Any]:
    from . import asr, speaker, speech

    v = voice.instance()
    sv = speaker.verifier()
    prep = voice.prepare()
    wake_st = v.wake_status()
    asr_st = asr.status()
    piper_ready = bool(prep.get("piper") and Path(prep.get("voice_model") or "").is_file())
    stt_ready = bool(asr_st.get("asr_ready") or (prep.get("whisper") and voice.FILES["whisper_model"] not in prep.get("missing", [])))
    return {
        "enabled": v.enabled,
        "mode": v.mode,
        "barge_in": _LIVE.barge_in if _LIVE else True,
        "barge_in_mode": _LIVE.barge_in_mode if _LIVE else "auto",
        "input_device": speech._INPUT_DEVICE,
        "output_device": speech._OUTPUT_DEVICE,
        **(_LIVE.diagnostics() if _LIVE else {"host_api": "idle", "input_samplerate": 16000, "frame_ms": 20, "aec_active": False}),
        "piper_ready": piper_ready,
        "stt_ready": stt_ready,
        "offline_ready": bool(piper_ready and stt_ready),
        **prep,
        **asr_st,
        "wake_ready": wake_st["ready"],
        "wake_models_installed": wake_st["models_installed"],
        "wake_missing": wake_st["missing"],
        "wake_downloading": wake_st["downloading"],
        "wake_error": wake_st["error"],
        "wake_threshold": wake_st["threshold"],
        "live_active": wake_st["live_active"],
        "mic_open": wake_st["mic_open"],
        "mic_error": wake_st["mic_error"],
        "verifier_enrolled": wake_st["verifier_enrolled"],
        "verifier_samples": wake_st["verifier_samples"],
        "pending_samples": wake_st["pending_samples"],
        "speaker_model": sv is not None,
        "voiceprint": bool(sv and sv.enrolled),
    }


@action
def speak(args: dict[str, Any]) -> dict[str, Any]:
    try:
        return voice.instance().speak(_str(args, "text"), bool(args.get("queue")))
    except RuntimeError as e:
        raise ActionError(f"Could not speak: {e}") from e


@action
def listen_now(_: dict[str, Any]) -> dict[str, Any]:
    """Push-to-talk: start taking a request now, without the wake word."""
    setup = voice.prepare()
    if (not setup["whisper"] or voice.FILES["whisper_model"] in setup["missing"]) and not voice.asr_ready():
        raise ActionError("No speech recognizer is installed yet, so JARVIS cannot listen. See Settings > Voice.")
    voice.instance().on_wake(1.0, by_voice=False)  # the user pressed the button: no voice check needed
    return {"listening": True}


@action
def stop_speaking(_: dict[str, Any]) -> dict[str, Any]:
    voice.instance().stop_speaking()
    return {"stopped": True}


# ======================= audio, media, display =======================

@action
def volume(args: dict[str, Any]) -> dict[str, Any]:
    op = (_str(args, "action", False) or "get").lower()
    before, muted = win.get_volume()
    step = int(args.get("step") or 10)
    target_level: int | None = None
    target_muted: bool | None = None

    if op == "set":
        if args.get("level") is None:
            raise ActionError("Missing 'level' (0-100).")
        target_level = max(0, min(100, int(args["level"])))
        win.set_volume(target_level)
    elif op == "up":
        target_level = max(0, min(100, before + step))
        win.set_volume(target_level)
    elif op == "down":
        target_level = max(0, min(100, before - step))
        win.set_volume(target_level)
    elif op in ("mute", "unmute"):
        target_muted = op == "mute"
        win.set_mute(target_muted)
    elif op != "get":
        raise ActionError(f"Unknown volume action '{op}'.")

    after, muted_after = win.get_volume()
    if op == "get":
        verified = True
        status = "ok"
    elif target_level is not None:
        verified = abs(after - target_level) <= 2
        status = "ok" if verified else ("unchanged" if after == before else "mismatch")
    else:
        assert target_muted is not None
        verified = muted_after == target_muted
        status = "ok" if verified else ("unchanged" if muted_after == muted else "mismatch")

    out: dict[str, Any] = {
        "action": op,
        "volume_before": before,
        "volume_now": after,
        "before_volume": before,
        "after_volume": after,
        "muted_before": muted,
        "muted_now": muted_after,
        "before_muted": muted,
        "after_muted": muted_after,
        "previous_value": {"level": before, "muted": muted},
        "verified": verified,
        "status": status,
    }
    if target_level is not None:
        out["target_volume"] = target_level
    if target_muted is not None:
        out["target_muted"] = target_muted
    if op != "get":
        win.JOURNAL.record(
            f"volume:{op}",
            target="system_audio",
            before={"level": before, "muted": muted},
            after={"level": after, "muted": muted_after},
            verified=verified,
            status=status,
        )
    return out


@action
def media(args: dict[str, Any]) -> dict[str, Any]:
    op = _str(args, "action").lower()
    keys = {"play_pause": "media_play_pause", "play": "media_play_pause", "pause": "media_play_pause",
            "next": "media_next", "previous": "media_previous", "stop": "media_stop"}
    if op not in keys:
        raise ActionError(f"Unknown media action '{op}'. Use play_pause, next, previous or stop.")
    win.press(keys[op])
    return {"sent": op, "note": "Sent the media key to whichever app is currently playing."}


@action
def brightness(args: dict[str, Any]) -> dict[str, Any]:
    try:
        before = win.get_brightness()
    except (win.WinError, ValueError, IndexError) as e:
        if args.get("level") is None:
            raise ActionError("This display does not support software brightness control (usually only laptop screens do).") from e
        target = max(0, min(100, int(args["level"])))
        return {
            "brightness_before": None,
            "brightness_now": None,
            "before_brightness": None,
            "after_brightness": None,
            "target": target,
            "previous_value": None,
            "verified": False,
            "status": "unsupported",
            "error": "This display does not support software brightness control (usually only laptop screens do).",
        }

    level_arg = args.get("level")
    if level_arg is None:
        return {
            "brightness": before,
            "before_brightness": before,
            "after_brightness": before,
            "verified": True,
            "status": "ok",
        }

    target = max(0, min(100, int(level_arg)))
    try:
        win.set_brightness(target)
        after = win.get_brightness()
        if abs(after - target) > 2:
            time.sleep(0.08)
            after = win.get_brightness()
    except (win.WinError, ValueError, IndexError) as e:
        return {
            "brightness_before": before,
            "brightness_now": before,
            "before_brightness": before,
            "after_brightness": before,
            "target": target,
            "previous_value": before,
            "verified": False,
            "status": "unverified",
            "error": str(e) or "Brightness could not be changed or read back.",
        }

    verified = abs(after - target) <= 2
    status = "ok" if verified else ("unchanged" if after == before else "mismatch")
    win.JOURNAL.record(
        "brightness",
        target="display",
        before={"level": before},
        after={"level": after},
        verified=verified,
        status=status,
    )
    return {
        "brightness_before": before,
        "brightness_now": after,
        "before_brightness": before,
        "after_brightness": after,
        "target": target,
        "previous_value": before,
        "verified": verified,
        "status": status,
    }


# ======================= screen, clipboard, keyboard =======================

def screenshots_dir() -> Path:
    d = Path.home() / "Pictures" / "JARVIS"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _grab():
    """The screen as the user sees it behind JARVIS: JARVIS's own window would otherwise cover what was asked about."""
    from PIL import ImageGrab

    with win.windows_hidden(int(os.environ.get("JARVIS_PARENT_PID", "0") or 0)):
        return ImageGrab.grab(all_screens=True)


SCREENSHOT_TTL_S = 180  # the user's rule: no screenshot JARVIS takes outlives three minutes


def purge_old_screenshots(now: float | None = None) -> int:
    """Permanently delete screenshots JARVIS made that are older than SCREENSHOT_TTL_S: saved ones in
    Pictures/JARVIS and any look_at_screen capture the backend did not get to delete (e.g. after a crash).
    Only JARVIS's own file names are touched."""
    import tempfile

    now = now or time.time()
    candidates = list(screenshots_dir().glob("Screenshot *.png")) + list(Path(tempfile.gettempdir()).glob("jarvis-screen-*.jpg"))
    removed = 0
    for p in candidates:
        try:
            if now - p.stat().st_mtime > SCREENSHOT_TTL_S:
                p.unlink()
                removed += 1
        except OSError:
            pass  # in use or already gone; the next sweep retries
    return removed


def warm_app_index() -> None:
    """Build the installed-apps list ahead of the first 'open X' request; Get-StartApps is slow."""
    try:
        _apps()
    except Exception:  # noqa: BLE001 - the first real request will retry and report the error
        pass


@action
def screenshot(_: dict[str, Any]) -> dict[str, Any]:
    img = _grab()
    path = screenshots_dir() / f"Screenshot {dt.datetime.now():%Y-%m-%d %H%M%S}.png"
    img.save(path)
    return {"saved_to": str(path), "width": img.width, "height": img.height, "deleted_after_seconds": SCREENSHOT_TTL_S}


@action
def capture_screen(_: dict[str, Any]) -> dict[str, Any]:
    """Temporary, downscaled capture for the AI to look at; the backend deletes it after use."""
    import tempfile

    img = _grab().convert("RGB")
    img.thumbnail((1600, 1600))
    fd, path = tempfile.mkstemp(prefix="jarvis-screen-", suffix=".jpg")
    os.close(fd)
    img.save(path, "JPEG", quality=80)
    return {"path": path, "width": img.width, "height": img.height}


def _fraction(args: dict[str, Any], key: str) -> float:
    try:
        v = float(args[key])
    except (KeyError, TypeError, ValueError) as e:
        raise ActionError(f"'{key}' must be a fraction of the screen between 0 and 1.") from e
    if not 0.0 <= v <= 1.0:
        raise ActionError(f"'{key}' must be between 0 and 1.")
    return v


def _out_of_the_way(fx: float, fy: float):
    """JARVIS's own window must not catch a click meant for the app behind it: hide it if it covers the point."""
    import contextlib

    pid = int(os.environ.get("JARVIS_PARENT_PID", "0") or 0)
    left, top, w, h = win.virtual_screen()
    if pid and win.windows_at(pid, left + int(fx * w), top + int(fy * h)):
        return win.windows_hidden(pid, settle=0.15)
    return contextlib.nullcontext()


@action
def mouse_click(args: dict[str, Any]) -> dict[str, Any]:
    """Click at a point given as fractions of the whole screenshot (x from the left, y from the top)."""
    fx, fy = _fraction(args, "x"), _fraction(args, "y")
    button = str(args.get("button") or "left").lower()
    if button not in ("left", "right", "middle"):
        raise ActionError("button must be left, right or middle.")
    from .uictl import changed, snapshot

    before = snapshot()
    with _out_of_the_way(fx, fy):
        win.mouse_click(fx, fy, button, bool(args.get("double")))
        time.sleep(0.25)
    time.sleep(0.3)
    moved = changed(before, snapshot())
    left, top, w, h = win.virtual_screen()
    return {"clicked": {"x": left + int(fx * w), "y": top + int(fy * h)}, "button": button, "double": bool(args.get("double")),
            "screen_changed": moved, **({} if moved else {"note": "Nothing visibly changed; look before assuming it worked."})}


@action
def mouse_scroll(args: dict[str, Any]) -> dict[str, Any]:
    clicks = int(args.get("clicks") or 5)
    over = ("x" in args and "y" in args and args["x"] is not None)
    win.mouse_scroll(clicks, _fraction(args, "x") if over else None, _fraction(args, "y") if over else None)
    return {"scrolled": clicks}


@action
def clipboard_get(_: dict[str, Any]) -> dict[str, Any]:
    import pyperclip

    text = pyperclip.paste()
    return {"text": text[:4000], "length": len(text), "truncated": len(text) > 4000}


@action
def clipboard_set(args: dict[str, Any]) -> dict[str, Any]:
    import pyperclip

    text = str(args.get("text", ""))
    pyperclip.copy(text)
    if pyperclip.paste() != text:
        raise ActionError("Windows did not accept the new clipboard contents.")
    return {"copied_characters": len(text)}


@action
def press_keys(args: dict[str, Any]) -> dict[str, Any]:
    keys = args.get("keys")
    if not isinstance(keys, list) or not keys:
        raise ActionError("Give 'keys' as a list, e.g. [\"ctrl\", \"c\"].")
    combo = [str(k) for k in keys]
    if sorted(k.lower() for k in combo) in (["alt", "ctrl", "delete"], ["alt", "ctrl", "del"]):
        raise ActionError("Ctrl+Alt+Delete cannot be sent by software; Windows blocks it by design.")
    win.press(*combo)
    return {"pressed": "+".join(combo)}


@action
def type_text(args: dict[str, Any]) -> dict[str, Any]:
    """Types into the focused window by pasting, then restores the clipboard."""
    import pyperclip

    text = str(args.get("text", ""))
    if not text:
        raise ActionError("Missing 'text'.")
    saved = pyperclip.paste()
    pyperclip.copy(text)
    time.sleep(0.05)
    win.press("ctrl", "v")
    time.sleep(0.15)
    pyperclip.copy(saved)
    return {"typed_characters": len(text), "into": "the focused window"}


# ======================= files =======================

_USER_DIRS = ["Desktop", "Documents", "Downloads", "Pictures", "Music", "Videos"]
_SYSTEM_ROOTS = [os.environ.get("SystemRoot", r"C:\Windows"), os.environ.get("ProgramFiles", r"C:\Program Files"),
                 os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), os.environ.get("ProgramData", r"C:\ProgramData")]


def _jarvis_dir() -> Path:
    from jarvis_common.paths import data_dir

    return data_dir().resolve()


# JARVIS's own saved keys (settings.dat, encrypted for this Windows user) and the token that unlocks its backend
# (runtime.json). No tool may open, copy or list them: a web page or file that talks the AI into it must find nothing.
_SECRET_FILES = ("settings.dat", "settings.tmp", "settings.unreadable", "runtime.json", "runtime.tmp")


def _is_secret(p: Path) -> bool:
    return p.parent == _jarvis_dir() and p.name.lower() in _SECRET_FILES


def _resolve(path: str) -> Path:
    p = Path(os.path.expandvars(os.path.expanduser(path.strip().strip('"'))))
    if not p.is_absolute():
        first = p.parts[0].lower() if p.parts else ""
        named = next((d for d in _USER_DIRS if d.lower() == first), None)
        p = (Path.home() / named / Path(*p.parts[1:])) if named else (Path.home() / p)
    p = p.resolve()
    if _is_secret(p):
        raise ActionError(f"{p.name} holds JARVIS's saved keys and login token; no tool may open it.")
    return p


def _guard(p: Path) -> None:
    s = str(p).lower()
    if any(s == r.lower() or s.startswith(r.lower() + "\\") for r in _SYSTEM_ROOTS if r):
        raise ActionError(f"{p} is a protected system location; I won't modify it.")
    if p == Path(p.anchor) or p == Path.home():  # a whole drive (C:\) or the whole home folder
        raise ActionError(f"Refusing to operate on {p} as a whole.")
    jd = _jarvis_dir()
    if p == jd or jd in p.parents:  # its settings, memory database and logs: changed only by JARVIS itself
        raise ActionError(f"{p} is JARVIS's own data folder; tools may read its logs but not change it.")


@action
def find_files(args: dict[str, Any]) -> dict[str, Any]:
    query = _str(args, "query").lower()
    roots = [_resolve(_str(args, "folder"))] if args.get("folder") else [Path.home() / d for d in _USER_DIRS]
    ext = (_str(args, "extension", False) or "").lower().lstrip(".")
    limit = min(int(args.get("limit") or 25), 100)
    deadline = time.time() + 8
    hits: list[dict[str, Any]] = []
    for root in roots:
        if not root.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and d not in ("node_modules", "__pycache__", "AppData")]
            for n in dirnames + filenames:
                if query in n.lower() and (not ext or n.lower().endswith("." + ext)):
                    full = Path(dirpath) / n
                    try:
                        st = full.stat()
                    except OSError:
                        continue
                    hits.append({"path": str(full), "folder": full.is_dir(), "size_kb": round(st.st_size / 1024),
                                 "modified": dt.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")})
            if len(hits) >= limit or time.time() > deadline:
                break
        if len(hits) >= limit or time.time() > deadline:
            break
    hits.sort(key=lambda h: h["modified"], reverse=True)
    return {"query": query, "searched": [str(r) for r in roots], "results": hits[:limit],
            "complete": time.time() <= deadline}


@action
def open_path(args: dict[str, Any]) -> dict[str, Any]:
    p = _resolve(_str(args, "path"))
    if not p.exists():
        raise ActionError(f"{p} does not exist.")
    is_dir = p.is_dir()
    before_hwnds: set[int] = set()
    if is_dir:
        try:
            before_hwnds = {int(w["hwnd"]) for w in win.inspect_windows(include_jarvis=False)}
        except Exception:  # noqa: BLE001
            before_hwnds = set()
    os.startfile(str(p))
    out: dict[str, Any] = {"opened": str(p), "kind": "folder" if is_dir else "file"}
    if is_dir:
        target: dict[str, Any] | None = None
        deadline = time.monotonic() + 1.5
        folder_name = p.name.lower()
        while True:
            try:
                wins = win.inspect_windows(include_jarvis=False)
            except Exception:  # noqa: BLE001
                wins = []
            explorer_new = [
                w for w in wins
                if int(w["hwnd"]) not in before_hwnds
                and (str(w.get("app") or "").lower() == "explorer" or str(w.get("process_name") or "").lower() == "explorer.exe")
            ]
            if explorer_new:
                target = explorer_new[0]
                break
            if time.monotonic() >= deadline:
                target = next(
                    (
                        w for w in wins
                        if (str(w.get("app") or "").lower() == "explorer" or str(w.get("process_name") or "").lower() == "explorer.exe")
                        and folder_name and folder_name in str(w.get("title") or "").lower()
                    ),
                    next(
                        (
                            w for w in wins
                            if str(w.get("app") or "").lower() == "explorer" or str(w.get("process_name") or "").lower() == "explorer.exe"
                        ),
                        None,
                    ),
                )
                break
            time.sleep(0.12)
        if target is not None:
            try:
                out["hwnd"] = int(target["hwnd"])
                out["focused"] = bool(win.focus_window(int(target["hwnd"]), timeout=0.6))
            except Exception:  # noqa: BLE001
                out["focused"] = False
    return out


@action
def list_folder(args: dict[str, Any]) -> dict[str, Any]:
    p = _resolve(_str(args, "path"))
    if not p.is_dir():
        raise ActionError(f"{p} is not a folder.")
    entries = []
    for e in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))[:200]:
        try:
            entries.append({"name": e.name, "folder": e.is_dir(), "size_kb": None if e.is_dir() else round(e.stat().st_size / 1024)})
        except OSError:
            continue
    return {"folder": str(p), "entries": entries, "total": len(list(p.iterdir()))}


@action
def create_folder(args: dict[str, Any]) -> dict[str, Any]:
    p = _resolve(_str(args, "path"))
    _guard(p)
    existed = p.exists()
    p.mkdir(parents=True, exist_ok=True)
    return {"folder": str(p), "already_existed": existed}


@action
def move_path(args: dict[str, Any]) -> dict[str, Any]:
    src = _resolve(_str(args, "source"))
    dst = _resolve(_str(args, "destination"))
    _guard(src)
    _guard(dst)
    if not src.exists():
        raise ActionError(f"{src} does not exist.")
    if dst.is_dir():
        dst = dst / src.name
    if dst.exists():
        raise ActionError(f"{dst} already exists; I won't overwrite it.")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    return {"moved_from": str(src), "moved_to": str(dst)}


@action
def delete_path(args: dict[str, Any]) -> dict[str, Any]:
    p = _resolve(_str(args, "path"))
    _guard(p)
    if not p.exists():
        raise ActionError(f"{p} does not exist.")
    win.recycle(str(p))
    if p.exists():
        raise ActionError(f"{p} is still there; Windows did not delete it.")
    return {"moved_to_recycle_bin": str(p)}


@action
def empty_recycle_bin(_: dict[str, Any]) -> dict[str, Any]:
    """Empty the Windows Recycle Bin with SHQueryRecycleBinW ground-truth verification."""
    return win.empty_recycle_bin()


_CATEGORIES = {
    "Images": {"jpg", "jpeg", "png", "gif", "bmp", "webp", "heic", "svg", "tif", "tiff"},
    "Documents": {"pdf", "doc", "docx", "txt", "rtf", "odt", "xls", "xlsx", "csv", "ppt", "pptx", "md"},
    "Videos": {"mp4", "mkv", "mov", "avi", "wmv", "webm"},
    "Audio": {"mp3", "wav", "flac", "aac", "ogg", "m4a"},
    "Archives": {"zip", "rar", "7z", "tar", "gz"},
    "Installers": {"exe", "msi", "msix"},
    "Code": {"py", "js", "ts", "html", "css", "json", "java", "c", "cpp", "rs", "go"},
}


@action
def organize_folder(args: dict[str, Any]) -> dict[str, Any]:
    """Sort loose files in a folder into category subfolders. dry_run=True only reports the plan."""
    p = _resolve(_str(args, "path"))
    _guard(p)
    if not p.is_dir():
        raise ActionError(f"{p} is not a folder.")
    plan = []
    for f in p.iterdir():
        if not f.is_file():
            continue
        cat = next((c for c, exts in _CATEGORIES.items() if f.suffix.lower().lstrip(".") in exts), "Other")
        plan.append((f, p / cat / f.name))
    if args.get("dry_run", True):
        counts: dict[str, int] = {}
        for _, d in plan:
            counts[d.parent.name] = counts.get(d.parent.name, 0) + 1
        return {"folder": str(p), "would_move": len(plan), "by_category": counts, "dry_run": True}
    moved, skipped = [], []
    for src, dst in plan:
        if dst.exists():
            skipped.append(src.name)
            continue
        dst.parent.mkdir(exist_ok=True)
        shutil.move(str(src), str(dst))
        moved.append(f"{src.name} -> {dst.parent.name}")
    return {"folder": str(p), "moved": moved, "skipped_name_conflicts": skipped}


# ======================= power & Windows =======================

@action
def lock_screen(_: dict[str, Any]) -> dict[str, Any]:
    win.lock_workstation()
    return {"locked": True}


@action
def sleep_pc(_: dict[str, Any]) -> dict[str, Any]:
    win.powershell("Add-Type -AssemblyName System.Windows.Forms; [System.Windows.Forms.Application]::SetSuspendState('Suspend', $false, $false) | Out-Null")
    return {"sleeping": True}


@action
def power(args: dict[str, Any]) -> dict[str, Any]:
    op = _str(args, "action").lower()
    delay = max(10, min(int(args.get("delay_seconds") or 60), 3600))
    flags = {"restart": "/r", "shutdown": "/s"}
    if op == "cancel":
        r = subprocess.run(["shutdown", "/a"], capture_output=True, text=True, creationflags=win.CREATE_NO_WINDOW)
        if r.returncode != 0:
            raise ActionError("There was no pending shutdown or restart to cancel.")
        return {"cancelled": True}
    if op not in flags:
        raise ActionError(f"Unknown power action '{op}'. Use restart, shutdown or cancel.")
    r = subprocess.run(["shutdown", flags[op], "/t", str(delay), "/c", f"JARVIS: {op} requested"],
                       capture_output=True, text=True, creationflags=win.CREATE_NO_WINDOW)
    if r.returncode != 0:
        raise ActionError((r.stderr or r.stdout).strip() or f"shutdown.exe failed ({r.returncode}).")
    return {"scheduled": op, "in_seconds": delay, "cancel_with": "power action=cancel"}


_SETTINGS_PAGES = {
    "display": "display", "sound": "sound", "bluetooth": "bluetooth", "wifi": "network-wifi", "network": "network",
    "battery": "batterysaver", "power": "powersleep", "storage": "storagesense", "apps": "appsfeatures",
    "default apps": "defaultapps", "notifications": "notifications", "update": "windowsupdate", "windows update": "windowsupdate",
    "privacy": "privacy", "personalization": "personalization", "background": "personalization-background",
    "themes": "themes", "mouse": "mousetouchpad", "keyboard": "typing", "time": "dateandtime", "language": "regionlanguage",
    "accounts": "yourinfo", "about": "about", "printers": "printers", "focus": "quiethours", "night light": "nightlight",
}


@action
def open_settings(args: dict[str, Any]) -> dict[str, Any]:
    page = (_str(args, "page", False) or "").lower()
    if page in ("task manager", "taskmgr"):
        subprocess.Popen(["taskmgr.exe"])
        return {"opened": "Task Manager"}
    if page in ("control panel", "control"):
        subprocess.Popen(["control.exe"])
        return {"opened": "Control Panel"}
    uri = "ms-settings:" + _SETTINGS_PAGES.get(page, "")
    if page and page not in _SETTINGS_PAGES:
        raise ActionError(f"Unknown settings page '{page}'. Known: {', '.join(sorted(_SETTINGS_PAGES))}, task manager, control panel.")
    os.startfile(uri)
    return {"opened": f"Settings{(' > ' + page) if page else ''}"}


@action
def notify(args: dict[str, Any]) -> dict[str, Any]:
    title = _str(args, "title")
    body = _str(args, "body", False)
    win.toast(title, body)
    return {"shown": True}


# ======================= full control: shell, files, processes =======================
# The backend decides what needs the user's yes first; these run what they are given, except a few commands
# that would wreck Windows itself, which are refused outright.

_WRECK = re.compile(
    r"\bformat(\.com)?\s+[a-z]:|\b(clear-disk|initialize-disk|diskpart|bcdedit)\b|(vssadmin|wbadmin)\s+delete|cipher\s+/w|"
    r"set-mppreference\b.*-disable|\breg(\.exe)?\s+delete\s+hklm|"
    r"\b(remove-item|rd|rmdir|del|rm)\b.*c:\\windows\b|\b(remove-item|rd|rmdir|del|rm)\b[^|;]*\s['\"]?c:\\['\"*]?(\s|$)", re.I)
# Commands that go after JARVIS's own secrets: the key store, the backend token, or Windows' decryption of them.
_SECRETS = re.compile(r"settings\.(dat|unreadable)|runtime\.json|JARVIS_TOKEN|ProtectedData|CryptUnprotectData|JARVIS-settings", re.I)
MAX_OUTPUT = 12000


def _backups() -> Path:
    from jarvis_common.paths import data_dir

    d = data_dir() / "backups"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _backup(p: Path) -> str | None:
    """Keep the old copy of a file JARVIS is about to change, so every edit can be undone."""
    if not p.is_file():
        return None
    dst = _backups() / f"{dt.datetime.now():%Y%m%d-%H%M%S}_{p.name}"
    shutil.copy2(p, dst)
    return str(dst)


def _tail(text: str) -> str:
    return text if len(text) <= MAX_OUTPUT else "…(earlier output cut)…\n" + text[-MAX_OUTPUT:]


@action
def run_command(args: dict[str, Any]) -> dict[str, Any]:
    """Run a PowerShell (or cmd) command, like a developer at a terminal, and return its real output."""
    command = _str(args, "command")
    if _WRECK.search(command):
        raise ActionError("That command could break Windows itself (formatting, boot config, wiping system folders), so I won't run it.")
    if _SECRETS.search(command):
        raise ActionError("That command reaches for JARVIS's saved keys or login token, which no command may read.")
    cwd =_resolve(_str(args, "cwd", False) or str(Path.home()))
    if not cwd.is_dir():
        raise ActionError(f"{cwd} is not a folder.")
    shell = (_str(args, "shell", False) or "powershell").lower()
    argv = ["cmd.exe", "/d", "/c", command] if shell == "cmd" else \
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", command]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if args.get("background"):  # servers, watchers, long builds: start it and hand back the process id
        log = _backups().parent / "logs" / f"cmd-{dt.datetime.now():%Y%m%d-%H%M%S}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "wb") as out:
            proc = subprocess.Popen(argv, cwd=str(cwd), stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=flags)
        return {"started": True, "pid": proc.pid, "output_log": str(log), "cwd": str(cwd)}
    timeout = max(5, min(int(args.get("timeout") or 120), 600))
    try:
        done = subprocess.run(argv, cwd=str(cwd), capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout, creationflags=flags)
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"").decode("utf-8", "replace")
        return {"exit_code": None, "timed_out": True, "seconds": timeout, "output": _tail(out),
                "note": "Still running when the time ran out, so it was stopped. Use background=true for long jobs."}
    return {"exit_code": done.returncode, "cwd": str(cwd),
            "output": _tail(done.stdout.decode("utf-8", "replace").strip()),
            "errors": _tail(done.stderr.decode("utf-8", "replace").strip())}


@action
def read_file(args: dict[str, Any]) -> dict[str, Any]:
    """Read a text file with line numbers; offset/limit page through long ones."""
    p = _resolve(_str(args, "path"))
    if not p.is_file():
        raise ActionError(f"{p} is not a file.")
    raw = p.read_bytes()
    if b"\0" in raw[:4096]:
        raise ActionError(f"{p.name} is a binary file; open it with open_path instead.")
    lines = raw.decode("utf-8", "replace").splitlines()
    start = max(int(args.get("offset") or 1), 1)
    count = max(1, min(int(args.get("limit") or 400), 2000))
    chunk = lines[start - 1:start - 1 + count]
    return {"path": str(p), "total_lines": len(lines), "from_line": start,
            "text": _tail("\n".join(f"{start + i}\t{t}" for i, t in enumerate(chunk))),
            "more": start - 1 + count < len(lines)}


def _atomic_write_text(p: Path, text: str) -> None:
    """Write UTF-8 text atomically via a same-directory temp file, fsync, and os.replace."""
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=str(p.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@action
def write_file(args: dict[str, Any]) -> dict[str, Any]:
    """Create or overwrite a text file (append=true adds to the end). The old version is backed up first."""
    p = _resolve(_str(args, "path"))
    _guard(p)
    content = str(args.get("content") or "")
    existed = p.exists()
    if p.is_dir():
        raise ActionError(f"{p} is a folder.")
    append = bool(args.get("append"))
    backup = _backup(p)
    if append and existed:
        with open(p, "r", encoding="utf-8", newline="") as rf:
            content = rf.read() + content
    _atomic_write_text(p, content)
    return {"path": str(p), "created": not existed, "appended": append, "bytes": p.stat().st_size, "backup": backup}


@action
def edit_file(args: dict[str, Any]) -> dict[str, Any]:
    """Replace an exact piece of text in a file, the way a code editor's find-and-replace does."""
    p = _resolve(_str(args, "path"))
    _guard(p)
    if not p.is_file():
        raise ActionError(f"{p} is not a file.")
    old, new = str(args.get("old_text") or ""), str(args.get("new_text") or "")
    if not old:
        raise ActionError("old_text is empty; read the file and copy the exact text to replace.")
    text = p.read_text(encoding="utf-8")
    found = text.count(old)
    if found == 0:
        raise ActionError("old_text was not found in the file; read it again and copy the text exactly, including spaces.")
    if found > 1 and not args.get("replace_all"):
        raise ActionError(f"old_text appears {found} times; include more surrounding text, or set replace_all=true.")
    backup = _backup(p)
    updated = text.replace(old, new) if args.get("replace_all") else text.replace(old, new, 1)
    _atomic_write_text(p, updated)
    return {"path": str(p), "replaced": found if args.get("replace_all") else 1, "backup": backup}


@action
def list_processes(args: dict[str, Any]) -> dict[str, Any]:
    query = (_str(args, "query", False) or "").lower()
    by = "memory_mb" if (_str(args, "sort", False) or "").lower().startswith("mem") else "cpu_percent"
    rows = []
    for p in psutil.process_iter(["pid", "name", "memory_info", "cpu_percent", "username"]):
        name = p.info["name"] or ""
        if query and query not in name.lower():
            continue
        mem = p.info["memory_info"]
        rows.append({"pid": p.info["pid"], "name": name, "memory_mb": round(mem.rss / 2**20) if mem else 0,
                     "cpu_percent": p.info["cpu_percent"] or 0.0})
    rows.sort(key=lambda r: r[by], reverse=True)
    return {"count": len(rows), "sorted_by": by, "processes": rows[:max(1, min(int(args.get("limit") or 25), 100))]}


@action
def kill_process(args: dict[str, Any]) -> dict[str, Any]:
    """End a process by pid (or every process with a name, through close_app's protections)."""
    if not args.get("pid"):
        return close_app({"name": _str(args, "name")})
    try:
        p = psutil.Process(int(args["pid"]))
        name = p.name()
    except (psutil.Error, ValueError) as e:
        raise ActionError(f"No process with id {args['pid']}.") from e
    if name.lower().removesuffix(".exe") in {"explorer", "winlogon", "csrss", "lsass", "services", "svchost", "system", "dwm", "smss", "wininit"} \
            or p.pid in (os.getpid(), os.getppid()):
        raise ActionError(f"Ending {name} could destabilise Windows or JARVIS itself, so I won't.")
    p.terminate()
    try:
        p.wait(timeout=5)
    except psutil.TimeoutExpired:
        p.kill()
    return {"ended": name, "pid": p.pid}


from . import coding, docs, extras, maps, outlook, sandbox, uictl  # noqa: E402,F401 - register their actions (coding agents, documents, system extras, places, Outlook, window and control tools)
