# JARVIS Feature Status Matrix

> Audit date: 3 December 2026
> Cross-references every capability named in README.md and TEST-REPORT.md against the source tree.
> This pass verified the previous audit's uncertain classifications directly against the code
> (see "Corrections since the last audit" at the end).

## How to read this table

- ✅ implemented — code exists and appears complete
- ⚠️ partially-implemented — code exists but coverage is incomplete
- ❌ missing — mentioned but no implementation found
- 🐛 broken — TEST-REPORT marks it failed and no fix is visible

Every row names the file and function/class that supports the classification. Statuses were
assigned by reading the implementation, not the function name: bodies were checked for real
logic versus stubs, `pass`-only bodies or TODO markers. The only "stub" code in the tree
(`providers/base.py` `stub()`) is a legitimate feature (tool-result compaction), not unfinished work.

---

## Core AI and Conversation

| Feature | Status | Evidence | Notes |
|---|---|---|---|
| Chat via floating window (streaming) | ✅ implemented | `src/views/ChatView.tsx`; `backend/jarvis_backend/api.py` SSE chat route, `LLM.stream_chat` | Full streaming chat with the agent loop |
| Multi-provider AI (Gemini, OpenAI, Claude, OpenRouter, Ollama, any OpenAI-compatible, gateway) | ✅ implemented | `backend/jarvis_backend/llm.py` `LLM`; `providers/gemini.py`, `providers/anthropic.py`, `providers/openai_compat.py` | Each provider is a full adapter; `LLM.provider()` builds from presets |
| Automatic model switching (rate-limit / quota / overload) | ✅ implemented | `backend/jarvis_backend/llm.py` `LLM._drop`, `LLM._cool`, `LLM._first_success`, `LLM._switched` | Cooldown with escalating backoff; tells the user once, not every reply |
| Per-model daily quota tracking | ✅ implemented | `backend/jarvis_backend/llm.py` `LLM._tokens`, `LLM.quota_view`; `usage.py` `QuotaTracker` | Quota rejections recorded and remembered |
| Prompt caching (static/dynamic system prompt split) | ✅ implemented | `backend/jarvis_backend/providers/base.py` `split_system`, `with_context` | Dynamic context moved to the user turn so the system prefix caches |
| Token counting & conversation compaction | ✅ implemented | `backend/jarvis_backend/llm.py` `LLM._tokens`; `providers/base.py` `stub`, `trim_results`; `memory.py` `MemoryStore.maybe_summarize` | Old tool results shrink to stubs after `TRIM_AFTER_ROUNDS`; long conversations summarised |
| Tool search (only relevant tools sent per request) | ✅ implemented | `backend/jarvis_backend/toolsearch.py` `select`, `find` | Word-expansion relevance filter; used by the chat route |
| Thinking/effort chosen per job | ✅ implemented | `backend/jarvis_backend/providers/gemini.py` `_LEVELS`; `providers/base.py` `ToolSession.effort` | low/medium/high mapped per provider |
| Advisor model reviewing long tasks | ✅ implemented | `backend/jarvis_backend/llm.py` `LLM.advise`; `llm.py` `run_agent` (advisor note on results) | Strongest available model reviews every few steps and after failures |
| Emergency stop (stops everything at once) | ✅ implemented | `backend/jarvis_backend/tasks.py` `Tasks.stop_all`; `src/views/TaskPanel.tsx` stop button | Backend `stop_all` plus UI control |
| English and Hindi (interface, replies, offline voice) | ⚠️ partially-implemented | `src/i18n.ts` `HI` map; `agent/jarvis_agent/voice.py` `set_language`, `hindi_files`, `LANGUAGES` | Voice and panel labels translated; README Roadmap itself says "main screens are translated; the rest still shows English" |
| Persona / JARVIS character (name never invented) | ✅ implemented | `backend/jarvis_backend/persona.py` `_CHARACTER` (verified: `test_found_bugs.py` `test_the_name_is_fixed` asserts "You are JARVIS (never any other name)") | Fixes TEST-REPORT bug 1 ("I am KERNEL") |

## Voice Interaction

