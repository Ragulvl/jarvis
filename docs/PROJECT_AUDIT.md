# JARVIS Project Audit

> **Status:** Read-only audit. No application source files were modified.
> Captured from repository state at `c:\Project\jarvis`.

---

## 1. Repository Overview

JARVIS is a Windows-only personal AI assistant modelled on the Iron Man films. It runs entirely from source (no installer yet) and consists of four cooperating processes:

| Process | Technology | Role |
|---|---|---|
| Desktop shell | Tauri 2 (Rust) | Window host, supervisor, single-instance guard, system tray |
| Backend | Python 3.12 / FastAPI | Brain — chat, memory, permissions, AI providers, scheduling |
| Desktop agent | Python 3.12 | Hands — apps, files, screen, voice, browser |
| React UI | React 18 / TypeScript / Vite | Chat, settings and management panels (served by Vite in dev; bundled into the Tauri webview in production) |

The shell starts the backend and agent as hidden child processes, health-checks them every second, and restarts them if they crash (up to 5 times per 2-minute window). All inter-process traffic stays on `127.0.0.1`; every request requires a random token generated at startup and stored in `%LOCALAPPDATA%\JARVIS\runtime.json`.

**Version:** 0.1.0 (all three package manifests).  
**Licence:** MIT.  
**Platform support:** Windows 10/11 only (DPAPI encryption, `CREATE_NO_WINDOW`, UI Automation, and voice are Windows-specific).

---

## 2. Technology Stack

| Layer | Language / Runtime | Key frameworks |
|---|---|---|
| Shell | Rust (edition 2021) | Tauri 2, serde / serde_json |
| UI | TypeScript + React 18 | Vite 5, `@tauri-apps/api` 2 |
| Backend | Python 3.12 | FastAPI, uvicorn, google-genai, httpx, pydantic, cryptography |
| Agent | Python 3.12 | websockets, psutil, Pillow, sounddevice, onnxruntime, sherpa-onnx |
| DB | SQLite (via stdlib `sqlite3`) | WAL mode, single shared connection per process |
| Voice (live) | Gemini Live API | streamed audio via `google-genai` |
| Voice (offline) | Local ONNX models | openWakeWord, Parakeet / Whisper, Piper, WeSpeaker |
| Documents | Local Python libs | pypdf, python-docx, openpyxl, python-pptx, fpdf2 |

---

## 3. Directory Structure

```
c:\Project\jarvis\
├── agent/            Python desktop-agent package
│   ├── jarvis_agent/ source
│   └── tests/        unit tests (~10 files)
├── backend/          Python backend package
│   ├── jarvis_backend/ source
│   ├── scripts/
│   └── tests/        unit tests (~20 files)
├── common/           Shared Python helpers (paths, logging, DPAPI)
│   └── jarvis_common/
├── community/        Plugin catalog (catalog.json + plugins/)
├── deploy/           Docker Compose files and Dockerfile
│   └── docker/
├── docs/             Documentation site (MkDocs)
├── sdk/              CLI, Python SDK, MCP server
│   └── jarvis_sdk/
├── setup/            install-deps.ps1, jarvis.cmd
├── src/              React / TypeScript UI
│   ├── views/        23 view/panel components
│   └── fx/           animation helpers
├── src-tauri/        Rust shell
│   ├── src/          lib.rs, main.rs, supervisor.rs
│   ├── capabilities/
│   └── icons/
├── .kiro/            Kiro spec files (not shipped)
├── package.json      npm manifest (UI + Tauri CLI)
├── requirements.txt  Shared Python dependencies
├── tsconfig.json     TypeScript config
├── vite.config.ts    Vite config
├── index.html        Tauri webview entry
├── mkdocs.yml        Docs site config
├── README.md
├── TEST-REPORT.md    Manual integration test results (14 Nov 2026)
├── CONTRIBUTING.md
├── SECURITY.md
└── LICENSE
```

### 3.1 Backend (`backend/jarvis_backend/`)

