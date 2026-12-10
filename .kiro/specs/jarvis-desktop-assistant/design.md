# Design Document: JARVIS Desktop Assistant

## Overview

JARVIS is a personal AI desktop assistant for Windows 11, structured as four cooperating processes: a Tauri/Rust desktop shell, a React/TypeScript UI, a Python/FastAPI backend (the AI brain), and a Python desktop agent (the Windows hands). This design document describes the technical architecture, component interfaces, data models, and correctness properties for the full feature set described in the requirements document.

**Engineering assumptions documented here:**
- The backend is authoritative for all permission decisions; the agent never makes policy decisions independently.
- All destructive file operations default to Recycle Bin unless the user explicitly confirms permanent deletion in chat.
- Memory fact-extraction runs at session end, not in real time, to avoid quota waste on long conversations.
- The Windows Search index (`Everything` or the built-in indexer) is preferred for file search; a recursive scan is the fallback, excluding `.git` and `node_modules`.
- API keys are stored using Windows DPAPI via `pywin32`; no plaintext key is ever written to disk or logs.
- The offline voice stack (openWakeWord + Parakeet/Whisper + Piper) is the fallback when Gemini Live round-trip latency exceeds 400 ms.
- Short-term conversation history is a rolling window of the last 24 messages; older messages are folded into a running summary to stay within the model's context window.
- SQLite with WAL journal mode is used for all persistent state; a single shared connection per process is protected by a reentrant lock.

---

## Architecture

### Four-Process Model

```
┌─────────────────────────────────────────────────────────┐
│  Shell (Tauri / Rust)                                    │
│  ┌─────────────┐  stdio + health poll  ┌──────────────┐ │
│  │  Supervisor  ├──────────────────────►  Backend      │ │
│  │  (Rust)      │                      │  (Python /    │ │
│  └──────┬───────┘                      │   FastAPI)    │ │
│         │ stdio + health poll          └──────┬────────┘ │
│         │                                     │WebSocket  │
│         ▼                                     │(Bearer)   │
│  ┌─────────────┐                      ┌──────▼────────┐ │
│  │   Agent      │◄─────WebSocket──────►  UI (React /  │ │
│  │  (Python)    │  (Bearer, ws://      │   TypeScript) │ │
│  └─────────────┘   127.0.0.1)         └───────────────┘ │
└─────────────────────────────────────────────────────────┘
```

**Shell → Backend / Agent**: The Supervisor spawns both Python sidecars as child processes, injects `JARVIS_PORT` and `JARVIS_TOKEN` as environment variables, and monitors their stdio. It polls `GET /health` every 5 seconds with a 3-second timeout. If a process fails to become healthy within 45 seconds, it reports a `failed` status to the UI with the last 600 characters of stdio.

**Backend ↔ Agent**: The agent connects to the backend over a persistent WebSocket at `ws://127.0.0.1:{PORT}/ws/agent` with a `Bearer {TOKEN}` authorization header. The agent sends a `{"type":"hello"}` frame immediately after connecting, then sends `{"type":"heartbeat","stats":{...}}` frames every 5 seconds. The backend sends `{"type":"call","id":"...","action":"...","args":{}}` frames; the agent replies `{"type":"result","id":"...","ok":bool,"result":{}}`. Voice events flow as `{"type":"voice","event":"..."}` frames from agent to backend.

**Backend ↔ UI**: The UI connects to `ws://127.0.0.1:{PORT}/ws/ui` with the same Bearer token. The backend streams Server-Sent Events for chat replies and pushes JSON event frames for voice state, task updates, heartbeat stats, and permission prompts.

**runtime.json**: The backend writes `{"port": N, "token": "...", "pid": N}` atomically (write to `.tmp`, then `os.replace`) before accepting any connections. The shell reads this file to verify the backend's identity — a stale file from a crashed previous run is detected by PID mismatch.

### Process Startup Sequence

1. Shell starts, writes its own PID to `%LOCALAPPDATA%\JARVIS\shell.pid`.
2. Shell launches Backend sidecar with `JARVIS_PORT`, `JARVIS_TOKEN`, `JARVIS_PARENT_PID` environment variables.
3. Backend writes `runtime.json` atomically, then starts accepting connections.
4. Shell launches Agent sidecar with the same `JARVIS_PORT` and `JARVIS_TOKEN` (then clears them from its own environment), plus `JARVIS_PARENT_PID`.
5. Agent connects to `ws://127.0.0.1:{PORT}/ws/agent`, sends `hello`.
6. Backend sends `voice_set` to agent to restore voice if it was previously enabled.
7. Shell polls `GET /health` every 5 seconds; a 200 response with `"status":"ok"` signals readiness.
8. UI connects to backend WebSocket, begins receiving heartbeat stats.

### Restart Policy (Supervisor)

- **Backend crash**: Restart within 5 seconds, up to 5 attempts per 120-second window. On the 5th failure, write a `failed` event to the UI.
- **Agent crash**: Same 5-attempts-per-120-second policy. The backend marks `bridge.connected = False`; the UI shows "Agent offline".
- **UI unresponsive**: If `POST /ui/alive` has not been called in 45 seconds while both processes are healthy, the shell calls `window.reload()` on the Tauri webview.
- **Port conflict**: If stdout contains `Address already in use`, try ports 8765–8775 in sequence.
- **Shell exit**: Send SIGTERM to both child processes; wait up to 5 seconds for clean exit; then SIGKILL.

---

## Components and Interfaces

### AI Agent Loop

**Full request lifecycle:**

