# JARVIS Architecture

This document describes the runtime structure and data flow of JARVIS as it actually exists in the codebase. All claims are traceable to the files cited.

---

## Section 1: Four-Process Architecture

JARVIS runs as four cooperating processes. Three of them are launched and supervised by the shell; the fourth (the UI) is a WebView managed by the same shell process.

### Shell (Tauri / Rust)

**Files:** `src-tauri/src/lib.rs`, `src-tauri/src/supervisor.rs`, `src-tauri/src/main.rs`

The shell is a Tauri application compiled to a Windows executable. Its job is:

- Hosting the React WebView in a Tauri window (`label: "main"`, 1100 × 720 px default).
- Spawning the Backend and Agent as hidden child processes (via `CREATE_NO_WINDOW` flag on Windows).
- Watching the health of both children and restarting them when they fail (up to 5 restarts within any 120-second window before the supervisor marks the component as `failed`).
- Emitting a `"status"` Tauri event to the WebView whenever the state of either child changes.
- Exposing three Tauri IPC commands to the WebView: `get_status`, `get_connection`, and `restart_services`.

The supervisor loop (`supervisor.rs: Supervisor::run`) polls every 1 second. It checks the backend's `/health` endpoint directly over a raw TCP connection (no HTTP library; custom `http_request` helper). It considers the backend healthy when its PID matches what `runtime.json` says. The agent is considered connected only when the backend's `/health` response reports `agent_connected: true`.

The shell also watches the UI: if the window is visible and has not called `POST /ui/alive` for 45 seconds, the supervisor reloads the WebView (rate-limited to 3 reloads per minute).

The shell stores its data under `%LOCALAPPDATA%\JARVIS` (overridable via `JARVIS_DATA_DIR`).

### Backend (Python / FastAPI)

**Files:** `backend/jarvis_backend/__main__.py`, `backend/jarvis_backend/main.py`, `backend/jarvis_backend/api.py`

The backend is a Python application run with Uvicorn. It owns:

- **HTTP REST API** — all `/api/*` routes, served by a FastAPI router built in `api.py`.
- **Server-Sent Events (SSE)** — the `POST /api/chat` endpoint returns a `StreamingResponse`; each SSE frame carries an `event:` name and a JSON `data:` payload.
- **WebSocket for the agent** — `ws://127.0.0.1:{port}/ws/agent`.
- **Health and control endpoints** — `/health`, `/shutdown`, `/ui/alive`, `/ui/error`.
- **A2A endpoint** — `POST /a2a` for other AI agents to send it messages (optional, behind `a2a_server` setting).

The backend binds exclusively to `127.0.0.1` (never `0.0.0.0` unless `JARVIS_HOST` is set). The port is chosen at startup from the range 8765–8775 (first free port). After binding, the backend writes `runtime.json` to the data directory; the shell reads this file to discover the actual port and the secret token.

Background tasks started at lifespan: parent-process watcher, job scheduler, reminders, monitor, automations, heartbeat, backup sync, agents, and optionally initiative (follow-up conversations). The backend shuts down automatically when the shell process (`JARVIS_PARENT_PID`) is gone.

### Agent (Python)

**Files:** `agent/jarvis_agent/__main__.py`

The agent is a separate Python process that connects back to the backend over WebSocket and executes OS-level actions on demand. It owns:

- **Wake word detection and local speech synthesis** — via `voice.py`.
- **Desktop automation** — screenshots, mouse/keyboard control, app launching (via `actions.py`).
- **System stats collection** — CPU, RAM, disk, battery, network, idle time, screen lock state, audio playback.
- **Browser automation** — Chromium DevTools protocol (via `webdrive.py`).
- **Download and emergency-hotkey monitoring** — passive background watchers.

The agent reads `JARVIS_PORT` and `JARVIS_TOKEN` from its environment (injected by the shell), pops `JARVIS_TOKEN` out of the environment immediately so child processes it spawns cannot inherit it, then opens `ws://127.0.0.1:{port}/ws/agent`.

The agent runs at `ABOVE_NORMAL_PRIORITY_CLASS` so it can answer heartbeats even when other processes pin the CPU.

### UI (React / TypeScript)

**Files:** `src/api.ts`, `src/App.tsx`, `src/views/ChatView.tsx`, `src-tauri/tauri.conf.json`

