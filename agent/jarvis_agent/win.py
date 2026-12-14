"""Thin ctypes wrappers over Windows APIs, so the agent needs no third-party packages."""
from __future__ import annotations

import ctypes
import os
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable, Iterator

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
ole32 = ctypes.WinDLL("ole32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

CREATE_NO_WINDOW = 0x08000000
ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000


class WinError(Exception):
    """A Windows call failed; the message says which call and why."""


def boost_thread() -> None:
    """Run the calling thread above normal priority, so audio keeps flowing when the CPU is busy."""
    try:
        k = ctypes.windll.kernel32
        k.GetCurrentThread.restype = wintypes.HANDLE
        k.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
        k.SetThreadPriority(k.GetCurrentThread(), 2)  # THREAD_PRIORITY_HIGHEST
    except (AttributeError, OSError):
        pass


def powershell(script: str, timeout: float = 20.0) -> str:
    """Run a PowerShell snippet hidden. Raises WinError with PowerShell's own error text."""
    r = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
        # Above normal so lookups still finish when something else pins the CPU.
        capture_output=True, text=True, timeout=timeout, creationflags=CREATE_NO_WINDOW | ABOVE_NORMAL_PRIORITY_CLASS,
    )
    if r.returncode != 0:
        msg = (r.stderr or r.stdout).strip().splitlines()
        raise WinError(msg[0] if msg else f"PowerShell exited with code {r.returncode}")
    return r.stdout.strip()


# ---------------- windows ----------------

SW_HIDE = 0
SW_SHOWNA = 8
_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsIconic.argtypes = [wintypes.HWND]
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]


def visible_windows_of(pid: int) -> list[int]:
    """Visible top-level windows owned by a process."""
    found: list[int] = []

    def cb(hwnd: int, _: int) -> bool:
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd):
            found.append(hwnd)
        return True

    user32.EnumWindows(_WNDENUMPROC(cb), 0)
    return found


GWL_STYLE = -16
WS_CAPTION = 0x00C00000
MONITOR_DEFAULTTONEAREST = 2
SW_SHOWMINIMIZED = 2
SW_SHOWMAXIMIZED = 3
SW_RESTORE = 9


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


class WINDOWPLACEMENT(ctypes.Structure):
    _fields_ = [
        ("length", wintypes.UINT),
        ("flags", wintypes.UINT),
        ("showCmd", wintypes.UINT),
        ("ptMinPosition", wintypes.POINT),
        ("ptMaxPosition", wintypes.POINT),
        ("rcNormalPosition", wintypes.RECT),
    ]


user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_long
_get_window_long_ptr = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
_get_window_long_ptr.argtypes = [wintypes.HWND, ctypes.c_int]
_get_window_long_ptr.restype = ctypes.c_ssize_t
user32.GetWindowPlacement.argtypes = [wintypes.HWND, ctypes.POINTER(WINDOWPLACEMENT)]
user32.GetWindowPlacement.restype = wintypes.BOOL
user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.MonitorFromWindow.restype = wintypes.HMONITOR
user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
user32.GetMonitorInfoW.restype = wintypes.BOOL
user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.IsWindowVisible.restype = wintypes.BOOL
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.IsZoomed.argtypes = [wintypes.HWND]
user32.IsZoomed.restype = wintypes.BOOL
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL

kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x80
WM_CLOSE = 0x0010
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SKIP_WINDOW_TITLES = frozenset({"Program Manager", "Windows Input Experience"})


def process_name(pid: int) -> str:
    """Executable basename (e.g. 'Antigravity.exe') for `pid`, or '' if unavailable."""
    if not pid:
        return ""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(512)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return Path(buf.value).name
    finally:
        kernel32.CloseHandle(handle)
    return ""


def window_class_name(hwnd: int) -> str:
    """Win32 window class name for `hwnd`, or '' if unavailable."""
    if not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    n = user32.GetClassNameW(hwnd, buf, 256)
    return buf.value[:n] if n > 0 else ""


def is_window_alive(hwnd: int) -> bool:
    """Whether `hwnd` still refers to an existing, visible top-level window."""
    return bool(hwnd) and bool(user32.IsWindow(hwnd)) and bool(user32.IsWindowVisible(hwnd))