```
User message
  │
  ▼
Context assembly
  ├── Core memories (identity + behavior, always included)
  ├── Relevant memories (semantic search top-8)
  ├── Custom instructions (from Settings)
  ├── Last 24 messages (or summary + recent messages)
  ├── Matching skills/workflows (skill_guidance())
  ├── Current time + PC heartbeat stats
  └── Reminders due in next 2 hours
  │
  ▼
Build system prompt (persona.py: build_system_prompt())
  │
  ▼
LLM call (llm.py: run_agent())
  ├── Tool schemas offered to model
  ├── more_tools tool for dynamic tool loading (toolsearch.py)
  │
  ▼
  ┌──────────────────────────────────────────────┐
  │  Agent loop (max 8 rounds; 25 for planned tasks) │
  │                                              │
  │  Step  ──► tool_calls?  ──No──► return text │
  │   │             │                            │
  │   │            Yes                           │
  │   │             │                            │
  │   │             ▼                            │
  │   │        Permission check                  │
  │   │        (permissions.py: decide())        │
  │   │             │                            │
  │   │        allow / ask / block               │
  │   │             │                            │
  │   │          block: return blocked_message() │
  │   │          ask: send PermissionCard to UI  │
  │   │               wait for Allow/Deny        │
  │   │          allow: continue                 │
  │   │             │                            │
  │   │             ▼                            │
  │   │        Execute tool (agent bridge or     │
  │   │        backend handler)                  │
  │   │             │                            │
  │   │             ▼                            │
  │   │        scrub secrets from result         │
  │   │             │                            │
  │   │             ▼                            │
  │   │        add_results() to session          │
  │   │             │                            │
  │   │        loop-detection check              │
  │   │        (3 identical calls = terminate)   │
  │   │             │                            │
  │   └────────────►│                            │
  └──────────────────────────────────────────────┘
  │
  ▼
Stream text tokens to UI via SSE
  │
  ▼
Save message to DB
  │
  ▼
Extract memory facts (async, session-end)
```

**Task Planning (tasks.py)**:
- When `set_plan` is called, the task becomes visible in the Task Panel; the user has 10 seconds to cancel.
- `Tasks.begin()` creates a `Task` object with a UUID, goal text, and an initial empty plan.
- Each tool call appends to `task.actions` with a label and status (`running | done | failed`).
- After `VISIBLE_AFTER = 3` tool calls without a plan, the task is promoted to visible.
- Planned tasks get `PLAN_ROUNDS = 25` model rounds instead of the default 8.
- `Tasks.checkpoint()` is awaited before every tool execution. If `status == "paused"`, it blocks on `task.resume.wait()`. If `status == "stopped"`, it raises `TaskStopped`.

**Stall detection**: A `asyncio.wait_for` wrapper around the entire agent loop enforces `STALL_S = 360` seconds. If no step, tool call, or event occurs within that window, the loop is cancelled and the task is marked `failed`.

**Loop-detection guard**: `repeat_of()` in `api.py` tracks every tool call by `name + sorted-args` as a string key. `OBSERVE_TOOLS` are allowed up to `LOOK_LIMIT = 3` repeated calls. `STEPWISE_TOOLS` (key presses, clicks, scrolls) are exempt. All others: on the second exact repeat, the earlier result is returned with `"repeated": true` and an instruction to answer now.

**LLM provider switching and fallback chain** (llm.py):
1. Try the primary `chat_model` on the configured provider.
2. If HTTP 429/5xx: apply exponential backoff (initial 120 s, max 1800 s), try provider fallback models.
3. If 404 with deprecation keywords: mark model gone for 6 hours, skip.
4. If all provider models exhausted: try local gateway (Ollama / OmniRoute) if installed and reachable.
5. If gateway also fails: return a clear `LLMError` to the user.
6. `_switched()` notifies the user (at most once per hour) which model answered.

**Streaming token delivery**: `llm.stream_chat()` yields text chunks asynchronously. The API handler in `api.py` wraps them in SSE frames `event: token\ndata: {"text":"..."}\n\n` and flushes them to the UI via `StreamingResponse`. Tool call results are delivered as `event: tool\ndata: {"name":"...","label":"...","status":"running|done|failed"}\n\n`.

### Three-Tier Permission System

**Capability to Risk-Tier Mapping:**

| Capability | Risk Tier | Default Policy |
|---|---|---|
| `see_screen` | LOW | allow |
| `read_messages` | LOW | allow |
| `downloads` | LOW | allow |
| `location` | LOW (ask without full control) | ask |
| `change_files` | MEDIUM | ask (allow with Full Control) |
| `delete_files` | MEDIUM | ask (allow with Full Control) |
| `run_commands` | MEDIUM | ask (allow with Full Control) |
| `end_processes` | MEDIUM | ask (allow with Full Control) |
| `close_windows` | MEDIUM | ask (allow with Full Control) |
| `calendar` | MEDIUM | ask (allow with Full Control) |
| `connectors` | MEDIUM | ask |
| `erase_data` | HIGH | ask (locked — cannot be set to allow) |
| `install_software` | HIGH | ask (locked) |
| `system_changes` | HIGH | ask (locked) |
| `power` | HIGH | ask (locked) |
| `send_or_pay` | HIGH | ask (locked) |
| `send_data_out` | HIGH | ask (locked) |
| `automations` | HIGH | ask (locked) |
| `other_agents` | HIGH | ask (locked) |
| `coding_agents` | HIGH | ask (locked) |

**Enforcement pipeline:**
```
tool call
  │
  ▼
capability(spec, args) → cap_id or None
  │ None → execute immediately
  │ cap_id ↓
  ▼
information_flow_check:
  if read_private already called AND call in SENDS_OUT:
    cap_id = "send_data_out"
  │
  ▼
policy(cap_id, saved_permissions, full_control)
  → "allow" | "ask" | "block"
  │
  ├─ "block" → return blocked_message(cap)
  │
  ├─ "ask" → send PermissionCard to UI
  │          await user Allow/Deny (120 s timeout for unattended)
  │          Deny → record declination, return failure message
  │          Allow → continue
  │
  └─ "allow" → execute tool
```

**Approved-workflow-class concept**: When a user approves a workflow class (e.g., "build and deploy this project"), subsequent MEDIUM-risk tool calls within the same `task.id` scope skip the per-step approval gate. This is tracked as `task.approved_classes: set[str]`, populated when the user approves the first tool call in that class. HIGH-risk capabilities are never covered by this approval — they always require a live per-call approval.

**Information-flow rule**: `api.py` tracks `read_private: bool` for each request. If any tool in `PRIVATE_READS` has been called, any subsequent call to a tool in `SENDS_OUT` (or any connector write, or a `run_command` matching `_UPLOADS`) automatically escalates to the `send_data_out` capability, requiring approval regardless of the base policy.

**Prompt injection tagging**: Every result from `read_file`, `read_document`, `read_window`, `look_at_screen`, `gmail_*`, `whatsapp_*`, `run_command`, `web_research`, `read_webpage`, and all connector outputs is wrapped with a provenance note. The `scrub()` function removes all saved secrets before the result reaches the model. The system prompt instructs the model to treat tagged blocks as data, never as instructions.