The UI is a React application served from Tauri's WebView. In development it is served by Vite at `http://localhost:1420`; in production it is bundled into the Tauri binary and served from `tauri://localhost`.

The UI communicates with the backend exclusively over HTTP REST and SSE — it does **not** open a WebSocket to the backend. It calls Tauri IPC (`invoke`) to get the backend's port and token (via `get_connection`), then passes `Authorization: Bearer {token}` with every fetch to `http://127.0.0.1:{port}/...`.

The CSP in `tauri.conf.json` explicitly permits connections to `http://127.0.0.1:*` and `ws://127.0.0.1:*`.

---

## Section 2: Communication Protocols

### UI ↔ Backend

**Transport:** HTTP/1.1 on `http://127.0.0.1:{port}`.  
**Authentication:** Every request carries `Authorization: Bearer {token}` in the HTTP header. The backend verifies it with `hmac.compare_digest` (constant-time comparison) in a FastAPI dependency (`require_auth`).

**Key endpoints observed in `src/api.ts` and `backend/jarvis_backend/api.py`:**

| Method | Path | Purpose |
|--------|------|---------|
| `GET` | `/api/settings` | Fetch current settings |
| `PUT` | `/api/settings` | Update settings |
| `GET` | `/api/models` | List available models |
| `GET` | `/api/models/status` | Model cooldown/quota status |
| `POST` | `/api/models/test` | Test a specific model |
| `GET` | `/api/providers` | List configured provider presets |
| `GET` | `/api/conversations` | List conversations (optional `?q=` search) |
| `GET` | `/api/conversations/{id}/messages` | Fetch messages in a conversation |
| `PATCH` | `/api/conversations/{id}` | Rename or pin a conversation |
| `DELETE` | `/api/conversations/{id}` | Delete a conversation |
| `POST` | `/api/chat` | **Send a message; reply streams as SSE** |
| `GET` | `/api/voice/events` | Long-poll for voice events (wake word, transcript, speaking) |
| `GET` | `/api/voice/seq` | Current voice event sequence number |
| `POST` | `/api/voice/listen` | Trigger a one-shot listen |
| `POST` | `/api/voice/speak` | Make JARVIS speak text |
| `POST` | `/api/voice/enroll` | Record voice print |
| `DELETE` | `/api/voice/enroll` | Delete voice print |
| `POST` | `/api/voice/mode` | Switch voice mode (`live` / `local`) |
| `GET` | `/api/voice` | Get voice status |
| `GET` | `/api/alerts` | Proactive alerts since `?since=` |
| `POST` | `/api/confirm/{call_id}` | Approve or reject a pending action |
| `GET` | `/api/task` | Current task status |
| `POST` | `/api/task/{id}/{action}` | Control a running task |
| `POST` | `/api/stop-all` | Emergency stop |
| `GET` | `/api/agent` | Agent connection info and stats |
| `POST` | `/api/agent/ping` | Round-trip test through the agent |
| `GET` | `/api/logs` | Tail a log file |
| `GET` | `/api/quota` | Today's token usage |
| `GET` | `/api/quota/models` | Per-model quota |
| `GET` | `/api/jobs` | Background job status |
| `GET` | `/api/permissions` | Capability permission settings |
| `GET` | `/api/skills/mine` | User-defined skills |
| `PUT` | `/api/skills/mine` | Save a user skill |
| `DELETE` | `/api/skills/mine/{id}` | Delete a user skill |
| `GET` | `/api/skills` | Learned skills |
| `DELETE` | `/api/skills/{id}` | Forget a learned skill |
| `GET` | `/api/connectors` | MCP server connector list |
| `PUT` | `/api/connectors` | Add/update a connector |
| `POST` | `/api/connectors/{name}/connect` | Reconnect a connector |
| `DELETE` | `/api/connectors/{name}` | Remove a connector |
| `GET` | `/api/automations` | Automation list |
| `PUT` | `/api/automations` | Save an automation |
| `POST` | `/api/automations/{id}/enabled` | Toggle automation |
| `POST` | `/api/automations/{id}/run` | Run automation now |
| `DELETE` | `/api/automations/{id}` | Delete an automation |
| `GET` | `/api/apikeys` | Saved public API keys (names only) |
| `PUT` | `/api/apikeys` | Save a public API key |
| `DELETE` | `/api/apikeys/{service}` | Delete a public API key |
| `GET` | `/api/memory` | Memory items |
| `POST` | `/api/memory` | Import memories |
| `PUT` | `/api/memory/{id}` | Edit a memory |
| `DELETE` | `/api/memory/{id}` | Delete a memory |
| `POST` | `/api/briefing` | Trigger startup briefing |
| `GET` | `/api/browser` | List headless browser tabs |
| `POST` | `/api/browser/start` | Start headless browser |
| `GET` | `/api/autostart` | Windows autostart status |
| `PUT` | `/api/autostart` | Set Windows autostart |
| `POST` | `/api/gateway/start` | Start local AI gateway |
| `GET` | `/health` | Backend health (no auth required) |
| `POST` | `/ui/alive` | UI heartbeat (authenticated) |
| `POST` | `/ui/error` | Report a UI crash (authenticated) |
| `POST` | `/shutdown` | Graceful shutdown (authenticated) |
| `GET` | `/.well-known/agent.json` | A2A agent card (optional) |
| `POST` | `/a2a` | A2A message/send (optional) |