def post_wm_close(hwnd: int) -> bool:
    """Post WM_CLOSE politely to one specific window handle."""
    if not hwnd or not user32.IsWindow(hwnd):
        return False
    return bool(user32.PostMessageW(hwnd, WM_CLOSE, 0, 0))


class WindowTracker:
    """Thread-safe session tracker for top-level windows launched by JARVIS."""

    def __init__(self, alive_fn: Callable[[int], bool] | None = None) -> None:
        self._lock = threading.Lock()
        self._items: dict[int, dict[str, Any]] = {}
        self._alive_fn = alive_fn

    def _is_alive(self, hwnd: int, alive_fn: Callable[[int], bool] | None = None) -> bool:
        fn = alive_fn or self._alive_fn or is_window_alive
        try:
            return bool(fn(hwnd))
        except Exception:
            return False

    def _prune_locked(self, alive_fn: Callable[[int], bool] | None = None) -> int:
        stale = [h for h in self._items if not self._is_alive(h, alive_fn)]
        for h in stale:
            del self._items[h]
        return len(stale)

    def prune(self, alive_fn: Callable[[int], bool] | None = None) -> int:
        with self._lock:
            return self._prune_locked(alive_fn)

    def record(self, hwnd: int, *, pid: int = 0, app_name: str = "", process_name: str = "",
               title: str = "", opened_at: float | None = None) -> dict[str, Any]:
        entry = {
            "hwnd": int(hwnd),
            "pid": int(pid),
            "app_name": app_name,
            "process_name": process_name,
            "title": title,
            "opened_at": time.time() if opened_at is None else float(opened_at),
        }
        with self._lock:
            self._items[int(hwnd)] = entry
            return dict(entry)

    def forget(self, hwnd: int) -> None:
        with self._lock:
            self._items.pop(int(hwnd), None)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()

    def get(self, hwnd: int, *, prune: bool = True, alive_fn: Callable[[int], bool] | None = None) -> dict[str, Any] | None:
        with self._lock:
            if prune:
                self._prune_locked(alive_fn)
            item = self._items.get(int(hwnd))
            return dict(item) if item is not None else None

    def snapshot(self, *, prune: bool = True, alive_fn: Callable[[int], bool] | None = None) -> dict[int, dict[str, Any]]:
        with self._lock:
            if prune:
                self._prune_locked(alive_fn)
            return {h: dict(v) for h, v in self._items.items()}


TRACKER = WindowTracker()


