"""Precise control of other apps: find and press controls by their real text, read a window's text, and
manage windows, the way a person would but without guessing from pixels.

Controls are found with Windows UI Automation (what screen readers use), and pressed through the control
itself where it allows that (a button's Invoke), so nothing depends on where the mouse lands. When an app
exposes no automation (games, some web canvases), the window is read with Windows' own built-in OCR
instead. Both are part of Windows: nothing extra is installed, and nothing is sent anywhere.

Both run in a short PowerShell script; arguments travel as JSON in an environment variable, never pasted
into the script text. Coordinates are physical pixels everywhere (the script makes itself DPI aware)."""
from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.parse
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path
from typing import Any

from . import webdrive, win
from .actions import ActionError, _out_of_the_way, _str, action, close_resolved_windows, resolve_window_candidates

user32 = ctypes.windll.user32

_PS_PRELUDE = r"""
$ErrorActionPreference = 'Stop'
Add-Type -Namespace J -Name Dpi -MemberDefinition '[DllImport("user32.dll")] public static extern bool SetProcessDpiAwarenessContext(System.IntPtr v);'
[void][J.Dpi]::SetProcessDpiAwarenessContext([IntPtr](-4))
$a = $env:JARVIS_ARG | ConvertFrom-Json
"""

_UIA_SCRIPT = _PS_PRELUDE + r"""
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$AE = [Windows.Automation.AutomationElement]
$win = $AE::FromHandle([IntPtr][long]$a.hwnd)
$q = ([string]$a.text).Trim().ToLower()
$found = @()
$all = $win.FindAll([Windows.Automation.TreeScope]::Descendants, [Windows.Automation.Condition]::TrueCondition)
foreach ($e in $all) {
  $c = $e.Current
  if (-not $c.Name -or $c.IsOffscreen) { continue }
  $n = $c.Name.Trim().ToLower()
  if ($q -and -not $n.Contains($q)) { continue }
  $r = $c.BoundingRectangle
  if ($r.IsEmpty -or $r.Width -le 1 -or $r.Height -le 1) { continue }
  $found += [pscustomobject]@{ el = $e; name = $c.Name; type = $c.ControlType.ProgrammaticName.Replace('ControlType.', '');
    automation_id = [string]$c.AutomationId; help_text = [string]$c.HelpText; is_password = [bool]$c.IsPassword;
    x = [int]$r.X; y = [int]$r.Y; w = [int]$r.Width; h = [int]$r.Height; enabled = $c.IsEnabled; exact = ($n -eq $q) }
  if ($found.Count -ge 80) { break }
}
$items = @($found | Sort-Object @{ e = { -not $_.exact } }, @{ e = { -not $_.enabled } })
$out = @{ window = $win.Current.Name; count = $items.Count }
if ($a.mode -eq 'type') {
  $fields = @($items | Where-Object { $_.type -in @('Edit', 'ComboBox', 'Document') })
  if ($fields.Count -eq 0) { $fields = $items }
  if ($fields.Count -eq 0) { $out.done = 'none' }
  else {
    $pick = $fields[[Math]::Min([int]$a.index, $fields.Count - 1)]
    $out.picked = @{ name = $pick.name; type = $pick.type; automation_id = $pick.automation_id; help_text = $pick.help_text;
      is_password = $pick.is_password; x = $pick.x; y = $pick.y; w = $pick.w; h = $pick.h }
    $secretRx = '(?i)pass(word|code)?|card|cvv|cvc|expir|otp|one-time|upi|vpa|\bpin\b|cc-'
    if ($pick.is_password -or $pick.name -match $secretRx -or $pick.automation_id -match $secretRx -or $pick.help_text -match $secretRx) {
      $out.done = 'secret_field'
    } else {
      $p = $null
      if ($pick.el.TryGetCurrentPattern([Windows.Automation.ValuePattern]::Pattern, [ref]$p) -and -not $p.Current.IsReadOnly) {
        $p.SetValue([string]$a.value); $out.done = 'set'
      } else {
        try { $pick.el.SetFocus(); $out.done = 'focused' } catch { $out.done = 'point' }
      }
    }
  }
} elseif ($a.mode -eq 'click') {
  if ($items.Count -eq 0) { $out.done = 'none' }
  else {
    $pick = $items[[Math]::Min([int]$a.index, $items.Count - 1)]
    $out.picked = @{ name = $pick.name; type = $pick.type; x = $pick.x; y = $pick.y; w = $pick.w; h = $pick.h }
    $out.done = 'point'
    if (-not $a.pointer) {
      $el = $pick.el
      $p = $null
      foreach ($pat in @([Windows.Automation.InvokePattern]::Pattern, [Windows.Automation.SelectionItemPattern]::Pattern,
                         [Windows.Automation.TogglePattern]::Pattern, [Windows.Automation.ExpandCollapsePattern]::Pattern)) {
        if ($el.TryGetCurrentPattern($pat, [ref]$p)) {
          if ($p -is [Windows.Automation.InvokePattern]) { $p.Invoke() }
          elseif ($p -is [Windows.Automation.SelectionItemPattern]) { $p.Select() }
          elseif ($p -is [Windows.Automation.TogglePattern]) { $p.Toggle() }
          else { if ($p.Current.ExpandCollapseState -eq 'Collapsed') { $p.Expand() } else { $p.Collapse() } }
          $out.done = 'pressed'; $out.how = $p.GetType().Name.Replace('Pattern', '')
          break
        }
      }
    }
  }
} else {
  $out.items = @($items | Select-Object -First ([int]$a.limit) | ForEach-Object {
    @{ name = $_.name; type = $_.type; x = $_.x; y = $_.y; w = $_.w; h = $_.h; enabled = $_.enabled } })
}
$out | ConvertTo-Json -Depth 5 -Compress
"""

_OCR_SCRIPT = _PS_PRELUDE + r"""
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime]
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, [Type]$t) { $task = $asTask.MakeGenericMethod($t).Invoke($null, @($op)); [void]$task.Wait(-1); $task.Result }
$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($a.path)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$dec = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bmp = Await ($dec.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$eng = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if (-not $eng) { throw 'Windows has no OCR language installed.' }
$res = Await ($eng.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
$lines = @(foreach ($l in $res.Lines) {
  $xs = $l.Words | ForEach-Object { $_.BoundingRect }
  $x1 = ($xs | Measure-Object X -Minimum).Minimum; $y1 = ($xs | Measure-Object Y -Minimum).Minimum
  $x2 = ($xs | ForEach-Object { $_.X + $_.Width } | Measure-Object -Maximum).Maximum
  $y2 = ($xs | ForEach-Object { $_.Y + $_.Height } | Measure-Object -Maximum).Maximum
  @{ text = $l.Text; x = [int]$x1; y = [int]$y1; w = [int]($x2 - $x1); h = [int]($y2 - $y1) }
})
$stream.Dispose()
@{ lines = $lines } | ConvertTo-Json -Depth 4 -Compress
"""

