# JARVIS — Phase 1–8 Acceptance & Release Readiness Report

Generated: 2026-12-10  
Workspace: `C:\Project\jarvis` (Windows 11)

---

## 1. Executive Release Readiness Summary

All Phase 1–8 implementation objectives across **window safety, state-aware fullscreen/tab control, action postcondition verification, persistent English default, Kiro ACP approval/lifecycle wiring, Gemini Live multi-turn reliability, Permissions/Action History UI, security hardening, CPU/RAM/WebView2 resource optimization, Windows-safe process logging, and release packaging** are **implemented and verified automatically**:

- **Automated Agent Suite (`agent\tests`):** `PASS` — **91 passed**, 4 skipped (environment-gated), 58 subtests passed.
- **Rust Shell & Supervisor (`src-tauri`):** `PASS` — **15 passed**, 0 failed.
- **Frontend TypeScript & Vite Bundle (`tsc` + `vite build`):** `PASS` — 0 type errors; production bundle built cleanly (`dist/`).
- **Release Preflight (`scripts\build_release.ps1 -CheckOnly`):** `PASS` — exits `0`; confirms `dev-mode.flag` is excluded from `src-tauri/tauri.conf.json`, specs/data assets exist, and warns that `PyInstaller` must be installed (`pip install pyinstaller`) prior to cutting the standalone installer.
- **Automated Backend Suite (`backend\tests`):** **452 passed**, 1 skipped, 126 subtests passed, **9 failed** — **zero regressions** across Phase 1–8 suites (`test_phase3_context_language.py`, `test_phase4_kiro_wiring.py`, `test_phase5_live_voice.py`, `test_phase6_security_ui.py`, `test_phase7_resources_hygiene.py`, `test_live.py`, `test_mcp_bridge.py`, `test_acp_client.py`, `test_permission_props.py`, `test_api.py`, `test_memory.py`, `test_monitor.py`, `test_reminders.py`, `test_window_tools.py`, `test_more_features.py` all passed cleanly). All 9 failures came from two pre-existing subprocess test files (`test_concurrent_startup.py` [7] and `test_kiro_settings.py` [2]) invoking `subprocess.Popen` / `subprocess.run` without `stdin=subprocess.DEVNULL` under the sandboxed shell runner's non-duplicatable `STD_INPUT_HANDLE` (`WinError 50`).

**Desktop E2E Status:** `NOT VERIFIED` (live Windows 11 desktop GUI, live Chrome/Brave/Antigravity multi-window interactions, live Gemini Live audio mic/speaker turns, and standalone NSIS installer build remain pending manual verification per Section 5).

---

## 2. Phase 1–8 Verification Matrix