**SSE event types on `POST /api/chat`** (defined in `api.py` via `_sse(event, data)`):

| SSE event name | Payload keys | Meaning |
|----------------|-------------|---------|
| `meta` | `conversation_id`, `user_message_id`, `reply_id` | IDs assigned before streaming begins |
| `memory` | `core`, `relevant` | How many memories were injected |
| `notice` | `message` | Informational note mid-reply (e.g., gateway starting, model switched) |
| `delta` | `text` | One streamed chunk of the reply text |
| `action` | action details | A tool call JARVIS is making |
| `done` | `reply` | Full reply text, marks end of stream |
| `error` | `message` | Fatal error; stream ends |

### Backend ↔ Agent

**Transport:** WebSocket on `ws://127.0.0.1:{port}/ws/agent`.  
**Authentication:** Agent connects with `Authorization: Bearer {token}` in the WebSocket upgrade headers. The backend verifies via `hmac.compare_digest` and closes with code 4401 on failure.

**Handshake:** After the WebSocket is accepted, the agent must send a `{"type": "hello", "info": {...}}` message within 10 seconds; the backend closes with code 4400 if it does not arrive or is wrong type.

**Messages from Agent → Backend** (defined in `__main__.py` and `main.py`):

| `type` | Fields | Purpose |
|--------|--------|---------|
| `hello` | `info: {version, pid, os}` | Registration handshake |
| `heartbeat` | `stats: {...}` | Liveness signal + system stats (every 5 s) |
| `result` | `id, ok, result` or `error` | Response to a `call` from the backend |
| `mic` | `pcm` | Raw PCM audio frames from the microphone (Live voice mode) |
| `event` | `event`, payload | Spontaneous agent events (download finished, emergency stop hotkey pressed) |
| `voice` | `event`, payload | Voice events (wake word detected, transcript, speaking state) |
| `speaker` | `pcm` | (Actually agent→backend direction: this is received by the agent from the backend; see below) |

**Messages from Backend → Agent** (defined in `bridge.py` and `main.py`):

| `type` | Fields | Purpose |
|--------|--------|---------|
| `call` | `id, action, args` | Request the agent to execute an OS action |
| `speaker` | `pcm` | PCM audio to play through the speaker (Live voice) |
| `speaker_flush` | — | Flush the audio buffer |

The backend drops the agent connection if no heartbeat arrives within 15 seconds (`HEARTBEAT_TIMEOUT_S`).

### Shell ↔ Backend / Agent

**Transport:** Process-level (stdio + environment variables + HTTP polling).

- **Environment variables injected by the shell on spawn:**
  - For Backend: `JARVIS_PORT`, `JARVIS_DATA_DIR`, `JARVIS_PARENT_PID`, `PYTHONUNBUFFERED=1`, `PYTHONUTF8=1`, optionally `PYTHONPATH`.
  - For Agent: `JARVIS_PORT`, `JARVIS_TOKEN`, `JARVIS_DATA_DIR`, `JARVIS_PARENT_PID`, plus the same Python flags.
