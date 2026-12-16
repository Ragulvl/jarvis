# JARVIS Workspace Rules (`C:\Project\jarvis`)

## Architecture & Process Boundaries
JARVIS is a Windows 11 4-process desktop assistant built on **Tauri 2 (Rust) + React/TS + Python/FastAPI** (cloud/external AI providers first; Python 3.12+ target).

### 1. `src-tauri/` (Rust Shell & Supervisor)
- Hosts the React WebView (`tauri://localhost` / Vite `:1420`).
- Holds single-instance `fs2` lock (`%LOCALAPPDATA%\JARVIS\instance.lock`).
- Scans ports `8765..8775` and spawns hidden `backend` and `agent` processes with per-run `JARVIS_TOKEN`.
- Polls `/health` every `1s` and checks `/ui/alive` every `45s`.

### 2. `src/` (React 18 + TypeScript UI)
- Talks to backend exclusively via `127.0.0.1:{PORT}` REST/SSE/long-poll (`Authorization: Bearer {token}`).
- **No `/ws/ui` WebSocket exists.**
- Talks to `src-tauri` via Tauri IPC (`get_status`, `get_connection`, `restart_services`).

### 3. `backend/jarvis_backend/` (FastAPI Brain)
- Owns LLM routing (`providers/`, `llm.py`), Kiro `acp/` + `mcpbridge/`, and tool schemas (`tools.py`).
- Owns permission engine (`permissions.py`), SQLite `jarvis.db` (18 WAL tables), DPAPI `settings.dat`, memory, schedulers, backups, and A2A.
- **Strict boundary**: Backend **never imports `jarvis_agent`**. Every OS action dispatches over `/ws/agent` via `AgentBridge.call()`.
- **Loopback security**: Binds `127.0.0.1` only unless `JARVIS_ALLOW_REMOTE=1` (Docker). Every non-`/health` route verifies constant-time Bearer auth (`hmac.compare_digest`).

### 4. `agent/jarvis_agent/` (Desktop Hands)
- Runs `ABOVE_NORMAL_PRIORITY_CLASS` Win32/COM/UIA/OCR automation, file/doc ops, Job-Object Python sandbox (`sandbox.py`), CDP browser (`webdrive.py`), and voice audio I/O.
- **Strict boundary**: Pops `JARVIS_TOKEN` immediately at startup (`__main__.py`); never exposes `JARVIS_TOKEN` or `JARVIS_PORT` to child processes or MCP servers.

### 5. `common/jarvis_common/` & `sdk/jarvis_sdk/`
- Shared `JARVIS_DATA_DIR` / `%LOCALAPPDATA%\JARVIS` path helpers, JSON logs, DPAPI/AES helpers (`dpapi.py`), and pure-stdlib SDK/CLI/`jarvis-mcp`.

### Key Runtime State (`%LOCALAPPDATA%\JARVIS` / `JARVIS_DATA_DIR`)
- `runtime.json`: atomic `{port, token, pid}` published by backend on startup.
- `settings.dat`: Windows DPAPI encrypted config & keys (Linux/Docker AES-GCM `.settings.key` fallback).
- `jarvis.db`: SQLite WAL database (18 tables: memories, conversations, messages, reminders, action_history, tasks, automations, agents, workflows, skills, calendars, plugins, usage).
- `instance.lock`: OS file lock held by Tauri supervisor (`src-tauri/src/supervisor.rs`).

## Hard Governance & Rejected Approaches
- **Extend, never rewrite**: Preserve Tauri 2/Rust, React/TS, Python/FastAPI, Phase 1–3 runtime/permission/`action_history`/emergency-stop code, provider abstraction, and K0–K2 ACP/MCP architecture.
- **Cloud-first AI only**: Do **not** add Ollama, Llama, `llama.cpp`, or local LLM download flows.
- **Kiro isolation boundary**:
  - **NEVER** read, modify, or touch `%USERPROFILE%\.kiro\settings\permissions.yaml`.
  - Keep Kiro scoped to `%USERPROFILE%\.kiro\agents\jarvis.json` (`tools: ["@jarvis"]`, `includeMcpJson: false`) with exact `chat.defaultAgent` restoration (`acp/lockdown.py`).
  - **NEVER** use `--trust-all-tools` or enable native Kiro FS/terminal capabilities.