_BROWSER_TAB_INSPECT_SCRIPT = _PS_PRELUDE + r"""
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$AE = [Windows.Automation.AutomationElement]
$CT = [Windows.Automation.ControlType]
$tabCond = New-Object Windows.Automation.PropertyCondition($AE::ControlTypeProperty, $CT::TabItem)
$editCond = New-Object Windows.Automation.PropertyCondition($AE::ControlTypeProperty, $CT::Edit)
$wins = @()
foreach ($h in $a.hwnds) {
  $entry = @{ hwnd = [long]$h; active_url = ''; tabs = @() }
  try {
    $w = $AE::FromHandle([IntPtr][long]$h)
    if ($w) {
      $edits = $w.FindAll([Windows.Automation.TreeScope]::Descendants, $editCond)
      $checked = 0
      foreach ($ed in $edits) {
        $checked++
        if ($checked -gt 6) { break }
        $vp = $null
        if ($ed.TryGetCurrentPattern([Windows.Automation.ValuePattern]::Pattern, [ref]$vp)) {
          $val = [string]$vp.Current.Value
          if ($val -and ($val -match '^https?://' -or $val -match '^[\w-]+(\.[\w-]+)+(/.*)?$')) {
            $entry.active_url = $val
            break
          }
        }
      }
      $tabs = $w.FindAll([Windows.Automation.TreeScope]::Descendants, $tabCond)
      $i = 0
      foreach ($tb in $tabs) {
        if ($i -ge 40) { break }
        $i++
        $c = $tb.Current
        if (-not $c.Name) { continue }
        $sel = $false
        $sp = $null
        if ($tb.TryGetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern, [ref]$sp)) {
          $sel = [bool]$sp.Current.IsSelected
        }
        $entry.tabs += @{ name = $c.Name; selected = $sel }
      }
    }
  } catch {}
  $wins += $entry
}
@{ windows = $wins } | ConvertTo-Json -Depth 5 -Compress
"""

_BROWSER_TAB_SELECT_SCRIPT = _PS_PRELUDE + r"""
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$AE = [Windows.Automation.AutomationElement]
$CT = [Windows.Automation.ControlType]
$tabCond = New-Object Windows.Automation.PropertyCondition($AE::ControlTypeProperty, $CT::TabItem)
$w = $AE::FromHandle([IntPtr][long]$a.hwnd)
$tabs = $w.FindAll([Windows.Automation.TreeScope]::Descendants, $tabCond)
$picked = $false
foreach ($tb in $tabs) {
  if ([string]$tb.Current.Name -eq [string]$a.tab_name) {
    $p = $null
    if ($tb.TryGetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern, [ref]$p)) {
      $p.Select(); $picked = $true; break
    } elseif ($tb.TryGetCurrentPattern([Windows.Automation.InvokePattern]::Pattern, [ref]$p)) {
      $p.Invoke(); $picked = $true; break
    }
  }
}
@{ selected = $picked } | ConvertTo-Json -Compress
"""