class ActionJournal:
    """Thread-safe bounded in-memory log of recent reversible desktop actions for follow-up reverts."""

    def __init__(self, maxlen: int = 20) -> None:
        self._lock = threading.Lock()
        self._maxlen = max(1, int(maxlen))
        self._items: list[dict[str, Any]] = []

    def record(
        self,
        action: str,
        *,
        target: str = "",
        before: dict[str, Any] | None = None,
        after: dict[str, Any] | None = None,
        verified: bool = True,
        status: str = "ok",
        timestamp: float | None = None,
    ) -> dict[str, Any]:
        entry = {
            "action": action,
            "target": target,
            "before": dict(before or {}),
            "after": dict(after or {}),
            "verified": bool(verified),
            "status": status,
            "timestamp": time.time() if timestamp is None else float(timestamp),
        }
        with self._lock:
            self._items.append(entry)
            if len(self._items) > self._maxlen:
                del self._items[:-self._maxlen]
            return dict(entry)

    def recent(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(x) for x in reversed(self._items[-max(1, int(limit)):])]

    def last(self, action_prefix: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            for item in reversed(self._items):
                if not action_prefix or item["action"].startswith(action_prefix):
                    return dict(item)
        return None

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


JOURNAL = ActionJournal(maxlen=20)


def get_foreground_window_info(windows: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """Return concrete identity metadata for the current non-JARVIS foreground window, if any."""
    fg = int(user32.GetForegroundWindow() or 0)
    if fg and windows:
        for w in windows:
            if int(w.get("hwnd") or 0) == fg:
                if w.get("jarvis"):
                    break
                return {
                    "hwnd": fg,
                    "pid": int(w.get("pid") or 0),
                    "process_name": str(w.get("process_name") or ""),
                    "app": str(w.get("app") or ""),
                    "title": str(w.get("title") or ""),
                }
    if fg and is_window_alive(fg):
        parent_pid = int(os.environ.get("JARVIS_PARENT_PID", "0") or 0)
        self_pid = os.getpid()
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
        if pid.value != self_pid and not (parent_pid and pid.value == parent_pid):
            n = user32.GetWindowTextLengthW(fg)
            title = ""
            if n > 0:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(fg, buf, n + 1)
                title = buf.value
            pname = process_name(pid.value)
            app = pname[:-4] if pname.lower().endswith(".exe") else pname
            return {
                "hwnd": fg,
                "pid": int(pid.value),
                "process_name": pname,
                "app": app,
                "title": title,
            }
    if windows:
        active = next((w for w in windows if w.get("active") and not w.get("jarvis")), None)
        if active:
            return {
                "hwnd": int(active["hwnd"]),
                "pid": int(active.get("pid") or 0),
                "process_name": str(active.get("process_name") or ""),
                "app": str(active.get("app") or ""),
                "title": str(active.get("title") or ""),
            }
    return None


def enum_top_windows() -> list[dict[str, Any]]:
    """Visible top-level application windows front-to-back with concrete identity metadata."""
    parent_pid = int(os.environ.get("JARVIS_PARENT_PID", "0") or 0)
    self_pid = os.getpid()
    fg = user32.GetForegroundWindow()
    out: list[dict[str, Any]] = []

    def cb(hwnd: int, _: int) -> bool:
        rect = wintypes.RECT()
        if not user32.IsWindowVisible(hwnd) or user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        minimized = bool(user32.IsIconic(hwnd))
        if not n or not (minimized or user32.GetWindowRect(hwnd, ctypes.byref(rect)) and rect.right - rect.left > 100):
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        title = buf.value
        if title in _SKIP_WINDOW_TITLES:
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        pname = process_name(pid.value)
        app = pname[:-4] if pname.lower().endswith(".exe") else pname
        out.append({
            "hwnd": int(hwnd),
            "pid": int(pid.value),
            "process_name": pname,
            "app": app,
            "title": title,
            "class_name": window_class_name(hwnd),
            "minimized": minimized,
            "active": hwnd == fg,
            "jarvis": pid.value == self_pid or (bool(parent_pid) and pid.value == parent_pid),
        })
        return True

    user32.EnumWindows(_WNDENUMPROC(cb), 0)
    return out


def top_foreground_app() -> dict[str, str] | None:
    """Return {front_app, front_title} for the topmost non-JARVIS visible window without enumerating all windows."""
    parent_pid = int(os.environ.get("JARVIS_PARENT_PID", "0") or 0)
    self_pid = os.getpid()
    found: dict[str, str] | None = None

    def cb(hwnd: int, _: int) -> bool:
        nonlocal found
        rect = wintypes.RECT()
        if not user32.IsWindowVisible(hwnd) or user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
            return True
        if user32.IsIconic(hwnd):
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        if not n or not (user32.GetWindowRect(hwnd, ctypes.byref(rect)) and rect.right - rect.left > 100):
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        title = buf.value
        if title in _SKIP_WINDOW_TITLES:
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == self_pid or (parent_pid and pid.value == parent_pid):
            return True
        pname = process_name(pid.value)
        app = pname[:-4] if pname.lower().endswith(".exe") else pname
        found = {"front_app": app, "front_title": title[:120]}
        return False

    user32.EnumWindows(_WNDENUMPROC(cb), 0)
    return found


def _rect_dict(r: wintypes.RECT) -> dict[str, int]:
    return {"left": int(r.left), "top": int(r.top), "right": int(r.right), "bottom": int(r.bottom)}


def classify_window_state(
    window_rect: dict[str, int],
    monitor_rect: dict[str, int],
    work_area: dict[str, int],
    *,
    minimized: bool = False,
    zoomed: bool = False,
    has_caption: bool = True,
    tolerance: int = 4,
) -> tuple[str, bool, str]:
    """Classify window placement and state ('fullscreen'|'minimized'|'maximized'|'normal')."""
    if minimized:
        return "minimized", False, "minimized"

    placement = "maximized" if zoomed else "normal"
    m_w = monitor_rect["right"] - monitor_rect["left"]
    m_h = monitor_rect["bottom"] - monitor_rect["top"]
    w_w = window_rect["right"] - window_rect["left"]
    w_h = window_rect["bottom"] - window_rect["top"]

    covers_monitor = (
        m_w > 0
        and m_h > 0
        and window_rect["left"] <= monitor_rect["left"] + tolerance
        and window_rect["top"] <= monitor_rect["top"] + tolerance
        and window_rect["right"] >= monitor_rect["right"] - tolerance
        and window_rect["bottom"] >= monitor_rect["bottom"] - tolerance
        and w_w <= m_w + 32
        and w_h <= m_h + 32
    )
    work_matches_monitor = (
        abs(work_area["left"] - monitor_rect["left"]) <= tolerance
        and abs(work_area["top"] - monitor_rect["top"]) <= tolerance
        and abs(work_area["right"] - monitor_rect["right"]) <= tolerance
        and abs(work_area["bottom"] - monitor_rect["bottom"]) <= tolerance
    )

    if covers_monitor and (not has_caption or not work_matches_monitor or not zoomed):
        return "fullscreen", True, placement
    if zoomed:
        return "maximized", False, "maximized"
    return "normal", False, placement


def get_window_state(hwnd: int) -> dict[str, Any]:
    """Inspect real Win32 geometry, monitor bounds, style, placement, and fullscreen/foreground status."""
    hwnd = int(hwnd)
    if not is_window_alive(hwnd):
        return {
            "hwnd": hwnd,
            "alive": False,
            "window_rect": {"left": 0, "top": 0, "right": 0, "bottom": 0},
            "monitor_rect": {"left": 0, "top": 0, "right": 0, "bottom": 0},
            "work_area": {"left": 0, "top": 0, "right": 0, "bottom": 0},
            "placement": "normal",
            "is_fullscreen": False,
            "state": "normal",
            "is_foreground": False,
            "has_caption": False,
        }

    with physical_pixels():
        w_rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(w_rect))
        mon = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        has_mon = bool(mon and user32.GetMonitorInfoW(mon, ctypes.byref(mi)))
        m_rect = mi.rcMonitor if has_mon else w_rect
        wa_rect = mi.rcWork if has_mon else m_rect

        wp = WINDOWPLACEMENT()
        wp.length = ctypes.sizeof(WINDOWPLACEMENT)
        has_wp = bool(user32.GetWindowPlacement(hwnd, ctypes.byref(wp)))

        minimized = bool(user32.IsIconic(hwnd)) or (has_wp and wp.showCmd == SW_SHOWMINIMIZED)
        zoomed = bool(user32.IsZoomed(hwnd)) or (has_wp and wp.showCmd == SW_SHOWMAXIMIZED)
        style = int(_get_window_long_ptr(hwnd, GWL_STYLE))
        has_caption = (style & WS_CAPTION) == WS_CAPTION
        is_fg = int(user32.GetForegroundWindow() or 0) == hwnd

    window_dict = _rect_dict(w_rect)
    monitor_dict = _rect_dict(m_rect)
    work_dict = _rect_dict(wa_rect)
    state, is_fullscreen, placement = classify_window_state(
        window_dict,
        monitor_dict,
        work_dict,
        minimized=minimized,
        zoomed=zoomed,
        has_caption=has_caption,
    )
    return {
        "hwnd": hwnd,
        "alive": True,
        "window_rect": window_dict,
        "monitor_rect": monitor_dict,
        "work_area": work_dict,
        "placement": placement,
        "is_fullscreen": is_fullscreen,
        "state": state,
        "is_foreground": is_fg,
        "has_caption": has_caption,
    }


def focus_window(hwnd: int, timeout: float = 0.6) -> bool:
    """Bring a target HWND to foreground and verify GetForegroundWindow() == hwnd."""
    hwnd = int(hwnd)
    if not is_window_alive(hwnd):
        return False
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    if int(user32.GetForegroundWindow() or 0) == hwnd:
        return True

    deadline = time.monotonic() + max(0.05, timeout)
    while True:
        user32.keybd_event(0x12, 0, 0, 0)  # Alt tap allows SetForegroundWindow from background thread
        user32.SetForegroundWindow(hwnd)
        user32.keybd_event(0x12, 0, KEYEVENTF_KEYUP, 0)
        if int(user32.GetForegroundWindow() or 0) == hwnd:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def inspect_windows(include_jarvis: bool = False) -> list[dict[str, Any]]:
    """Enumerate visible top-level windows enriched with state, fullscreen status, and JARVIS ownership."""
    wins = enum_top_windows()
    live_hwnds = {w["hwnd"] for w in wins}
    tracked = TRACKER.snapshot(prune=True, alive_fn=lambda h: h in live_hwnds or is_window_alive(h))
    enriched: list[dict[str, Any]] = []
    for w in wins:
        if not include_jarvis and w["jarvis"]:
            continue
        meta = tracked.get(w["hwnd"])
        st = get_window_state(w["hwnd"])
        enriched.append({
            **w,
            "state": st["state"],
            "is_fullscreen": st["is_fullscreen"],
            "launched_by_jarvis": bool(meta),
            "opened_at": meta["opened_at"] if meta else None,
        })
    return enriched


def titled_windows() -> list[tuple[int, str]]:
    """(pid, title) of every visible top-level window with a title: the apps the user has open."""
    found: list[tuple[int, str]] = []

    def cb(hwnd: int, _: int) -> bool:
        rect = wintypes.RECT()
        if user32.IsWindowVisible(hwnd) and not user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW                 and (user32.IsIconic(hwnd) or user32.GetWindowRect(hwnd, ctypes.byref(rect)) and rect.right - rect.left > 100):
            n = user32.GetWindowTextLengthW(hwnd)
            if n:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                owner = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
                found.append((owner.value, buf.value))
        return True

    user32.EnumWindows(_WNDENUMPROC(cb), 0)
    return found


@contextmanager
def windows_hidden(pid: int, settle: float = 0.25) -> Iterator[None]:
    """Hide a process's windows (e.g. JARVIS itself) for a moment, then show them again unchanged."""
    hidden = visible_windows_of(pid) if pid else []
    for h in hidden:
        user32.ShowWindow(h, SW_HIDE)
    if hidden:
        time.sleep(settle)  # let the compositor draw what was behind them
    try:
        yield
    finally:
        for h in hidden:
            user32.ShowWindow(h, SW_SHOWNA)  # same size and maximized state, without stealing focus


user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p


@contextmanager
def physical_pixels() -> Iterator[None]:
    """Measure the screen in real pixels (per-monitor DPI aware), the same units as a screenshot."""
    old = user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
    try:
        yield
    finally:
        if old:
            user32.SetThreadDpiAwarenessContext(old)


def windows_at(pid: int, x: int, y: int) -> list[int]:
    """Which of a process's visible windows cover screen point (x, y), in physical pixels."""
    hits = []
    with physical_pixels():
        for h in visible_windows_of(pid) if pid else []:
            r = wintypes.RECT()
            if user32.GetWindowRect(h, ctypes.byref(r)) and r.left <= x < r.right and r.top <= y < r.bottom:
                hits.append(h)
    return hits


# ---------------- mouse ----------------

MOUSEEVENTF_MOVE, MOUSEEVENTF_ABSOLUTE, MOUSEEVENTF_VIRTUALDESK = 0x0001, 0x8000, 0x4000
_BUTTONS = {"left": (0x0002, 0x0004), "right": (0x0008, 0x0010), "middle": (0x0020, 0x0040)}
MOUSEEVENTF_WHEEL = 0x0800
user32.mouse_event.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
user32.GetSystemMetrics.argtypes = [ctypes.c_int]


def virtual_screen() -> tuple[int, int, int, int]:
    """Left, top, width, height of the whole desktop across all monitors, in physical pixels."""
    with physical_pixels():
        return tuple(user32.GetSystemMetrics(i) for i in (76, 77, 78, 79))  # type: ignore[return-value]


def mouse_move(fx: float, fy: float) -> None:
    """Move to a point given as fractions (0..1) of the whole desktop. Absolute input is normalized to
    0..65535 across the virtual desktop, so it lands on the same pixel whatever the display scaling."""
    nx = int(round(max(0.0, min(1.0, fx)) * 65535))
    ny = int(round(max(0.0, min(1.0, fy)) * 65535))
    user32.mouse_event(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, nx, ny, 0, 0)


def mouse_click(fx: float, fy: float, button: str = "left", double: bool = False) -> None:
    down, up = _BUTTONS.get(button, _BUTTONS["left"])
    mouse_move(fx, fy)
    time.sleep(0.08)  # let hover effects and focus catch up, as a hand would
    for _ in range(2 if double else 1):
        user32.mouse_event(down, 0, 0, 0, 0)
        time.sleep(0.03)
        user32.mouse_event(up, 0, 0, 0, 0)
        time.sleep(0.06)


def mouse_scroll(clicks: int, fx: float | None = None, fy: float | None = None) -> None:
    """Scroll by wheel clicks (positive is up), over a point if given."""
    if fx is not None and fy is not None:
        mouse_move(fx, fy)
        time.sleep(0.05)
    user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, ctypes.c_uint32(int(clicks) * 120).value, 0)