- **Permission & data-flow invariants**:
  - Never lower capability risk tiers or bypass `permissions.decide()` / `prompt_gate()`.
  - Locked `HIGH`-risk capabilities never auto-allow; `PRIVATE_READS` -> `SENDS_OUT` escalates to `send_data_out` (`ask`).
  - External callers (`from_outside` via A2A/`jarvis-mcp`) always prompt `ask`.
  - Web payment clicks (`PAYS` / `RISKY_CLICK`) and credential/OTP/UPI fields (`SECRET_FIELD`) are refused in code.
- **Rejected shortcuts**:
  - No blind process termination (`psutil.process_iter` + `proc.terminate()` or `taskkill /IM`) across all instances of an app.
  - No blind fullscreen/maximize toggles or unverified UI clicks.
  - No mock/parallel replacement apps, unrelated refactors, weakened assertions, or deleted evidence files.

## Mandatory Desktop Safety Pipeline
Every desktop/UI/window action must follow:
`Understand -> Resolve target -> Check preconditions -> Permit -> Execute -> Verify -> Respond`

- **Concrete window identity**: Enumerate visible top-level windows with `hwnd`, `pid`, `process_name`, `title`, `class_name`, `launched_by_jarvis`, and `opened_at`. Never strip `hwnd` from window listings.
- **Session ownership tracking**: `open_app` snapshots pre-existing HWNDs before spawning and records only newly appeared matching window HWNDs in `win.TRACKER` as `launched_by_jarvis=True` (never claiming pre-existing user windows). Prune stale HWNDs on reads.
- **Ambiguity gate**: When multiple visible windows match a close/target request without unique disambiguation (`hwnd`, unique `title`, or scoped `only_jarvis_opened`), **abort without acting** and return structured `ambiguous` candidates.
- **Graceful close & verification**: Send `WM_CLOSE` to the target `hwnd`, poll for disappearance, verify sibling windows remain alive, and report honest status (`closed`, `still_open`, `ambiguous`). Never claim success merely because `Popen` or `PostMessageW` returned without raising, and never silently force-kill on `still_open`.

## Voice Pipeline Separation
- **Canonical Architecture**: See [docs/VOICE_AND_SYSTEM_ARCHITECTURE.md](docs/VOICE_AND_SYSTEM_ARCHITECTURE.md) for the authoritative `VoiceSessionFSM`, Zero-Leak Acoustic Engine, and 4-plane system invariants.
- **Live Voice**: Gemini Live bidirectional PCM audio (`backend/jarvis_backend/live.py`, `agent/jarvis_agent/live_audio.py`) via `sounddevice`/PortAudio (`16 kHz` in / `24 kHz` out).
- **Offline Voice**: Optional local ONNX/subprocess stack (`wakeword.py`, `asr.py` Parakeet/Whisper, `speech.py` Piper, `speaker.py` WeSpeaker) loaded lazily and cleanly decoupled from live audio streaming and core text chat.

## Engineering & Verification Workflow
1. **Investigate before editing**: Read the actual implementation, callers, schemas, and tests first; confirm exact file paths, line numbers, and symbols.
2. **Narrow, reversible diffs**: Modify only files required for the task; honor `JARVIS_DATA_DIR`, thread safety (`RLock`/`Lock`), and atomic file operations.
3. **Targeted tests first**:
   - Agent suite: `$env:PYTHONPATH = "$PWD\agent;$PWD\common"; pytest -q agent\tests`
   - Backend targeted tests: `$env:PYTHONPATH = "$PWD\backend;$PWD\common"; pytest -q backend\tests\<file>.py`
   - Frontend typecheck: `npx tsc --noEmit`
   - Rust supervisor: `cargo test --manifest-path src-tauri\Cargo.toml`
4. **Git discipline**: Do **not** run `git commit` or `git push` unless explicitly instructed.
5. **Local release installer sync**: Whenever bumping the version or cutting a release/app update, always also rebuild the local NSIS installer via `powershell -ExecutionPolicy Bypass -File .\scripts\build_release.ps1` so `C:\Project\jarvis\src-tauri\target\release\bundle\nsis` has the matching `JARVIS_<version>_x64-setup.exe`.
6. **Truthful verification reporting**:
   - Always classify verification as **`PASS` / `FAIL` / `NOT VERIFIED`** with exact command outputs.
   - Live Windows 11 GUI behavior that cannot run headlessly must be marked `NOT VERIFIED` with concrete manual verification steps.