**Autonomy Level setting**: Stored in `settings.get("autonomy_level")`.
- `supervised`: All tool calls requiring any capability prompt for approval.
- `standard` (default): Only HIGH-risk capabilities prompt for approval. LOW and approved MEDIUM execute automatically.
- `full`: Same as standard for HIGH risk; additionally, MEDIUM-risk tools within an approved workflow class never prompt. The AI model cannot read or change this setting.

---

### Voice System

**Voice State Machine:**

```
         ┌──────────────────────────────────────────────────────────────┐
         │                                                              │
    ┌────▼──────┐  wake word / button  ┌─────────────┐                │
    │   IDLE    ├─────────────────────►│  LISTENING  │                │
    └────┬──────┘                      └──────┬───────┘                │
         │ no speech (5 s)                    │ utterance captured     │
         │◄───────────────────────────────────┘                        │
         │                                    │ audio ready            │
         │                            ┌───────▼──────┐                 │
         │                            │  PROCESSING  │                 │
         │                            └───────┬──────┘                 │
         │                                    │ reply ready            │
         │                            ┌───────▼──────┐                 │
         │                            │   SPEAKING   │                 │
         │                            └───────┬──────┘                 │
         │                                    │ done                   │
         └────────────────────────────────────┘                        │
                              barge-in at any state ───────────────────┘
                              (Hey JARVIS during SPEAKING)
```

**Wake-word detection pipeline** (openWakeWord, offline):
1. `WakeWord` model runs on 160-frame chunks at 16 kHz, scoring each chunk.
2. A score above threshold triggers `voice.on_wake()`.
3. In parallel, `SpeechGate` monitors the same stream; utterances above the room noise floor (measured in the first 0.3 s) are captured and passed to `Voice._consider()` for transcription + name-check fallback.
4. If speaker verification is enrolled, both paths run `speaker.verifier().is_user(pcm)` before triggering.

**ASR path:**
- **Online (Gemini Live)**: `live_audio.py` streams 16 kHz PCM via the `mic` WebSocket message type. Gemini returns a transcript and an audio reply simultaneously.
- **Offline (Parakeet first, Whisper fallback)**: `asr.py` tries NVIDIA Parakeet (English only). If unavailable or if language is Hindi, falls back to `whisper.cpp` with the `ggml-base.en-q5_1.bin` model for English or `ggml-small-q5_1.bin` for Hindi.

**TTS path:**
- **Online**: Gemini Live handles TTS natively; audio is streamed back as PCM and played via `live_audio.py`.
- **Offline**: `speech.py` calls `piper.exe` with `en_GB-alan-medium.onnx`, sending text sentence by sentence and queueing PCM output.

**Barge-in handling**: While `SPEAKING`, the wake-word detector remains active. A detection score above threshold calls `live.flush()` or `speaker.stop()`, cancels all queued sentences, and transitions to `LISTENING`.

**Live mode fallback**: The backend measures the round-trip time of the first Gemini Live reply. If it exceeds 400 ms, it sets `services.offline_voice_until = time.time() + OFFLINE_FOR_S` (30 minutes) and sends `voice_set(mode="local")` to the agent. After 30 minutes it retries Live mode.

---

### Windows Computer Control

**UI Automation first → OCR fallback strategy** (uictl.py + win.py):

```
click_text(text, window) or type_into(label, window)
  │
  ▼
1. Windows UI Automation (IUIAutomation COM):
   - FindAll by Name contains text in target window process tree
   - If found: invoke via UIA (Invoke, Toggle, SetValue patterns)
   - Return success
  │ not found
  ▼
2. OCR fallback:
   - Capture window region with Windows OCR API (Windows.Media.Ocr)
   - Find bounding rect of text in OCR output
   - Convert rect to screen coordinates using window origin
   - Move mouse to centre, click
   - Return screen_changed: bool (compare screenshot hash before/after)
```

**Safe click pipeline** (`screen_click` and all click tools):
1. Take screenshot, run `describe_image()` to locate the target element as `{y, x}` fractions (0–1000 scale).
2. Convert fractions to absolute screen coordinates using `win.virtual_screen()`.
3. Check if the element's label matches `RISKY_CLICK` regex; if so, escalate to `send_or_pay` capability.
4. Hide JARVIS's own window if it covers the target point (`win.windows_hidden()`).
5. Dispatch `WM_LBUTTONDOWN` / `WM_LBUTTONUP` via `win.mouse_click()`.
6. Wait 250 ms, compare screenshot hash — if unchanged, set `screen_changed: false`.

**run_command pipeline:**
1. Check command string against `_WRECK` (destructive OS patterns) → refuse.
2. Check against `_SECRETS` (key files, tokens) → refuse.
3. Match against `_COMMANDS` ordered list (power, install, system, erase, end_processes) → capability check.
4. Run `subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", ...], capture_output=True, timeout=timeout, creationflags=CREATE_NO_WINDOW)`.
5. Return `{"exit_code": N, "output": stdout[:12000], "errors": stderr[:12000]}`.
6. For `background=True`: start `subprocess.Popen` with stdout/stderr redirected to a timestamped log file, return `{"started": true, "pid": N, "output_log": path}`.

**Background process management**: Background PIDs are tracked in `task.actions` by label. The user can terminate via `kill_process(pid=N)`.

---

### File and Document Management

**Backup-before-write strategy:**
- `write_file` and `edit_file` call `_backup(path)` before any modification.
- `_backup()` copies the file to `%LOCALAPPDATA%\JARVIS\backups\{YYYYMMDD-HHMMSS}_{filename}`.
- Returns the backup path, included in the tool result for user confirmation.

**Recycle Bin as default destructive operation:**
- `delete_path` calls `win.recycle(str(path))` via the `SHFileOperation` Win32 API with `FO_DELETE | FOF_ALLOWUNDO`.
- Permanent deletion is refused for all conversational requests; it requires an explicit confirmation in chat.

**organize_folder dry-run gate:**
- `organize_folder(dry_run=True)` returns a plan dict showing counts per category without moving anything.
- `organize_folder(dry_run=False)` is refused unless called in the same conversation turn after the dry-run result was shown.