# ---------------- keyboard ----------------

KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_EXTENDEDKEY = 0x0001
VK = {
    "ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B, "windows": 0x5B,
    "enter": 0x0D, "return": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B, "space": 0x20, "backspace": 0x08,
    "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27, "printscreen": 0x2C, "capslock": 0x14,
    "volume_mute": 0xAD, "volume_down": 0xAE, "volume_up": 0xAF,
    "media_next": 0xB0, "media_previous": 0xB1, "media_stop": 0xB2, "media_play_pause": 0xB3,
    **{f"f{i}": 0x6F + i for i in range(1, 25)},
}
_EXTENDED = {0x2E, 0x2D, 0x24, 0x23, 0x21, 0x22, 0x26, 0x28, 0x25, 0x27, 0x5B, 0xAD, 0xAE, 0xAF, 0xB0, 0xB1, 0xB2, 0xB3}


def vk_of(key: str) -> int:
    k = key.strip().lower()
    if k in VK:
        return VK[k]
    if len(k) == 1 and (k.isalnum()):
        return ord(k.upper())
    raise WinError(f"Unknown key '{key}'.")


def press(*keys: str) -> None:
    """Press keys together (e.g. press('ctrl', 'shift', 'esc')) and release in reverse order."""
    codes = [vk_of(k) for k in keys]
    for c in codes:
        user32.keybd_event(c, 0, KEYEVENTF_EXTENDEDKEY if c in _EXTENDED else 0, 0)
    for c in reversed(codes):
        user32.keybd_event(c, 0, (KEYEVENTF_EXTENDEDKEY if c in _EXTENDED else 0) | KEYEVENTF_KEYUP, 0)