| File | Purpose |
|---|---|
| `__main__.py` | Entry point: reads `JARVIS_PORT`, calls `create_app()`, runs uvicorn. Binds `127.0.0.1` by default; Docker overrides with `JARVIS_HOST`. |
| `main.py` | `create_app()`: wires all services, registers the router, writes `runtime.json`. |
| `api.py` | All HTTP + SSE endpoints; chat/agent loop; permission check before each tool call; scrubs secrets from tool results before the AI sees them. |
| `llm.py` | `LLM` class: provider selection, automatic model switching on rate-limits/quota, streaming, embeddings, JSON generation, image description, token counting, quota tracking. |
| `providers/base.py` | `Provider` abstract base class; `ProviderError`. |
| `providers/gemini.py` | Gemini provider (thinking configs, function declarations, usage parsing). |
| `providers/anthropic.py` | Anthropic provider (cache breakpoints, reasoning, schema closing). |
| `providers/openai_compat.py` | OpenAI-compatible provider — covers OpenAI, OpenRouter, Groq, DeepSeek, Together, Mistral, LM Studio, OmniRoute, Ollama. |
| `providers/__init__.py` | `provider_class()` / `make_provider()` factory. |
| `memory.py` | `MemoryStore`: vector + keyword search, fact insert/update/retire, summarisation, maintenance, export/import. Uses `Embedder` protocol; falls back to keyword search when no embedding model is configured (e.g. Claude). |
| `extraction.py` | Fact extractor: turns each reply into create/update/delete memory operations via a JSON-schema LLM call. |
| `db.py` | `DB`: shared SQLite connection (WAL, foreign keys). Schema covers memories, conversations, messages, reminders, and meta. Live-migrates missing columns on startup. |
| `settings.py` | `SettingsStore`: encrypted JSON on disk (Windows DPAPI). Manages provider configs, API keys, service keys, connectors, and user profile. |
| `permissions.py` | `decide()` / `policy()` / `capability()`: maps every tool call to a capability; applies Allow / Ask / Block per saved policy or full-control flag. |
| `tools.py` | `ToolSpec` definitions for every tool the AI can call; `describe_call()` for human-readable labels. |
| `toolsearch.py` | Selects the relevant tool subset to send per request (reduces prompt size). |
| `persona.py` | JARVIS's character string (`_CHARACTER`) and `build_system_prompt()`. The character string asserts `"You are JARVIS (never any other name)"` — the fix for TEST-REPORT bug #1. |
| `apps.py` | Built-in app connections (news feeds, Hacker News, Obsidian, GitHub, Oura, Granola, Google Drive/Contacts/Tasks, Dropbox, Strava, IMAP email); single cross-app search. |
| `connectors.py` | MCP client: spawns MCP server processes via stdio, discovers tools, proxies calls. |
| `automations.py` | Scheduled automations (cron-style); result optionally spoken aloud. |
| `agents.py` | Always-running agents: each has a goal, a notebook, and wakes every N minutes (minimum 15). Silently drops messages when nothing to report. |
| `workflows.py` | Step-and-branch workflows. |
| `a2a.py` | Agent-to-Agent (A2A) protocol: disabled by default, enabled in Settings → Developers. |
| `calendars.py` | Calendar: JARVIS's own (SQLite), linked .ics calendars, Outlook on-PC (via agent). |
| `plugins.py` | Plugin install/remove; community catalog fetch; plugin export. |
| `backup.py` | AES-256 (PBKDF2) encrypted backup to file; sync to a shared folder (OneDrive / Google Drive / Dropbox). |
| `reminders.py` | Reminders, alarms, timers — fired at due time via the speak path. |
| `research.py` | Web search + page reading; user-agent transparency for Wikipedia (`HONEST_HOSTS`, `HONEST_UA`). |
| `deep_research.py` | Multi-round research: AI plans searches, evidence accumulates across rounds, private data never leaks into web queries. |
| `public_apis.py` | ~2,200 public APIs from the public-apis list; routes calls by category. |
| `live.py` | `LiveVoice`: relays microphone audio to Gemini Live; streams spoken reply back to agent speakers with sentence-level captions. |
| `briefing.py` | Startup briefing: PC health, running apps, upcoming calendar events. |
| `initiative.py` | Proactive welcome-back and conversation follow-up (capped at 3 per hour). |
| `heartbeat.py` | Periodic background check list; speaks only when a check needs attention; respects quiet hours. |
| `monitor.py` | Presence tracking (active / passive / away) based on agent heartbeats. |
| `tasks.py` | Long-task tracking: plan + progress visible in the TaskPanel; pause / resume / stop. |
| `skills.py` | User-authored named skills; learned workflows. |
| `gateway.py` | Local AI gateway (OmniRoute) launcher. |
| `usage.py` | Per-model daily token counting; quota learning. |
| `bridge.py` | WebSocket hub between backend and agent. |
| `jobs.py` | `Jobs`: background housekeeping scheduler — memory upkeep, summaries, and usage pruning run only when the user is away/idle and on battery power, one job at a time, with a 60 s tick and an overdue override so nothing is deferred forever. |
| `data/public_apis.json` | Bundled public-APIs dataset. |
| `data/public_apis.LICENSE` | License for the dataset. |