_EXPLORER_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$a = $env:JARVIS_ARG | ConvertFrom-Json
$shell = New-Object -ComObject Shell.Application
function Find-Win { foreach ($w in $shell.Windows()) { try { if ($w.Document.Folder.Self.Path -eq $a.folder) { return $w } } catch {} } }
$w = Find-Win
if (-not $w) {
  Start-Process explorer.exe -ArgumentList ('"' + $a.folder + '"')
  for ($i = 0; $i -lt 40 -and -not $w; $i++) { Start-Sleep -Milliseconds 150; $w = Find-Win }
}
if (-not $w) { throw 'File Explorer did not open the folder.' }
$doc = $w.Document
$picked = @()
$first = $true
foreach ($it in $doc.Folder.Items()) {
  $name = $it.Name
  $path = $it.Path
  $ext = [IO.Path]::GetExtension($path).TrimStart('.').ToLower()
  if ($a.extension -and $ext -ne $a.extension) { continue }
  if ($a.contains -and -not $name.ToLower().Contains($a.contains)) { continue }
  if ($it.IsFolder -and -not $a.extension -and -not $a.include_folders) { continue }
  $flags = if ($first) { 1 + 4 + 8 + 16 } else { 1 }  # select; first one also deselects the rest, shows and focuses it
  $doc.SelectItem($it, $flags)
  $first = $false
  $picked += $name
  if ($picked.Count -ge 2000) { break }
}
try { (New-Object -ComObject WScript.Shell).AppActivate($w.LocationName) | Out-Null } catch {}
@{ folder = $a.folder; selected = $picked.Count; names = @($picked | Select-Object -First 25) } | ConvertTo-Json -Compress
"""


def _ps(script: str, arg: dict[str, Any], timeout: float = 30.0) -> dict[str, Any]:
    env = {**os.environ, "JARVIS_ARG": json.dumps(arg)}
    try:
        r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, env=env,
                           creationflags=win.CREATE_NO_WINDOW | win.ABOVE_NORMAL_PRIORITY_CLASS)
    except subprocess.TimeoutExpired as e:
        raise ActionError(f"The app did not answer within {timeout:.0f} s.") from e
    if r.returncode != 0:
        lines = [l for l in (r.stderr or r.stdout).strip().splitlines() if l.strip()]
        raise ActionError(lines[0] if lines else f"PowerShell exited with code {r.returncode}")
    line = next((l for l in reversed(r.stdout.strip().splitlines()) if l.lstrip().startswith("{")), "")
    try:
        return json.loads(line, strict=False)  # PowerShell 5 leaves some control characters unescaped in strings
    except ValueError as e:
        detail = (r.stderr or r.stdout).strip()[-200:]
        raise ActionError("Windows returned nothing readable" + (f": {detail}" if detail else ".")) from e


# ---------------- windows ----------------

def _windows() -> list[dict[str, Any]]:
    """Visible top-level app windows, front to back, with concrete identity and JARVIS-launch metadata."""
    return win.inspect_windows(include_jarvis=True)


def _target(title: str = "") -> dict[str, Any]:
    """The window meant: one whose title or app name contains `title`, else the frontmost one that is not JARVIS."""
    wins = [w for w in _windows() if not w["jarvis"]]
    if title:
        t = title.lower()
        hit = next((w for w in wins if t in w["title"].lower()), None) or next((w for w in wins if t in w["app"].lower()), None)
        if hit is None:
            raise ActionError(f"No open window matches '{title}'. Open: " + "; ".join(w["title"][:40] for w in wins[:12]))
        return hit
    hit = next((w for w in wins if not w["minimized"]), None)
    if hit is None:
        raise ActionError("No app window is open.")
    return hit


def _rect(hwnd: int) -> tuple[int, int, int, int]:
    rect = wintypes.RECT()
    with win.physical_pixels():
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return rect.left, rect.top, rect.right, rect.bottom


def _bring_up(hwnd: int, timeout: float = 0.6) -> bool:
    return win.focus_window(hwnd, timeout=timeout)


def snapshot() -> Any:
    """A tiny grey picture of the whole screen, to tell whether an action changed anything."""
    from PIL import ImageGrab

    with win.physical_pixels():
        return ImageGrab.grab(all_screens=True).convert("L").resize((192, 108))


def changed(before: Any, after: Any) -> bool:
    """Whether the screen visibly changed between two snapshots (a menu opened, a page loaded, text appeared)."""
    from PIL import ImageChops, ImageStat

    diff = ImageChops.difference(before, after)
    return ImageStat.Stat(diff).mean[0] > 0.6 or diff.point(lambda v: 255 if v > 40 else 0).getbbox() is not None


def _click_point(x: int, y: int, button: str = "left", double: bool = False) -> None:
    left, top, w, h = win.virtual_screen()
    fx, fy = (x - left) / w, (y - top) / h
    with _out_of_the_way(fx, fy):
        win.mouse_click(fx, fy, button, double)
        time.sleep(0.25)


_DESKTOP_BROWSERS = {
    "brave": "brave.exe",
    "chrome": "chrome.exe",
    "edge": "msedge.exe",
    "msedge": "msedge.exe",
    "firefox": "firefox.exe",
    "opera": "opera.exe",
    "vivaldi": "vivaldi.exe",
    "arc": "arc.exe",
}
_BROWSER_EXES = set(_DESKTOP_BROWSERS.values())
_BROWSER_NAMES = {e.removesuffix(".exe") for e in _BROWSER_EXES} | set(_DESKTOP_BROWSERS.keys())
_BROWSER_SUFFIX_RE = re.compile(
    r"\s*(?:-|—|\|)\s*(?:brave|google chrome|microsoft edge|mozilla firefox|opera|vivaldi|arc)(?:\s+and\s+\d+\s+more\s+pages?)?\s*$",
    re.I,
)
_GENERIC_TLD = {"co", "com", "org", "net", "edu", "gov", "io", "in", "uk", "us", "ai", "app", "dev", "www"}
_GENERIC_PATH_TOKENS = {"watch", "search", "results", "index", "home", "page", "view", "post", "status"}


def _tab_title_matches_url(title: str, target_url: str) -> bool:
    """Conservatively check whether a browser tab or window title clearly matches `target_url`."""
    clean_title = _BROWSER_SUFFIX_RE.sub("", (title or "").strip()).lower()
    if not clean_title:
        return False
    norm = webdrive.normalize_url(target_url)
    host = norm.get("host") or ""
    if not norm.get("is_http") or not host:
        return False
    bare_host = host.split(":", 1)[0]
    if bare_host in clean_title and norm["is_root"]:
        return True

    host_parts = [p for p in bare_host.split(".") if len(p) >= 2 and p not in _GENERIC_TLD]
    if not host_parts:
        host_parts = [bare_host.split(".")[0]]
    primary_host = host_parts[-1] if len(host_parts) > 1 and host_parts[0] in {"m", "mobile", "en", "docs"} else host_parts[0]
    host_hit = bare_host in clean_title or (
        len(primary_host) >= 3 and bool(re.search(rf"\b{re.escape(primary_host)}\b", clean_title))
    )
    if norm["is_root"]:
        return host_hit

    path_parts = [
        tok for seg in norm["path"].strip("/").split("/")
        for tok in re.split(r"[-_.\s]+", urllib.parse.unquote(seg).lower())
        if len(tok) >= 3 and tok not in _GENERIC_PATH_TOKENS
    ]
    query_parts = [
        tok for _k, v in norm["query"]
        for tok in re.split(r"[-_.\s+]+", v.lower())
        if len(tok) >= 3
    ]
    specific = path_parts + query_parts
    if not specific:
        return False
    return all(tok in clean_title for tok in specific) and (host_hit or len(specific) >= 2)


def _inspect_desktop_browser_tabs(hwnds: list[int], timeout: float = 2.5) -> dict[int, dict[str, Any]]:
    """Bounded UIA inspection of open desktop browser tabs and active address bars."""
    if not hwnds:
        return {}
    try:
        out = _ps(_BROWSER_TAB_INSPECT_SCRIPT, {"hwnds": hwnds}, timeout=max(0.5, min(timeout, 5.0)))
    except Exception:
        return {}
    by_hwnd: dict[int, dict[str, Any]] = {}
    for entry in out.get("windows") or []:
        if entry.get("hwnd") is not None:
            by_hwnd[int(entry["hwnd"])] = entry
    return by_hwnd


def _select_desktop_browser_tab(hwnd: int, tab_name: str, timeout: float = 2.0) -> bool:
    """Activate an inactive UIA TabItem inside a desktop browser window."""
    try:
        out = _ps(_BROWSER_TAB_SELECT_SCRIPT, {"hwnd": hwnd, "tab_name": tab_name}, timeout=max(0.5, min(timeout, 4.0)))
        return bool(out.get("selected"))
    except Exception:
        return False


def find_or_focus_browser_tab(url: str, browser: str = "", timeout: float = 2.5) -> dict[str, Any] | None:
    """Find an existing matching desktop browser tab/window, select/focus it, and return match details."""
    wins = [w for w in _windows() if not w.get("jarvis")]
    bq = browser.strip().lower()
    if bq:
        target_exe = _DESKTOP_BROWSERS.get(bq, bq if bq.endswith(".exe") else f"{bq}.exe")
        stem = target_exe.removesuffix(".exe")
        browser_wins = [
            w for w in wins
            if str(w.get("process_name") or "").lower() == target_exe
            or str(w.get("app") or "").lower() in (bq, stem)
        ]
    else:
        browser_wins = [
            w for w in wins
            if str(w.get("process_name") or "").lower() in _BROWSER_EXES
            or str(w.get("app") or "").lower() in _BROWSER_NAMES
        ]
    if not browser_wins:
        return None

    uia = _inspect_desktop_browser_tabs([int(w["hwnd"]) for w in browser_wins[:6]], timeout=timeout)

    for w in browser_wins:
        hwnd = int(w["hwnd"])
        info = uia.get(hwnd) or {}
        active_url = str(info.get("active_url") or "").strip()
        if active_url and webdrive.urls_match(active_url, url):
            focused = _bring_up(hwnd)
            return {
                "hwnd": hwnd,
                "app": w.get("app", ""),
                "process_name": w.get("process_name", ""),
                "title": w.get("title", ""),
                "matched_by": "active_url",
                "focused": focused,
            }

    for w in browser_wins:
        hwnd = int(w["hwnd"])
        info = uia.get(hwnd) or {}
        for tab in info.get("tabs") or []:
            tname = str(tab.get("name") or "")
            if not tname:
                continue
            if webdrive.urls_match(tname, url) or _tab_title_matches_url(tname, url):
                if not tab.get("selected"):
                    _select_desktop_browser_tab(hwnd, tname, timeout=min(timeout, 2.0))
                focused = _bring_up(hwnd)
                return {
                    "hwnd": hwnd,
                    "app": w.get("app", ""),
                    "process_name": w.get("process_name", ""),
                    "title": tname,
                    "window_title": w.get("title", ""),
                    "matched_by": "uia_tab",
                    "focused": focused,
                }

    for w in browser_wins:
        hwnd = int(w["hwnd"])
        info = uia.get(hwnd) or {}
        if info.get("active_url") or info.get("tabs"):
            continue
        if _tab_title_matches_url(str(w.get("title") or ""), url):
            focused = _bring_up(hwnd)
            return {
                "hwnd": hwnd,
                "app": w.get("app", ""),
                "process_name": w.get("process_name", ""),
                "title": w.get("title", ""),
                "matched_by": "window_title",
                "focused": focused,
            }

    return None


def _poll_window_state(
    hwnd: int,
    predicate: Callable[[dict[str, Any]], bool],
    *,
    timeout: float = 1.2,
    interval: float = 0.06,
) -> tuple[bool, dict[str, Any]]:
    deadline = time.monotonic() + max(0.05, timeout)
    state = win.get_window_state(hwnd)
    while True:
        if predicate(state):
            return True, state
        if time.monotonic() >= deadline:
            return False, state
        time.sleep(interval)
        state = win.get_window_state(hwnd)


def _candidate_summary(w: dict[str, Any]) -> dict[str, Any]:
    return {
        "hwnd": w["hwnd"],
        "pid": w.get("pid", 0),
        "process_name": w.get("process_name", ""),
        "app": w.get("app", ""),
        "title": w.get("title", ""),
        "state": w.get("state", "normal"),
        "is_fullscreen": bool(w.get("is_fullscreen")),
        "launched_by_jarvis": bool(w.get("launched_by_jarvis")),
    }


def _is_browser_window(w: dict[str, Any], browser: str = "") -> bool:
    proc = str(w.get("process_name") or "").lower()
    app = str(w.get("app") or "").lower()
    bq = browser.strip().lower()
    if bq:
        target_exe = _DESKTOP_BROWSERS.get(bq, bq if bq.endswith(".exe") else f"{bq}.exe")
        stem = target_exe.removesuffix(".exe")
        return proc == target_exe or app in (bq, stem)
    return proc in _BROWSER_EXES or app in _BROWSER_NAMES


def _tab_matches_query(tab_name: str, active_url: str, query: str) -> bool:
    q = (query or "").strip()
    if not q:
        return False
    ql = q.lower()
    tl = (tab_name or "").strip().lower()
    if ql in tl:
        return True
    if active_url and (ql in active_url.lower() or webdrive.urls_match(active_url, q)):
        return True
    if "://" in q or "." in q:
        try:
            if webdrive.urls_match(tab_name, q) or _tab_title_matches_url(tab_name, q):
                return True
        except Exception:
            pass
    return False


@action
def close_tab(args: dict[str, Any]) -> dict[str, Any]:
    """Safely close ONE browser tab via verified focus + Ctrl+W (never WM_CLOSE or process kill)."""
    browser_arg = _str(args, "browser", False) or ""
    tab_query = _str(args, "url", False) or _str(args, "title", False) or _str(args, "tab", False) or ""
    hwnd_arg = args.get("hwnd")
    only_jarvis_opened = bool(args.get("only_jarvis_opened") or args.get("newly_opened"))
    latest = bool(args.get("latest") or args.get("most_recent"))
    poll_timeout = float(args["timeout"]) if args.get("timeout") is not None else 1.2
    focus_timeout = float(args["focus_timeout"]) if args.get("focus_timeout") is not None else 0.6

    all_wins = [w for w in _windows() if not w.get("jarvis")]
    browser_wins = [w for w in all_wins if _is_browser_window(w, browser_arg)]
    if not browser_wins:
        return {
            "ok": False,
            "done": False,
            "verified": False,
            "status": "not_found",
            "keys_sent": [],
            "message": f"No visible {browser_arg or 'browser'} window found.",
        }

    candidates = browser_wins
    if hwnd_arg is not None or only_jarvis_opened or latest:
        candidates, _ = resolve_window_candidates(
            browser_wins,
            window=browser_arg,
            hwnd=hwnd_arg,
            only_jarvis_opened=only_jarvis_opened,
            latest=latest,
        )
        if not candidates:
            return {
                "ok": False,
                "done": False,
                "verified": False,
                "status": "not_found",
                "keys_sent": [],
                "message": "No matching browser window found for tab close.",
            }

    before_uia = _inspect_desktop_browser_tabs([int(w["hwnd"]) for w in candidates[:6]], timeout=2.0)

    target_win: dict[str, Any] | None = None
    target_tab_name = ""
    if tab_query:
        matched_pairs: list[tuple[dict[str, Any], str, bool]] = []
        for w in candidates:
            hw = int(w["hwnd"])
            info = before_uia.get(hw) or {}
            active_url = str(info.get("active_url") or "")
            tabs = list(info.get("tabs") or [])
            if tabs:
                for tab in tabs:
                    tname = str(tab.get("name") or "")
                    is_sel = bool(tab.get("selected"))
                    if _tab_matches_query(tname, active_url if is_sel else "", tab_query):
                        matched_pairs.append((w, tname, is_sel))
            elif _tab_matches_query(str(w.get("title") or ""), active_url, tab_query):
                matched_pairs.append((w, str(w.get("title") or ""), True))
        if not matched_pairs:
            return {
                "ok": False,
                "done": False,
                "verified": False,
                "status": "tab_not_found",
                "keys_sent": [],
                "query": tab_query,
                "message": f"No open browser tab matched '{tab_query}'.",
            }
        uniq_hwnds = {int(w["hwnd"]) for w, _, _ in matched_pairs}
        if len(uniq_hwnds) > 1 or len(matched_pairs) > 1:
            return {
                "ok": False,
                "done": False,
                "verified": False,
                "status": "ambiguous",
                "query": tab_query,
                "keys_sent": [],
                "candidates": [
                    {**_candidate_summary(w), "tab_title": tname, "selected": is_sel}
                    for w, tname, is_sel in matched_pairs
                ],
                "message": f"Multiple tabs matched '{tab_query}'; refusing to close blindly.",
            }
        target_win, target_tab_name, is_sel = matched_pairs[0]
        if not is_sel and target_tab_name:
            if not _select_desktop_browser_tab(int(target_win["hwnd"]), target_tab_name, timeout=1.5):
                return {
                    "ok": False,
                    "done": False,
                    "verified": False,
                    "status": "tab_select_failed",
                    "hwnd": int(target_win["hwnd"]),
                    "keys_sent": [],
                    "message": f"Could not activate tab '{target_tab_name}' before closing.",
                }
            # Refresh selected snapshot after activating target tab
            refreshed = _inspect_desktop_browser_tabs([int(target_win["hwnd"])], timeout=1.5)
            if refreshed.get(int(target_win["hwnd"])):
                before_uia[int(target_win["hwnd"])] = refreshed[int(target_win["hwnd"])]
    elif len(candidates) == 1:
        target_win = candidates[0]
    else:
        fg_info = win.get_foreground_window_info(candidates) or {}
        fg_hwnd = int(fg_info.get("hwnd") or 0)
        fg_matches = [w for w in candidates if int(w["hwnd"]) == fg_hwnd]
        if len(fg_matches) == 1:
            target_win = fg_matches[0]
        else:
            return {
                "ok": False,
                "done": False,
                "verified": False,
                "status": "ambiguous",
                "keys_sent": [],
                "candidates": [_candidate_summary(w) for w in candidates],
                "message": "Multiple browser windows are open and none is uniquely focused; specify browser or tab title.",
            }

    hwnd = int(target_win["hwnd"])
    before_info = before_uia.get(hwnd) or {}
    before_tabs = [str(t.get("name") or "") for t in (before_info.get("tabs") or [])]
    selected_before = next(
        (str(t.get("name") or "") for t in (before_info.get("tabs") or []) if t.get("selected")),
        target_tab_name or str(target_win.get("title") or ""),
    )
    before_title = str(target_win.get("title") or "")

    if not _bring_up(hwnd, timeout=focus_timeout):
        return {
            "ok": False,
            "done": False,
            "verified": False,
            "status": "focus_failed",
            "hwnd": hwnd,
            "app": target_win.get("app", ""),
            "process_name": target_win.get("process_name", ""),
            "target_tab": selected_before,
            "keys_sent": [],
            "message": f"Failed to focus browser window '{before_title}' before sending Ctrl+W.",
        }

    win.press("ctrl", "w")
    deadline = time.monotonic() + max(0.15, poll_timeout)
    window_gone = False
    after_tabs = list(before_tabs)
    after_title = before_title
    after_selected = selected_before
    verified = False
    while True:
        live_wins = {int(w["hwnd"]): w for w in _windows() if not w.get("jarvis")}
        live_w = live_wins.get(hwnd)
        if live_w is None:
            window_gone = True
            after_tabs = []
            verified = len(before_tabs) <= 1
            break
        after_title = str(live_w.get("title") or "")
        after_uia = _inspect_desktop_browser_tabs([hwnd], timeout=1.0).get(hwnd) or {}
        if after_uia.get("tabs") is not None:
            after_tabs = [str(t.get("name") or "") for t in (after_uia.get("tabs") or [])]
            after_selected = next(
                (str(t.get("name") or "") for t in (after_uia.get("tabs") or []) if t.get("selected")),
                after_title,
            )
        if before_tabs:
            if len(after_tabs) < len(before_tabs) or (after_tabs and after_tabs != before_tabs and selected_before not in after_tabs):
                verified = True
                break
        elif after_title != before_title:
            verified = True
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.08)

    if window_gone:
        status = "last_tab_closed_window" if len(before_tabs) <= 1 else "window_closed_unexpectedly"
        return {
            "ok": status == "last_tab_closed_window",
            "done": status == "last_tab_closed_window",
            "verified": status == "last_tab_closed_window",
            "status": status,
            "hwnd": hwnd,
            "app": target_win.get("app", ""),
            "process_name": target_win.get("process_name", ""),
            "closed_tab": selected_before,
            "before_tab_count": len(before_tabs),
            "after_tab_count": 0,
            "keys_sent": ["ctrl+w"],
        }

    return {
        "ok": verified,
        "done": verified,
        "verified": verified,
        "status": "tab_closed" if verified else "unchanged",
        "hwnd": hwnd,
        "app": target_win.get("app", ""),
        "process_name": target_win.get("process_name", ""),
        "closed_tab": selected_before if verified else "",
        "active_tab_after": after_selected,
        "before_tab_count": len(before_tabs),
        "after_tab_count": len(after_tabs),
        "keys_sent": ["ctrl+w"],
        **({} if verified else {"message": f"Browser tab state did not change in '{before_title}' after Ctrl+W."}),
    }


@action
def list_windows(_: dict[str, Any]) -> dict[str, Any]:
    wins = [{k: v for k, v in w.items() if k != "jarvis"} for w in _windows() if not w["jarvis"]]
    return {"windows": wins[:40], "count": len(wins)}


@action
def window_control(args: dict[str, Any]) -> dict[str, Any]:
    """Focus, minimize, maximize, restore, enter/exit fullscreen, or safely close a window with state verification."""
    what = _str(args, "action").lower()
    window_arg = _str(args, "window", False) or ""
    title_arg = _str(args, "title", False) or ""
    hwnd_arg = args.get("hwnd")
    only_jarvis_opened = bool(args.get("only_jarvis_opened") or args.get("newly_opened"))
    latest = bool(args.get("latest") or args.get("most_recent"))
    poll_timeout = float(args["timeout"]) if args.get("timeout") is not None else 1.2
    focus_timeout = float(args["focus_timeout"]) if args.get("focus_timeout") is not None else 0.6

    if what == "close":
        all_windows = [w for w in _windows() if not w.get("jarvis")]
        close_timeout = float(args["timeout"]) if args.get("timeout") is not None else 3.5
        candidates, query_label = resolve_window_candidates(
            all_windows,
            window=window_arg,
            title=title_arg,
            hwnd=int(hwnd_arg) if hwnd_arg is not None else None,
            only_jarvis_opened=only_jarvis_opened,
            latest=latest,
        )
        return close_resolved_windows(candidates, all_windows, query_label, close_timeout=close_timeout)

    if what in ("focus", "switch", "show", "activate"):
        mode = "focus"
    elif what in ("minimize", "minimise"):
        mode = "minimize"
    elif what in ("maximize", "maximise"):
        mode = "maximize"
    elif what == "restore":
        mode = "restore"
    elif what in ("enter_fullscreen", "fullscreen_enter"):
        mode = "enter_fullscreen"
    elif what in ("exit_fullscreen", "fullscreen_exit", "unfullscreen", "leave_fullscreen"):
        mode = "exit_fullscreen"
    elif what in ("fullscreen", "toggle_fullscreen"):
        mode = "fullscreen"
    else:
        raise ActionError(
            "action must be focus, minimize, maximize, restore, enter_fullscreen, exit_fullscreen, fullscreen or close."
        )

    wins = [w for w in _windows() if not w.get("jarvis")]
    if hwnd_arg is not None or only_jarvis_opened or window_arg or title_arg:
        candidates, query_label = resolve_window_candidates(
            wins,
            window=window_arg,
            title=title_arg,
            hwnd=int(hwnd_arg) if hwnd_arg is not None else None,
            only_jarvis_opened=only_jarvis_opened,
            latest=latest,
        )
        if not candidates:
            raise ActionError(f"No open window matches '{query_label}'.")
        if len(candidates) > 1:
            return {
                "status": "ambiguous",
                "done": False,
                "action": what,
                "match_count": len(candidates),
                "candidates": [_candidate_summary(c) for c in candidates],
                "message": (
                    f"Multiple windows match '{query_label}' ({len(candidates)}); "
                    "specify hwnd, title, or only_jarvis_opened=true."
                ),
            }
        w = candidates[0]
    else:
        if mode == "restore" and wins:
            w = next((x for x in wins if not x.get("minimized")), wins[0])
        else:
            w = _target("")

    prev_fg = win.get_foreground_window_info(wins)
    hwnd = int(w["hwnd"])
    base = {
        "window": w["title"],
        "app": w.get("app", ""),
        "hwnd": hwnd,
        "pid": w.get("pid", 0),
        "process_name": w.get("process_name", ""),
        "launched_by_jarvis": bool(w.get("launched_by_jarvis")),
        "action": what,
        "previous_hwnd": prev_fg["hwnd"] if prev_fg else None,
        "previous_title": prev_fg["title"] if prev_fg else "",
        "previous_process": prev_fg["process_name"] if prev_fg else "",
    }
    before = win.get_window_state(hwnd)
    effective_mode = ("exit_fullscreen" if before.get("is_fullscreen") else "enter_fullscreen") if mode == "fullscreen" else mode
    res = _execute_window_control(what, effective_mode, hwnd, w, base, before, poll_timeout=poll_timeout, focus_timeout=focus_timeout)
    before_st = res.get("before_state") or {}
    after_st = res.get("after_state") or {}
    win.JOURNAL.record(
        f"window_control:{effective_mode}",
        target=w["title"],
        before={
            "hwnd": hwnd,
            "state": before_st.get("state"),
            "previous_hwnd": base["previous_hwnd"],
            "previous_title": base["previous_title"],
        },
        after={
            "hwnd": hwnd,
            "state": after_st.get("state", res.get("state")),
            "is_foreground": after_st.get("is_foreground"),
        },
        verified=bool(res.get("verified", True)),
        status=str(res.get("status") or "ok"),
    )
    return res


def _execute_window_control(
    what: str,
    effective_mode: str,
    hwnd: int,
    w: dict[str, Any],
    base: dict[str, Any],
    before: dict[str, Any],
    *,
    poll_timeout: float,
    focus_timeout: float,
) -> dict[str, Any]:
    if effective_mode == "exit_fullscreen":
        if not before.get("is_fullscreen"):
            return {
                **base,
                "status": "already_not_fullscreen",
                "done": what,
                "verified": True,
                "keys_sent": [],
                "before_state": before,
                "after_state": before,
                "state": before.get("state", "normal"),
                "is_fullscreen": False,
                "window_rect": before.get("window_rect"),
                "monitor_rect": before.get("monitor_rect"),
            }
        if not _bring_up(hwnd, timeout=focus_timeout):
            return {
                **base,
                "status": "focus_failed",
                "done": False,
                "verified": False,
                "keys_sent": [],
                "before_state": before,
                "after_state": before,
                "state": before.get("state", "fullscreen"),
                "is_fullscreen": True,
                "message": f"Failed to focus '{w['title']}' before sending fullscreen exit keys.",
            }
        keys_sent: list[str] = ["f11"]
        win.press("f11")
        ok, after = _poll_window_state(hwnd, lambda s: not s.get("is_fullscreen"), timeout=poll_timeout)
        if not ok:
            if not _bring_up(hwnd, timeout=focus_timeout):
                return {
                    **base,
                    "status": "focus_failed",
                    "done": False,
                    "verified": False,
                    "keys_sent": keys_sent,
                    "before_state": before,
                    "after_state": after,
                    "state": after.get("state", "fullscreen"),
                    "is_fullscreen": bool(after.get("is_fullscreen")),
                    "message": f"Lost focus on '{w['title']}' before Escape fallback.",
                }
            keys_sent.append("esc")
            win.press("esc")
            ok, after = _poll_window_state(hwnd, lambda s: not s.get("is_fullscreen"), timeout=poll_timeout)
        return {
            **base,
            "status": "exited_fullscreen" if ok else "unchanged",
            "done": what if ok else False,
            "verified": ok,
            "keys_sent": keys_sent,
            "before_state": before,
            "after_state": after,
            "state": after.get("state", "normal"),
            "is_fullscreen": bool(after.get("is_fullscreen")),
            "window_rect": after.get("window_rect"),
            "monitor_rect": after.get("monitor_rect"),
            **({} if ok else {"message": f"'{w['title']}' remained fullscreen after F11 and Escape."}),
        }

    if effective_mode == "enter_fullscreen":
        if before.get("is_fullscreen"):
            return {
                **base,
                "status": "already_fullscreen",
                "done": what,
                "verified": True,
                "keys_sent": [],
                "before_state": before,
                "after_state": before,
                "state": before.get("state", "fullscreen"),
                "is_fullscreen": True,
                "window_rect": before.get("window_rect"),
                "monitor_rect": before.get("monitor_rect"),
            }
        if not _bring_up(hwnd, timeout=focus_timeout):
            return {
                **base,
                "status": "focus_failed",
                "done": False,
                "verified": False,
                "keys_sent": [],
                "before_state": before,
                "after_state": before,
                "state": before.get("state", "normal"),
                "is_fullscreen": False,
                "message": f"Failed to focus '{w['title']}' before entering fullscreen.",
            }
        win.press("f11")
        ok, after = _poll_window_state(hwnd, lambda s: bool(s.get("is_fullscreen")), timeout=poll_timeout)
        return {
            **base,
            "status": "entered_fullscreen" if ok else "unchanged",
            "done": what if ok else False,
            "verified": ok,
            "keys_sent": ["f11"],
            "before_state": before,
            "after_state": after,
            "state": after.get("state", "normal"),
            "is_fullscreen": bool(after.get("is_fullscreen")),
            "window_rect": after.get("window_rect"),
            "monitor_rect": after.get("monitor_rect"),
            **({} if ok else {"message": f"'{w['title']}' did not enter fullscreen after F11."}),
        }

    if effective_mode == "focus":
        ok = bool(_bring_up(hwnd, timeout=focus_timeout))
        after = win.get_window_state(hwnd)
        verified = bool(ok and after.get("is_foreground", ok))
        return {
            **base,
            "status": "focused" if verified else "focus_failed",
            "done": what if verified else False,
            "verified": verified,
            "before_state": before,
            "after_state": after,
            "state": after.get("state", before.get("state", "normal")),
            "is_fullscreen": bool(after.get("is_fullscreen")),
        }

    if effective_mode == "minimize":
        if before.get("state") == "minimized" or before.get("placement") == "minimized":
            return {
                **base,
                "status": "already_minimized",
                "done": what,
                "verified": True,
                "before_state": before,
                "after_state": before,
                "state": "minimized",
                "is_fullscreen": False,
            }
        user32.ShowWindow(hwnd, 6)
        ok, after = _poll_window_state(
            hwnd, lambda s: s.get("state") == "minimized" or s.get("placement") == "minimized", timeout=poll_timeout
        )
        return {
            **base,
            "status": "minimized" if ok else "unchanged",
            "done": what if ok else False,
            "verified": ok,
            "before_state": before,
            "after_state": after,
            "state": after.get("state", before.get("state", "normal")),
            "is_fullscreen": bool(after.get("is_fullscreen")),
        }

    if effective_mode == "maximize":
        if before.get("state") == "maximized" and not before.get("is_fullscreen"):
            return {
                **base,
                "status": "already_maximized",
                "done": what,
                "verified": True,
                "before_state": before,
                "after_state": before,
                "state": "maximized",
                "is_fullscreen": False,
            }
        user32.ShowWindow(hwnd, 3)
        _bring_up(hwnd, timeout=focus_timeout)
        ok, after = _poll_window_state(
            hwnd, lambda s: s.get("state") == "maximized" and not s.get("is_fullscreen"), timeout=poll_timeout
        )
        return {
            **base,
            "status": "maximized" if ok else "unchanged",
            "done": what if ok else False,
            "verified": ok,
            "before_state": before,
            "after_state": after,
            "state": after.get("state", before.get("state", "normal")),
            "is_fullscreen": bool(after.get("is_fullscreen")),
        }

    if before.get("state") == "normal":
        return {
            **base,
            "status": "already_normal",
            "done": what,
            "verified": True,
            "before_state": before,
            "after_state": before,
            "state": "normal",
            "is_fullscreen": False,
        }
    user32.ShowWindow(hwnd, 9)
    ok, after = _poll_window_state(hwnd, lambda s: s.get("state") == "normal", timeout=poll_timeout)
    return {
        **base,
        "status": "restored" if ok else "unchanged",
        "done": what if ok else False,
        "verified": ok,
        "before_state": before,
        "after_state": after,
        "state": after.get("state", before.get("state", "normal")),
        "is_fullscreen": bool(after.get("is_fullscreen")),
    }


# ---------------- controls by text ----------------

def _ocr(hwnd: int) -> tuple[list[dict[str, Any]], tuple[int, int, int, int]]:
    """OCR one window. The capture is deleted as soon as it is read."""
    from PIL import ImageGrab

    _bring_up(hwnd)
    box = _rect(hwnd)
    with win.physical_pixels():
        img = ImageGrab.grab(bbox=box, all_screens=True)
    fd, path = tempfile.mkstemp(prefix="jarvis-ocr-", suffix=".png")
    os.close(fd)
    try:
        img.save(path)
        lines = _ps(_OCR_SCRIPT, {"path": path}, timeout=40).get("lines") or []
    finally:
        Path(path).unlink(missing_ok=True)
    return lines, box


@action
def find_controls(args: dict[str, Any]) -> dict[str, Any]:
    """Controls in a window whose visible name contains text (all named controls if text is empty)."""
    w = _target(_str(args, "window", False) or "")
    out = _ps(_UIA_SCRIPT, {"hwnd": w["hwnd"], "text": _str(args, "text", False) or "", "mode": "find",
                            "limit": max(1, min(int(args.get("limit") or 30), 80))}, timeout=40)
    return {"window": out.get("window") or w["title"], "app": w["app"], "matches": out.get("count", 0), "controls": out.get("items") or []}


@action
def click_text(args: dict[str, Any]) -> dict[str, Any]:
    """Press the control showing `text` in a window: through UI Automation first, else by OCR and a click."""
    text = _str(args, "text").strip()
    button = (_str(args, "button", False) or "left").lower()
    double = bool(args.get("double"))
    index = max(0, int(args.get("index") or 0))
    w = _target(_str(args, "window", False) or "")
    _bring_up(w["hwnd"])
    before = snapshot()
    out = _click_text(w, text, index, button, double)
    time.sleep(0.4)
    out["screen_changed"] = changed(before, snapshot())
    if not out["screen_changed"]:
        out["note"] = "Nothing visibly changed. Check with read_window or look_at_screen before assuming it worked."
    return out


def _click_text(w: dict[str, Any], text: str, index: int, button: str, double: bool) -> dict[str, Any]:
    pointer = button != "left" or double  # right clicks and double clicks need the real mouse
    try:
        out = _ps(_UIA_SCRIPT, {"hwnd": w["hwnd"], "text": text, "mode": "click", "index": index, "pointer": pointer}, timeout=40)
    except ActionError:
        out = {"done": "none"}
    if out.get("done") == "pressed":
        return {"window": w["title"], "pressed": out["picked"]["name"], "control": out["picked"]["type"], "via": "ui automation",
                "action": out.get("how"), "other_matches": max(0, out.get("count", 1) - 1)}
    if out.get("done") == "point":
        p = out["picked"]
        _click_point(p["x"] + p["w"] // 2, p["y"] + p["h"] // 2, button, double)
        return {"window": w["title"], "clicked": p["name"], "control": p["type"], "via": "ui automation",
                "other_matches": max(0, out.get("count", 1) - 1)}
    lines, (left, top, _r, _b) = _ocr(w["hwnd"])
    t = text.lower()
    hits = [l for l in lines if l["text"].strip().lower() == t] or [l for l in lines if t in l["text"].lower()]
    if not hits:
        seen = "; ".join(l["text"] for l in lines[:30])
        raise ActionError(f"'{text}' is not visible in {w['title'] or w['app']}." + (f" Visible text: {seen}" if seen else ""))
    hit = hits[min(index, len(hits) - 1)]
    _click_point(left + hit["x"] + hit["w"] // 2, top + hit["y"] + hit["h"] // 2, button, double)
    return {"window": w["title"], "clicked": hit["text"], "via": "ocr", "other_matches": len(hits) - 1}


_SECRET_FIELD_MSG = (
    "That field asks for a password, card, OTP, PIN or UPI detail. "
    "JARVIS never fills those; the user must type it."
)


def _is_secret_field(label: str, picked: dict[str, Any] | None = None) -> bool:
    """Return True if the requested label or inspected UIA control is a sensitive credential/payment field."""
    rx = webdrive.SECRET_FIELD
    if label and rx.search(label):
        return True
    if not picked:
        return False
    if picked.get("is_password"):
        return True
    return any(
        rx.search(str(picked.get(k) or ""))
        for k in ("name", "automation_id", "help_text")
    )


@action
def type_into(args: dict[str, Any]) -> dict[str, Any]:
    """Type into a field found by its label (e.g. 'Email', 'Search', 'Message'): set through UI Automation where the
    field allows it, else focused (or clicked) and typed into. submit=true presses Enter after."""
    from .actions import type_text

    label = _str(args, "label").strip()
    value = str(args.get("text") or "")
    if _is_secret_field(label):
        return {
            "ok": False,
            "status": "blocked",
            "reason": "secret_field",
            "field": label,
            "error": _SECRET_FIELD_MSG,
        }
    w = _target(_str(args, "window", False) or "")
    _bring_up(w["hwnd"])
    out = _ps(_UIA_SCRIPT, {"hwnd": w["hwnd"], "text": label, "mode": "type", "value": value,
                            "index": max(0, int(args.get("index") or 0))}, timeout=40)
    done = out.get("done")
    picked = out.get("picked") if isinstance(out.get("picked"), dict) else None
    if done == "secret_field" or _is_secret_field(label, picked):
        return {
            "ok": False,
            "status": "blocked",
            "reason": "secret_field",
            "window": w["title"],
            "field": (picked or {}).get("name") or label,
            "error": _SECRET_FIELD_MSG,
        }
    if done == "none":
        raise ActionError(f"No field labelled '{label}' in {w['title'] or w['app']}. Try find_controls to see the field names.")
    if done in ("focused", "point"):
        if done == "point":
            p = out["picked"]
            _click_point(p["x"] + p["w"] // 2, p["y"] + p["h"] // 2)
        win.press("ctrl", "a")
        type_text({"text": value})
    if args.get("submit"):
        time.sleep(0.15)
        win.press("enter")
    return {"window": w["title"], "field": out["picked"]["name"], "control": out["picked"]["type"],
            "how": "set directly" if done == "set" else "typed", "characters": len(value), "submitted": bool(args.get("submit"))}


@action
def read_window(args: dict[str, Any]) -> dict[str, Any]:
    """The visible text of a window, read with Windows OCR, top to bottom."""
    w = _target(_str(args, "window", False) or "")
    lines, _box = _ocr(w["hwnd"])
    text = "\n".join(l["text"] for l in sorted(lines, key=lambda l: (l["y"] // 8, l["x"])))
    return {"window": w["title"], "app": w["app"], "text": text[:8000], "lines": len(lines)}


# ---------------- music ----------------

def _song_rows(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Track rows on Spotify's search page: a title line with a 'Song · artist' line just under it."""
    rows = []
    for top in lines:
        under = next((l for l in lines if 0 < l["y"] - top["y"] < 30 and abs(l["x"] - top["x"]) < 12
                      and l["text"].strip().lower().startswith("song")), None)
        if under:
            artist = under["text"].strip()[4:]
            while artist and not artist[0].isalnum():  # the '·' after "Song" comes out of OCR as a stray symbol
                artist = artist[1:]
            rows.append({**top, "artist": artist.strip()})
    return sorted(rows, key=lambda r: r["y"])