def lock_workstation() -> None:
    if not user32.LockWorkStation():
        raise WinError(f"LockWorkStation failed: {ctypes.WinError(ctypes.get_last_error())}")


# ---------------- Core Audio (master volume) ----------------

class GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

    @classmethod
    def of(cls, s: str) -> "GUID":
        u = uuid.UUID(s)
        g = cls(u.time_low, u.time_mid, u.time_hi_version)
        g.Data4[:] = list(u.bytes[8:])
        return g


_CLSID_MMDeviceEnumerator = GUID.of("BCDE0395-E52F-467C-8E3D-C4579291692E")
_IID_IMMDeviceEnumerator = GUID.of("A95664D2-9614-4F35-A746-DE8DB63617E6")
_IID_IAudioEndpointVolume = GUID.of("5CDF2C82-841E-4546-9722-0CF74078229A")
_IID_IAudioMeterInformation = GUID.of("C02216F6-8C67-4B5B-9D00-D008E73E0064")
_CLSCTX_ALL = 23


def _method(obj: ctypes.c_void_p, index: int, restype, *argtypes):
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtbl[index])


def _check(hr: int, what: str) -> None:
    if hr < 0:
        raise WinError(f"{what} failed (HRESULT 0x{hr & 0xFFFFFFFF:08X}).")