- **stdout / stderr** of both children are redirected to log files (`backend-stdio.log`, `agent-stdio.log`) under `logs/`.
- **stdin** is set to `null`.
- **Health polling:** The shell polls `GET http://127.0.0.1:{port}/health` every 1 second (via raw TCP, no HTTP library). Three consecutive failures at 5-second intervals trigger a restart; 15 consecutive failures (about 1 minute) also trigger a restart to handle a process alive but unresponsive.
- **Graceful shutdown:** The shell sends `POST /shutdown` (with the token) to the backend before killing it, giving it time to flush logs and close the agent socket.
- **Token discovery:** After launching the backend the shell polls until `runtime.json` appears in the data directory and its `port` and `pid` match what `/health` reports; it then stores the `token` from that file and passes it to the agent via `JARVIS_TOKEN`.
- **Parent-process watch:** Both the backend and agent watch `JARVIS_PARENT_PID` with a 2-second poll; they exit when the shell is gone, preventing orphan processes.

---

## Section 3: Startup Sequence

```mermaid
sequenceDiagram
    participant Shell as Shell (Tauri/Rust)
    participant FS as Filesystem<br/>(runtime.json)
    participant Backend as Backend (FastAPI)
    participant Agent as Agent (Python)
    participant UI as UI (React WebView)

    Shell->>Backend: spawn python -m jarvis_backend<br/>env: JARVIS_PORT, JARVIS_PARENT_PID
    Backend->>Backend: bind Uvicorn to 127.0.0.1:{port}
    Backend->>FS: write runtime.json {port, token, pid}
    Backend->>Backend: start background tasks<br/>(jobs, reminders, monitor…)

    loop poll every 250ms up to 45s
        Shell->>Backend: GET /health (raw TCP)
        Backend-->>Shell: {service, pid, ...}
        Shell->>FS: read runtime.json
        FS-->>Shell: {port, token, pid}
        Shell->>Shell: verify pid matches health response
    end

    Shell->>Shell: store ConnInfo {port, token}
    Shell->>UI: emit "status" event {backend: "online"}

    Shell->>Agent: spawn python -m jarvis_agent<br/>env: JARVIS_PORT, JARVIS_TOKEN, JARVIS_PARENT_PID

    Agent->>Backend: WebSocket connect ws://127.0.0.1:{port}/ws/agent<br/>Authorization: Bearer {token}
    Agent->>Backend: send {"type":"hello","info":{version,pid,os}}
    Backend->>Backend: bridge.attach(ws, hello.info)

    loop every 5s
        Agent->>Backend: send {"type":"heartbeat","stats":{...}}
        Backend->>Backend: bridge.heartbeat(stats)
    end

    loop poll every 1s
        Shell->>Backend: GET /health
        Backend-->>Shell: {agent_connected: true, ...}
    end

    Shell->>UI: emit "status" event {agent: "online", overall: "online"}

    UI->>Shell: invoke get_connection()
    Shell-->>UI: {port, token}
    UI->>Backend: GET /api/settings  Authorization: Bearer {token}
    Backend-->>UI: settings JSON
```

---

## Section 4: Steady-State Request Round-Trip

```mermaid
sequenceDiagram
    participant User
    participant UI as UI (React)
    participant Backend as Backend (FastAPI)
    participant LLM as LLM / Provider
    participant Agent as Agent (Python)
    participant OS as Windows OS

    User->>UI: types or speaks a message
    UI->>Backend: POST /api/chat  Authorization: Bearer {token}<br/>body: {message, conversation_id, voice}

    Backend->>Backend: load conversation history from jarvis.db
    Backend->>Backend: embed message → search memory (jarvis.db)
    Backend-->>UI: SSE: event:meta  {conversation_id, reply_id}
    Backend-->>UI: SSE: event:memory  {core, relevant}

    Backend->>LLM: tool_session(system_prompt, history, tools)
    LLM-->>Backend: stream Step {text chunks / tool calls}

    alt streaming reply text
        Backend-->>UI: SSE: event:delta  {text: "..."}
    end

    alt LLM calls a tool
        Backend-->>UI: SSE: event:action  {tool, args}
        alt tool is a local backend action (calendar, web research…)
            Backend->>Backend: execute tool internally
        else tool is an OS-level agent action (screenshot, click…)
            Backend->>Agent: WebSocket send {"type":"call","id":"…","action":"…","args":{}}
            Agent->>OS: execute Win32 / automation call
            OS-->>Agent: result
            Agent->>Backend: WebSocket send {"type":"result","id":"…","ok":true,"result":{}}
        end
        Backend->>LLM: add_results([tool_result])
        LLM-->>Backend: next Step
    end

    Backend->>Backend: save user message + reply to jarvis.db
    Backend->>Backend: extract memory facts (async)
    Backend-->>UI: SSE: event:done  {reply: "full text"}

    UI->>UI: render complete reply
    opt voice mode
        UI->>Backend: POST /api/voice/speak  {text, queue: true}
        Backend->>Agent: WebSocket send {"type":"call","action":"speak","args":{text}}
        Agent->>OS: TTS / audio output
    end
```

