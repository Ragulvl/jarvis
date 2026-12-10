# JARVIS Development Roadmap

> Generated: 2026-12-03
> Based on: Phase 0 Repository Audit — full source inspection of `backend/`, `agent/`, `src/`, `src-tauri/src/`, and `TEST-REPORT.md`

## Effort Scale
- **S** (Small): 1–4 hours of focused work
- **M** (Medium): 4–16 hours
- **L** (Large): 16+ hours

---

## Phase 0 — Repository Audit ✅ (current phase)

| Gap | Affected Files | Effort | Notes |
|-----|---------------|--------|-------|
| No `docs/DEVELOPMENT_ROADMAP.md` existed before this audit | *(none — this document is the deliverable)* | S | Phase 0 output |
| `TEST-REPORT.md` documents 8 bugs found during the Nov 2026 live test; all 8 were fixed and regression tests added | `backend/tests/test_found_bugs.py` | — | Already done; pinned by tests |
| `CLOSE_TO_TRAY = False` constant left as a named to-do in lib.rs — closing the main window quits the whole app instead of hiding to tray | `src-tauri/src/lib.rs` line 11 | S | Requires a settings flag and window-event wiring |
| README "Roadmap → Done" claims the installer is complete; `tauri.conf.json` only targets `nsis` with no signing config, no auto-update, and no bundled Python/Node runtime | `src-tauri/tauri.conf.json`, `setup/install-deps.ps1` | — | Logged under Phase 10 |
| Hindi i18n is partial: `i18n.ts` covers settings, Customize, and calendar strings but omits the System panel, task panel, Developer card, and plugin catalog strings | `src/i18n.ts`, `src/views/SystemPanel.tsx`, `src/views/TaskPanel.tsx`, `src/views/PluginsCard.tsx`, `src/views/DeveloperCard.tsx` | M | Logged under Phase 9 |

---

## Phase 1 — Stability and Reliability

| Gap | Affected Files | Effort | Notes |
|-----|---------------|--------|-------|
| `CLOSE_TO_TRAY = False` — the app exits completely on window close instead of hiding to the system tray; the supervisor and backend die with it | `src-tauri/src/lib.rs` (line 11), `src-tauri/src/supervisor.rs` | S | Flip the constant and wire the settings toggle; supervisor.rs already handles shutdown cleanly |
| No port-conflict guard before binding: supervisor picks a free port via `pick_port()` but the error on `1420` (the Vite dev port) is handled only by a README table entry, not in code | `src-tauri/src/supervisor.rs` (`pick_port`, `start_backend`) | S | Should retry or report a user-readable error when 1420 is already claimed |
| Supervisor restart budget (`within_budget`) limits to 3 restarts per 5 minutes but does not surface a persistent failure to the UI beyond setting `status.overall = "error"` — the user gets no actionable guidance | `src-tauri/src/supervisor.rs` (`within_budget`, `run`), `src/views/SystemPanel.tsx` | M | Add a "Service crashed repeatedly — click to view log" notice to SystemPanel |
| No token rotation: the backend token is generated once at start (`_write_runtime`) and never refreshed; a leaked log file would give indefinite access until restart | `backend/jarvis_backend/main.py` (`_write_runtime`), `src-tauri/src/supervisor.rs` (`read_runtime`) | M | Rotate the token on each restart; the supervisor already re-reads the runtime file |
| `AgentBridge.heartbeat_age` timeout is 15 s; the agent's heartbeat interval is not documented in code and could silently drift apart — the backend shows the agent as disconnected during a heavy OS operation | `backend/jarvis_backend/bridge.py` (`HEARTBEAT_TIMEOUT_S`), `agent/jarvis_agent/__main__.py` | S | Make the heartbeat interval and timeout a shared constant; add hysteresis before declaring disconnected |
| When the backend restarts mid-conversation, in-flight SSE streams to the React UI are dropped silently; the UI shows a spinner forever | `backend/jarvis_backend/api.py` (SSE routes), `src/api.ts`, `src/views/ChatView.tsx` | M | Detect the stream drop in `api.ts` and surface a "Connection lost — retry?" prompt |
| The supervisor uses fixed paths for `backend/__main__.py` and `agent/__main__.py`; if the Python venv is missing or corrupt the error is buried in a log file | `src-tauri/src/supervisor.rs` (`launch_for`, `start_backend`, `spawn_agent`) | S | Check venv existence before launching; emit a user-visible "Run setup/install-deps.ps1" message |
| Loop-detection (`repeat_of`) correctly stops identical tool calls, but the watchdog that stops a stalled run is configured in `api.py`'s `run_agent` call with no exposed tuning; long file operations (organize_folder, delete) legitimately exceed the default timeout | `backend/jarvis_backend/api.py` (`run_agent`), `backend/jarvis_backend/llm.py` (`FIRST_RESPONSE_TIMEOUT_S`) | S | Expose a per-tool timeout override; file-operation tools should declare an expected-long flag |