### 3.2 Agent (`agent/jarvis_agent/`)

| File | Purpose |
|---|---|
| `__main__.py` | Entry point: connects to backend WebSocket, dispatches tool calls, sends heartbeats with presence/stats. |
| `actions.py` | Core action dispatcher; system status (CPU/memory/disk/battery), apps (open/close/find), URL handling, web search, download, volume, brightness, media keys, mouse/keyboard control, screenshots, file operations (find/read/write/edit/copy/move/delete/organise), process list/kill, run command. |
| `uictl.py` | Windows UI Automation; OCR fallback; window control; Spotify integration. |
| `webdrive.py` | JARVIS's own browser session (Brave/Chrome/Edge via CDP); navigation, reading, clicking, typing. Payment and credential fields are refused in code. |
| `mailchat.py` | Read-only Gmail and WhatsApp via the browser session. |
| `maps.py` | Google Maps search using the PC's real location (Windows Location API → IP fallback). |
| `coding.py` | Hands off coding tasks to Claude Code, OpenCode, or OpenHands. |
| `docs.py` | Local document reading (PDF, Word, Excel, PowerPoint, text, images via OCR) and creation; file store with index for instant recall. |
| `sandbox.py` | Sandboxed Python execution: no network, no program spawning, file access limited to sandbox folder. |
| `voice.py` | Voice pipeline orchestration (live vs. offline mode). |
| `wakeword.py` | openWakeWord wake-word detection (hey_jarvis_v0.1.onnx). |
| `asr.py` | Speech recognition: Parakeet (sherpa-onnx) or Whisper (whisper.cpp via subprocess). |
| `speech.py` | Piper text-to-speech (onnxruntime). |
| `speaker.py` | Speaker verification: WeSpeaker embeddings (wespeaker_en_voxceleb_resnet34_LM.onnx); enrol / verify / forget. |
| `live_audio.py` | Microphone capture and streaming for Gemini Live; `VoiceGate` for speaker verification gating. |
| `outlook.py` | Classic Outlook on-PC calendar read and event creation via PowerShell automation. |
| `perf.py` | `Meter` class: lightweight PC performance sampler (CPU, memory, disk, battery, GPU). |
| `extras.py` | Hardware info (GPU via nvidia-smi), autostart, file copy. |
| `win.py` | Low-level Windows helpers used across the agent: thread priority boost, PowerShell runner, Win32 window enumeration, mouse/keyboard input (SendInput), screen coordinates, volume control (Core Audio COM), Recycle Bin deletion (`SHFileOperation`), toast notifications. |
| `__init__.py` | Package marker. |

### 3.3 UI (`src/`)

| File / Dir | Purpose |
|---|---|
| `main.tsx` | React root; renders `<App />`. |
| `App.tsx` | Top-level app: `QuotaStrip`, `VoiceLink`, subtitle renderer, view routing. |
| `api.ts` | Typed HTTP client for all backend REST endpoints and SSE streams. |
| `shell.ts` | Tauri IPC: `get_status`, `get_connection`, `restart_services` commands. |
| `Reactor.tsx` | Animated JARVIS core graphic (idle / listening / thinking / speaking states). |
| `recovery.tsx` | Error recovery UI shown when backend/agent fail to start. |
| `i18n.ts` | Minimal English/Hindi string table. |
| `theme.ts` | CSS theme tokens. |
| `styles.css` | Global styles. |
| `telemetry.ts` | UI-side keepalive ping to backend (`/api/ui-ping`). |
| `widgets.tsx` | Shared UI primitives. |
| `fx/activity.ts` | Custom DOM event helpers (`jarvis:send`, `jarvis:pulse`). |
| `fx/pacer.ts` | Animation frame throttler. |
| `views/ChatView.tsx` | Chat panel: message thread, streaming SSE, confirmation prompts. |
| `views/MemoryView.tsx` | Memory panel: list, edit, delete, export, import. |
| `views/CustomizeView.tsx` | Customize hub: instructions, skills, automations, heartbeat, calendar, agents, workflows, apps, plugins, connectors, API keys. |
| `views/SettingsView.tsx` | Settings: AI & models, voice, permissions, backup, autostart, developer, system. |
| `views/SystemPanel.tsx` | Real-time system stats. |
| `views/SystemCard.tsx` | System status card. |
| `views/TaskPanel.tsx` | Running task plan + progress; pause/stop controls. |
| `views/HistoryPanel.tsx` | Conversation history browser. |
| `views/BrowserPanel.tsx` | JARVIS's browser session control panel. |
| `views/ModelPicker.tsx` | AI model selector in the top bar. |
| `views/Onboarding.tsx` | First-run provider setup wizard. |
| `views/AgentsCard.tsx` | Always-running agents card. |
| `views/ApiKeysCard.tsx` | Public API key management. |
| `views/AppsCard.tsx` | App connections card. |
| `views/AutomationsCard.tsx` | Automations card. |
| `views/BackupCard.tsx` | Backup and sync card. |
| `views/CalendarCard.tsx` | Calendar linking and events card. |
| `views/ConnectorsCard.tsx` | MCP connectors card. |
| `views/DeveloperCard.tsx` | A2A toggle and developer options. |
| `views/HeartbeatCard.tsx` | Heartbeat config card. |
| `views/PermissionsCard.tsx` | Permissions (Allow / Ask / Block) card. |
| `views/PluginsCard.tsx` | Plugin catalog and install card. |
| `views/WorkflowsCard.tsx` | Workflow builder card. |