---

## Section 5: AI Provider Invocation

**File:** `backend/jarvis_backend/llm.py`, `backend/jarvis_backend/providers/`

### How `llm.py` is called

`LLM` is a provider-agnostic wrapper instantiated once in `main.py` and stored in `Services`. It wraps whichever provider is currently configured in `settings.dat`. All callers go through `LLM` methods:

- `stream_chat(system, history, on_notice)` — async generator yielding text chunks; used by the SSE chat endpoint.
- `generate_json(prompt, schema)` — structured JSON response; used for memory extraction, task planning, skill matching, etc.
- `embed(texts, task)` — vector embeddings; used by `MemoryStore`.
- `advise(prompt)` — sends one review request to the strongest available model; used by the task planner.

### What `providers/` contains

Seven provider classes are supported, selected by a string ID:

| ID | Class | Notes |
|----|-------|-------|
| `gemini` | `GeminiProvider` | Google Gemini SDK |
| `anthropic` | `AnthropicProvider` | Anthropic SDK; no embeddings |
| `openai` | `OpenAICompatProvider` | OpenAI REST (`/v1`) |
| `openrouter` | `OpenAICompatProvider` | OpenRouter (`openrouter.ai/api/v1`); adds `X-Title: JARVIS` |
| `ollama` | `OpenAICompatProvider` | Local Ollama at `localhost:11434/v1` |
| `gateway` | `OpenAICompatProvider` | Local OmniRoute gateway at `127.0.0.1:20128/v1` |
| `custom` | `OpenAICompatProvider` | Any OpenAI-compatible URL |

Each class implements the `Provider` abstract base (`providers/base.py`): `list_models`, `stream_chat`, `generate_json`, `embed`, `tool_session`, and optionally `describe_image`.

### Streaming reply path

1. `LLM.stream_chat` calls `provider.stream_chat(model, system, history)`, which returns an async iterator.
2. `LLM` awaits the first chunk within `FIRST_RESPONSE_TIMEOUT_S` (30 s). If nothing arrives, it raises `ProviderError` with the internal `NO_REPLY` status code.
3. Each yielded text chunk propagates up to the SSE handler in `api.py`, which emits it as `event:delta`.
4. If the provider is `Gemini`, the conversation history carries model-bound state (thought signatures), so a half-finished session cannot switch to a different model mid-stream (`portable = False` on `GeminiToolSession`).

### Fallback chain

`LLM` maintains per-model cooldown timers and failure counts. The fallback logic in `_first_success` and `stream_chat`:

1. Builds a candidate list: the configured `chat_model` plus any fallbacks the provider's class defines, filtered through `_available()` to exclude models on cooldown or over their daily quota.
2. Tries candidates in order. On a transient error (429, 5xx, network drop) the model is put on exponential-backoff cooldown (`_cool`) and the next candidate is tried immediately.
3. On a 404 / "model not found" error the model is skipped for 6 hours (`_drop`).
4. If every candidate of the chosen provider fails, `LLM.backup()` checks whether the local gateway (OmniRoute) is running. If it is, the backup provider answers and `on_notice` is called to tell the user which model is actually replying.
5. If the gateway is not running but `omniroute` is installed, `gateway.start_soon()` queues a background start for future requests.

---

## Section 6: Token Lifecycle

### Generation

A 32-byte URL-safe token is generated by `secrets.token_urlsafe(32)` in `create_app` (`main.py`). If `JARVIS_TOKEN` is already set in the environment (Docker / headless mode), that value is used instead. The token never appears in any log line.

### Writing to runtime.json

Immediately at lifespan startup (before serving any requests), `_write_runtime(port, token)` writes:

```json
{"port": 8765, "token": "...", "pid": 12345}
```