def _spotify() -> dict[str, Any] | None:
    return next((w for w in _windows() if w["app"].lower() == "spotify"), None)


@action
def play_music(args: dict[str, Any]) -> dict[str, Any]:
    """Play a song on Spotify: open Spotify's own search for it, double-click the best matching track, and confirm
    it is playing from the window title (Spotify shows 'Artist - Song' while it plays)."""
    from urllib.parse import quote

    query = _str(args, "query").strip()
    try:
        os.startfile("spotify:search:" + quote(query))
    except OSError as e:
        raise ActionError("Spotify isn't installed (or can't open search links). Play it on YouTube with open_url instead.") from e
    w = None
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and (w := _spotify()) is None:
        time.sleep(0.5)
    if w is None:
        raise ActionError("Spotify did not open within 20 s.")
    words = {x for x in query.lower().split() if x not in ("by", "the", "song", "a")}
    rows: list[dict[str, Any]] = []
    left = top = 0
    for _ in range(4):  # results take a moment to load, longer when Spotify has just started
        time.sleep(1.5)
        lines, (left, top, _r, _b) = _ocr(w["hwnd"])
        if rows := _song_rows(lines):
            break
    if not rows:
        raise ActionError(f"Spotify's search for '{query}' showed no songs I could read.")

    def score(r: dict[str, Any]) -> int:
        have = set((r["text"] + " " + r["artist"]).lower().replace("-", " ").split())
        return len(words & have)

    pick = max(rows, key=score)  # max keeps the first (top) row among equals
    before = w["title"]
    _click_point(left + pick["x"] + min(pick["w"], 80) // 2, top + pick["y"] + pick["h"] // 2, "left", True)
    title = before
    for _ in range(16):
        time.sleep(0.4)
        now = next((x for x in _windows() if x["hwnd"] == w["hwnd"]), None)
        title = now["title"] if now else ""
        if title != before and " - " in title:
            return {"playing": title, "searched": query, "picked": pick["text"], "artist": pick["artist"]}
    if " - " in before and pick["text"].lower() in before.lower():
        return {"playing": before, "searched": query, "note": "That song was already playing."}
    raise ActionError(f"I double-clicked '{pick['text']}' in Spotify but it didn't start (window title: '{title}'). "
                      "Check with read_window.")


# ---------------- mouse, waiting, Explorer ----------------

@action
def mouse_drag(args: dict[str, Any]) -> dict[str, Any]:
    """Press at one point and release at another (fractions of the whole screen), moving in steps like a hand."""
    from .actions import _fraction

    x1, y1, x2, y2 = (_fraction(args, k) for k in ("x1", "y1", "x2", "y2"))
    with _out_of_the_way(x1, y1):
        win.mouse_move(x1, y1)
        time.sleep(0.1)
        user32.mouse_event(0x0002, 0, 0, 0, 0)  # left down
        for i in range(1, 21):
            win.mouse_move(x1 + (x2 - x1) * i / 20, y1 + (y2 - y1) * i / 20)
            time.sleep(0.02)
        time.sleep(0.1)
        user32.mouse_event(0x0004, 0, 0, 0, 0)  # left up
        time.sleep(0.3)
    left, top, w, h = win.virtual_screen()
    return {"dragged_from": {"x": left + int(x1 * w), "y": top + int(y1 * h)}, "to": {"x": left + int(x2 * w), "y": top + int(y2 * h)}}


@action
def wait_for_window(args: dict[str, Any]) -> dict[str, Any]:
    """Wait (up to 15 s) until a window whose title contains `title` is in front, or until the front window
    changes when no title is given. Returns what is in front now."""
    want = (_str(args, "title", False) or "").lower()
    limit = max(0.5, min(float(args.get("seconds") or 5), 15.0))
    first = next((w for w in _windows() if w["active"]), None)
    start = time.monotonic()
    while time.monotonic() - start < limit:
        now = next((w for w in _windows() if w["active"]), None)
        if now and (want and want in now["title"].lower() or not want and (first is None or now["hwnd"] != first["hwnd"] or now["title"] != first["title"])):
            return {"changed": True, "active": now["title"], "app": now["app"], "waited_s": round(time.monotonic() - start, 1)}
        time.sleep(0.25)
    now = next((w for w in _windows() if w["active"]), None)
    return {"changed": False, "active": now["title"] if now else "", "app": now["app"] if now else "", "waited_s": round(limit, 1)}


@action
def select_files(args: dict[str, Any]) -> dict[str, Any]:
    """Open a folder in File Explorer (or reuse its window) and select the matching files there."""
    from .actions import _resolve

    folder = _resolve(_str(args, "folder"))
    if not folder.is_dir():
        raise ActionError(f"{folder} is not a folder.")
    ext = (_str(args, "extension", False) or "").lower().lstrip(".").lstrip("*.")
    out = _ps(_EXPLORER_SCRIPT, {"folder": str(folder), "extension": ext, "contains": (_str(args, "name_contains", False) or "").lower(),
                                 "include_folders": bool(args.get("include_folders"))}, timeout=60)
    if not out.get("selected"):
        raise ActionError(f"Nothing in {folder} matches" + (f" .{ext}" if ext else "") + "; the folder is open in Explorer.")
    return out