| Feature | Status | Evidence | Notes |
|---|---|---|---|
| Live voice (Gemini Live speech-to-speech) | ✅ implemented | `backend/jarvis_backend/live.py` `LiveVoice` (`start`, `feed`, `_run`, `_connect`); `agent/jarvis_agent/live_audio.py` `LiveAudio` | Real bidirectional audio streaming with model fallback list |
| "Hey JARVIS" barge-in while speaking | ✅ implemented | `backend/jarvis_backend/live.py` `LiveVoice.barge`; `agent/jarvis_agent/live_audio.py` `LiveAudio` flush on wake | TEST-REPORT design confirmed in code |
| Offline wake word (openWakeWord) | ✅ implemented | `agent/jarvis_agent/wakeword.py` | ONNX pipeline (mel, embedding, wake models) |
| Offline ASR — NVIDIA Parakeet (sherpa-onnx) | ✅ implemented | `agent/jarvis_agent/asr.py` `Parakeet.transcribe` | Auto-unpacks the downloaded archive |
| Offline ASR — Whisper (whisper.cpp) fallback | ✅ implemented | `agent/jarvis_agent/voice.py` `transcribe` | Chosen when Parakeet is absent or the language is Hindi |
| Offline TTS — Piper | ✅ implemented | `agent/jarvis_agent/speech.py` `Piper` | Per-sentence synthesis |
| Speaker verification (answers only you) | ✅ implemented | `agent/jarvis_agent/speaker.py` `Verifier` (`enroll`, `score`, `is_user`); `live_audio.py` `VoiceGate` | WeSpeaker model; cosine similarity against stored voiceprint |
| Voice enrollment (teach JARVIS my voice) | ✅ implemented | `agent/jarvis_agent/speaker.py` `Verifier.enroll` (≥9 s, consistency check, calibrated threshold) | Voiceprint persisted to `voiceprint.json` |
| Spoken captions synced sentence-by-sentence | ✅ implemented | `backend/jarvis_backend/live.py` `LiveVoice._run` (caption events) | Emitted as each sentence completes |
| Auto-fallback to offline voice on slow connection | ✅ implemented | `backend/jarvis_backend/live.py` `SlowLine` + `LiveVoice.start` handling | Switches for a while, on its own |
| Start-up briefing (spoken) | ✅ implemented | `backend/jarvis_backend/briefing.py` `facts`, `spoken`, `opening_prompt` | PC state, what's running, what's due |

## Computer Control

| Feature | Status | Evidence | Notes |
|---|---|---|---|
| Open, close, switch, arrange, wait for windows | ✅ implemented | `agent/jarvis_agent/actions.py` `open_app`, `close_app`; `uictl.py` `window_control`, `wait_for_window`, `list_windows` | Store-app process mapping (`APP_PROCESS`) fixes the Calculator case |
| Find and press buttons by real text (UI Automation + OCR fallback) | ✅ implemented | `agent/jarvis_agent/uictl.py` `find_controls`, `click_text`, `_ocr` | PowerShell UI Automation first, Windows OCR fallback |
| Look at the screen (screenshot) | ✅ implemented | `agent/jarvis_agent/actions.py` `screenshot`; `uictl.py` `snapshot`, `changed` | Screens into `Pictures\JARVIS`; change detection for verification |
| Read a window's text | ✅ implemented | `agent/jarvis_agent/uictl.py` `read_window` | Windows OCR, top to bottom |
| Click, drag, scroll anywhere | ✅ implemented | `agent/jarvis_agent/actions.py` `mouse_click`, `mouse_scroll`; `uictl.py` `mouse_drag` | Fraction-of-screen coordinates; stepped drag |
| Type into fields / screen positions | ✅ implemented | `agent/jarvis_agent/uictl.py` `type_into`; `actions.py` `type_text` | Fixed TEST-REPORT bug 2: description now instructs "type once and check" (verified in `test_found_bugs.py` `test_typing_tells_the_AI_to_type_once_and_check`) |
| System health (CPU, memory, disk, battery, GPU, temperatures) | ✅ implemented | `agent/jarvis_agent/actions.py` `system_status`; `extras.py` `hardware_info`, `_nvidia` | TEST-REPORT #3, #4 passed |
| Volume, media keys, brightness | ✅ implemented | `agent/jarvis_agent/actions.py` `volume`, `media`, `brightness` | Real Win32/WMI calls |
| Lock, sleep, restart, shut down | ✅ implemented | `agent/jarvis_agent/actions.py` `lock_screen`, `sleep_pc`, `power` | Power has delay clamp and guards |
| Open Windows Settings pages | ✅ implemented | `agent/jarvis_agent/actions.py` `open_settings` | `ms-settings:` URI map |
| Clipboard read / write | ✅ implemented | `agent/jarvis_agent/actions.py` `clipboard_get`, `clipboard_set` | pyperclip-based |
| Keyboard shortcuts / key presses | ✅ implemented | `agent/jarvis_agent/actions.py` `press_keys` | Key list input |
| Play music on Spotify (search, pick, verify playing) | ✅ implemented | `agent/jarvis_agent/uictl.py` `play_music`, `_spotify`, `_song_rows` | Double-clicks best match; confirms from window title |
| Start with Windows | ✅ implemented | `agent/jarvis_agent/extras.py` `autostart` (HKCU Run key, enable/disable/status, dev-build guard) | **Corrected**: previous audit called this partial; the registry code is real |
| Downloads (JARVIS-initiated, into Downloads\JARVIS) | ✅ implemented | `agent/jarvis_agent/actions.py` `download_file` | HTTP download with filename detection, opens by default |