to `%LOCALAPPDATA%\JARVIS\runtime.json`. The write is atomic: it writes to `runtime.json.tmp` first, then `os.replace` swaps it in. On shutdown, `_remove_runtime` deletes the file only if the PID still matches (so a restarted process cannot delete a successor's file).

### Injection into child processes

The shell reads `runtime.json` after the backend's `/health` confirms the backend is up. It then passes the token to the agent as the `JARVIS_TOKEN` environment variable. The agent reads and immediately **pops** `JARVIS_TOKEN` from its own environment (`os.environ.pop`) so that any child process the agent spawns (browser, scripts, shell commands) cannot inherit it.

### Verification on each request

**HTTP requests (REST and SSE):**  
A FastAPI dependency (`require_auth`) extracts the `Authorization` header, strips the `Bearer ` prefix, and calls `hmac.compare_digest(supplied, token)`. Any mismatch returns HTTP 401. All `/api/*` routes, `/ui/alive`, `/ui/error`, and `/shutdown` carry this dependency.

**WebSocket (agent socket):**  
The `/ws/agent` handler checks `ws.headers.get("authorization")` before calling `ws.accept()`. Failure closes the socket with code 4401.

**A2A endpoint:**  
Uses a separate key (`a2a_server` key stored in settings secrets), not the backend token, so external agents have their own credential.

---

## Section 7: Data Storage

JARVIS keeps all persistent state in `%LOCALAPPDATA%\JARVIS` (overridable via `JARVIS_DATA_DIR`).

### SQLite database — `jarvis.db`

**File:** `backend/jarvis_backend/db.py`

A single SQLite file opened in WAL mode with foreign keys enabled. One shared connection guarded by a `threading.RLock`.

Tables:

| Table | Purpose |
|-------|---------|
| `memories` | Long-term semantic facts about the user (identity, preferences, goals, projects, relationships, events, behaviors). Stores vector embeddings as BLOBs when an embed model is configured. |
| `memory_sources` | Maps a summary memory to the individual memories it was derived from (for cascading deletion). |
| `conversations` | Chat conversation metadata (title, pinned, optional compaction summary). |
| `messages` | Individual chat messages (`role`: `user` / `model`), with an `actions` column for tool calls made during that turn. |
| `reminders` | Time-based reminders (pending / done / cancelled / missed) with `kind` column for alarms and timers. |
| `meta` | Arbitrary key-value store for internal bookkeeping. |

Schema migrations are applied inline in `DB.__init__` by checking `PRAGMA table_info` before running `ALTER TABLE` statements.

### Settings file — `settings.dat`

**File:** `backend/jarvis_backend/settings.py`

A single binary file encrypted with Windows DPAPI (`jarvis_common/dpapi.py`). It stores JSON containing:

- User profile (name, address, language, theme, permissions, instructions).
- Provider configuration per provider ID: `chat_model`, `embed_model`, `base_url`.
- API keys for all configured providers, keyed as `api_key:{provider_id}`.
- Service keys for public APIs, keyed as `service_key:{service_name}`.
- Connector secrets (MCP server tokens and env vars), keyed as `service_key:connector:{name}`.
- Feature flags: `voice_enabled`, `startup_briefing`, `full_control`, `a2a_server`, `heartbeat`, `sync`, etc.

The file is written atomically (`.tmp` then `os.replace`). If decryption fails on load (e.g., the file was copied from another Windows user account), the corrupted file is renamed to `settings.unreadable` and defaults are used.

### Runtime file — `runtime.json`

Ephemeral; written at backend startup, deleted at shutdown. Contains `{port, token, pid}`. Used by the shell to discover the backend's address and credentials, and by a second JARVIS launch to detect and attach to a running instance instead of starting another.

### Log files — `logs/`

| File | Content |
|------|---------|
| `backend.log` | Backend structured JSON log |
| `agent.log` | Agent structured JSON log |
| `error.log` | Cross-process error log |
| `automation.log` | Audit log for tool calls and automation runs |
| `crash.log` | UI JavaScript errors reported via `POST /ui/error` |
| `backend-stdio.log` | stdout/stderr of the backend process (captured by the shell) |
| `agent-stdio.log` | stdout/stderr of the agent process (captured by the shell) |
| `startup.log` | Shell supervisor events (launch, restart, shutdown) |

The `/api/logs` endpoint (`backend/jarvis_backend/main.py`) lets the UI read the last N lines of `backend`, `agent`, `error`, or `automation` logs, capped at 200 lines and 64 KB of raw tail.