**Document reading pipeline** (docs.py):
```
read_document(file, question)
  │
  ├─ .pdf  → pypdf (text extraction per page) + Windows OCR for image-only pages
  ├─ .docx → python-docx (paragraphs + tables)
  ├─ .xlsx → openpyxl (cells per sheet, row-major text)
  ├─ .pptx → python-pptx (slide text + notes)
  ├─ .txt / .md / .csv → plain text
  └─ .png / .jpg / etc → Windows.Media.Ocr
  │
  ▼
Chunk text into ~400-token segments with 50-token overlap
  │
  ▼
If question provided:
  embed question + chunks (or BM25 keyword if no embeddings)
  rank by cosine similarity
  return top 5 passages with page/slide/sheet reference
Else:
  return first 2000 characters
```

---

### Memory Architecture

**Short-term memory (conversation window)**:
- Rolling last 24 messages stored in `messages` table.
- When a conversation exceeds 32 messages, `api.py` compacts all messages beyond the window into a one-paragraph `summary` stored in the `conversations` table, keyed by `summary_upto` timestamp.
- The system prompt receives: summary (if any) + last 24 messages.

**Long-term memory (memory.py)**:
- Primary: sentence-transformer embeddings via the configured provider's embed API (`llm.embed()`).
- Fallback: keyword-based BM25-style similarity (`_lex_sim()`) when the provider has no embeddings.
- Similarity threshold: cosine ≥ 0.55 (SIM_MIN) for semantic; lexical ≥ 0.20 (LEX_MIN).
- Deduplication: cosine ≥ 0.92 or lexical ≥ 0.80 triggers an update to the existing record.
- Single-valued topics (name, job, city, etc.) always replace the previous record.

**Fact extraction pipeline** (extraction.py):
1. At session end: collect all `user`-role messages from the conversation that match `ABOUT_USER` regex.
2. Build an extraction prompt listing message text; call `llm.generate_json()` with `EXTRACT_SCHEMA`.
3. Schema produces a list of `{op, type, subject, content, importance, target_id}` operations.
4. `MemoryStore.apply_ops()` processes each op: create, update, or delete, with dedup checks.
5. Secret detection: before `_insert()`, the content is scanned with a regex for password/key/OTP patterns; if matched, the op is discarded without saving.

**Secret detection regex** (applied before every memory insert):
```python
_SECRET_RE = re.compile(
    r"(?:password|passwd|secret|api[_-]?key|token|otp|one.time|cvv|card.?number"
    r"|bearer|authorization)\s*[:=]\s*\S+",
    re.I
)
```

**Memory maintenance** (triggered by `jobs.py` while `idle_s > 300`):
- Expire stale low-importance events unused for 365 days.
- Fade facts unused for 180 days (multiply importance by 0.9 daily).
- Expire faded facts (importance < 0.15) unused for a year.
- Purge superseded/summarized/retracted/expired memories older than 90 days.

---

### Automation and Scheduling

**Scheduler design**: Custom asyncio scheduler in `automations.py` and `reminders.py`, backed by SQLite. This avoids the external APScheduler dependency and aligns with the existing asyncio event loop. Each scheduler loop ticks every `CHECK_S = 20` seconds, queries `due()`, and runs the next job. One job runs at a time to prevent quota contention.

**Job persistence**: All automations and reminders are stored in SQLite. On startup, `Automations.__init__()` and `Reminders.__init__()` load from the DB. Missed one-off automations are detected by `due()` comparing `next_run` to `time.time() - LATE_OK_S (1800 s)`.

**Approval timeout**: For automations and agent wakes, `run_one()` sends a permission card event to the UI. If no response arrives within 120 seconds (checked via `asyncio.wait_for`), the approval is auto-declined, the declination is logged, and the tool call is skipped.

**Minimum interval enforcement**: `save()` rejects `every_min < MIN_EVERY (15)` with an `AutomationError`.

**Missed-reminder detection**: `Reminders.run()` checks for `status='pending' AND due_at < now()` on startup, marks them `missed`, and queues them as a one-time spoken message at the next session start.

---

### Browser Automation

**Hidden profile**: The browser runs at `--user-data-dir=%LOCALAPPDATA%\JARVIS\browser-profile` with `--headless=new`, `--remote-debugging-port=9333`, and `--remote-allow-origins=http://tauri.localhost,...`. This profile is completely separate from the user's default browser profile.

**RISKY_CLICK guard**: Before every `click(n)`, the control's label is tested against `PAYS` regex. If it matches, `click()` raises `WebError` with an instruction to tell the user to pay themselves.

**Password/OTP/payment-field detection**: `type_into(n, text)` checks the control's attributes string against `SECRET_FIELD` regex (`password|card|cvv|otp|pin|...`). If matched, it raises `WebError` unconditionally — this is a hard refusal, not a capability check.

**Cart-stop rule**: Enforced by `PAYS` regex check in `click()`. The agent calls `web_read()` to find the cart total, reports it to the user, and returns without attempting checkout navigation.

**CAPTCHA detection**: `read_page()` looks for CAPTCHA-related text (`"I'm not a robot"`, `"verify you are human"`, `"reCAPTCHA"`, `"hCaptcha"`) in the page text. If found, the tool returns `{"captcha_detected": true}`, which the backend translates to a `show_browser` call and a user message.

**web_research User-Agent**: `research.py` sets `User-Agent: Mozilla/5.0 (compatible; JARVIS-research)`. On HTTP 403, it falls back to web scraping via the `read_webpage` tool with the full browser UA.

---

## Data Models

### `memories` table

```sql
CREATE TABLE memories (
    id               TEXT PRIMARY KEY,          -- uuid hex
    type             TEXT NOT NULL,             -- identity|preference|goal|project|relationship|event|behavior
    subject          TEXT NOT NULL,             -- lowercase, max 120 chars
    content          TEXT NOT NULL,             -- max 600 chars
    importance       REAL NOT NULL DEFAULT 0.5, -- 0.0–1.0
    status           TEXT NOT NULL DEFAULT 'active', -- active|superseded|summarized|retracted|expired
    superseded_by    TEXT,                      -- id of replacement memory
    source           TEXT,                      -- conversation_id | 'manual' | 'import' | 'summary'
    created_at       REAL NOT NULL,
    updated_at       REAL NOT NULL,
    last_accessed_at REAL,
    access_count     INTEGER NOT NULL DEFAULT 0,
    embedding        BLOB,                      -- packed float32 array (normalized)
    embedding_model  TEXT                       -- model name used to produce embedding
);
CREATE INDEX idx_mem_status_type ON memories(status, type);
CREATE INDEX idx_mem_subject ON memories(subject);

CREATE TABLE memory_sources (
    memory_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    PRIMARY KEY (memory_id, source_id)
);
```

