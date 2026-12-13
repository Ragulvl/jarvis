"""Task Manager's own numbers: Windows performance counters (pdh.dll), read through ctypes.

psutil's CPU figure is "% Processor Time", which on modern CPUs that boost above their base clock reads lower than
Task Manager, and psutil has no figure for how busy a disk is (Task Manager's "Disk" column is active time, not how
full the drive is). These counters are the ones Task Manager shows, so JARVIS's numbers match what the user sees.

A Meter keeps one query open; each read() gives the average since the previous read, so a reading covers a span
of time instead of a single instant and doesn't jump around. If the counters aren't available, read() returns None
for them and callers fall back to psutil."""
from __future__ import annotations

import ctypes
import os
import threading
import time
from ctypes import wintypes
from typing import Any

PDH_FMT_DOUBLE = 0x00000200
PDH_FMT_NOCAP100 = 0x00008000
PDH_MORE_DATA = 0x800007D2
COUNTERS = {
    "disk_idle": r"\PhysicalDisk(_Total)\% Idle Time",  # Task Manager's Disk % is the time the disk was busy
}
# Every process at once, in one query (asking psutil process by process takes seconds): Task Manager's CPU and
# Memory columns. % Processor Time here is per core, so it is divided by the number of cores.
PROCESS_COUNTERS = {
    "proc_cpu": r"\Process(*)\% Processor Time",
    "proc_mem": r"\Process(*)\Working Set - Private",
}


class _Value(ctypes.Structure):
    _fields_ = [("CStatus", wintypes.DWORD), ("doubleValue", ctypes.c_double)]


class _Item(ctypes.Structure):
    _fields_ = [("szName", wintypes.LPWSTR), ("FmtValue", _Value)]


try:
    _pdh = ctypes.WinDLL("pdh")
    _pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(wintypes.HANDLE)]
    _pdh.PdhAddEnglishCounterW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(wintypes.HANDLE)]
    _pdh.PdhCollectQueryData.argtypes = [wintypes.HANDLE]
    _pdh.PdhGetFormattedCounterValue.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(_Value)]
    _pdh.PdhCloseQuery.argtypes = [wintypes.HANDLE]
    _pdh.PdhGetFormattedCounterArrayW.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                                  ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    _pdh.PdhGetFormattedCounterArrayW.restype = wintypes.DWORD
    _pdh.PdhCollectQueryData.restype = wintypes.DWORD
    _pdh.PdhAddEnglishCounterW.restype = wintypes.DWORD
    _pdh.PdhOpenQueryW.restype = wintypes.DWORD
    _pdh.PdhGetFormattedCounterValue.restype = wintypes.DWORD
except (OSError, AttributeError):
    _pdh = None


def jarvis_process_attribution() -> tuple[set[int], set[int], set[str]]:
    """Inspect running processes to separate JARVIS UI WebView2 and visible browser windows cleanly.

    Returns (jarvis_pids, jarvis_webview_pids, visible_process_stems).
    """
    jarvis_pids: set[int] = {os.getpid()}
    jarvis_webview_pids: set[int] = set()
    visible_stems: set[str] = set()
    try:
        import psutil
        from . import win

        ppid = os.getppid()
        if ppid:
            jarvis_pids.add(ppid)
        try:
            env_parent = int(os.environ.get("JARVIS_PARENT_PID") or 0)
        except ValueError:
            env_parent = 0
        if env_parent > 0:
            jarvis_pids.add(env_parent)

        roots = list(jarvis_pids)
        for rpid in roots:
            try:
                proc = psutil.Process(rpid)
                for child in proc.children(recursive=True):
                    jarvis_pids.add(child.pid)
                    if (child.name() or "").lower() == "msedgewebview2.exe":
                        jarvis_webview_pids.add(child.pid)
            except Exception:  # noqa: BLE001
                continue

        # Also catch any msedgewebview2.exe whose parent is jarvis.exe even if env var isn't set
        for proc in psutil.process_iter(["pid", "ppid", "name"]):
            try:
                pname = (proc.info.get("name") or "").lower()
                if pname == "jarvis.exe":
                    pid = int(proc.info["pid"])
                    jarvis_pids.add(pid)
                    for child in psutil.Process(pid).children(recursive=True):
                        jarvis_pids.add(child.pid)
                        if (child.name() or "").lower() == "msedgewebview2.exe":
                            jarvis_webview_pids.add(child.pid)
            except Exception:  # noqa: BLE001
                continue

        for wpid, _title in win.titled_windows():
            try:
                visible_stems.add(psutil.Process(int(wpid)).name().removesuffix(".exe").lower())
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass
    return jarvis_pids, jarvis_webview_pids, visible_stems