### 3.4 Shell (`src-tauri/`)

| File | Purpose |
|---|---|
| `src/main.rs` | Native entry point (calls `jarvis_lib::run()`). |
| `src/lib.rs` | Tauri app setup: system tray, single-instance plugin, `get_status` / `get_connection` / `restart_services` IPC commands, window close behaviour, shutdown hook. |
| `src/supervisor.rs` | `Supervisor`: starts / health-checks / restarts backend and agent as hidden child processes. Implements port scanning (8765–8775), runtime.json attach, `UI_SILENT_RELOAD_S` watchdog, graceful shutdown. Contains a pure-Rust HTTP/1.1 client for `127.0.0.1` health checks. |
| `build.rs` | Calls `tauri_build::build()`. |
| `tauri.conf.json` | App metadata, window dimensions (1100×720, min 720×520), CSP, NSIS bundle target, before-dev/build commands. |
| `Cargo.toml` | Rust manifest (see §4.4). |
| `Cargo.lock` | Dependency lock file. |
| `capabilities/` | Tauri permission capability files. |
| `icons/` | App icons (32×32, 128×128, 128×128@2x, icon.ico). |

### 3.5 Supporting directories

| Directory | Contents |
|---|---|
| `common/jarvis_common/` | `paths.py` — `%LOCALAPPDATA%\JARVIS` path helpers; `logs.py` — JSON log formatter, rotating file handlers; `dpapi.py` — Windows DPAPI encrypt/decrypt via ctypes. |
| `sdk/jarvis_sdk/` | `cli.py` — `jarvis` CLI command (status, apps, agents, workflows, search…); `mcp_server.py` — MCP server wrapping all JARVIS tools; `__init__.py`. |
| `community/` | `catalog.json` — community plugin catalog; `plugins/` — contributed plugin files; `README.md`. |
| `deploy/docker/` | `Dockerfile`, `docker-compose.yml`, `docker-compose.gpu.yml`, `requirements.txt` (backend only), `.env.example` (`JARVIS_TOKEN`). |
| `docs/` | MkDocs documentation site (index, get-started, safety, apps, research, agents-and-workflows, developers, docker, report) plus the audit family: `PROJECT_AUDIT.md`, `ARCHITECTURE.md`, `FEATURE_STATUS.md`, `DEVELOPMENT_ROADMAP.md`. |
| `setup/` | `install-deps.ps1` — dependency installer (creates `.venv`, installs `requirements.txt`, runs `npm install`, retries up to 3×); `jarvis.cmd` — convenience launcher. |
| `.github/` | Issue templates (bug report, feature request, provider report, question) and PR template. `workflows/docs.yml` — MkDocs deploy. |

---

## 4. Dependency Table

### 4.1 Python Backend + Agent dependencies (`requirements.txt`)

This single file serves both the backend and agent (they share one `.venv`).