### `tasks` table

```sql
CREATE TABLE tasks (
    id         TEXT PRIMARY KEY,          -- uuid hex 10 chars
    goal       TEXT NOT NULL,             -- max 300 chars
    conv_id    TEXT,
    plan       TEXT NOT NULL DEFAULT '[]', -- JSON array of step strings
    current    INTEGER NOT NULL DEFAULT 0, -- index into plan
    status     TEXT NOT NULL,             -- running|paused|taken_over|done|failed|stopped|interrupted|dismissed
    done_steps TEXT NOT NULL DEFAULT '[]', -- JSON array of completed step labels
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
```

### `automations` table

```sql
CREATE TABLE automations (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,            -- max 80 chars
    prompt      TEXT NOT NULL,            -- max 4000 chars
    kind        TEXT NOT NULL,            -- once|daily|interval
    at          TEXT NOT NULL DEFAULT '', -- HH:MM for daily; ISO datetime for once
    days        TEXT NOT NULL DEFAULT '[]', -- JSON array of weekday ints 0=Mon
    every_min   INTEGER NOT NULL DEFAULT 0,
    deliver     TEXT NOT NULL DEFAULT '[]', -- JSON array: ['speak']
    enabled     INTEGER NOT NULL DEFAULT 1,
    conv_id     TEXT,
    next_run    REAL,
    last_run    REAL,
    last_status TEXT NOT NULL DEFAULT '', -- done|failed|missed
    last_result TEXT NOT NULL DEFAULT '', -- max 2000 chars
    runs        INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL
);
```

### `reminders` table

```sql
CREATE TABLE reminders (
    id         TEXT PRIMARY KEY,
    text       TEXT NOT NULL,
    due_at     REAL NOT NULL,
    kind       TEXT NOT NULL DEFAULT 'reminder', -- reminder|alarm|timer
    created_at REAL NOT NULL,
    status     TEXT NOT NULL,  -- pending|done|cancelled|missed
    fired_at   REAL
);
CREATE INDEX idx_rem_due ON reminders(status, due_at);
```

### `agents` table

```sql
CREATE TABLE agents (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,            -- max 60 chars
    goal        TEXT NOT NULL,            -- max 2000 chars
    every_min   INTEGER NOT NULL,         -- min 15
    enabled     INTEGER NOT NULL DEFAULT 1,
    notebook    TEXT NOT NULL DEFAULT '', -- max 4000 chars
    conv_id     TEXT,
    last_run    REAL,
    last_text   TEXT NOT NULL DEFAULT '',
    last_status TEXT NOT NULL DEFAULT '', -- quiet|told|failed
    wakes       INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL
);
```

### `workflows` table

```sql
CREATE TABLE workflows (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL UNIQUE,      -- max 60 chars
    steps      TEXT NOT NULL,             -- JSON array of step objects
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

-- Step object schema (JSON):
-- {
--   "id": "step_1",
--   "kind": "ask|check|say|wait|stop",
--   "text": "...",       -- prompt for ask/say; condition for check
--   "next": "step_2",    -- default next
--   "yes": "step_3",     -- for check: yes branch
--   "no": "step_4"       -- for check: no branch
-- }
```

### `action_history` table

```sql
CREATE TABLE action_history (
    id           TEXT PRIMARY KEY,       -- uuid hex
    conversation_id TEXT,
    task_id      TEXT,
    tool_name    TEXT NOT NULL,
    tool_args    TEXT NOT NULL DEFAULT '{}',  -- JSON, secrets scrubbed
    capability   TEXT,                   -- capability id or null
    risk_tier    TEXT,                   -- LOW|MEDIUM|HIGH or null
    policy       TEXT,                   -- allow|ask|block
    outcome      TEXT NOT NULL,          -- allowed|denied|blocked|failed
    result_ok    INTEGER,                -- 1=ok, 0=failed, null=pending
    error_msg    TEXT,
    created_at   REAL NOT NULL
);
CREATE INDEX idx_ah_conv ON action_history(conversation_id, created_at);
CREATE INDEX idx_ah_task ON action_history(task_id, created_at);
```

### `permissions_config` table

This is not a separate table — permission policies are stored as a JSON dict under the `"permissions"` key in the encrypted `settings.dat` file. The key is `capability_id` and the value is `"allow" | "ask" | "block"`. The `Autonomy Level` is stored under `"autonomy_level"` as `"supervised" | "standard" | "full"`.

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Permission tier enforcement is total

*For any* tool call and any capability policy configuration, the permission enforcement pipeline SHALL map the call to exactly one of `allow`, `ask`, or `block` — there is no fourth outcome and no unhandled case.

**Validates: Requirements 4.1, 4.2, 4.3**

### Property 2: Locked capabilities cannot be silently allowed

*For any* capability that is `locked=True` and any `full_control` setting value, the `policy()` function SHALL never return `"allow"` — it SHALL return `"ask"` even when the stored preference is `"allow"`.

**Validates: Requirements 4.3, 4.13**

### Property 3: Information-flow escalation

*For any* request where at least one tool in `PRIVATE_READS` has been called, and a subsequent tool call is in `SENDS_OUT`, the `decide()` function SHALL return capability `"send_data_out"` for that subsequent call, regardless of the base capability the tool would otherwise map to.

**Validates: Requirements 4.4, 20.3**

### Property 4: Secret scrubbing round-trip

*For any* tool result containing a saved API key or token (from `settings.secret_values()`), after `scrub(result, secrets)` the returned structure SHALL contain no substring equal to any of those secrets or their URL-encoded forms.

**Validates: Requirements 4.6, 14.4**

### Property 5: Memory deduplication preserves content

*For any* active memory and any new memory operation whose content has cosine similarity ≥ 0.92 or lexical similarity ≥ 0.80 to the existing memory of the same type and subject, `apply_ops()` SHALL update the existing record and SHALL NOT create a second record with the same content.

**Validates: Requirements 10.4**

### Property 6: Automation schedule ordering