def normalize_process_usage(
    cpu_by_name: dict[str, float],
    mem_by_name: dict[str, float],
    cores: int,
    *,
    jarvis_wv_cpu_pct: float = 0.0,
    jarvis_wv_mem_bytes: float = 0.0,
    visible_stems: set[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Attribute JARVIS UI (WebView2), Windows WebView2 (background), and headless vs visible Edge accurately."""
    vis = {s.lower().removesuffix(".exe") for s in (visible_stems or set())}
    out_cpu: dict[str, float] = {}
    out_mem: dict[str, float] = {}

    for raw_name, raw_val in cpu_by_name.items():
        val = float(raw_val) / max(1, cores)
        stem = str(raw_name).strip()
        low = stem.lower().removesuffix(".exe")
        if low == "msedgewebview2":
            rem = max(0.0, val - max(0.0, jarvis_wv_cpu_pct))
            if rem > 0.05:
                out_cpu["Windows WebView2 (background)"] = out_cpu.get("Windows WebView2 (background)", 0.0) + rem
            if jarvis_wv_cpu_pct > 0.05:
                out_cpu["JARVIS UI (WebView2)"] = out_cpu.get("JARVIS UI (WebView2)", 0.0) + jarvis_wv_cpu_pct
        elif low == "msedge":
            label = "Microsoft Edge" if "msedge" in vis else "msedge (background, no window open)"
            out_cpu[label] = out_cpu.get(label, 0.0) + val
        elif low in ("jarvis",):
            out_cpu["JARVIS UI (WebView2)"] = out_cpu.get("JARVIS UI (WebView2)", 0.0) + val
        else:
            out_cpu[stem] = out_cpu.get(stem, 0.0) + val

    for raw_name, raw_val in mem_by_name.items():
        val = float(raw_val)
        stem = str(raw_name).strip()
        low = stem.lower().removesuffix(".exe")
        if low == "msedgewebview2":
            rem = max(0.0, val - max(0.0, jarvis_wv_mem_bytes))
            if rem > 0.0:
                out_mem["Windows WebView2 (background)"] = out_mem.get("Windows WebView2 (background)", 0.0) + rem
            if jarvis_wv_mem_bytes > 0.0:
                out_mem["JARVIS UI (WebView2)"] = out_mem.get("JARVIS UI (WebView2)", 0.0) + jarvis_wv_mem_bytes
        elif low == "msedge":
            label = "Microsoft Edge" if "msedge" in vis else "msedge (background, no window open)"
            out_mem[label] = out_mem.get(label, 0.0) + val
        elif low in ("jarvis",):
            out_mem["JARVIS UI (WebView2)"] = out_mem.get("JARVIS UI (WebView2)", 0.0) + val
        else:
            out_mem[stem] = out_mem.get(stem, 0.0) + val

    return {
        "top_cpu": [{"name": n, "cpu_percent": round(v, 1)} for n, v in sorted(out_cpu.items(), key=lambda x: -x[1])[:5]],
        "top_memory": [{"name": n, "memory_mb": round(v / 1024**2)} for n, v in sorted(out_mem.items(), key=lambda x: -x[1])[:5]],
    }


def _jarvis_wv_metrics(jarvis_webview_pids: set[int], raw_wv_cpu_total: float, cores: int) -> tuple[float, float]:
    """Return (jarvis_webview_cpu_pct, jarvis_webview_mem_bytes) cleanly without double-counting."""
    if not jarvis_webview_pids:
        return 0.0, 0.0
    try:
        import psutil

        jw_mem = 0.0
        total_wv_mem = 0.0
        for p in psutil.process_iter(["pid", "name", "memory_info"]):
            try:
                if (p.info.get("name") or "").lower() != "msedgewebview2.exe":
                    continue
                mi = p.info.get("memory_info")
                rss = float(getattr(mi, "rss", 0) or 0)
                total_wv_mem += rss
                if int(p.info["pid"]) in jarvis_webview_pids:
                    jw_mem += rss
            except Exception:  # noqa: BLE001
                continue
        ratio = (jw_mem / total_wv_mem) if total_wv_mem > 0.0 else 0.0
        jw_cpu = (max(0.0, raw_wv_cpu_total) / max(1, cores)) * ratio
        return jw_cpu, jw_mem
    except Exception:  # noqa: BLE001
        return 0.0, 0.0


class Meter:
    """One open counter query. Thread-safe; read() returns the averages since the last read()."""

    def __init__(self, processes: bool = False) -> None:
        self._lock = threading.Lock()
        self._query = wintypes.HANDLE()
        self._counters: dict[str, wintypes.HANDLE] = {}
        self._last = 0.0
        self._last_cpu: tuple[float, float] | None = self._cpu_totals()
        if _pdh is None or _pdh.PdhOpenQueryW(None, 0, ctypes.byref(self._query)) != 0:
            self._query = None
            return
        for name, path in {**COUNTERS, **(PROCESS_COUNTERS if processes else {})}.items():
            h = wintypes.HANDLE()
            if _pdh.PdhAddEnglishCounterW(self._query, path, 0, ctypes.byref(h)) == 0:
                self._counters[name] = h
        self._collect()

    def _collect(self) -> bool:
        ok = self._query is not None and _pdh.PdhCollectQueryData(self._query) == 0
        self._last = time.monotonic()
        return ok

    def _value(self, name: str) -> float | None:
        h = self._counters.get(name)
        if h is None:
            return None
        v = _Value()
        if _pdh.PdhGetFormattedCounterValue(h, PDH_FMT_DOUBLE | PDH_FMT_NOCAP100, None, ctypes.byref(v)) != 0 or v.CStatus not in (0, 1):
            return None
        return v.doubleValue

    @property
    def has_processes(self) -> bool:
        return "proc_cpu" in self._counters

    def _array(self, name: str) -> dict[str, float]:
        """Every instance of a wildcard counter, summed by program name (chrome#3 counts as chrome)."""
        h = self._counters.get(name)
        if h is None:
            return {}
        size, count = wintypes.DWORD(0), wintypes.DWORD(0)
        if _pdh.PdhGetFormattedCounterArrayW(h, PDH_FMT_DOUBLE | PDH_FMT_NOCAP100, ctypes.byref(size), ctypes.byref(count), None) != PDH_MORE_DATA:
            return {}
        buf = ctypes.create_string_buffer(size.value)
        if _pdh.PdhGetFormattedCounterArrayW(h, PDH_FMT_DOUBLE | PDH_FMT_NOCAP100, ctypes.byref(size), ctypes.byref(count), buf) != 0:
            return {}
        out: dict[str, float] = {}
        for item in ctypes.cast(buf, ctypes.POINTER(_Item))[:count.value]:
            label = (item.szName or "").split("#")[0]
            if label in ("_Total", "Idle", "") or item.FmtValue.CStatus not in (0, 1):
                continue
            out[label] = out.get(label, 0.0) + item.FmtValue.doubleValue
        return out

    def processes(self) -> dict[str, list[dict[str, Any]]] | None:
        """Top programs by CPU and by memory over the last read's span, or None if the counters aren't there.
        Call right after read() or fresh()."""
        with self._lock:
            if "proc_cpu" not in self._counters:
                return None
            cpu, mem = self._array("proc_cpu"), self._array("proc_mem")
        if not cpu and not mem:
            return None
        cores = os.cpu_count() or 1
        _, jwv_pids, vis_stems = jarvis_process_attribution()
        jwv_cpu, jwv_mem = _jarvis_wv_metrics(jwv_pids, cpu.get("msedgewebview2", 0.0), cores)
        return normalize_process_usage(
            cpu,
            mem,
            cores,
            jarvis_wv_cpu_pct=jwv_cpu,
            jarvis_wv_mem_bytes=jwv_mem,
            visible_stems=vis_stems,
        )

    @staticmethod
    def _cpu_totals() -> tuple[float, float] | None:
        try:
            import psutil

            t = psutil.cpu_times()
            tot = float(sum(t)) - float(getattr(t, "guest", 0.0)) - float(getattr(t, "guest_nice", 0.0))
            busy = tot - float(t.idle) - float(getattr(t, "iowait", 0.0))
            return tot, busy
        except Exception:  # noqa: BLE001
            return None

    def read(self, min_span: float = 0.0) -> dict[str, Any]:
        """{"cpu_percent", "disk_active_percent", "span_s"}: instance-local OS CPU% delta + PDH disk active%."""
        with self._lock:
            wait = min_span - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            span = time.monotonic() - self._last
            cur = self._cpu_totals()
            cpu = None
            if cur is not None and self._last_cpu is not None:
                dt_tot = cur[0] - self._last_cpu[0]
                dt_busy = cur[1] - self._last_cpu[1]
                if dt_tot > 0.0:
                    cpu = round(min(max((dt_busy / dt_tot) * 100.0, 0.0), 100.0), 1)
                self._last_cpu = cur
            elif cur is not None:
                self._last_cpu = cur
            idle = None
            if self._query is not None and self._counters and self._collect():
                idle = self._value("disk_idle")
            else:
                self._last = time.monotonic()
        return {
            "cpu_percent": cpu,
            "disk_active_percent": None if idle is None else round(min(max(100.0 - idle, 0.0), 100.0), 1),
            "span_s": round(span, 1),
        }

    def fresh(self, seconds: float = 1.5) -> dict[str, Any]:
        """A reading of right now: starts a new span, waits `seconds`, and reads it (not the time since an old read)."""
        with self._lock:
            self._collect()
        return self.read(min_span=seconds)

    def close(self) -> None:
        with self._lock:
            if self._query is not None:
                _pdh.PdhCloseQuery(self._query)
                self._query = None