| Package | Role | Used by |
|---|---|---|
| `fastapi` | HTTP + WebSocket API framework | Backend |
| `uvicorn` | ASGI server for FastAPI | Backend |
| `google-genai` | Gemini provider + Gemini Live voice | Backend |
| `httpx` | Async HTTP client (all non-Gemini providers) | Backend |
| `pydantic` | Request/response validation | Backend |
| `websockets` | Agent ↔ backend WebSocket | Agent |
| `cryptography` | AES-256 encrypted backup (PBKDF2 + AES-GCM) | Backend |
| `tzdata` | Time-zone data for linked calendars | Backend |
| `psutil` | CPU / memory / disk / battery / process info | Agent |
| `pyperclip` | Clipboard read/write | Agent |
| `Pillow` | Screenshot capture and image handling | Agent |
| `pypdf` | PDF reading | Agent |
| `python-docx` | Word document reading and creation | Agent |
| `openpyxl` | Excel reading and creation | Agent |
| `python-pptx` | PowerPoint reading and creation | Agent |
| `fpdf2` | PDF creation | Agent |
| `numpy` | Audio signal processing, voice embedding math | Agent |
| `sounddevice` | Microphone input / speaker output | Agent |
| `onnxruntime` | Piper TTS inference, wake word, speaker verification | Agent |
| `sherpa-onnx` | Parakeet / Whisper ASR inference | Agent |

### 4.2 Python SDK dependencies (`sdk/pyproject.toml`)

The SDK has **no runtime dependencies** beyond the Python standard library. It communicates with a running JARVIS instance over HTTP.

| Package | Version | Role |
|---|---|---|
| (none) | — | SDK uses only stdlib (`http.client`, `json`, `argparse`, etc.) |

The SDK installs two console scripts:

| Script | Entry point |
|---|---|
| `jarvis` | `jarvis_sdk.cli:main` |
| `jarvis-mcp` | `jarvis_sdk.mcp_server:serve` |

### 4.3 Frontend (npm) dependencies (`package.json`)

**Runtime dependencies:**

| Package | Version | Role |
|---|---|---|
| `@tauri-apps/api` | ^2.0.0 | Tauri IPC bridge (invoke commands, listen for events) |
| `react` | ^18.3.1 | UI framework |
| `react-dom` | ^18.3.1 | React DOM renderer |

**Dev dependencies:**

| Package | Version | Role |
|---|---|---|
| `@tauri-apps/cli` | ^2.0.0 | `npx tauri dev` / `npx tauri build` |
| `@types/react` | ^18.3.3 | TypeScript types for React |
| `@types/react-dom` | ^18.3.0 | TypeScript types for React DOM |
| `@vitejs/plugin-react` | ^4.3.1 | Vite React plugin (Babel fast-refresh) |
| `typescript` | ^5.5.4 | TypeScript compiler |
| `vite` | ^5.4.0 | Frontend build tool and dev server |

### 4.4 Rust (Cargo) dependencies (`src-tauri/Cargo.toml`)

**Build dependencies:**

| Crate | Version | Role |
|---|---|---|
| `tauri-build` | 2 | Generates Tauri build artefacts |

**Runtime dependencies:**

| Crate | Version | Features | Role |
|---|---|---|---|
| `tauri` | 2 | `tray-icon` | App framework, webview, IPC, system tray |
| `tauri-plugin-single-instance` | 2 | — | Prevents multiple JARVIS windows; focuses the existing one |
| `serde` | 1 | `derive` | Serialisation / deserialisation |
| `serde_json` | 1 | — | JSON encode/decode for health check responses and runtime.json |

> **Note:** The Rust shell intentionally uses a minimal dependency footprint. All complex logic lives in Python. The supervisor's HTTP health client is implemented from scratch in `supervisor.rs` using `std::net::TcpStream` to avoid adding reqwest or hyper as Cargo dependencies.

---

## 5. Build Procedure

### Prerequisites

| Tool | Required version | Install |
|---|---|---|
| Python | 3.12 | `winget install --id Python.Python.3.12 -e` |
| Node.js | LTS (18+) | `winget install --id OpenJS.NodeJS.LTS -e` |
| Rust / rustup | stable | `winget install --id Rustlang.Rustup -e` |
| MSVC C++ Build Tools | VS 2022 | `winget install --id Microsoft.VisualStudio.2022.BuildTools -e --override "..."` |
| Git | any recent | `winget install --id Git.Git -e` |

No `uv` or `pnpm` are used. The installer uses `python -m venv` and plain `pip`, plus `npm install`.

### Step 1 — Create the Python virtual environment and install Python packages

```powershell
powershell -ExecutionPolicy Bypass -File setup\install-deps.ps1
```

This script:
1. Creates `.venv` in the repository root (if it does not exist).
2. Upgrades pip.
3. Installs `requirements.txt` (3 attempts, 120 s timeout, 15 retries each).
4. Runs `npm install` from the repository root (3 attempts).

The script does **not** install the SDK or agent packages separately; both are run in-place via their directories' `__main__` modules with `PYTHONPATH` pointing to `common/`.

### Step 2 — Frontend build (TypeScript → `dist/`)

Performed automatically by Tauri before `dev` or `build`:

```powershell
npm run build   # tsc --noEmit && vite build
```

Vite outputs to `dist/` (configured via `tauri.conf.json` → `frontendDist`). Target: `ES2021`, no source maps in production.

### Step 3 — Tauri dev or production build

**Development (run from source):**

```powershell
npx tauri dev
```

Tauri runs `npm run dev` (Vite dev server on port 1420), then compiles the Rust shell in debug mode. The supervisor's `launch_for()` function uses `cfg!(debug_assertions)` to locate Python via `.venv\Scripts\python.exe` and run the packages with `-m jarvis_backend` / `-m jarvis_agent`.

**Production bundle:**

```powershell
npx tauri build
```

Produces an NSIS installer. In release mode, `launch_for()` expects pre-built Python sidecar executables at `jarvis-backend\jarvis-backend.exe` and `jarvis-agent\jarvis-agent.exe` next to the app binary. These sidecars are **not yet included** in the repository — the production packaging step for bundling Python is unfinished (README states "no installer yet").

### Environment variables set by the supervisor at launch

| Variable | Set to | Purpose |
|---|---|---|
| `JARVIS_PORT` | chosen port (8765–8775) | Backend listen port |
| `JARVIS_TOKEN` | random token | Bearer auth (backend also writes it to `runtime.json`) |
| `JARVIS_DATA_DIR` | `%LOCALAPPDATA%\JARVIS` | Data directory override |
| `JARVIS_PARENT_PID` | shell PID | Child watches parent and exits if it dies |
| `PYTHONUNBUFFERED` | `1` | Immediate log flushing |
| `PYTHONUTF8` | `1` | UTF-8 I/O on Windows |
| `PYTHONPATH` | `<root>/common` | Makes `jarvis_common` importable (dev mode only) |

---

## 6. Run Procedure

### Development mode (from source)

```powershell
cd C:\Users\<you>\jarvis
npx tauri dev
```

- First run: compiles the Rust shell (~5–10 min). Subsequent runs: ~30–60 s.
- Vite dev server starts on `http://localhost:1420`.
- Supervisor spawns the backend (Python) and agent (Python) as hidden processes.
- Closing the JARVIS window stops all three processes. `Ctrl+C` in the PowerShell window also stops everything.

### Docker (backend only)

```powershell
cd deploy/docker
cp .env.example .env     # fill in JARVIS_TOKEN
docker compose up
```

`JARVIS_HOST` defaults to `0.0.0.0` inside the container so the backend is reachable from outside. The agent and voice features are unavailable in Docker. See `docs/docker.md`.

### CLI / SDK (requires a running JARVIS)

```powershell
jarvis status
jarvis search "turing"
jarvis-mcp    # starts the MCP server on stdio
```

### Installed mode

Not yet available. README roadmap item: "A normal Windows installer (.exe) and a portable build."

---

## 7. Environment Variables

The table below lists every environment variable observed in the source code.

| Variable | Where read | Purpose | Required |
|---|---|---|---|
| `JARVIS_PORT` | `backend/__main__.py`, `agent/__main__.py`, `supervisor.rs` | Backend HTTP/WS port | Set by supervisor; defaults to 8765 |
| `JARVIS_TOKEN` | `backend/__main__.py`, `agent/__main__.py`, `supervisor.rs` | Bearer token for all requests | Set by supervisor (generated); required for Docker |
| `JARVIS_DATA_DIR` | `common/jarvis_common/paths.py`, `supervisor.rs` | Data directory override | Optional; defaults to `%LOCALAPPDATA%\JARVIS` |
| `JARVIS_HOST` | `backend/__main__.py` | Backend bind address | Optional; defaults to `127.0.0.1`; Docker sets `0.0.0.0` |
| `JARVIS_PARENT_PID` | `agent/__main__.py` | PID of the shell process (child exits when parent dies) | Set by supervisor |
| `LOCALAPPDATA` | `supervisor.rs`, `common/paths.py` | Locates `%LOCALAPPDATA%\JARVIS` | Required (always set on Windows) |
| `PYTHONUNBUFFERED` | `supervisor.rs` (sets it) | Immediate stdout/stderr flushing | Set by supervisor |
| `PYTHONUTF8` | `supervisor.rs` (sets it) | UTF-8 mode on Windows | Set by supervisor |
| `PYTHONPATH` | `supervisor.rs` (sets it, dev only) | Adds `common/` to Python path | Dev mode only |

**AI Provider keys** are stored encrypted in `%LOCALAPPDATA%\JARVIS\settings.dat` (DPAPI-protected), not in environment variables. They are entered through the UI's Settings → AI & models screen.