---

## Phase 2 — AI Core

| Gap | Affected Files | Effort | Notes |
|-----|---------------|--------|-------|
| `ToolSession.portable = False` on the Gemini provider means a mid-session model switch (rate limit on Gemini Flash during a long task) drops the conversation history | `backend/jarvis_backend/providers/base.py` (`portable`), `backend/jarvis_backend/llm.py` (`_first_success`) | M | Convert Gemini thought signatures to plain text before switch; set portable=True once safe |
| Context compaction (`maybe_summarize`) runs as a background job and uses the same `generate_json` path as foreground requests; under a free-tier quota it can exhaust the daily budget silently | `backend/jarvis_backend/memory.py` (`maybe_summarize`), `backend/jarvis_backend/jobs.py` | M | Count compaction tokens against a separate budget or run it only on the utility (smaller) model |
| Advisor model review (`advise`) is called every few steps on long tasks but `pick_advisor` defaults to the same model as chat; on providers with one model there is no actual second opinion | `backend/jarvis_backend/llm.py` (`advise`, `_utility_candidates`), `backend/jarvis_backend/providers/base.py` (`pick_advisor`) | S | Fall back to a cheaper/smaller model for advisor; document the two-model pattern |
| Embedding fallback for Claude (keyword search via `_lex_sim`) produces relevance scores on a different scale than vector cosine; mixed-provider setups produce inconsistent memory recall | `backend/jarvis_backend/memory.py` (`search`, `_lex_sim`), `backend/jarvis_backend/llm.py` (`can_embed`) | M | Normalize keyword and vector scores; consider routing embeddings to OpenAI even when Claude is the chat model |
| `stream_chat` has no end-to-end test with a real streaming SSE client; the only tests mock the provider | `backend/tests/test_api.py`, `backend/jarvis_backend/providers/` | M | Add an integration test using an in-process ASGI client and a stub provider that streams chunks |
| `generate_json` retries on `ProviderError` but not on malformed JSON from `parse_json_loose`; a one-off bad JSON response from a model terminates the request | `backend/jarvis_backend/providers/base.py` (`parse_json_loose`), `backend/jarvis_backend/providers/anthropic.py`, `backend/jarvis_backend/providers/gemini.py` | S | Add one retry with a corrective prompt ("you returned invalid JSON; return only the JSON object") |
| `toolsearch.select` returns a fixed core plus up to 12 matched extras; Gemini Live gets all ~70 tools because the tool list is fixed at session open — adding new tools to `tools.py` bloats every Live session | `backend/jarvis_backend/toolsearch.py` (`select`), `backend/jarvis_backend/live.py` (`_config`) | M | Filter Live tools to the same core + matched set; refresh on session events |

---

## Phase 3 — Permission System