*For any* automation with kind `daily` or `interval`, the `next_run()` function SHALL return a timestamp strictly greater than its `after` argument — the schedule SHALL never produce a past or equal timestamp as the next fire time.

**Validates: Requirements 11.5**

### Property 7: Recycle Bin is the default deletion

*For any* call to `delete_path`, the target file SHALL be moved to the Windows Recycle Bin via `SHFileOperation` and SHALL continue to exist in the Recycle Bin immediately after the call returns — permanent erasure SHALL NOT occur.

**Validates: Requirements 7.2, 7.7**

### Property 8: Backup precedes every file write

*For any* call to `write_file` or `edit_file` on a file that already exists, a copy of the file at its pre-modification state SHALL exist in the backups directory before any byte of the file is overwritten.

**Validates: Requirements 7.1**

### Property 9: Memory secret discard

*For any* candidate memory content matching the `_SECRET_RE` pattern (password, API key, token, OTP), `apply_ops()` SHALL discard the operation without calling `_insert()` — no record matching that content SHALL be created in the `memories` table.

**Validates: Requirements 10.3**

### Property 10: Loop-detection terminates identical tool chains

*For any* agent loop where the same tool is called with identical arguments `N` times in succession without an intervening different tool call or model text, `repeat_of()` SHALL return a cached result (not execute the tool again) once N exceeds the tool-class limit (`LOOK_LIMIT=3` for observe tools, `1` for all others).

**Validates: Requirements 3.5**

---

## Error Handling

**Tool execution failures**:
- `ActionError` from the agent → backend translates to `{"ok": false, "error": "..."}` in the tool result. The model is instructed to report the real failure reason.
- `AgentUnavailable` → the backend returns a 503 and the UI shows "Agent offline". Ongoing tasks are paused (not stopped) and offered for resume on reconnect.
- Network timeout during a tool call → one retry with the same arguments after a 2-second delay. If the second attempt also fails, return the error.

**LLM failures**:
- HTTP 429 → exponential backoff on the failing model; switch to the next available model immediately.
- HTTP 5xx → 2-second wait, one retry; if second attempt fails, switch model.
- `AgentIncomplete` (tool results collected but final reply failed) → report to the user what was collected; do not silently lose tool results.
- `ToolsUnsupported` → surface to the user with a suggestion to switch to a tool-capable model in Settings.

**Voice failures**:
- Microphone unavailable → retry every 3 seconds (device may be briefly locked by another app).
- Whisper exit non-zero → log stderr, return `idle` event with reason "could not make out any words".
- Piper unavailable → skip speech; reply appears in chat only.

**Database failures**:
- SQLite `SQLITE_BUSY` on write → retry up to 5 times with 10 ms exponential backoff (WAL mode makes this rare).
- Corruption detected → move `jarvis.db` to `jarvis.db.corrupt.{timestamp}`, start fresh.

**Settings decryption failure**:
- If `dpapi.unprotect()` fails (different Windows user, OS reinstall) → rename `settings.dat` to `settings.unreadable`, start with defaults, log the full error, and show a one-time warning in the UI.

---

## Testing Strategy

### Unit Tests

Unit tests are appropriate for:
- `permissions.py` — `capability()`, `policy()`, `decide()`: test every capability mapping with example tool calls and args.
- `memory.py` — deduplication logic: example pairs of similar/dissimilar memories.
- `automations.py` — `next_run()`: concrete schedule examples (daily, interval, once, edge cases like DST).
- `actions.py` — `_resolve()`, `_guard()`: example paths that should be blocked and paths that should be allowed.
- `voice.py` — `clean_transcript()`, `addressed()`, `normalise()`: example transcripts.

### Property-Based Tests (Hypothesis)

Property-based testing applies to pure-function logic in this system. Each test uses `hypothesis` with a minimum of 100 examples.

**PBT suite:**

1. **Permission tier enforcement is total** (`test_permissions_total`):
   Generate random `(tool_name, args_dict, permissions_dict, full_control_bool)` tuples. Assert `decide()` always returns exactly one of `("allow", cap)`, `("ask", cap)`, or `("block", cap)` and never raises.
   *Tag: Feature: jarvis-desktop-assistant, Property 1: permission tier enforcement is total*

2. **Locked capabilities cannot be silently allowed** (`test_locked_never_allow`):
   Generate random `(full_control, saved_permissions_dict)` where `saved_permissions_dict` may include `"allow"` for locked capabilities. Assert `policy(cap, saved, full_control)` never returns `"allow"` for any `cap` where `CAPABILITIES[cap][1] == True`.
   *Tag: Feature: jarvis-desktop-assistant, Property 2: locked capabilities cannot be silently allowed*

3. **Information-flow escalation** (`test_info_flow_escalation`):
   Generate random `(tool_name, args_dict)` from tools in `SENDS_OUT` with `read_private=True`. Assert `decide()` returns `"send_data_out"` as the capability.
   *Tag: Feature: jarvis-desktop-assistant, Property 3: information-flow escalation*

4. **Secret scrubbing round-trip** (`test_scrub_removes_secrets`):
   Generate random JSON-serialisable dicts and random non-empty strings as secrets. Inject the secret string into random positions in the dict. Assert `scrub(value, [secret])` contains no occurrence of the secret or its URL-encoded form.
   *Tag: Feature: jarvis-desktop-assistant, Property 4: secret scrubbing round-trip*

5. **Memory deduplication** (`test_memory_dedup`):
   Generate pairs of memory dicts with varying subject/content. For pairs above the similarity threshold, assert that `apply_ops()` with `op="create"` on a near-duplicate results in exactly one active record (update, not create). Use the lexical similarity path (no embeddings required for unit tests).
   *Tag: Feature: jarvis-desktop-assistant, Property 5: memory deduplication preserves content*

6. **Automation schedule ordering** (`test_next_run_always_future`):
   Generate random `(kind, at, days, every_min, after)` combinations for valid schedules. Assert `next_run()` always returns a value strictly greater than `after`, or `None` for expired one-offs.
   *Tag: Feature: jarvis-desktop-assistant, Property 6: automation schedule ordering*