**Service keys** (Oura, Granola, GitHub, public APIs) are stored in the same encrypted settings file.

---

## 8. Existing Tests

### Backend tests (`backend/tests/`)

Run with:
```powershell
cd backend
..\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"
```

README claims approximately 250 tests total (backend + agent combined).

| File | What it covers |
|---|---|
| `test_api.py` | Token auth, settings roundtrip, settings encryption |
| `test_automations.py` | Schedule parsing (daily/weekday/interval/words), automation store |
| `test_briefing.py` | Briefing facts (system + processes), agent-offline case, quota exhaustion |
| `test_connectors.py` | MCP connector STDIO protocol handling |
| `test_context.py` | Prompt cache breakpoints, long-task result shrinking |
| `test_control.py` | Full-control / ask / block permission logic, destructive-always-ask |
| `test_features.py` | Feature-level integration tests |
| `test_found_bugs.py` | Regression tests for the 8 bugs found in TEST-REPORT.md (see §9) |
| `test_initiative.py` | Initiative triggers and suppression |
| `test_jobs.py` | Background job scheduling (idle detection, overdue logic) |
| `test_live.py` | Gemini Live voice relay |
| `test_memory.py` | Memory search, insert, retire, summarise, duplicate detection |
| `test_monitor.py` | Presence tracking |
| `test_more_features.py` | Additional feature tests |
| `test_providers.py` | Provider error classification, transient detection |
| `test_public_apis.py` | Public-API catalogue: full list searchable, parameter parsing, no reach to this PC or the LAN |
| `test_reminders.py` | Reminder / alarm / timer firing |
| `test_research.py` | Web search + page reading |
| `test_screen.py` | Click-by-sight approval rules (pay/send/delete/confirm clicks ask first; ordinary clicks don't) |
| `test_skills.py` | Skill matching |
| `test_switching.py` | Automatic model-switching on rate-limit/quota |
| `test_tasks.py` | Task mode: pause, hand-back, stop, offer-once after restart |
| `test_usage.py` | Quota tracking: Pacific-day boundaries, counting, limits learned from Google 429 messages |
| `live_check.py` | Manual live-integration helper (not a unittest) |
| `live_agent_check.py` | Manual live-agent helper (not a unittest) |
| `persona_eval.py` | LLM-graded persona evaluation script (not a unittest) |

### Agent tests (`agent/tests/`)

Run with:
```powershell
cd agent
..\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"
```

| File | What it covers |
|---|---|
| `test_control.py` | App open/close/find; window management |
| `test_docs.py` | Document read/create (PDF, Word, Excel, PowerPoint) |
| `test_downloads.py` | Download tracking and naming |
| `test_extras.py` | Hardware info, autostart, file copy |
| `test_live_audio.py` | Microphone capture, VoiceGate speaker verification gating |
| `test_sandbox.py` | Sandboxed Python execution constraints |
| `test_speaker.py` | Speaker verification enrol/verify/forget |
| `test_speech.py` | Piper TTS |
| `test_voice.py` | Voice pipeline (live vs. offline mode selection) |
| `test_webdrive.py` | Browser session, payment/credential field refusal |

### TypeScript type check

```powershell
npx tsc --noEmit
```

No TypeScript unit test framework is configured; the check is a compile-only pass (`noEmit: true`, `strict: true`).

### Integration test record

`TEST-REPORT.md` documents a 50-request manual integration test run on 14 November 2026 (Gemini Flash-Lite, Full control, Windows PC). Result: **39 passed, 6 passed with a problem, 5 failed** (2 of the 5 because Gmail/WhatsApp were not signed in). All 8 bugs found were subsequently fixed and covered by regression tests in `test_found_bugs.py`.

---

## 9. Known Issues and Bugs

The following are taken directly from `TEST-REPORT.md` and the bugs-fixed section. All 8 items were fixed before the report was filed, but are recorded here for context.

| # | Description | Status | Test coverage |
|---|---|---|---|
| 1 | Model invented the name "KERNEL" for itself | Fixed — `_CHARACTER` now asserts `"You are JARVIS (never any other name)"` | `test_found_bugs.py::test_the_name_is_fixed` |
| 2 | Calculator arithmetic wrong — typed input twice, did not check result | Fixed — `type_into` description now explicitly says "type once and check" | `test_found_bugs.py::test_typing_tells_the_ai_to_type_once_and_check` |
| 3 | `system_status` called 7 times in one turn | Fixed — repeat detection now treats all `system_status` calls as identical regardless of args | `test_found_bugs.py::test_system_status_is_measured_once_whatever_the_arguments` |
| 4 | Declined shutdown proposed 3 more times | Fixed — same mechanism as bug 3: declined destructive steps are now deduplicated | `test_found_bugs.py` (workflow test covers the ask-once logic) |
| 5 | Wikipedia returned 403 | Fixed — Wikipedia gets a truthful User-Agent (`HONEST_UA`) and is listed in `HONEST_HOSTS` | `test_found_bugs.py::test_wikipedia_gets_a_reader_that_says_who_it_is` |
| 6 | Obsidian search returned results from `node_modules` | Fixed — `Apps.list_items("obsidian")` now skips program directories | `test_found_bugs.py::test_obsidian_skips_program_folders` |
| 7 | Saving a workflow from chat crashed the reply | Fixed — `describe_call` now handles list-of-steps argument | `test_found_bugs.py::test_a_workflow_in_chat_no_longer_breaks_the_label` |
| 8 | `close_app` did not know Calculator's process name (`CalculatorApp`) | Fixed — app index now includes the correct process name | `test_control.py` |

**Open items observed in source (not in TEST-REPORT):**

- `CLOSE_TO_TRAY = False` in `src-tauri/src/lib.rs` — close-to-tray behaviour is commented out pending a Settings screen. Closing the window currently quits the app.
- Production Python sidecar executables (`jarvis-backend.exe`, `jarvis-agent.exe`) are not present in the repository. The release path in `supervisor.rs` `launch_for()` will fail until these are built and bundled. No installer exists yet.
- Voice models (Piper, whisper.cpp, Parakeet, openWakeWord, WeSpeaker) must be downloaded manually into `%LOCALAPPDATA%\JARVIS\voice\downloads` — there is no automated downloader.

---

## 10. Security Observations

These are observations from reading the source code, not from active testing.

### Strengths observed

| Observation | Evidence |
|---|---|
| All backend traffic bound to `127.0.0.1` | `backend/__main__.py`, `supervisor.rs`, CSP in `tauri.conf.json` |
| Random per-session bearer token; every request requires it | `main.py::create_app()`, `supervisor.rs::start_backend()` |
| Settings and API keys encrypted with Windows DPAPI (user-scoped) | `common/jarvis_common/dpapi.py`, `settings.py` |
| Secrets scrubbed from tool results before the AI sees them | `api.py::scrub()` |
| External content marked as data, not instructions (prompt-injection guard) | `permissions.py::policy()`, `api.py` |
| Sending anything to a website after reading private data always asks the user | `permissions.py::capability()` — `"send_private"` capability |
| Payment and credential fields refused in browser automation | `webdrive.py` (refusal implemented in code) |
| `jarvis-mcp` and `jarvis-sdk` refuse to open the key store or login token | No tool path to `settings.dat` via SDK |
| Sandboxed Python: no network, no program spawn, restricted file access | `sandbox.py` |
| CSP restricts connects to `127.0.0.1:*` and `ipc.localhost` only | `tauri.conf.json` → `app.security.csp` |
| Single-instance plugin prevents token leakage via second window | `tauri-plugin-single-instance` in `lib.rs` |

### Potential concerns

| Concern | Location | Note |
|---|---|---|
| `runtime.json` stores the token in plaintext in `%LOCALAPPDATA%\JARVIS\` | `supervisor.rs::read_runtime()`, `main.py::_write_runtime()` | Any process running as the same Windows user can read it. DPAPI protection is applied to `settings.dat` but not to `runtime.json`. This is by design (the UI needs to read it), but it means the token is accessible to other user-level processes. |
| Backend binds `0.0.0.0` in Docker (`JARVIS_HOST`) | `backend/__main__.py` | Intentional for Docker, but could expose the backend if the container's port is published without a firewall rule. The `.env.example` reminder to set `JARVIS_TOKEN` is the primary protection. |
| `backend/tests/live_check.py` and `live_agent_check.py` communicate with a live running JARVIS | test scripts | These are not automated tests; they should not be run in CI against production instances. |
| `voice\downloads` files downloaded manually from GitHub/HuggingFace | README install instructions | The download links are pinned to specific release tags (e.g. whisper.cpp b5130, Piper 2023.11.14-2), which is good, but integrity hashes are not verified before use. |
| `deploy/docker/docker-compose.gpu.yml` exposes GPU capabilities | docker compose file | This is expected for GPU inference but increases the blast radius if the container is compromised. |

---

*End of audit. This document was created by reading source files; no application code was executed or modified.*