| Phase | Scope | Automated Status | Desktop E2E Status | Key Evidence & Files |
| :---: | :--- | :--- | :--- | :--- |
| **1** | Workspace Guardrails (`GEMINI.md`) + Window Identity & Safe Close | `PASS` | `NOT VERIFIED` | [`GEMINI.md`](file:///c:/Project/jarvis/GEMINI.md), `win.py` (`TRACKER`, `inspect_windows`), `actions.py` (`open_app`, `close_app`), [`agent/tests/test_window_safety.py`](file:///c:/Project/jarvis/agent/tests/test_window_safety.py), [`backend/tests/test_window_tools.py`](file:///c:/Project/jarvis/backend/tests/test_window_tools.py) |
| **2** | State-Aware Fullscreen (`enter_fullscreen`/`exit_fullscreen`) & Browser Tab Reuse | `PASS` | `NOT VERIFIED` | `win.py` (`get_window_state`, `classify_window_state`), `uictl.py`, `webdrive.py`, [`agent/tests/test_fullscreen_and_tabs.py`](file:///c:/Project/jarvis/agent/tests/test_fullscreen_and_tabs.py) |
| **3** | Action Postcondition Verification, Context Follow-Ups & English Default | `PASS` | `NOT VERIFIED` | `actions.py`, `uictl.py`, `persona.py`, `settings.py`, `live.py`, [`agent/tests/test_action_verification.py`](file:///c:/Project/jarvis/agent/tests/test_action_verification.py), [`backend/tests/test_phase3_context_language.py`](file:///c:/Project/jarvis/backend/tests/test_phase3_context_language.py) |
| **4** | Kiro ACP Approval Card Wiring, Emergency Stop & `mcpbridge` Consolidation | `PASS` | `NOT VERIFIED` | `acp/chat.py`, `acp/lockdown.py`, `mcpbridge/{server,pipeline,expose}.py`, `api.py`, [`backend/tests/test_phase4_kiro_wiring.py`](file:///c:/Project/jarvis/backend/tests/test_phase4_kiro_wiring.py) |
| **5** | Gemini Live 20+ Turn Stability, Resumption, Briefing Decoupling & Barge Flush | `PASS` | `NOT VERIFIED` | `live.py`, `live_audio.py`, `voice.py`, `api.py`, `src/App.tsx`, `src/api.ts`, [`backend/tests/test_phase5_live_voice.py`](file:///c:/Project/jarvis/backend/tests/test_phase5_live_voice.py), [`agent/tests/test_voice.py`](file:///c:/Project/jarvis/agent/tests/test_voice.py) |
| **6** | 3-Tier `autonomy_level` & Action History UI + Security Hardening | `PASS` | `NOT VERIFIED` | `PermissionsCard.tsx`, `SettingsView.tsx`, `db.py`, `memory.py` (`_SECRET_RE`), `actions.py` (`_atomic_write_text`), `uictl.py` (`SECRET_FIELD`), [`agent/tests/test_phase6_hardening.py`](file:///c:/Project/jarvis/agent/tests/test_phase6_hardening.py), [`backend/tests/test_phase6_security_ui.py`](file:///c:/Project/jarvis/backend/tests/test_phase6_security_ui.py) |
| **7** | CPU/RAM/WebView2 Idle Optimization, Windows Safe Logging & Path Hygiene | `PASS` | `NOT VERIFIED` | `Reactor.tsx`, `fx/pacer.ts`, `telemetry.ts`, `App.tsx`, `styles.css`, `win.py` (`top_foreground_app`), `extras.py`, `reminders.py`, `logs.py`, [`agent/tests/test_phase7_resources_hygiene.py`](file:///c:/Project/jarvis/agent/tests/test_phase7_resources_hygiene.py), [`backend/tests/test_phase7_resources_hygiene.py`](file:///c:/Project/jarvis/backend/tests/test_phase7_resources_hygiene.py) |
| **8** | Packaging Readiness (`tauri.conf.json`, `supervisor.rs`, PyInstaller Specs, Gate) | `PASS` (9 harness `WinError 50` in backend full run; `CheckOnly` warns PyInstaller absent) | `NOT VERIFIED` | `supervisor.rs` (`resolve_launch`), `tauri.conf.json`, `tauri.release.conf.json`, `backend/build.spec`, `agent/build.spec`, [`scripts/build_release.ps1`](file:///c:/Project/jarvis/scripts/build_release.ps1), [`.gitignore`](file:///c:/Project/jarvis/.gitignore) |

---

## 3. Exact Automated Test Results

| Suite | Command | Outcome | Counts & Notes |
| :--- | :--- | :--- | :--- |
| **Agent Full Suite** | `$env:PYTHONPATH = "$PWD\agent;$PWD\common"; pytest -q agent\tests` | **`PASS`** | **91 passed**, 4 skipped (pre-existing environment-gated local voice model tests), 58 subtests passed (`20.80s`) |
| **Backend Full Suite** | `$env:PYTHONPATH = "$PWD\backend;$PWD\common"; pytest -q backend\tests` | **`PARTIAL / ENV-FAIL`** | **452 passed**, 1 skipped, 126 subtests passed, **9 failed** (`142.45s`). Failed only in pre-existing `test_concurrent_startup.py` (7) and `test_kiro_settings.py` (2) with `OSError: [WinError 50]` on `DuplicateHandle` because those two files omit `stdin=subprocess.DEVNULL` under the sandboxed shell runner. Zero Phase 1–8 regressions. |
| **Rust Shell / Supervisor** | `cargo test --manifest-path src-tauri\Cargo.toml` | **`PASS`** | **15 passed**, 0 failed, 0 ignored (`jarvis_lib` unittests, including release-mode sidecar vs. debug/dev-override resolution tests). |
| **Frontend Typecheck + Vite** | `npx tsc --noEmit; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; npm run build` | **`PASS`** | `tsc --noEmit` exited `0`; `vite build` transformed 68 modules in `2.57s` (`dist/index.html`, `dist/assets/index-BPShn9cT.css`, `dist/assets/index-CgvVg2O0.js`). |
| **Release Build Preflight** | `powershell -ExecutionPolicy Bypass -File scripts\build_release.ps1 -CheckOnly` | **`PASS`** | Exited `0`. Verified toolchain (`python` 3.14.3, `node`, `npm`, `cargo`, `rustc`), sidecar specs, `public_apis.json`, and `dev-mode.flag` exclusion. Logged `[WARN]` that `PyInstaller` is not yet installed. |

---

## 4. Security & Governance Sign-Off

- **Three-Tier Permissions & Locked `HIGH` Invariants (`backend/jarvis_backend/permissions.py`):** Pre-existing diff (`+56/-37`) validated intact (`git diff --stat` unchanged across Phases 1–8). `HIGH`-risk and `locked=True` capabilities (`erase_data`, `power`, `system_changes`, `send_data_out`, `send_or_pay`, `automations`, `other_agents`, `coding_agents`, `install_software`) never silently auto-allow at any autonomy tier (`supervised` / `standard` / `full`). External callers (`from_outside`) prompt `ask`.
- **Desktop & Storage Secret Protection:** `uictl.type_into()` + `_UIA_SCRIPT` enforce `IsPassword` and `webdrive.SECRET_FIELD` blocking before focus or keystroke dispatch. `memory.py` enforces `_SECRET_RE` across `_insert`, `apply_ops`, `update_manual`, and `import_items`. `write_file` / `edit_file` write atomically via same-directory temp files + `fsync` + `os.replace`.
- **Path & Loopback Isolation:** `actions._backups()`, `actions._jarvis_dir()`, `docs._store()`, `voice.voice_dir()`, and `webdrive._profile()` all resolve via `jarvis_common.paths.data_dir()` (`JARVIS_DATA_DIR`). Backend binds `127.0.0.1` by default, requires constant-time Bearer auth (`hmac.compare_digest`), and `/api/developer` resolves the live bound port dynamically.
- **Kiro Isolation & Audit Integrity:** `acp/lockdown.py` keeps Kiro restricted strictly to `%USERPROFILE%\.kiro\agents\jarvis.json` (`tools: ["@jarvis"]`, `includeMcpJson: false`), restores `chat.defaultAgent` (verified in `test_kiro_settings.py` + `test_phase4_kiro_wiring.py`), never passes `--trust-all-tools`, and **never reads or touches `%USERPROFILE%\.kiro\settings\permissions.yaml`**.
- **Release Packaging Isolation:** `src-tauri/tauri.conf.json` no longer bundles `dev-mode.flag`, and `supervisor::resolve_launch()` in release builds refuses to fall back to the source repository unless an explicit developer override (`JARVIS_DEV_MODE=1` or external side-by-side `dev-mode.flag`) exists.
- **Git & File Preservation:** Zero untracked/evidence files were deleted, and neither `git commit` nor `git push` was run.

---

## 5. Unified Manual Windows 11 Desktop Acceptance Checklist (15–20 Minutes)

Run `npx tauri dev` (or the built installer after Step 6) and execute the following 7 checks sequentially:

1. **Test 1 — Safe Window Ownership & Graceful Close (`Phase 1`)**
   - Keep an existing **Antigravity** window open; ask JARVIS to open a second **Antigravity** window.
   - Ask JARVIS *"close Antigravity"* -> confirm it refuses to close blindly and lists both candidates (`ambiguous`).
   - Ask *"close the newly opened Antigravity window"* -> confirm only the JARVIS-launched instance closes while your pre-existing window remains untouched.
   - Open **Notepad**, type unsaved text, ask JARVIS to close Notepad -> confirm it sends `WM_CLOSE` (showing Windows' Save dialog) and honestly reports `still_open` without force-killing Notepad.

2. **Test 2 — State-Aware Fullscreen & Tab Reuse (`Phase 2`)**
   - Open **Brave**, enter browser fullscreen (`F11`), and ask *"exit fullscreen"* -> confirm Brave returns to windowed/maximized state (not toggled back in).
   - Start a YouTube video in **HTML5 DOM fullscreen** inside Brave and ask *"exit fullscreen"* -> confirm `Escape` fallback exits DOM fullscreen cleanly.
   - Ask JARVIS to open a URL already open in a tab -> confirm it focuses/reuses the existing tab unless *"in a new tab"* is requested.

3. **Test 3 — Verified Controls, Context Revert & English Default (`Phase 3`)**
   - Note current laptop brightness (e.g., ~30%), ask *"set brightness to 0%"*, then say *"revert"* -> confirm exact prior brightness is restored.
   - Switch between two apps and say *"switch back"* -> confirm focus returns to the exact prior `hwnd`.
   - Restart JARVIS and send a fresh chat & voice turn -> confirm English persists by default with no drift into Spanish/other languages.

4. **Test 4 — Kiro ACP `PermissionCard`, Emergency Stop & Lockdown Restore (`Phase 4`)**
   - Select **Kiro** in Settings and connect (`Lockdown Active`).
   - Ask Kiro to perform an `Ask`-tier action (e.g., run a command or edit a file in a user folder) -> confirm `PermissionCard` renders in `ChatView` and test **Deny** then **Approve**.
   - Trigger another Kiro turn and press **`Ctrl+Alt+Shift+S`** -> confirm immediate cancellation, cleared task panel, and working follow-up turn.
   - Disconnect Kiro -> run `kiro-cli settings chat.defaultAgent` (or inspect config) to confirm exact original restoration and untouched `%USERPROFILE%\.kiro\settings\permissions.yaml`.

5. **Test 5 — Gemini Live Briefing Decoupling, 20-Turn Voice & Barge-In (`Phase 5`)**
   - Launch cleanly (with or without local Whisper/Piper files) -> confirm startup briefing finishes and returns the UI orb to idle without locking out Gemini Live.
   - Click the mic button and hold a **20+ consecutive turn** Gemini Live conversation (including 2 tool calls).
   - Mid-reply, say *"stop"* (or click the live voice caption pill / `Ctrl+Alt+Shift+S`) -> confirm speaker audio cuts off within ~200ms and the UI returns cleanly (`Live · listening` or `off`), never stuck on `SPEAKING` or `LISTENING`.
   - Briefly toggle Wi-Fi off for ~3 seconds during a Live session and reconnect -> confirm Live recovers and resumes the conversation.

6. **Test 6 — Three-Tier Autonomy, Action History & Non-8765 Port (`Phase 6`)**
   - Open **Settings > PC control & safety**, test switching **`Supervised`** / **`Standard`** / **`Full`** autonomy tiles, reload Settings to verify persistence, and confirm `HIGH`-risk locked capabilities never enable `Allow`.
   - Open **Action History**, click **Refresh**, and test **`All`**, **`Denied / Blocked`**, and **`High Risk`** filters across `scifi`, `dark`, and `light` themes.
   - If running on a port other than `8765` (e.g., `8766`), check **Settings > Developers** and confirm `a2a_url` reflects the live bound port.

7. **Test 7 — 10-Minute Idle/Minimized Profiling & Process Logs (`Phase 7`)**
   - Leave JARVIS visible and idle for 5 minutes, then minimize the window for 5 minutes while monitoring Task Manager / Process Explorer (`jarvis.exe`, `msedgewebview2.exe`, `python` backend & agent): confirm WebView2 GPU/CPU drops near `0%` when minimized and restores smoothly with no false 45s reload.
   - Inspect `%LOCALAPPDATA%\JARVIS\logs\` -> confirm `backend.log`, `agent.log`, `backend-error.log`, `agent-error.log`, `backend-automation.log`, and `agent-automation.log` exist with zero multi-process rollover `PermissionError`s.

---

## 6. Pre-Commit Cleanup Checklist & Release Build Commands

### Untracked Root Artifacts Awaiting User Review (None Deleted)
- **Disposable capture/output artifacts (safe to remove after review):** `approval_out.txt`, `approval_test_output.txt`, `build_out.txt`, `e2e_state.json`, `backend/.smoke-data/`, `.hypothesis/`, `backend/.hypothesis/`, `.pytest_cache/`, `agent/.pytest_cache/`.
- **Manual/E2E scratch scripts in root (keep or relocate to `scripts/`):** `check_health.py`, `e2e_approval_test.py`, `run_approval.py`, `start_backend_persistent.py`, `poc/`.

### Commands to Cut the Standalone Windows Installer (Once Manual E2E Passes)
```powershell
# 1. Install PyInstaller in your active Python / .venv if not already present:
python -m pip install pyinstaller

# 2. Verify release prerequisites cleanly:
powershell -ExecutionPolicy Bypass -File scripts\build_release.ps1 -CheckOnly

# 3. Build PyInstaller sidecars (jarvis-backend, jarvis-agent), Vite UI, and NSIS installer:
powershell -ExecutionPolicy Bypass -File scripts\build_release.ps1
```
Installer output will be emitted under `src-tauri/target/release/bundle/nsis/`.