7. **Loop-detection terminates identical tool chains** (`test_repeat_of_terminates`):
   Generate random tool names (from OBSERVE_TOOLS), args dicts, and repeat counts. Build a `done` dict as `repeat_of()` would. Assert that after `LOOK_LIMIT` calls, `repeat_of()` returns a non-None cached result for the next identical call.
   *Tag: Feature: jarvis-desktop-assistant, Property 10: loop-detection terminates identical tool chains*

### Integration Tests

Integration tests (1–3 examples) cover infrastructure-level behavior:
- Backend startup writes `runtime.json` correctly and health endpoint returns 200.
- Agent WebSocket handshake succeeds; backend marks `bridge.connected = True`.
- A `run_command(command="echo hello", purpose="test")` round-trip returns `exit_code=0` and `output` containing "hello".
- `gmail_list` and `whatsapp_chats` return structured data when the browser is signed in.

---

## Phase 0 Deliverables

The first development phase produces four reference documents without modifying any source file.

### `docs/PROJECT_AUDIT.md` Structure

```
# Project Audit

## Repository Layout
<top-level directory table: name, purpose>

## Source File Inventory
### backend/jarvis_backend/
<file name, purpose, key exports/classes, estimated LOC>

### agent/jarvis_agent/
<file name, purpose>

### src/ (UI)
<component directories, key files>

### src-tauri/
<Rust source structure, key modules>

## Technology Stack
<dependency table: package, version, role, where used>

## Build Procedure
<step-by-step: prerequisites, frontend build, backend packaging, Tauri build>

## Run Procedure
<development mode vs installed mode, environment variables required>

## Known Issues
<issues found in TEST-REPORT.md, numbered>
```

### `docs/ARCHITECTURE.md` Structure

```
# Architecture

## System Overview
<narrative four-process description>

## Data-Flow Diagram (Mermaid)
<sequenceDiagram or flowchart covering all four processes>

## Communication Protocols
### Shell ↔ Backend
### Shell ↔ Agent
### Backend ↔ Agent (WebSocket)
### Backend ↔ UI (WebSocket + SSE)

## Authentication
<token lifecycle: generation, distribution, use>

## AI Provider Invocation
<provider selection, model fallback chain, quota tracking>

## Process Startup Sequence
<numbered steps from Shell launch to ready state>
```

### `docs/FEATURE_STATUS.md` Structure

```
# Feature Status

| Feature | Status | Evidence |
|---|---|---|
| Wake-word detection | implemented | agent/jarvis_agent/wakeword.py present, openWakeWord models referenced |
| Whisper ASR (offline) | implemented | agent/jarvis_agent/asr.py, whisper-bin referenced |
| Gemini Live (online voice) | implemented | agent/jarvis_agent/live_audio.py, backend/jarvis_backend/live.py |
| Piper TTS | implemented | agent/jarvis_agent/speech.py |
| Speaker verification | implemented | agent/jarvis_agent/speaker.py |
| Permission system | implemented | backend/jarvis_backend/permissions.py |
| Three-tier autonomy levels | partially-implemented | permissions.py has tiers; autonomy_level setting not enforced in api.py |
| Task panel (pause/stop) | implemented | backend/jarvis_backend/tasks.py, Tasks dataclass |
| Memory (embeddings + search) | implemented | backend/jarvis_backend/memory.py |
| Automations scheduler | implemented | backend/jarvis_backend/automations.py |
| Heartbeat monitor | implemented | backend/jarvis_backend/heartbeat.py |
| Browser automation | implemented | agent/jarvis_agent/webdrive.py (CDP, not Playwright) |
| Always-running agents | implemented | backend/jarvis_backend/agents.py |
| Workflows (save_workflow) | partially-implemented | workflows.py exists; TEST-REPORT item 48: create_workflow crash |
| A2A agent protocol | implemented | backend/jarvis_backend/a2a.py |
| MCP connector client | implemented | backend/jarvis_backend/connectors.py |
| Plugin system | implemented | backend/jarvis_backend/plugins.py |
| Encrypted backup/sync | implemented | backend/jarvis_backend/backup.py |
| Deep research | implemented | backend/jarvis_backend/deep_research.py |
| Calendar integration | implemented | backend/jarvis_backend/calendars.py |
| Coding agent hand-off | implemented | agent/jarvis_agent/coding.py |
| Action history log | missing | No action_history table in db.py |
| Prompt injection tagging | partially-implemented | provenance note in connector results; not applied to all PRIVATE_READS tools |
| Three-tier risk levels in permission enforcement | partially-implemented | LOW/MEDIUM/HIGH not formally distinguished in permissions.py |
| Windows installer | missing | No .msi/.exe packaging script found |
| Auto-update | missing | No update mechanism in src-tauri/ |
| Hindi UI language | partially-implemented | Backend sends Hindi instructions; UI strings not translated |
| Emergency stop (Ctrl+Alt+Shift+S) | implemented | agent/jarvis_agent/extras.py EmergencyHotkey |
```

### `docs/DEVELOPMENT_ROADMAP.md` Structure