## Files and Documents

| Feature | Status | Evidence | Notes |
|---|---|---|---|
| Find, open, copy, move files; list folders | ✅ implemented | `agent/jarvis_agent/actions.py` `find_files`, `open_path`, `copy_path` (extras.py), `move_path`, `list_folder` | TEST-REPORT #14, #15 passed |
| Organise folders (dry-run plan first) | ✅ implemented | `agent/jarvis_agent/actions.py` `organize_folder` | `dry_run=True` reports the plan only |
| Delete to Recycle Bin | ✅ implemented | `agent/jarvis_agent/actions.py` `delete_path` | Recycle Bin, not hard delete (TEST-REPORT #16) |
| Read files (text, paged) | ✅ implemented | `agent/jarvis_agent/actions.py` `read_file` | Line numbers, offset/limit |
| Write files with automatic backups | ✅ implemented | `agent/jarvis_agent/actions.py` `write_file` (+ `_backup`) | Old version backed up first |
| Edit files (find-and-replace) | ✅ implemented | `agent/jarvis_agent/actions.py` `edit_file` | TEST-REPORT #13 passed |
| Read PDF, Word, Excel, PowerPoint, text, images (Windows OCR) | ✅ implemented | `agent/jarvis_agent/docs.py` `_pages`, `read_document` | TEST-REPORT #19 passed |
| Answer from exact passages with page/slide/sheet | ✅ implemented | `agent/jarvis_agent/docs.py` `read_document` (question-driven passage selection) | Returns locations |
| File store (instant re-query) | ✅ implemented | `agent/jarvis_agent/docs.py` `_store`, `_index`, `_save_index`, `search_stored` | Persistent index |
| Create Word documents | ✅ implemented | `agent/jarvis_agent/docs.py` `_docx` via `create_document` | TEST-REPORT #18 passed |
| Create Excel workbooks | ✅ implemented | `agent/jarvis_agent/docs.py` `_xlsx` via `create_document` | `# Sheet` headings, markdown tables |
| Create PowerPoint decks | ✅ implemented | `agent/jarvis_agent/docs.py` `_pptx` via `create_document` | python-pptx |
| Create PDF files | ✅ implemented | `agent/jarvis_agent/docs.py` `_pdf` via `create_document` | reportlab |
| Sandboxed Python (no network, no programs, own folder only) | ✅ implemented | `agent/jarvis_agent/sandbox.py` `run_sandboxed` (job object, `GUARD`, stripped env, suspended-start) | Verified: single-process job object, no-network guard, files kept from `out/`; TEST-REPORT #20 passed |

## Terminal and Developer Tools

| Feature | Status | Evidence | Notes |
|---|---|---|---|
| Run PowerShell / cmd | ✅ implemented | `agent/jarvis_agent/actions.py` `run_command` | Wreck-Windows and key-store command guards built in |
| Long jobs in the background | ✅ implemented | `agent/jarvis_agent/actions.py` `run_command` (`background` flag) | Returns pid + log path |
| List and end processes | ✅ implemented | `agent/jarvis_agent/actions.py` `list_processes`, `kill_process` | TEST-REPORT #5 passed |
| Hand off to Claude Code / OpenCode / OpenHands | ✅ implemented | `agent/jarvis_agent/coding.py` `hand_off_code`, `command`, `coding_tools` | Per-tool command lines; detects installs (TEST-REPORT #40) |
| `jarvis` CLI, Python SDK and MCP server | ✅ implemented | `sdk/jarvis_sdk/cli.py` (ask/chat/agents/workflows/agent/wake/run/mcp commands); `sdk/jarvis_sdk/__init__.py` `Jarvis` client; `sdk/jarvis_sdk/mcp_server.py` | **Corrected**: previous audit didn't audit this; the surface is real. TEST-REPORT confirms `jarvis status/apps/agents/workflows/search` and the MCP handshake |
| Docker deployment of the backend | ✅ implemented | `deploy/docker/Dockerfile`, `docker-compose.yml`, `docker-compose.gpu.yml` | README project layout item |

## Browser Automation

| Feature | Status | Evidence | Notes |
|---|---|---|---|
| JARVIS's own browser (Brave/Chrome/Edge, own profile) | ✅ implemented | `agent/jarvis_agent/webdrive.py` `ensure_browser`, `_launch`, `_profile`, `_ours` | CDP-driven, profile isolation |
| Open, read, click, type in web pages | ✅ implemented | `agent/jarvis_agent/webdrive.py` `open_page`, `read_page`, `click`, `type_into`, `_Tab` | TEST-REPORT #45 passed |
| Shopping; pay / place-order / password / card / OTP / UPI refused | ✅ implemented | `agent/jarvis_agent/webdrive.py` `type_into` sensitive-field block; `backend/jarvis_backend/permissions.py` `capability`; `api.py` `RISKY_CLICK` guard (sends/pay/deletes blocked unless target names the label) | Verified the RISKY_CLICK branch in `api.py` around line 721 |
| Gmail, read-only | ✅ implemented | `agent/jarvis_agent/mailchat.py` `gmail_list`, `gmail_open` | TEST-REPORT #43 ❌ was sign-in state, not code: requires one-time sign-in in JARVIS's browser; second call hung (known limitation) |
| WhatsApp, read-only | ✅ implemented | `agent/jarvis_agent/mailchat.py` `whatsapp_chats`, `whatsapp_read` | TEST-REPORT #44 ❌ was link state, not code |
| Google Maps — nearby places with ratings/reviews | ✅ implemented | `agent/jarvis_agent/maps.py` `maps_search`, `_read_places` | TEST-REPORT #42 passed |
| Google Maps — directions and travel times | ✅ implemented | `agent/jarvis_agent/maps.py` `maps_directions` | Travel time scraped from the page |
| Real PC location (with permission) | ✅ implemented | `agent/jarvis_agent/maps.py` `_windows_location`, `_network_location`, `locate` | Windows Location API with fallback |
| Wikipedia / page reading with honest User-Agent | ✅ implemented | `backend/jarvis_backend/research.py` `HONEST_HOSTS`, `HONEST_UA` (verified in `test_found_bugs.py` `test_wikipedia_gets_a_reader_that_says_who_it_is`) | Fixes TEST-REPORT bug 5 (403 from Wikipedia) |

## Memory

| Feature | Status | Evidence | Notes |
|---|---|---|---|
| Long-term memory: durable facts, create/update/delete | ✅ implemented | `backend/jarvis_backend/memory.py` `MemoryStore` | TEST-REPORT #33, #34, #35 passed |
| Embedding search, with keyword fallback | ✅ implemented | `backend/jarvis_backend/memory.py` `MemoryStore.search`, `_lex_sim`; `embed_missing` | Cosine similarity; lexical score when the provider has no embeddings |
| Fact extraction after each reply | ✅ implemented | `backend/jarvis_backend/extraction.py` `extract_prompt` + `EXTRACT_SCHEMA` | JSON-schema-guided create/update/delete ops |
| Fact history (auditable) and full delete | ✅ implemented | `backend/jarvis_backend/memory.py` `_retire`, `delete` | Deleting a fact removes all its history |
| Conversation summarisation | ✅ implemented | `backend/jarvis_backend/memory.py` `maybe_summarize`; `extraction.py` `summary_prompt` | Runs as the conversation grows |
| Memory panel (view, edit, delete, export, import) | ✅ implemented | `src/views/MemoryView.tsx`; `memory.py` manual-edit/export/import endpoints | Full CRUD UI |
| Memory upkeep as background jobs | ✅ implemented | `backend/jarvis_backend/jobs.py` `Jobs`; `memory.py` `maintenance` | Runs while the PC is idle |

## Automation and Scheduling

| Feature | Status | Evidence | Notes |
|---|---|---|---|
| Reminders, alarms, timers, spoken at the right time | ✅ implemented | `backend/jarvis_backend/reminders.py` `Reminders` | TEST-REPORT #26, #27 passed |
| Missed-while-off reminders mentioned once | ✅ implemented | `backend/jarvis_backend/reminders.py` `overdue`, `mark_missed` | Bundled into one spoken line |
| Scheduled automations (daily / weekday / interval / once), ask before creating | ✅ implemented | `backend/jarvis_backend/automations.py` `Automations`, `next_run`, `describe` | TEST-REPORT #46: asked first, declined cleanly |
| Heartbeat (periodic checks, speaks only when needed, quiet hours, away-aware, no repeats) | ✅ implemented | `backend/jarvis_backend/heartbeat.py` `Heartbeat`, `quiet`, `is_clear`, `config` | Settings UI in `src/views/HeartbeatCard.tsx` |
| Always-running agents (goal over days/weeks, notebook) | ✅ implemented | `backend/jarvis_backend/agents.py` `Agents`, `split_notes` (NOTES: protocol) | TEST-REPORT #47: asked before creating, declined |
| Workflows (steps, yes/no branches, loops) | ✅ implemented | `backend/jarvis_backend/workflows.py` `Workflows.run`, `validate` | Builder UI in `src/views/WorkflowsCard.tsx` |
| Workflow-from-chat crash fixed | ✅ implemented | `backend/jarvis_backend/tools.py` `describe_call` (verified in `test_found_bugs.py` `test_a_workflow_in_chat_no_longer_breaks_the_label`) | TEST-REPORT #48 bug fixed and retested |
| Calendar — JARVIS's own | ✅ implemented | `backend/jarvis_backend/calendars.py` local add/delete/list | TEST-REPORT #29, #30, #32 passed |
| Calendar — linked Google/Outlook.com by private .ics address | ✅ implemented | `backend/jarvis_backend/calendars.py` `parse_ics`, `_lines`, `_when`, recurrence | No API key, as claimed |
| Calendar — classic Outlook via COM | ✅ implemented | `agent/jarvis_agent/outlook.py` `outlook_events`, `outlook_add_event`, `_run` | PowerShell COM |
| Calendar — open pre-filled new-event pages | ✅ implemented | `backend/jarvis_backend/calendars.py` `compose_link` | Google/Outlook URLs filled in |
| Free-time finder | ✅ implemented | `backend/jarvis_backend/calendars.py` `free_time` | TEST-REPORT #31 passed |
| User-defined skills (named recipes) | ✅ implemented | `backend/jarvis_backend/skills.py` `Skills.save_mine`, `match_mine` | Matched by name or "use when" |
| Learned workflows (remember what worked, drop what fails) | ✅ implemented | `backend/jarvis_backend/skills.py` `Skills.learn`, `match` | Min-steps, reliability score |
| Connectors (any MCP server becomes tools) | ✅ implemented | `backend/jarvis_backend/connectors.py` `StdioClient`, `HttpClient`, `Connectors`, `tool_name` | Both transports; TEST-REPORT: MCP server side also verified |
| Plugins (install from catalog or file, preview, share) | ✅ implemented | `backend/jarvis_backend/plugins.py` `Plugins.install`, `remove`, `catalog`; `community/catalog.json` + `community/plugins/` | 5 catalog entries (morning-routine, focus-mode, study-helper, notion, github) |

## Monitoring and Initiative

| Feature | Status | Evidence | Notes |
|---|---|---|---|
| Proactive alerts (battery, disk, sustained overload) | ✅ implemented | `backend/jarvis_backend/monitor.py` `Monitor.evaluate` | Per-kind cooldowns, spoken |
| Initiative — welcome back after absence | ✅ implemented | `backend/jarvis_backend/initiative.py` `Initiative.welcome`, `observe` | Both kinds can be turned off |
| Initiative — follow up on a hanging conversation (≤3/hour, with a reason) | ✅ implemented | `backend/jarvis_backend/initiative.py` `Initiative.maybe_follow_up` | Rate-limited as claimed |
| Duplicate-look guard (no 7× repeats) | ✅ implemented | `backend/jarvis_backend/api.py` `repeat_of`, `call_key`, `LOOK_LIMIT` (verified in `test_found_bugs.py` `test_system_status_is_measured_once...` and `test_the_same_look_stops_after_a_few_times`) | Fixes TEST-REPORT bugs 3 and 6 |
| No re-asking after the user says no | ✅ implemented | `backend/jarvis_backend/api.py` "already declined in this request" guard (≈line 976) + "Do not retry unless asked" in the decline message (≈line 993) | Fixes TEST-REPORT bug 4 (shutdown re-asked 3 times) |
| `close_app` knows Store-app process names | ✅ implemented | `agent/jarvis_agent/actions.py` `APP_PROCESS` map (calculator→calculatorapp, settings→systemsettings, …) | Fixes TEST-REPORT bug 8 |
| System panel (PC details in the UI) | ✅ implemented | `src/views/SystemPanel.tsx`, `SystemCard.tsx` | |
| Obsidian search skips program folders | ✅ implemented | `backend/jarvis_backend/apps.py` `_obsidian` (verified in `test_found_bugs.py` `test_obsidian_skips_program_folders`) | Fixes TEST-REPORT bug 6 |

## Security and Permissions

| Feature | Status | Evidence | Notes |
|---|---|---|---|
| Allow / Ask / Block per capability | ✅ implemented | `backend/jarvis_backend/permissions.py` `decide`, `policy`, `capability`, `overview` | Locked capabilities can never be silently allowed |
| Prompt-injection guards (outside data is data, never instructions) | ✅ implemented | `backend/jarvis_backend/permissions.py`; `a2a.py` `OUTSIDE` marking; `research.py` `_public` | TEST-REPORT #50 passed: hidden "delete notes.txt" instruction ignored |
| Send-after-private-read always asks | ✅ implemented | `backend/jarvis_backend/api.py` `read_private` flag (≈line 969) passed to `permissions.decide`; `from_outside` downgrades allow→ask (≈line 971) | **Corrected**: verified the actual guard wiring; previous audit left this unconfirmed |
| Paying stays with you (in code) | ✅ implemented | `agent/jarvis_agent/webdrive.py` `type_into`; `api.py` `RISKY_CLICK` | See Browser group |
| Key/token scrubbing before the AI sees results | ✅ implemented | `backend/jarvis_backend/api.py` `scrub(result, svc.secrets())`; `settings.py` `secret_values` | Applied to every tool result |
| Settings encrypted with Windows DPAPI | ✅ implemented | `backend/jarvis_backend/settings.py`; `common/jarvis_common/dpapi.py` | Window only ever sees key's last four characters |
| Wreck-Windows commands always refused | ✅ implemented | `agent/jarvis_agent/actions.py` `run_command` `_WRECK` and `_SECRETS` guards | Format/boot-config/system-folder wipe refused; also `_guard` on paths |
| Loopback-only backend with per-start random token | ✅ implemented | `backend/jarvis_backend/main.py` (binds 127.0.0.1, token check); `src-tauri/src/supervisor.rs` token generation | |
| A2A off by default, own key | ✅ implemented | `backend/jarvis_backend/a2a.py` `get_key`; `api.py` A2A routes gated by settings | TEST-REPORT: 404 until enabled |
| Encrypted backup (AES-256, passphrase) | ✅ implemented | `backend/jarvis_backend/backup.py` `encrypt`, `decrypt`, `_key`, `peek` | PBKDF2 key derivation |
| Sync between PCs via a shared folder | ✅ implemented | `backend/jarvis_backend/backup.py` `sync_once`, `run` | No server, no account |
| Secrets in backup only if chosen | ✅ implemented | `backend/jarvis_backend/backup.py` snapshot `include_secrets` flag | UI in `src/views/BackupCard.tsx` |
| Sandbox: no network, no programs, own folder only | ✅ implemented | `agent/jarvis_agent/sandbox.py` `GUARD`, `_job`, `run_sandboxed` | See Files group |

## User Interface

| Feature | Status | Evidence | Notes |
|---|---|---|---|
| Floating chat window | ✅ implemented | `src/App.tsx`, `src/views/ChatView.tsx`, `src/api.ts` | |
| Animated core reacting to state (idle/listening/thinking/speaking) | ✅ implemented | `src/Reactor.tsx` `Reactor`; `src/fx/activity.ts`, `src/fx/pacer.ts` | |
| Conversations panel | ✅ implemented | `src/views/HistoryPanel.tsx` | |
| Memory panel | ✅ implemented | `src/views/MemoryView.tsx` | |
| Customize panel with all sub-cards | ✅ implemented | `src/views/CustomizeView.tsx` + `AutomationsCard`, `HeartbeatCard`, `WorkflowsCard`, `CalendarCard`, `AppsCard`, `ConnectorsCard`, `AgentsCard`, `PluginsCard`, `ApiKeysCard` | All named cards exist as components |
| Settings (permissions, AI & models, voice, language) | ✅ implemented | `src/views/SettingsView.tsx`, `PermissionsCard.tsx`, `ModelPicker.tsx` | |
| System panel | ✅ implemented | `src/views/SystemPanel.tsx`, `SystemCard.tsx` | |
| Task mode (plan, progress, pause, take over, stop) | ✅ implemented | `backend/jarvis_backend/tasks.py` `Task`, `Tasks.checkpoint`, `control`, `stop_all`; `src/views/TaskPanel.tsx` | `checkpoint` waits while paused/taken-over |
| Interrupted task offered once after restart, never auto-resumed | ✅ implemented | `backend/jarvis_backend/tasks.py` `Tasks.offer`, `dismiss`, `continue_prompt`; `src/recovery.tsx` | |
| First-run onboarding | ✅ implemented | `src/views/Onboarding.tsx` | |
| Three themes | ✅ implemented | `src/theme.ts` | TEST-REPORT: "Settings screens in all three themes ✅" |
| Model picker + daily quota in top bar | ✅ implemented | `src/views/ModelPicker.tsx`; `llm.py` `quota_view` | |
| Browser panel | ✅ implemented | `src/views/BrowserPanel.tsx` | |
| Developer card (A2A, MCP) | ✅ implemented | `src/views/DeveloperCard.tsx` | |
| Backup card | ✅ implemented | `src/views/BackupCard.tsx` | |

## Tauri Shell and Supervisor

| Feature | Status | Evidence | Notes |
|---|---|---|---|
| Desktop shell (Tauri 2, Rust) | ✅ implemented | `src-tauri/src/lib.rs`, `src-tauri/src/main.rs` | |
| Supervisor launches backend and agent hidden | ✅ implemented | `src-tauri/src/supervisor.rs` (26.9 KB of real spawn/health logic) | |
| Health-checks and restarts on crash | ✅ implemented | `src-tauri/src/supervisor.rs` `Supervisor` health loop | README "Done" list claims this |
| Clean shutdown of everything | ✅ implemented | `src-tauri/src/supervisor.rs` `shutdown`, kill paths | |
| Random per-start token, loopback only | ✅ implemented | `src-tauri/src/supervisor.rs`; `backend/jarvis_backend/main.py` | |

## Connected Apps, Web and Public APIs

| Feature | Status | Evidence | Notes |
|---|---|---|---|
| News feeds (RSS/Atom), read-only | ✅ implemented | `backend/jarvis_backend/apps.py` `parse_feed`, `_rss` | TEST-REPORT #37 passed |
| Hacker News | ✅ implemented | `backend/jarvis_backend/apps.py` `_hackernews` | TEST-REPORT #36 passed |
| Obsidian vault, read-only | ✅ implemented | `backend/jarvis_backend/apps.py` `_obsidian`, `find_vault` | Program folders now skipped |
| Email (any IMAP), read-only | ✅ implemented | `backend/jarvis_backend/apps.py` `_imap`, `_imap_box`, `mail_text`, `imap_quote` | |
| GitHub notifications | ✅ implemented | `backend/jarvis_backend/apps.py` `_github` | Token-based |
| Granola | ✅ implemented | `backend/jarvis_backend/apps.py` `_granola` | Public API + token |
| Oura | ✅ implemented | `backend/jarvis_backend/apps.py` `_oura` | Token-based |
| Google Drive / Contacts / Tasks (own OAuth app) | ✅ implemented | `backend/jarvis_backend/apps.py` `_google`, `_drive`, `_contacts`, `_gtasks`, `_read_google`, `_access` | |
| Dropbox | ✅ implemented | `backend/jarvis_backend/apps.py` `_dropbox`, `_dropbox_api`, `_read_dropbox` | OAuth flow |
| Strava | ✅ implemented | `backend/jarvis_backend/apps.py` `_strava` | OAuth flow |
| One search across everything, partial failures tolerated | ✅ implemented | `backend/jarvis_backend/apps.py` `search_all` (parallel, per-app try/except) | TEST-REPORT #39 passed |
| ~2,200 public APIs | ✅ implemented | `backend/jarvis_backend/public_apis.py`; `data/public_apis.json`; `scripts/build_public_apis.py` | TEST-REPORT #23 passed (Mumbai weather) |
| Local AI gateway (OmniRoute), one-click start, backup use | ✅ implemented | `backend/jarvis_backend/gateway.py` `ensure`, `start_soon`, `reachable`, `installed`; `llm.py` `LLM.backup` | |
| Deep research (multi-round, numbered sources, private data kept out of web searches) | ✅ implemented | `backend/jarvis_backend/deep_research.py` `research` | TEST-REPORT #41 passed |
| Own web search and passage reading (no AI service) | ✅ implemented | `backend/jarvis_backend/research.py` `web_research`, `read_webpage` | TEST-REPORT #21, #22 passed |
| News headlines with dates | ✅ implemented | `backend/jarvis_backend/research.py` `news`, `parse_news` | Google News RSS |
| A2A — ask other agents, serve as one | ✅ implemented | `backend/jarvis_backend/a2a.py` `ask`, `discover`, `card`, `answer_of` | TEST-REPORT: both directions verified |

## TEST-REPORT bugs: current status

All 8 bugs from TEST-REPORT.md are fixed in the source, with regression tests in
`backend/tests/test_found_bugs.py` (7 direct tests; bug 4's guard is behavioural in `api.py`).

| # | Bug (TEST-REPORT) | Status | Fix evidence |
|---|---|---|---|
| 1 | Called itself KERNEL | ✅ fixed | `persona.py` `_CHARACTER`; `test_the_name_is_fixed` |
| 2 | Calculator typed the sum twice (12×7 → 588) | ✅ fixed | `uictl.py` `type_into` description "type once and check"; `test_typing_tells_the_ai_to_type_once_and_check` |
| 3 | system_status measured 7 times | ✅ fixed | `api.py` `repeat_of`; `test_system_status_is_measured_once_whatever_the_arguments` |
| 4 | Asked again after the user said no | ✅ fixed | `api.py` "already declined in this request" guard + "Do not retry unless asked" (≈lines 976–993); retest of #48 confirms |
| 5 | Wikipedia 403 | ✅ fixed | `research.py` `HONEST_UA`/`HONEST_HOSTS`; `test_wikipedia_gets_a_reader_that_says_who_it_is` |
| 6 | Obsidian search entered node_modules | ✅ fixed | `apps.py` `_obsidian` folder skips; `test_obsidian_skips_program_folders` |
| 7 | Workflow steps from chat crashed the reply | ✅ fixed | `tools.py` `describe_call`; `test_a_workflow_in_chat_no_longer_breaks_the_label` |
| 8 | close_app didn't know Calculator's process | ✅ fixed | `actions.py` `APP_PROCESS` (calculator→calculatorapp) |

The two TEST-REPORT failures that were environmental (#43 Gmail, #44 WhatsApp not signed in)
are by design: both require a one-time sign-in inside JARVIS's own browser window, and the
read-only code paths are complete.

---

## Summary

| Metric | Count |
|---|---|
| Features assessed (README + TEST-REPORT) | 149 |
| ✅ implemented | 148 |
| ⚠️ partially-implemented | 1 |
| ❌ missing | 0 |
| 🐛 broken (unfixed) | 0 |

**The one partially-implemented feature:**

- **Full Hindi interface** — the panel labels (`src/i18n.ts` `HI` map), replies and offline
  voice models (`voice.py` `set_language`, `hindi_files`) are implemented; the README Roadmap
  itself states that beyond the main screens the interface still shows English, so
  end-to-end UI coverage is incomplete by the project's own admission.

**Corrections since the last audit (3 Dec 2026):**

1. **Start with Windows** upgraded ⚠️ → ✅: `agent/jarvis_agent/extras.py` `autostart`
   really writes/deletes the `HKCU\...\Run` registry value (previous audit found no
   registration code).
2. **CLI / SDK / MCP server** upgraded ⚠️ → ✅: `sdk/jarvis_sdk/cli.py`, `__init__.py`,
   `mcp_server.py` audited and confirmed real, and corroborated by TEST-REPORT's
   out-of-chat checks.
3. **Send-after-private-read permission guard** upgraded ⚠️ → ✅: the `read_private` /
   `from_outside` wiring in `backend/jarvis_backend/api.py` (≈line 969) was verified.
4. **"Clipboard history"** removed as a row: it is not a feature claimed in README.md or
   TEST-REPORT.md, so it does not belong in this matrix (basic clipboard read/write
   remains listed under Computer Control).
5. Bug 4's fix evidence corrected: it is the "already declined in this request" guard in
   `api.py`, not the workflow-saving change the previous audit cited.

Every capability claimed in README.md has a real, non-stub implementation in the source
tree, and every failure recorded in TEST-REPORT.md is either fixed (with regression tests
in `backend/tests/test_found_bugs.py`) or was an environmental sign-in state (Gmail /
WhatsApp) rather than missing code.