| Gap | Affected Files | Effort | Notes |
|-----|---------------|--------|-------|
| `permissions.decide` enforces Allow/Ask/Block but there is no audit log of approved or declined actions persisted to the database; the user cannot review what JARVIS did without reading log files | `backend/jarvis_backend/permissions.py`, `backend/jarvis_backend/db.py`, `backend/jarvis_backend/api.py` | M | Add an `action_history` table (tool, args summary, decision, timestamp) and expose it in the System panel |
| Re-asking after a declined action (TEST-REPORT bug #4, test 49) was fixed for workflow saves but the fix only guards `create_workflow`; a declined `run_command` or `power` can be re-proposed on the next AI step if the model rephrases the request | `backend/jarvis_backend/api.py` (`repeat_of`, `call_key`), `backend/jarvis_backend/permissions.py` | M | Record declined capability+args hash in the session; block the same capability from being re-asked until the conversation turn ends |
| The `locked` capability list (actions that can never be silently allowed) is checked in `decide` but `overview` returns all capabilities; the UI `PermissionsCard.tsx` correctly disables the Allow radio for locked items but only visually — the API accepts `{"permissions": {"install_software": "allow"}}` and stores it, then `decide` overrides it; a confused settings state can persist | `backend/jarvis_backend/permissions.py` (`policy`), `backend/jarvis_backend/api.py` (settings endpoint), `src/views/PermissionsCard.tsx` | S | Reject locked-capability Allow writes in the settings endpoint, not just in the UI |
| Prompt-injection guard marks external content as data, but the check is done in the persona system prompt text, not enforced in code; a tool result that itself contains the string `[[jarvis:dynamic]]` could confuse the prompt-splitting logic | `backend/jarvis_backend/providers/base.py` (`DYNAMIC_MARK`, `split_system`), `backend/jarvis_backend/api.py` | S | Sanitize tool results to strip the `DYNAMIC_MARK` sentinel before inserting them into the message history |
| Key scrubbing (`scrub`) uses a simple string-replace on the JSON-serialized result; a key that appears as a substring of a URL or base64 blob may be missed or cause invalid JSON | `backend/jarvis_backend/api.py` (`scrub`) | M | Tokenize the JSON tree and replace exact string values, not substrings |
| There is no per-connector permission scope; all connectors share the same "connector" capability; a malicious connector tool could request the same permissions as a local file action | `backend/jarvis_backend/connectors.py`, `backend/jarvis_backend/permissions.py` | L | Add per-connector Allow/Ask/Block and scope connector tools to a narrower capability class |

---

## Phase 4 — Voice Interaction

| Gap | Affected Files | Effort | Notes |
|-----|---------------|--------|-------|
| Voice setup requires 7–9 manual file downloads into a specific folder path; there is no in-app download helper or progress indicator | `agent/jarvis_agent/voice.py` (`prepare`), `agent/jarvis_agent/asr.py` (`model_dir`), `src/views/SettingsView.tsx` | L | Add a voice-setup wizard in SettingsView that fetches and verifies model files with progress feedback |
| The offline voice state machine (`Voice._wake_loop`, `_consider`) runs entirely in threads; a crash in the wake loop silently stops wake-word detection with no recovery or user notification | `agent/jarvis_agent/voice.py` (`_wake_loop`, `_consider`) | M | Wrap the loop in a supervisor thread that restarts it and emits a voice event on failure |
| Barge-in during Gemini Live (`LiveVoice.barge`) is wired but the wake-word thread and the live session run independently; if wake-word fires while the live session is reconnecting, the event is lost | `agent/jarvis_agent/live_audio.py`, `agent/jarvis_agent/voice.py` (`on_wake`), `backend/jarvis_backend/live.py` | M | Serialize barge-in through a queue with a timeout; log dropped barge-ins |
| `SpeechGate` (live voice) uses a 1.2 s `JUDGE_S` window to decide if audio is from the user; on a slow CPU with high load, the 40 ms mic frames may accumulate and delay the decision beyond the window | `agent/jarvis_agent/live_audio.py` (`VoiceGate.JUDGE_S`) | S | Make JUDGE_S adaptive based on measured frame latency; cap the held buffer |
| `asr.py` falls back silently to Whisper when Parakeet cannot load; the user sees no indication of which ASR model is active in the voice settings UI | `agent/jarvis_agent/asr.py` (`status`), `src/views/SettingsView.tsx` | S | Surface `asr.status()` in the voice settings card next to the wake-word status |
| Hindi offline voice requires a separate `ggml-small-q5_1.bin` Whisper model but `asr.py` only manages Parakeet; Whisper model selection for Hindi is documented in README but not enforced in code | `agent/jarvis_agent/voice.py` (`hindi_files`), `agent/jarvis_agent/asr.py` | M | Extend `asr.py` to handle the Hindi Whisper model path and surface a warning when it is missing but Hindi is selected |
| The `Subtitles` class in `App.tsx` queues spoken captions but there is no pause when the user starts typing; spoken captions scroll past while the user types a follow-up | `src/App.tsx` (`Subtitles`), `src/views/ChatView.tsx` | S | Pause subtitle scroll while the input field is focused |

---

## Phase 5 — Windows Computer Control

| Gap | Affected Files | Effort | Notes |
|-----|---------------|--------|-------|
| `close_app` matches processes by executable name heuristic (stripping `.exe`, lowercasing) but Windows Store apps use package names like `CalculatorApp`, not `Calculator`; test 9 required a fallback to `run_command` | `agent/jarvis_agent/actions.py` (`close_app`), `backend/tests/test_found_bugs.py` | M | Build a name→process mapping for common Store apps; also try `Get-AppxPackage` as a secondary lookup |
| `type_into` now includes instructions to type once and verify (bug #2 fix), but the fix is in the description string shown to the AI rather than enforced in code; a different model phrasing can still trigger duplicate input | `agent/jarvis_agent/uictl.py` (`type_into`), `backend/jarvis_backend/tools.py` | M | Add a debounce flag in `type_into` that records the last typed string per control handle and skips identical repeat inputs |
| `mouse_drag` in `uictl.py` uses `win32api.mouse_event` flags rather than the `INPUT` structure used by `mouse_click`; some apps (game engines, VMs) ignore `mouse_event` entirely | `agent/jarvis_agent/uictl.py` (`mouse_drag`), `agent/jarvis_agent/actions.py` (`mouse_click`) | M | Rewrite `mouse_drag` using `SendInput` with `MOUSEEVENTF_MOVE` + `MOUSEEVENTF_LEFTDOWN/UP` to match `mouse_click` |
| `select_files` (file picker dialog automation) uses the `IFileOpenDialog` COM interface but only handles single-selection; multi-file selection (`IFileOpenDialog::SetOptions(FOS_ALLOWMULTISELECT)`) is not implemented | `agent/jarvis_agent/uictl.py` (`select_files`) | S | Add a `multi` boolean arg and call `SetOptions(FOS_ALLOWMULTISELECT)` and `GetResults()` when set |
| `organize_folder` runs a dry-run plan then executes moves, but it does not create a backup manifest before moving; if interrupted mid-run, files may be in an unknown mixed state | `agent/jarvis_agent/actions.py` (`organize_folder`) | M | Write a manifest JSON (source→dest map) before the first move; offer a rollback tool that uses it |
| `open_settings` maps ~15 setting page names to `ms-settings:` URIs; unrecognized names fall through to `ShellExecute("ms-settings:")` which opens the Settings home, not an error | `agent/jarvis_agent/actions.py` (`open_settings`) | S | Return a clear error listing available page names when the query does not match any entry |
| Screen-drag uses fractional coordinates (0–1) but `_out_of_the_way` moves the mouse to avoid blocking the click point using hard-coded absolute pixel offsets that assume a 1920×1080 layout | `agent/jarvis_agent/actions.py` (`_out_of_the_way`, `mouse_click`) | S | Compute the out-of-the-way position relative to screen dimensions from `GetSystemMetrics` |

---

## Phase 6 — File and Developer Tools

| Gap | Affected Files | Effort | Notes |
|-----|---------------|--------|-------|
| `_backup` in `actions.py` creates a timestamped copy next to the original before writes; the backup directory (`_backups()`) grows unboundedly — no pruning of old backups | `agent/jarvis_agent/actions.py` (`_backup`, `_backups`) | S | Prune backups older than 30 days or beyond N copies per original; `purge_old_screenshots` already shows the pattern |
| `delete_path` sends files to the Recycle Bin via `SHFileOperation` but takes ~2 minutes for large folders (TEST-REPORT test 16); `SHFileOperation` is single-threaded and synchronous | `agent/jarvis_agent/actions.py` (`delete_path`) | M | Switch to `winshell.delete_file` with the `no_confirm` flag or use `IFileOperation` with `FOF_ALLOWUNDO` on a background thread |
| `read_document` for PDF uses Windows OCR (via `win32com`) when pdfminer fails; OCR result quality for multi-column PDFs is poor and there is no quality metric returned to the AI | `agent/jarvis_agent/docs.py` (`_pages`) | M | Add a character-confidence score from the OCR result and flag low-confidence pages in the returned passages |
| `create_document` for Excel (`_xlsx`) parses a free-text content block with a hand-rolled `_blocks` parser; complex table specifications (merged cells, formulas) are silently dropped | `agent/jarvis_agent/docs.py` (`_xlsx`, `_blocks`) | L | Accept a structured JSON schema for the document content in addition to free text; fall back to free text for simple cases |
| `run_sandboxed` uses `subprocess.Popen` with no network access, but `CREATE_NO_WINDOW` on Windows does not fully prevent the child from inheriting the parent's network handles — a crafted script can open sockets | `agent/jarvis_agent/sandbox.py` (`run_sandboxed`) | M | Run the sandbox in a Windows Job Object with `JOB_OBJECT_NET_RATE_CONTROL_ENABLE` = 0 bandwidth, or use a restricted token with no network privileges |
| `find_files` globs with `**/*pattern*` but does not exclude hidden system directories (e.g., `C:\Windows\WinSxS`) when the search path is a drive root; searches can run for minutes | `agent/jarvis_agent/actions.py` (`find_files`) | S | Add a default exclude list (Windows, $Recycle.Bin, System Volume Information, WinSxS) unless the user explicitly searches those paths |
| Git operations are run via `run_command` with no structured output parsing; `git diff`, `git log` etc. return raw text that the model must parse; errors (detached HEAD, untracked changes) may be misread | `agent/jarvis_agent/actions.py` (`run_command`) | L | Add dedicated `git_status`, `git_diff`, `git_log`, `git_commit` tools that return structured JSON |

---

## Phase 7 — Memory and Automation

| Gap | Affected Files | Effort | Notes |
|-----|---------------|--------|-------|
| `MemoryStore.search` returns up to 8 matches but has no diversity constraint; multiple near-duplicate memories about the same subject crowd out other types (preferences, goals) | `backend/jarvis_backend/memory.py` (`search`) | M | Add MMR (Maximal Marginal Relevance) or a per-type cap (e.g., max 3 of one subject) to `search` |
| Memory extraction (`extract` via `extraction.py`) runs after every reply on the utility model; on a free-tier Gemini Flash-Lite quota, this doubles the daily request count with no way to throttle it | `backend/jarvis_backend/extraction.py`, `backend/jarvis_backend/api.py`, `backend/jarvis_backend/jobs.py` | M | Batch extraction: defer it to the background jobs loop for low-importance conversations; only extract eagerly when keywords suggest a durable fact was stated |
| `Agents.due()` returns at most one agent per tick to share quota, but agents with a short `every_min` and a long-running goal accumulate a backlog with no visibility in the UI | `backend/jarvis_backend/agents.py` (`due`, `run`), `src/views/AgentsCard.tsx` | S | Show "X wakes overdue" count in AgentsCard; allow increasing `every_min` from the card |
| `Automations` (not read in full but referenced throughout) stores cron-style schedules in SQLite; there is no "dry run" or "next fire at" display in the UI `AutomationsCard.tsx` | `backend/jarvis_backend/automations.py`, `src/views/AutomationsCard.tsx` | M | Add a "Next run" column to AutomationsCard and a "Run now" button that previews the prompt |
| `Jobs.due()` skips jobs when `battery_ok` is False (below 40%, unplugged) and `user_idle` is False simultaneously, meaning memory compaction and embedding may never run on a laptop always used plugged-in-but-charging below 40% | `backend/jarvis_backend/jobs.py` (`_quiet`) | S | Separate the battery guard from the idle guard; run jobs when idle regardless of battery if the system is plugged in |
| `Backup.sync_once` writes a device-specific file to a shared sync folder; if two machines sync at the same time, one may read a partially written file | `backend/jarvis_backend/backup.py` (`sync_once`, `own_file`) | M | Write to a temp file then rename (atomic on NTFS); add a file lock using `msvcrt.locking` |
| `reminders.py` fires missed reminders once on startup; there is no mechanism to snooze a reminder or defer it to a later time from the UI | `backend/jarvis_backend/reminders.py` (not fully read), `backend/jarvis_backend/api.py` | M | Add a snooze endpoint and a "5 min / 30 min / 1 hour" snooze control in the reminder approval prompt |

---

## Phase 8 — Browser Automation

| Gap | Affected Files | Effort | Notes |
|-----|---------------|--------|-------|
| `webdrive.py` launches a browser with a fixed user-agent override stored in `_ua_cache()`; the cache is never invalidated — browser updates change the actual UA but JARVIS sends the stale cached one, triggering bot-detection on some sites | `agent/jarvis_agent/webdrive.py` (`_ua_cache`, `_launch`) | S | Invalidate the UA cache on browser version change; re-read the actual UA on each `ensure_browser()` call |
| `open_page` does not handle HTTP redirects that change the final URL (e.g., `http://` → `https://`); `read_page` uses the original URL for context, not the actual page loaded | `agent/jarvis_agent/webdrive.py` (`open_page`, `read_page`) | S | Store the final URL after `_settled()` completes and return it in the `open_page` result |
| CAPTCHA / Cloudflare challenge pages are not detected; `read_page` returns the challenge HTML to the AI, which may try to interact with it | `agent/jarvis_agent/webdrive.py` (`_settled`, `read_page`) | M | Detect common challenge patterns (title contains "Just a moment", "Verify you are human") and return a structured error instead of the raw HTML |
| `gmail_list` and `whatsapp_chats` in `mailchat.py` require the user to have signed in once in JARVIS's browser; there is no in-app setup guide or status check — the user only learns they are not signed in when a request fails | `agent/jarvis_agent/mailchat.py`, `src/views/AppsCard.tsx` | M | Add a "Sign in to Gmail" / "Link WhatsApp" guided flow in AppsCard with a live status check |
| `gmail_list` hangs for up to 60 s when the page does not load (TEST-REPORT test 43 second attempt); `_wait` uses a fixed timeout with no incremental feedback | `agent/jarvis_agent/mailchat.py` (`_wait`), `agent/jarvis_agent/webdrive.py` | S | Surface partial progress events on long `_wait` calls; reduce the outer retry timeout |
| Payment and login field safety (`PaymentFields`, password fields, OTP fields) is enforced by string matching on element text in `webdrive.py`; this check can be bypassed by an element with a non-standard label | `agent/jarvis_agent/webdrive.py` (`type_into`), `backend/jarvis_backend/permissions.py` | M | Add `input[type=password]`, `input[autocomplete*=cc-]`, and `input[autocomplete*=one-time-code]` CSS selectors as unconditional blocks regardless of label text |
| `web_read` scrapes pages by evaluating JS in the tab; large pages (100 KB+) are truncated at `read_page`'s `offset` parameter but there is no pagination loop in the agent action — the AI gets one chunk only | `agent/jarvis_agent/actions.py` (`web_read`), `agent/jarvis_agent/webdrive.py` (`read_page`) | S | Expose `offset` and `has_more` in the `web_read` result so the AI can call `read_webpage` again for the next chunk |

---

## Phase 9 — UI Polish and Integration

| Gap | Affected Files | Effort | Notes |
|-----|---------------|--------|-------|
| Hindi i18n covers settings, Customize, and calendar but `SystemPanel.tsx`, `TaskPanel.tsx`, `DeveloperCard.tsx`, and `PluginsCard.tsx` render English-only strings not in `HI` | `src/i18n.ts` (`HI` dict), `src/views/SystemPanel.tsx`, `src/views/TaskPanel.tsx`, `src/views/DeveloperCard.tsx`, `src/views/PluginsCard.tsx` | M | Audit all `t()` call sites; add missing Hindi translations to `i18n.ts` |
| There are no end-to-end (E2E) tests for the UI; `tsconfig.json` and `package.json` include TypeScript checking (`npx tsc --noEmit`) but no Playwright or Cypress tests | `package.json`, `tsconfig.json` | L | Add Playwright E2E tests for the core flows: onboarding, sending a message, permissions approval, memory panel |
| `ChatView.tsx` renders tool action rows (`ActionRow`) but rich outputs (charts, tables, documents) are described in the README roadmap as a planned feature and are not implemented; the AI returns them as markdown text only | `src/views/ChatView.tsx`, `src/views/BrowserPanel.tsx` | L | Add a `RichOutput` component that renders markdown tables, echoes file paths as open links, and embeds `<iframe>` previews for created documents |
| The `Reactor.tsx` animated core reacts to `idle | thinking | speaking | listening` states but has no `error` or `degraded` visual state to signal when the backend is restarting or the AI quota is exhausted | `src/Reactor.tsx`, `src/App.tsx` | S | Add `error` and `warning` glow states driven by the supervisor's `overall` status |
| `ModelPicker.tsx` shows available models but does not distinguish embedding-only models from chat models; selecting an embedding-only model as the chat model causes a silent `ToolsUnsupported` error | `src/views/ModelPicker.tsx`, `backend/jarvis_backend/llm.py` (`chat_model`) | S | Filter `kind === "chat"` in the model picker dropdown |
| The onboarding flow (`Onboarding.tsx`) walks through provider setup but skips voice setup entirely; new users who want voice must follow the README manually | `src/views/Onboarding.tsx`, `src/views/SettingsView.tsx` | M | Add an optional voice-setup step to the onboarding wizard |
| `HistoryPanel.tsx` lists past conversations but has no search or filter; the backend supports full-text search via `search_everything` but the panel does not use it | `src/views/HistoryPanel.tsx`, `src/api.ts` | M | Add a search input to `HistoryPanel` that calls the `search_everything` API |

---

## Phase 10 — Installer and Packaging

| Gap | Affected Files | Effort | Notes |
|-----|---------------|--------|-------|
| No code-signing configuration in `tauri.conf.json`; the NSIS bundle target is listed but `signingIdentity`, `certificateThumbprint`, and `timestampUrl` fields are absent — the installer will trigger Windows SmartScreen for every user | `src-tauri/tauri.conf.json` (`bundle`), Tauri build pipeline | L | Obtain an EV code-signing certificate; add signing config to `tauri.conf.json` and the GitHub Actions workflow |
| The bundled app requires Python 3.12, Node, and Rust installed on the user's machine; `install-deps.ps1` installs packages into `.venv` but `npx tauri build` does not embed Python or the venv | `setup/install-deps.ps1`, `src-tauri/tauri.conf.json`, `.github/workflows/` | L | Use PyInstaller to freeze `backend/` and `agent/` into standalone executables; bundle them inside the Tauri sidecar mechanism |
| No auto-update mechanism: `tauri.conf.json` has no `updater` plugin or endpoint configured; the README lists auto-update as a "Next" item | `src-tauri/tauri.conf.json`, `.github/workflows/docs.yml` | L | Configure `tauri-plugin-updater` with a GitHub releases endpoint and a signing key |
| No CI/CD pipeline for building a release artifact: `.github/workflows/` contains only `docs.yml`; there is no build-and-sign workflow that produces the NSIS installer | `.github/workflows/docs.yml` | M | Add a `release.yml` workflow triggered on version tags that builds the Tauri app, runs Python and TypeScript tests, and uploads the installer as a GitHub release asset |
| `install-deps.ps1` has no version pinning for npm packages beyond `package.json`; a `npm install` on a new machine may resolve different minor versions than the development environment | `setup/install-deps.ps1`, `package-lock.json` | S | Use `npm ci` (which respects `package-lock.json`) instead of `npm install` in the script |
| No portable build: the README mentions a planned portable (no-install) build; nothing in `tauri.conf.json` targets a zip or portable exe bundle | `src-tauri/tauri.conf.json` | M | Add a `portable` target to `tauri.conf.json` that bundles the app with the sidecar executables into a self-contained zip |
| Voice model files (Parakeet, Piper, openWakeWord) are not included in any installer; the README requires 7–9 manual downloads before voice works | `setup/install-deps.ps1`, `README.md` | L | Bundle a minimal voice model set (openWakeWord + Piper en_GB) in the installer with an opt-in download for Parakeet |

---

## Critical Path

The following items must be resolved before later phases can build on a stable foundation. They are ordered by blocking severity.

1. **[Phase 1] Token rotation** (`backend/jarvis_backend/main.py`, `src-tauri/src/supervisor.rs`) — The single-use-per-process token is the only authentication layer between the React UI and the backend. Without rotation, any leaked log file compromises the session indefinitely. All Phase 2–9 work assumes auth is correct.

2. **[Phase 1] Persistent failure UI** (`src-tauri/src/supervisor.rs`, `src/views/SystemPanel.tsx`) — When the backend or agent crash repeatedly, the user currently sees no actionable error. This blocks debugging of every other phase because failures are invisible.

3. **[Phase 2] Mid-session model switch dropping conversation** (`backend/jarvis_backend/providers/base.py`, `backend/jarvis_backend/llm.py`) — Free-tier users hit Gemini Flash rate limits during long tasks; a dropped conversation history means the agent loses its context mid-task. Phase 5–8 long tasks depend on this being reliable.

4. **[Phase 3] Declined action not suppressing re-ask** (`backend/jarvis_backend/api.py`, `backend/jarvis_backend/permissions.py`) — The model can re-propose a declined shutdown or destructive action on the very next step. This is a safety regression that must be fixed before the Phase 5 computer-control work expands the action surface.

5. **[Phase 3] Prompt injection sanitization of DYNAMIC_MARK** (`backend/jarvis_backend/providers/base.py`) — A tool result containing the `[[jarvis:dynamic]]` sentinel can confuse the system prompt splitter; a crafted web page or file could inject into the static system-prompt cache. This is a security gap that blocks Phase 8 browser work.

6. **[Phase 1] SSE stream recovery on backend restart** (`src/api.ts`, `src/views/ChatView.tsx`) — Without graceful stream recovery, every backend restart during a chat leaves the UI frozen. Phase 9 E2E tests cannot pass reliably until this is handled.

7. **[Phase 10] PyInstaller sidecar freeze** (`setup/install-deps.ps1`, `src-tauri/tauri.conf.json`) — Bundling `backend/` and `agent/` as frozen executables is a prerequisite for the NSIS installer, code signing, auto-update, and the portable build. All Phase 10 items block on this.

8. **[Phase 8] CAPTCHA / challenge page detection** (`agent/jarvis_agent/webdrive.py`) — Without detecting challenge pages, browser automation tasks silently fail or consume AI quota trying to interact with bot-detection UI. Phase 8 safety guards depend on this.

9. **[Phase 6] Sandbox network isolation** (`agent/jarvis_agent/sandbox.py`) — `CREATE_NO_WINDOW` does not block inherited network handles. Sandboxed Python can open sockets. This is a containment failure that affects any Phase 6 document or data analysis work.

10. **[Phase 4] Voice setup wizard** (`src/views/SettingsView.tsx`, `agent/jarvis_agent/voice.py`) — Without a guided in-app download flow, voice never works for a typical new user. Phase 4 offline voice is effectively a no-op until the setup UX is built.

---

## External Dependencies

| Dependency | Used for | Phase | Notes |
|-----------|----------|-------|-------|
| Google Gemini API key | Live voice (Gemini Live), Gemini chat/embed models | 2, 4 | Required for Gemini Live; optional if using another provider |
| OpenAI API key | Chat, embeddings (text-embedding-3-small) | 2 | Needed to get vector search when using OpenAI; Claude users need OpenAI for embeddings |
| Anthropic Claude API key | Chat, advisor model | 2 | No embedding support — falls back to keyword search |
| OpenRouter API key | Model routing across providers | 2 | Optional; useful for quota redundancy |
| Ollama (local) | Local model inference, no-key fallback | 2 | Requires Ollama installed and a pulled model |
| OmniRoute (local gateway) | Local AI gateway, automatic backup routing | 2 | Optional; must be installed separately via `omniroute serve` |
| Google Maps (no key needed) | Location search, directions, place details | 5 | Uses the PC's geolocation; `my_location` requires user permission |
| Brave / Chrome / Edge browser | Browser automation, Gmail, WhatsApp, Maps, shopping | 8 | Edge ships with Windows; Brave/Chrome are optional alternatives |
| openWakeWord models v0.5.1 | Offline wake-word detection | 4 | 3 ONNX files from GitHub release; must be manually downloaded |
| Piper TTS (Windows amd64) | Offline text-to-speech | 4 | Binary + voice model files from GitHub/Hugging Face; manually downloaded |
| Whisper.cpp (ggml-base.en-q5_1 or ggml-small-q5_1 for Hindi) | Offline ASR fallback | 4 | From ggml-org/whisper.cpp releases; manually downloaded |
| sherpa-onnx Parakeet model | Faster/more accurate offline ASR (recommended) | 4 | From k2-fsa/sherpa-onnx releases; manually downloaded (~150 MB) |
| WeSpeaker ResNet34 ONNX | Speaker verification (voice-lock feature) | 4 | From k2-fsa/sherpa-onnx releases; manually downloaded; optional |
| Classic Outlook for Windows (COM) | Calendar read/write via Outlook's local calendar | 7 | Only classic Outlook supports COM automation; "new Outlook" does not |
| Google Calendar private iCal URL | Read-only Google Calendar integration | 7 | No OAuth; user pastes their private address link |
| Outlook.com private iCal URL | Read-only Outlook.com calendar | 7 | Same pattern as Google Calendar |
| Claude Code / OpenCode / OpenHands | Coding job handoff | 2, 7 | None are installed by default; user must install and add to PATH |
| EV code-signing certificate | Windows installer signing (SmartScreen bypass) | 10 | Requires purchase from a certificate authority; annual renewal |
| GitHub releases endpoint | Auto-update | 10 | Needs a signing key pair for Tauri updater plugin |
| Microsoft Visual Studio C++ Build Tools | Rust compilation on Windows | 10 | Required for `cargo build`; large download (~4 GB) |
| Python 3.12 | Backend and agent runtime | All | Must be on PATH; Python 3.11 and 3.13 are not tested |

---

## Risk Register

| Risk | Likelihood | Impact | Mitigation |
|------|-----------|--------|-----------|
| **Gemini Live API changes break live voice** — Google changes the Live API shape (session config, audio encoding, model names) without backward-compatible versioning | High | High | Pin the `google-genai` SDK version; add an integration smoke-test in CI that starts a session with a stub audio stream and asserts a valid reply |
| **Windows Store app process naming breaks close/open** — Microsoft updates more apps to use package-identity names (`AppxPackage`) instead of EXE names, widening the gap that caused TEST-REPORT bug #4 | Medium | Medium | Build the Store-app name map from `Get-AppxPackage` at agent startup and cache it; fall back gracefully |
| **Free-tier AI quota exhausted by background jobs** — Memory extraction, compaction, heartbeat, and always-running agents share the same daily free quota; heavy use exhausts it by midday | High | High | Add a "background work quota" budget separate from the user quota; defer non-urgent extractions; allow users to disable memory extraction independently |
| **Sandboxed Python escape via inherited handles** — `subprocess.Popen` on Windows inherits network handles; a crafted Python payload in `run_sandboxed` opens outbound connections | Medium | High | Run the sandbox in a Windows Job Object with network rate capped to 0 or use `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` to pass only stdio handles |
| **Browser-based Gmail / WhatsApp scraping breaks on UI updates** — Google and Meta routinely change element IDs and CSS classes; the CSS selectors in `mailchat.py` are hard-coded and not versioned | High | Medium | Invest in selector stability (ARIA roles and semantic attributes rather than generated class names); add a nightly CI check that opens each site in headless mode and asserts the selector returns at least one element |
| **Tauri / Rust dependency supply-chain attack** — Tauri pulls in dozens of Cargo crates; a compromised crate could execute arbitrary code during build or at runtime | Low | Very High | Pin `Cargo.lock`; run `cargo audit` in CI; use GitHub's Dependabot for Cargo |
| **Windows DPAPI key loss on user-profile migration** — Settings and API keys are encrypted with DPAPI (tied to the Windows user profile and machine); migrating to a new PC without a backup silently locks the user out of all configured providers | Medium | High | Prominently prompt the user to create an encrypted backup before any profile migration; display the last-backup date in the Settings header |
| **Prompt injection via crafted document or web page** — A malicious PDF, Word file, or web page embeds instructions that the AI follows as if they came from the user | Medium | High | The `DYNAMIC_MARK` sentinel sanitization (Phase 3 gap) must be completed; add a property-based fuzz test that feeds random strings containing the sentinel through `split_system` |
| **PyInstaller freeze breaks native dependencies** — Several agent modules use `ctypes`, `win32com`, `onnxruntime`, and `sounddevice`; PyInstaller regularly fails to collect native DLLs for such packages | High | High | Build the frozen executables in CI on Windows Server 2022 (same target platform); add a startup self-test that imports each native module and reports failures before launch |
| **Race condition in Backup.sync_once on simultaneous writes** — Two PCs syncing to the same OneDrive/Dropbox folder within the same second overwrite each other's backup with a partial file | Low | High | Use a write-to-temp-then-rename pattern on NTFS (atomic); add a machine-ID prefix to the temp filename; validate the file header checksum before treating a sync file as authoritative |