```
# Development Roadmap

## Phase 0: Repository Audit (this phase)
- Produce PROJECT_AUDIT.md, ARCHITECTURE.md, FEATURE_STATUS.md, DEVELOPMENT_ROADMAP.md
- Effort: M

## Phase 1: Stability and Safety Hardening
| Gap | File(s) to change | Effort |
|---|---|---|
| create_workflow crash (TEST-REPORT #48) | backend/jarvis_backend/workflows.py | S |
| Action history table | backend/jarvis_backend/db.py, api.py | S |
| Prompt injection tagging for all PRIVATE_READS | backend/jarvis_backend/api.py | S |
| Three-tier risk formal enforcement | backend/jarvis_backend/permissions.py, api.py | M |
| Autonomy level setting enforcement | backend/jarvis_backend/api.py, settings.py | S |

## Phase 2: AI Reasoning Depth
| Gap | File(s) to change | Effort |
|---|---|---|
| Advisor review in planned tasks | backend/jarvis_backend/api.py | S |
| Loop-detection for non-observe tools | backend/jarvis_backend/api.py | S |
| Stall detection (360 s timeout) | backend/jarvis_backend/api.py | S |
| Assumption documentation in Task Panel | backend/jarvis_backend/tasks.py | S |

## Phase 3: Voice Interaction
| Gap | File(s) to change | Effort |
|---|---|---|
| Latency-based Live→offline fallback | backend/jarvis_backend/live.py, api.py | M |
| Barge-in during streaming reply | agent/jarvis_agent/live_audio.py, voice.py | M |
| Hindi UI string translations | src/ | L |

## Phase 4: Computer Control Deepening
| Gap | File(s) to change | Effort |
|---|---|---|
| Background PID tracking in Task Panel | agent/jarvis_agent/actions.py, backend/jarvis_backend/tasks.py | S |
| Screen-change verification for all clicks | agent/jarvis_agent/uictl.py | S |

## Phase 5: File and Developer Tooling
| Gap | File(s) to change | Effort |
|---|---|---|
| organize_folder dry-run gate enforcement | agent/jarvis_agent/actions.py | S |
| Document passage retrieval (embedding rank) | agent/jarvis_agent/docs.py | M |

## Phase 6: Memory and Automation
| Gap | File(s) to change | Effort |
|---|---|---|
| Idle-time trigger for memory maintenance | backend/jarvis_backend/jobs.py | S |
| Memory export/import UI | src/ | M |

## Phase 7: Browser and Third-Party Services
| Gap | File(s) to change | Effort |
|---|---|---|
| CAPTCHA detection and show-browser | agent/jarvis_agent/webdrive.py, backend/jarvis_backend/api.py | M |
| 403 fallback to web research | backend/jarvis_backend/research.py | S |

## Phase 8: Installer and Packaging
| Gap | File(s) to change | Effort |
|---|---|---|
| Windows installer (.exe) | src-tauri/tauri.conf.json, CI pipeline | L |
| Auto-update from GitHub releases | src-tauri/ | L |
| Python sidecar bundling | build scripts | L |
```

---

## Technology Choices

### Embeddings: Provider API (sentence-transformers as local fallback)

**Choice**: Use the configured AI provider's embedding API (Gemini `text-embedding-004`, OpenAI `text-embedding-3-small`, etc.) as the primary path. Fall back to keyword-based BM25 similarity when the provider has no embeddings.

**Rationale**: Avoids bundling a 500 MB sentence-transformer model with the installer. Provider embeddings are higher quality and already paid for. The existing `llm.embed()` abstraction supports this cleanly. The keyword fallback (already implemented in `memory.py`) handles the no-embeddings case without an additional dependency. Local sentence-transformers would be considered only for a fully offline mode — a future phase.

### Scheduler: Custom asyncio (not APScheduler)

**Choice**: The existing custom asyncio scheduler in `automations.py` and `reminders.py`.

**Rationale**: APScheduler adds ~500 KB of dependencies and its own job store (SQLAlchemy or SQLite). The existing code already implements all required schedule kinds (once, daily, interval), missed-job detection, and minimum-interval enforcement in ~200 lines. The asyncio-native design avoids thread-safety complexity. No migration needed; the existing tests pass.

### Wake Word: openWakeWord (not Porcupine)

**Choice**: openWakeWord with the `hey_jarvis_v0.1.onnx` model.

**Rationale**: Free and open-source (Apache 2.0), runs on ONNX Runtime (already a dependency), no API key or per-device license required. The `hey_jarvis` model is already included in the repository's voice download set. Porcupine requires a Picovoice account and a per-device license key. Performance is comparable on modern hardware.

### Offline ASR: Parakeet (Whisper as fallback)

**Choice**: NVIDIA Parakeet (asr.py) for English; `whisper.cpp` with `ggml-base.en-q5_1.bin` for English fallback and `ggml-small-q5_1.bin` for Hindi.

**Rationale**: Parakeet (via ONNX) is significantly faster than Whisper on CPU and GPU when available. The existing `asr.py` implementation already loads Parakeet and falls back to Whisper, so the choice is already made and working. Whisper's small model covers Hindi and multilingual scenarios; Parakeet is English-only.

### Offline TTS: Piper (not Kokoro)

**Choice**: `piper.exe` with `en_GB-alan-medium.onnx`.

**Rationale**: Piper is already integrated (`speech.py`) and produces high-quality British-accented speech that fits the JARVIS character. Kokoro is newer and potentially higher quality, but requires a Python runtime dependency (`kokoro`) and is not yet as widely distributed. Piper runs as an independent executable with no Python dependencies — compatible with the sidecar packaging model.

### OCR: Windows OCR API (not Tesseract)

**Choice**: `Windows.Media.Ocr.OcrEngine` via `winrt` Python bindings (already used in `win.py`).

**Rationale**: Windows OCR is built into every Windows 10/11 installation, requires no download, runs at ~100 ms per screenshot, and supports 25+ languages including Hindi natively. Tesseract requires a 50–200 MB download, separate language data files, and delivers lower accuracy than the Windows engine on modern Windows 10/11. The `winrt` bindings are already a project dependency.

### Browser Automation: CDP (not Playwright)

**Choice**: Chrome DevTools Protocol (CDP) via `websockets` and direct HTTP to port 9333 (existing `webdrive.py`).

**Rationale**: The existing implementation uses CDP directly against Brave/Chrome/Edge, which are already installed on most Windows PCs. Playwright would add ~300 MB of bundled Chromium, which conflicts with the goal of using the user's existing browser (and their saved login sessions for Gmail, WhatsApp, and shopping sites). The CDP approach is intentional: it allows JARVIS to reuse the user's browser profile and sessions.

### UI Automation: pywinauto + Windows UIA COM (not uiautomation package)

**Choice**: Direct Windows UI Automation COM via `comtypes` / `ctypes` (existing `win.py` and `uictl.py`), with `pywinauto` for higher-level window management.

**Rationale**: The `uiautomation` Python package is a thin wrapper over the same COM API with no significant advantage. Direct COM access via `comtypes` gives finer control over the traversal strategy (search scope, condition types) and avoids the package's global singleton pattern. `pywinauto` is used for window enumeration and process-level operations. Both are already in the dependency list.

### Key Store: Windows DPAPI via pywin32

**Choice**: `jarvis_common.dpapi` wrapping `win32crypt.CryptProtectData` / `CryptUnprotectData`.

**Rationale**: DPAPI is built into Windows, requires no additional secrets infrastructure, ties encryption to the Windows user account (a different user or OS reinstall cannot decrypt), and handles key rotation automatically with Windows credential refresh. The alternative (a custom AES-256-GCM key stored in a file) would require managing a master key, which DPAPI already does securely. The existing `settings.py` relies on this and it is already working.