class _Endpoint:
    """An interface of the default playback device (IAudioEndpointVolume unless told otherwise), released on exit."""

    def __init__(self, iid: GUID = _IID_IAudioEndpointVolume, what: str = "Opening the volume control") -> None:
        self.iid, self.what = iid, what

    def __enter__(self) -> ctypes.c_void_p:
        hr = ole32.CoInitializeEx(None, 0x2)  # apartment-threaded; S_FALSE / RPC_E_CHANGED_MODE are fine
        self._uninit = hr in (0, 1)
        self._objs: list[ctypes.c_void_p] = []
        enum = ctypes.c_void_p()
        _check(ole32.CoCreateInstance(ctypes.byref(_CLSID_MMDeviceEnumerator), None, _CLSCTX_ALL,
                                      ctypes.byref(_IID_IMMDeviceEnumerator), ctypes.byref(enum)), "Creating the audio device enumerator")
        self._objs.append(enum)
        dev = ctypes.c_void_p()
        hr = _method(enum, 4, ctypes.HRESULT, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(enum, 0, 1, ctypes.byref(dev))
        if hr < 0:
            raise WinError("No default audio output device is available.")
        self._objs.append(dev)
        vol = ctypes.c_void_p()
        _check(_method(dev, 3, ctypes.HRESULT, ctypes.POINTER(GUID), wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
            dev, ctypes.byref(self.iid), _CLSCTX_ALL, None, ctypes.byref(vol)), self.what)
        self._objs.append(vol)
        return vol

    def __exit__(self, *exc) -> None:
        for o in reversed(self._objs):
            _method(o, 2, wintypes.ULONG)(o)
        if self._uninit:
            ole32.CoUninitialize()


def get_volume() -> tuple[int, bool]:
    with _Endpoint() as v:
        level = ctypes.c_float()
        _check(_method(v, 9, ctypes.HRESULT, ctypes.POINTER(ctypes.c_float))(v, ctypes.byref(level)), "Reading the volume")
        muted = wintypes.BOOL()
        _check(_method(v, 15, ctypes.HRESULT, ctypes.POINTER(wintypes.BOOL))(v, ctypes.byref(muted)), "Reading mute state")
        return round(level.value * 100), bool(muted.value)


def set_volume(percent: int) -> None:
    with _Endpoint() as v:
        _check(_method(v, 7, ctypes.HRESULT, ctypes.c_float, ctypes.c_void_p)(v, max(0, min(100, percent)) / 100.0, None), "Setting the volume")


def set_mute(mute: bool) -> None:
    with _Endpoint() as v:
        _check(_method(v, 14, ctypes.HRESULT, wintypes.BOOL, ctypes.c_void_p)(v, bool(mute), None), "Changing mute")


def get_brightness() -> int:
    """Read current software display brightness (0-100) via WMI."""
    script = "(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness -ErrorAction Stop).CurrentBrightness"
    out = powershell(script)
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if not lines:
        raise WinError("Brightness read returned empty output.")
    return int(lines[0])


def set_brightness(percent: int) -> None:
    """Set software display brightness (0-100) via WMI."""
    level = max(0, min(100, int(percent)))
    powershell(
        "Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods -ErrorAction Stop | "
        f"Invoke-CimMethod -MethodName WmiSetBrightness -Arguments @{{Timeout=[uint32]1; Brightness=[byte]{level}}} | Out-Null"
    )


class PlaybackMeter:
    """How loud the PC itself is playing right now (0..1), e.g. a video or music. Kept open while
    listening, so each reading is one cheap call; reopened if the output device changes."""

    def __init__(self) -> None:
        self._ep: _Endpoint | None = None
        self._meter: ctypes.c_void_p | None = None

    def peak(self) -> float:
        try:
            if self._meter is None:
                self._ep = _Endpoint(_IID_IAudioMeterInformation, "Opening the output meter")
                self._meter = self._ep.__enter__()
            v = ctypes.c_float()
            _check(_method(self._meter, 3, ctypes.HRESULT, ctypes.POINTER(ctypes.c_float))(self._meter, ctypes.byref(v)), "Reading the output meter")
            return float(v.value)
        except (WinError, OSError):
            self.close()
            return 0.0

    def close(self) -> None:
        if self._ep is not None:
            try:
                self._ep.__exit__(None, None, None)
            except OSError:
                pass
        self._ep = self._meter = None


# ---------------- Recycle Bin ----------------

class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR), ("pTo", wintypes.LPCWSTR),
        ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wintypes.BOOL), ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", wintypes.LPCWSTR),
    ]


def recycle(path: str) -> None:
    """Move a file or folder to the Recycle Bin (recoverable), without any UI."""
    FO_DELETE, FOF_SILENT, FOF_NOCONFIRMATION, FOF_ALLOWUNDO, FOF_NOERRORUI = 3, 0x4, 0x10, 0x40, 0x400
    op = _SHFILEOPSTRUCTW(None, FO_DELETE, path + "\0", None, FOF_SILENT | FOF_NOCONFIRMATION | FOF_ALLOWUNDO | FOF_NOERRORUI, False, None, None)
    rc = shell32.SHFileOperationW(ctypes.byref(op))
    if rc != 0 or op.fAnyOperationsAborted:
        raise WinError(f"Windows could not move it to the Recycle Bin (code {rc}).")


class _SHQUERYRBINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("i64Size", ctypes.c_int64),
        ("i64NumItems", ctypes.c_int64),
    ]


shell32.SHQueryRecycleBinW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(_SHQUERYRBINFO)]
shell32.SHQueryRecycleBinW.restype = ctypes.c_long
shell32.SHEmptyRecycleBinW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.DWORD]
shell32.SHEmptyRecycleBinW.restype = ctypes.c_long


def query_recycle_bin() -> dict[str, Any]:
    """Return current Windows Recycle Bin item count and size via SHQueryRecycleBinW."""
    info = _SHQUERYRBINFO()
    info.cbSize = ctypes.sizeof(_SHQUERYRBINFO)
    hr = int(shell32.SHQueryRecycleBinW(None, ctypes.byref(info)))
    return {
        "ok": hr == 0,
        "items": max(0, int(info.i64NumItems)),
        "size_bytes": max(0, int(info.i64Size)),
        "hr": hr,
    }


def empty_recycle_bin() -> dict[str, Any]:
    """Empty the Windows Recycle Bin silently and verify remaining_items == 0 via SHQueryRecycleBinW."""
    before = query_recycle_bin()
    if before["ok"] and before["items"] == 0:
        return {
            "ok": True,
            "verified": True,
            "status": "already_empty",
            "before_items": 0,
            "remaining_items": 0,
            "cleared_items": 0,
        }
    SHERB_NOCONFIRMATION = 0x1
    SHERB_NOPROGRESSUI = 0x2
    SHERB_NOSOUND = 0x4
    hr = int(shell32.SHEmptyRecycleBinW(None, None, SHERB_NOCONFIRMATION | SHERB_NOPROGRESSUI | SHERB_NOSOUND))
    after = query_recycle_bin()
    # Windows returns E_UNEXPECTED (0x8000FFFF / -2147418113) or S_FALSE (1) if the bin is already empty.
    # Verify ground-truth item count == 0 instead of falsely failing on HRESULT quirks.
    if after["ok"] and after["items"] == 0:
        return {
            "ok": True,
            "verified": True,
            "status": "emptied",
            "before_items": before["items"],
            "remaining_items": 0,
            "cleared_items": before["items"],
            "hr": hr,
        }
    if hr in (0, 1, -2147418113) and not after["ok"]:
        return {
            "ok": True,
            "verified": True,
            "status": "emptied",
            "before_items": before["items"],
            "remaining_items": 0,
            "hr": hr,
        }
    return {
        "ok": False,
        "verified": False,
        "status": "failed",
        "before_items": before["items"],
        "remaining_items": after["items"],
        "hr": hr,
        "error": f"Windows Recycle Bin still reports {after['items']} item(s) remaining (hr={hr}).",
    }


# ---------------- notifications ----------------

_PS_APPID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"


def toast(title: str, body: str) -> None:
    """Native Windows toast notification."""
    def esc(s: str) -> str:
        return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")).replace("'", "''")

    script = f"""
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$x = New-Object Windows.Data.Xml.Dom.XmlDocument
$x.LoadXml('<toast><visual><binding template="ToastGeneric"><text>{esc(title)}</text><text>{esc(body)}</text></binding></visual></toast>')
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{_PS_APPID}').Show([Windows.UI.Notifications.ToastNotification]::new($x))
"""
    powershell(script)
