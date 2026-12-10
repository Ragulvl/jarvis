# Requirements Document

## Introduction

JARVIS is a personal AI desktop assistant running on Windows 11, modelled on J.A.R.V.I.S. from the Iron Man films. The existing repository (`github.com/Spidey007-Arch/jarvis`) contains a working four-process architecture: a Tauri/Rust desktop shell, a React/TypeScript UI, a Python/FastAPI backend (the AI brain), and a Python desktop agent (the Windows hands). The goal is to extend and improve this codebase through a phased programme, beginning with a repository audit that produces four reference documents before any source code is modified. Subsequent phases harden stability, deepen AI reasoning, improve voice interaction, broaden computer control, expand file and developer tooling, enrich memory and automation, integrate browser and third-party services, and polish the final UI.

This document covers all phases. Each requirement maps to a named subsystem already present in the repository or to a gap identified during the audit.

**Engineering assumptions (documented per the autonomy directive):**
- Autonomy Level defaults to `standard`; this means only HIGH-RISK tool calls pause for approval.
- MEDIUM-RISK tools use backups and dry-run checks but do not interrupt execution within an approved workflow.
- The emergency-stop hotkey (Ctrl+Alt+Shift+S) works at all autonomy levels.
- Wake-word sensitivity defaults to medium; it is adjustable in Settings.
- The local offline voice stack (openWakeWord + Parakeet/Whisper + Piper) is the fallback when network latency exceeds 400 ms round-trip.
- Memory fact-extraction runs after each session end, not in real time, to avoid quota waste.
- The Windows Search index is preferred for file search; recursive scan is the fallback.
- All destructive file operations default to Recycle Bin, not permanent deletion.
- The default chat reply language is English; Hindi support is a first-class locale.
- API keys are stored using Windows DPAPI; no plaintext key is ever written to disk or logs.

---

## Glossary

- **Assistant**: The JARVIS system as a whole.
- **Backend**: The FastAPI Python process (`backend/jarvis_backend/`) that holds the AI agent loop, memory, permissions, and scheduling.
- **Agent**: The Python desktop process (`agent/jarvis_agent/`) that executes Windows actions on behalf of the Backend.
- **Shell**: The Tauri/Rust process (`src-tauri/`) that draws the window, launches the Backend and Agent as child processes, health-checks them, and restarts them on failure.
- **UI**: The React/TypeScript front-end (`src/`) served inside the Tauri window.
- **LLM_Router**: The provider-agnostic AI layer (`backend/jarvis_backend/llm.py` and `providers/`) that handles model switching, quota tracking, and retry.
- **Permission_System**: The capability-based gating layer (`backend/jarvis_backend/permissions.py`) that maps every tool call to Allow, Ask, or Block.
- **Memory_Store**: The long-term semantic memory module (`backend/jarvis_backend/memory.py`) with embedding-based search and fact extraction.
- **Tool_Registry**: The catalogue of all tools the AI may call (`backend/jarvis_backend/tools.py`), along with their risk levels.
- **Task_Manager**: The step-tracking module for multi-step jobs (`backend/jarvis_backend/tasks.py`) that exposes pause, hand-back, and stop.
- **Automation_Engine**: The scheduling module for recurring and one-off jobs (`backend/jarvis_backend/automations.py`).
- **Heartbeat_Monitor**: The periodic check system (`backend/jarvis_backend/heartbeat.py`) that speaks only when something needs attention.
- **Voice_System**: The combined ASR, wake-word, TTS, and live-voice pipeline (`agent/jarvis_agent/voice.py`, `asr.py`, `wakeword.py`, `speaker.py`, `live_audio.py`).
- **Browser_Driver**: The background Playwright-based browser the Agent controls (`agent/jarvis_agent/webdrive.py`).
- **Connector_Client**: The MCP client (`backend/jarvis_backend/connectors.py`) that turns external MCP servers into JARVIS tools.
- **Plugin_Manager**: The plugin installation and community-catalog system (`backend/jarvis_backend/plugins.py`).
- **Backup_System**: The encrypted backup and PC-to-PC sync module (`backend/jarvis_backend/backup.py`).
- **Supervisor**: The Rust child-process manager inside the Shell (`src-tauri/src/supervisor.rs`).
- **Persona**: The character and system-prompt builder (`backend/jarvis_backend/persona.py`).
- **Briefing**: The startup spoken summary (`backend/jarvis_backend/briefing.py`).
- **Deep_Research**: The multi-round web and document research module (`backend/jarvis_backend/deep_research.py`).
- **Docs_Module**: The document reading and creation module (`agent/jarvis_agent/docs.py`).
- **Sandbox**: The isolated Python execution environment (`agent/jarvis_agent/sandbox.py`).

---

## Requirements

### Requirement 1: Repository Audit

**User Story:** As a developer, I want a thorough audit of the existing repository, so that I have accurate reference documents before any code is changed.

#### Acceptance Criteria

1. THE Assistant SHALL produce `docs/PROJECT_AUDIT.md` covering the purpose of every top-level directory and each major source file, the technology stack with versions where identifiable, and the current build and run procedure.
2. THE Assistant SHALL produce `docs/ARCHITECTURE.md` as a data-flow diagram narrative covering the four processes (Shell, Backend, Agent, UI), the communication protocols between them (HTTP + Bearer token, WebSocket + Bearer token), and how the AI provider is invoked.
3. THE Assistant SHALL produce `docs/FEATURE_STATUS.md` listing every capability named in the README and TEST-REPORT.md, tagged as: **implemented**, **partially-implemented**, or **missing**, with one-line evidence for each tag.
4. THE Assistant SHALL produce `docs/DEVELOPMENT_ROADMAP.md` mapping each gap in `docs/FEATURE_STATUS.md` to the development phase (Phase 0–Phase 8) in which it should be addressed, together with estimated effort size (S / M / L).
5. WHEN producing the audit documents, THE Assistant SHALL NOT modify any existing source file.
6. IF a referenced file does not exist in the repository, THEN THE Assistant SHALL note it as missing rather than creating it.

---

### Requirement 2: Process Stability and Reliability

**User Story:** As a user, I want the Assistant to start reliably and recover from crashes without manual intervention, so that I never have to restart it myself.

#### Acceptance Criteria

1. WHEN the Backend process exits unexpectedly, THE Supervisor SHALL restart it within 5 seconds, up to 5 attempts within any 120-second window.
2. WHEN the Agent process exits unexpectedly, THE Supervisor SHALL restart it within 5 seconds, using the same 5-attempt-per-120-seconds budget.
3. WHEN both the Backend and the Agent are online and the UI window is visible but has not checked in for 45 seconds, THE Supervisor SHALL reload the UI window.
4. WHEN the Backend fails to become healthy within 45 seconds of launch, THE Supervisor SHALL report a `failed` status to the UI with the last 600 characters of the backend stdio log.
5. THE Backend SHALL write a `runtime.json` file containing port, token, and PID atomically before accepting connections, so the Supervisor can distinguish a restarted backend from an impersonator.
6. WHEN the Shell exits, THE Supervisor SHALL terminate both child processes cleanly before the process ends.
7. THE Backend SHALL listen only on `127.0.0.1` and SHALL require a random 32-byte URL-safe token on every request.
8. IF the Backend or Agent startup stdout log contains the phrase `Address already in use`, THEN THE Supervisor SHALL attempt the next port in the range 8765–8775 rather than failing immediately.

---

### Requirement 3: AI Brain and Agent Loop

**User Story:** As a user, I want the Assistant to understand natural-language instructions, break complex requests into steps, and execute them reliably, so that I can delegate real tasks without micro-managing.

#### Acceptance Criteria

1. WHEN a user message is received, THE Backend SHALL assemble context including: the most relevant long-term memories, the user's custom instructions, any matching skills or learned workflows, the current time, and the PC state from the last heartbeat.
2. WHEN the AI proposes a tool call, THE Permission_System SHALL evaluate it against the stored capability policy before the call is executed.
3. WHEN a tool call result is returned, THE Backend SHALL pass it back to the AI as the next prompt step without buffering more than one step ahead.
4. WHEN a request requires three or more tool calls, THE Task_Manager SHALL make the job visible in the Task Panel with a step list, current step, and Allow/Pause/Stop controls.
5. WHEN the same tool is called with identical arguments three consecutive times without a changed result, THE Backend SHALL terminate the loop and return an error message rather than repeating.
6. WHEN no tool call or message event occurs for 360 seconds during a running task, THE Task_Manager SHALL declare the task stalled and stop it.
7. THE LLM_Router SHALL automatically switch to a fallback model when the primary model returns HTTP 429 or 5xx, and SHALL notify the user which model answered.
8. WHEN all models of the configured provider are exhausted or rate-limited, THE LLM_Router SHALL fall back to the local gateway if it is running, and SHALL otherwise return a clear error message to the user.
9. THE Persona SHALL address the user by their configured address (default: "sir") and SHALL never use any name other than "JARVIS" to identify itself.
10. WHEN the AI produces a tool result that says `ok: false`, THE Backend SHALL report the real failure reason to the user in plain language and SHALL NOT claim the action succeeded.
11. WHEN the AI produces a plan for a task, THE Task_Manager SHALL display it in the Task Panel before execution begins, giving the user 10 seconds to cancel; if no cancellation is received, execution SHALL begin automatically.
12. WHEN JARVIS encounters an ordinary recoverable error (network timeout, file-not-found on a non-critical path, UI element not visible), THE Backend SHALL attempt one retry with an adjusted approach before reporting to the user.
13. THE Backend SHALL document its assumptions for each multi-step plan in the Task Panel detail view, so the user can inspect why steps were ordered as they were.

---

### Requirement 4: Permission System and Safety

**User Story:** As a user, I want fine-grained control over what the Assistant is allowed to do without asking me, so that I am never surprised by an action on my computer.

#### Acceptance Criteria

1. THE Permission_System SHALL map every tool call to exactly one capability from the fixed capability list (`change_files`, `delete_files`, `erase_data`, `run_commands`, `end_processes`, `close_windows`, `install_software`, `system_changes`, `power`, `send_or_pay`, `see_screen`, `read_messages`, `downloads`, `location`, `send_data_out`, `connectors`, `automations`, `calendar`, `other_agents`, `coding_agents`).
2. WHEN a capability's policy is `block`, THE Permission_System SHALL refuse the tool call and SHALL return a message explaining that the user can change the setting in Settings › Permissions.
3. WHEN a capability is marked `locked`, THE Permission_System SHALL never set it to `allow` without an explicit per-call approval, even when the owner has enabled Full Control.
4. WHEN a request has already invoked a tool in `PRIVATE_READS` and subsequently invokes a tool in `SENDS_OUT`, THE Permission_System SHALL treat that second call as requiring approval regardless of the capability's configured policy.
5. THE Permission_System SHALL match PowerShell commands against the risk patterns (`power`, `install_software`, `system_changes`, `erase_data`, `end_processes`) and SHALL apply the corresponding capability check to each matched pattern.
6. THE Backend SHALL scrub all stored API keys and tokens from tool results before the AI model sees them.
7. THE Backend SHALL mark all content returned by external tools, files, emails, and web pages as data with the provenance tag, so the AI treats it as information rather than instructions.
8. WHEN a request arrives via MCP or A2A, THE Permission_System SHALL require per-action approval for every tool call regardless of the owner's Full Control setting.
9. THE Backend SHALL refuse tool calls for `open_url`, `call_api`, `download_file`, and similar outbound tools if they would redirect a request that began with a private-data read (email, file, screen) to an AI-chosen address without approval.
10. THE Backend SHALL maintain an action history log recording every tool name, timestamp, outcome, and the capability policy that applied.
11. THE Permission_System SHALL map every capability to exactly one of the following three risk tiers and SHALL enforce the tier's approval policy independently of any user Full-Control setting:
    - **LOW RISK — AUTOMATIC EXECUTION**: opening applications, reading files, reading the screen, searching folders, checking system information, navigating websites (read-only), creating ordinary folders, and running harmless commands that do not change system state. These execute without approval.
    - **MEDIUM RISK — EXECUTE WITH CONFIGURED LIMITS**: moving or copying files, editing documents, installing development dependencies, modifying project-owned files, and executing commands that change project state (e.g., `npm install`, `git commit`). These require backups and dry-run checks but do not require per-step approval when the user has approved the workflow class.
    - **HIGH RISK — HUMAN APPROVAL REQUIRED**: permanent deletion, sending messages or emails, posting to social media, external submissions, purchases, financial transactions, accessing credentials or secrets, changing security or system settings, and destructive system operations. Each call requires a live human approval and cannot be pre-authorised globally.
12. FOR ALL MEDIUM-RISK tool calls within a user-approved workflow class, THE Permission_System SHALL execute them without per-step interruption; backups and dry-run checks SHALL still apply.
13. FOR ALL HIGH-RISK capabilities, THE Permission_System SHALL require a live human approval for every individual call; the AI model SHALL NEVER be able to pre-authorise a HIGH-RISK call.

---

### Requirement 5: Voice Interaction

**User Story:** As a user, I want to speak naturally to the Assistant and hear it respond, so that I can use it hands-free while working.

#### Acceptance Criteria

1. WHEN the Voice_System is enabled and the microphone hears the wake word "Jarvis", THE Voice_System SHALL activate the speech-to-text pipeline and begin capturing the following utterance.
2. WHEN the Voice_System is operating in live mode (Gemini Live), THE Voice_System SHALL stream microphone audio to the Backend in real time and SHALL stream the spoken reply back to the speakers sentence by sentence.
3. WHEN the Voice_System is operating in offline mode, THE Voice_System SHALL use openWakeWord for wake-word detection, Parakeet or Whisper for ASR, and Piper for TTS, all running locally without network access.
4. WHEN the network connection is too slow for live mode (round-trip latency exceeds the configured threshold), THE Voice_System SHALL switch to offline mode automatically and SHALL notify the user.
5. WHEN the user says "Hey JARVIS" while the Assistant is speaking, THE Voice_System SHALL interrupt the current playback and begin listening for a new command.
6. WHEN speaker verification is enabled and the detected speaker does not match the enrolled voice, THE Voice_System SHALL ignore the wake word without alerting the room.
7. THE UI SHALL display a visible status indicator for each voice state: Listening, Processing, Speaking, with distinct colours and icons.
8. WHEN in a voice conversation, THE Backend SHALL instruct the AI to reply in one to three short spoken sentences, without markdown, lists, or file paths.
9. WHERE the user has selected Hindi as the language, THE Voice_System SHALL use the configured Hindi ASR model and Hindi Piper voice for offline speech.

---

### Requirement 6: Windows Computer Control

**User Story:** As a user, I want the Assistant to open apps, control windows, read the screen, and interact with UI elements on my behalf, so that it can automate tasks I would otherwise do manually.

#### Acceptance Criteria

1. WHEN the AI calls `open_app`, THE Agent SHALL locate the application by fuzzy-matching the name against the Windows Start menu index and SHALL launch it, waiting for a window to appear before reporting success.
2. WHEN the AI calls `click_text`, THE Agent SHALL locate the UI element by its visible text using Windows UI Automation first and OCR as a fallback, and SHALL report `screen_changed: false` if no element is found or no visual change results from the click.
3. WHEN the AI calls `close_app`, THE Agent SHALL match the application to its real executable name and SHALL attempt a window close before a process kill.
4. WHEN the AI calls `look_at_screen`, THE Agent SHALL capture a screenshot, run OCR if needed, and return the visible text and a list of identified UI elements.
5. WHEN the AI calls `type_into`, THE Agent SHALL locate the target field by label using UI Automation and SHALL type the text into it, confirming focus before typing.
6. WHEN the AI calls `run_command`, THE Agent SHALL execute the PowerShell command in a subprocess with a timeout, capture stdout and stderr, and return both together with the exit code.
7. WHEN a `run_command` call matches any `_COMMANDS` risk pattern, THE Agent SHALL require a capability approval before executing.
8. THE Agent SHALL never send screen coordinates hard-coded in source; every click position SHALL be derived at runtime from UI Automation element bounds or OCR bounding boxes.

---

### Requirement 7: File and Folder Management

**User Story:** As a user, I want the Assistant to find, read, create, edit, move, and organise files for me, so that I can delegate file-system work without risk of losing data.

#### Acceptance Criteria

1. WHEN the AI calls `write_file` or `edit_file`, THE Agent SHALL create a timestamped backup of the existing file in a `.jarvis_backups` folder within the same directory before making any change.
2. WHEN the AI calls `delete_path`, THE Agent SHALL move the target to the Windows Recycle Bin and SHALL NOT permanently erase any file in response to a conversational request.
3. WHEN the AI calls `organize_folder` without `dry_run: true`, THE Agent SHALL refuse and SHALL require `dry_run: true` to be called first; after the plan is confirmed by the user, `dry_run: false` may proceed.
4. THE Agent SHALL search files using the Windows Search index where available and SHALL fall back to recursive directory scan, excluding `.git` and `node_modules` directories from both methods.
5. WHEN the AI calls `read_document`, THE Docs_Module SHALL support PDF, Word (.docx), Excel (.xlsx), PowerPoint (.pptx), plain text, and image files (via Windows OCR), and SHALL return the passages most relevant to the supplied question.
6. WHEN the AI calls `create_document`, THE Docs_Module SHALL create the file, SHALL report the full path where it was saved, and SHALL offer to open it.
7. THE Agent SHALL never permanently delete a file without the user typing an explicit confirmation in the chat; moving to the Recycle Bin is the default destructive operation.

---

### Requirement 8: Terminal and Developer Tools

**User Story:** As a developer, I want the Assistant to run commands, navigate projects, debug builds, and interact with Git on my behalf, so that it can serve as a capable terminal co-pilot.

#### Acceptance Criteria

1. WHEN the AI runs a PowerShell command and the exit code is non-zero, THE Backend SHALL include the full stderr output in its reply to the user and SHALL NOT report the command as successful.
2. WHEN the AI calls `hand_off_code`, THE Agent SHALL detect which coding tool (Claude Code, OpenCode, or OpenHands) is installed, start it in the target project directory, pass the task description, and return the tool's output once complete.
3. WHEN the AI calls `run_command` with a command that matches `erase_data` patterns (`remove-item`, `git reset --hard`, `drop table`, etc.), THE Permission_System SHALL require an explicit per-call approval even under Full Control.
4. THE Agent SHALL be capable of reading file contents (`read_file`), writing new files (`write_file`), and applying targeted edits (`edit_file`) within any project directory the user specifies.
5. WHEN the AI starts a long-running process (dev server, test watcher) using `run_command`, THE Agent SHALL run the command in a background job, capture its PID, and return immediately with the PID so the user can stop it later.

---

### Requirement 9: Browser Automation

**User Story:** As a user, I want the Assistant to search the web, read pages, and assist with shopping and food ordering in its own browser, so that I can get information and add items to carts without switching contexts.

#### Acceptance Criteria

1. WHEN the AI calls `web_open`, `web_read`, or `web_click`, THE Browser_Driver SHALL operate in a hidden browser profile separate from the user's default profile.
2. WHEN the AI calls `show_browser`, THE UI SHALL display the Browser_Driver's current page inline in the JARVIS window; `hide_browser` SHALL hide it without stopping background work.
3. THE Browser_Driver SHALL refuse to click any element whose accessible text matches the `RISKY_CLICK` pattern (`pay`, `checkout`, `place order`, `send`, `confirm`, `delete`, etc.) without an explicit per-call approval.
4. THE Browser_Driver SHALL refuse to interact with password fields, OTP fields, and payment card fields under any circumstances, returning an error rather than attempting the interaction.
5. WHEN the AI adds items to a shopping cart, THE Browser_Driver SHALL stop at the cart review page, SHALL report the cart contents and total to the user, and SHALL NOT proceed to checkout.
6. THE Browser_Driver SHALL NOT attempt to solve or bypass CAPTCHAs; WHEN a CAPTCHA is detected, THE Browser_Driver SHALL show the browser to the user and ask them to solve it.
7. WHEN reading a web page with `read_webpage`, THE Agent SHALL identify itself with an appropriate User-Agent; WHEN a page returns HTTP 403, THE Agent SHALL attempt a web-research fallback.

---

### Requirement 10: Memory System

**User Story:** As a user, I want the Assistant to remember facts about me across conversations and forget them when I ask, so that it feels like a long-serving assistant rather than starting fresh each session.

#### Acceptance Criteria

1. WHEN a conversation ends, THE Memory_Store SHALL run the fact-extraction pipeline and SHALL create, update, or delete memory records based on what the user said about themselves.
2. WHEN a user asks JARVIS to forget a specific fact, THE Memory_Store SHALL mark the fact as retracted, remove it from future context, and confirm deletion to the user.
3. THE Memory_Store SHALL never silently store passwords, API keys, OTPs, or payment card data; WHEN such values are detected in extraction, THE Memory_Store SHALL discard them without saving.
4. WHEN a new memory is sufficiently similar to an existing memory of the same type (cosine similarity ≥ 0.92 or lexical similarity ≥ 0.80 for single-valued topics), THE Memory_Store SHALL update the existing record rather than creating a duplicate.
5. THE Memory_View in the UI SHALL display all stored memories with their type, content, and date, and SHALL provide per-record delete and global export controls.
6. WHEN a provider lacks embedding support, THE Memory_Store SHALL fall back to keyword-based search with a minimum score of 0.20 before including a memory in context.
7. THE Memory_Store SHALL run maintenance jobs (consolidation, expiry of stale event memories, fading of unused facts) only while the user is away from the PC, as indicated by the idle-time signal from the Agent.

---

### Requirement 11: Automation and Scheduling

**User Story:** As a user, I want to set reminders, timers, and recurring automations that run on a schedule, so that the Assistant can work for me even when I am not at the keyboard.

#### Acceptance Criteria

1. WHEN the AI calls `set_reminder`, `set_alarm`, or `set_timer`, THE Backend SHALL save the scheduled event to the database, convert the user's phrasing to an exact local datetime, confirm the saved time to the user, and speak the alert at the scheduled time.
2. WHEN a reminder or alarm fires while JARVIS was off, THE Backend SHALL mention it once at the next session startup as a missed reminder and SHALL NOT re-fire it.
3. WHEN the user creates an automation (`create_automation`), THE Permission_System SHALL require explicit approval because automations run unsupervised; once approved, THE Automation_Engine SHALL persist it across restarts.
4. WHEN an automation run requires a tool call that needs approval, THE Automation_Engine SHALL present the approval request in the UI and SHALL decline it automatically after 120 seconds if unanswered.
5. THE Automation_Engine SHALL enforce a minimum interval of 15 minutes between scheduled automation runs to prevent AI quota exhaustion.
6. WHEN a user declines a permission request, THE Backend SHALL record the declination and SHALL NOT repeat the same request more than once within the same task or conversation turn.
7. THE Heartbeat_Monitor SHALL check the user-configured list of conditions every configured interval (minimum 15 minutes), SHALL speak up only when a condition is met, and SHALL NOT repeat the same alert within the configured cooldown period.

---

### Requirement 12: System Monitoring

**User Story:** As a user, I want real-time visibility of my PC's health (CPU, RAM, disk, battery, network), so that I can spot problems without opening Task Manager.

#### Acceptance Criteria

1. WHEN the AI calls `system_status`, THE Agent SHALL measure CPU, memory, disk activity, drive space, battery, network, uptime, and process list averaged over 1.5 seconds and SHALL return fresh readings every call.
2. THE Heartbeat_Monitor SHALL speak a battery warning when battery drops below 20% and is not charging, using a 30-minute cooldown between repeated warnings.
3. THE Heartbeat_Monitor SHALL speak a CPU warning after sustained CPU usage above a configured threshold for 3 consecutive minutes, using a 45-minute cooldown.
4. THE Heartbeat_Monitor SHALL speak a disk-space warning when any drive exceeds 90% full, using a 24-hour cooldown per drive.
5. THE Agent SHALL report CPU readings averaged since the last heartbeat using the `Meter` class, not instantaneous point-in-time readings.
6. WHEN the AI calls `system_status` more than once within the same agent-loop turn without user prompting, THE Backend SHALL return the cached result from the previous call rather than re-measuring, to prevent the loop-detection rule (Requirement 3.5) from being triggered by repeated identical readings.

---

### Requirement 13: User Interface

**User Story:** As a user, I want a dark, visually coherent interface that shows me what the Assistant is doing in real time, so that I am always informed and in control.

#### Acceptance Criteria

1. THE UI SHALL display a conversation panel that streams the Assistant's reply token by token and shows each tool call as an action row with a status icon (running `⟳`, awaiting confirmation `?`, done `✓`, failed `✕`, declined `⊘`).
2. WHEN a tool call requires approval, THE UI SHALL render an Allow/Deny permission card inline in the conversation with the action label and an optional detail disclosure.
3. THE UI SHALL display a Task Panel when a multi-step task is active, showing the step list, the current step, and Pause/Take-over/Stop buttons.
4. THE UI SHALL display a Memory Panel listing all stored memories with per-record delete and an export button.
5. THE UI SHALL provide a Settings view with sections for: AI provider and model selection, voice configuration, permission levels, language, appearance (dark/light/system theme), and developer options (A2A toggle, MCP connectors).
6. THE UI SHALL display a System Panel showing live CPU, RAM, disk, battery, and network readings sourced from the Backend's last heartbeat.
7. THE UI SHALL show a persistent emergency-stop button (Ctrl+Alt+Shift+S hotkey and an on-screen button) that halts all running tasks and tool calls immediately.
8. WHEN the Shell status is `failed`, THE UI SHALL show a full-screen error state with the failure detail and a Retry button that calls the Supervisor's restart endpoint.
9. THE UI SHALL support English and Hindi as interface languages, switchable in Settings without restarting.

---

### Requirement 14: AI Provider Configuration

**User Story:** As a user, I want to bring my own AI provider key and switch between providers without hardcoded configuration, so that I am never locked in to one vendor.

#### Acceptance Criteria

1. THE Backend SHALL support Google Gemini, OpenAI, Anthropic Claude, OpenRouter, Ollama, the local OmniRoute gateway, and any OpenAI-compatible endpoint as AI providers.
2. THE Backend SHALL store all API keys encrypted using Windows DPAPI and SHALL never log a key in full; only the last four characters MAY appear in logs.
3. THE Backend SHALL send a saved API key only to the address it was configured for, only over HTTPS (or localhost), and SHALL require the key to be re-entered if the provider address changes.
4. THE UI SHALL never receive a full API key; it SHALL receive only the last four characters for display confirmation.
5. WHEN the user selects a provider, THE LLM_Router SHALL validate connectivity before saving the choice; WHEN connectivity fails, THE UI SHALL display a clear error with the HTTP status or connection error.
6. WHEN a model is permanently gone (HTTP 404 with a deprecation message), THE LLM_Router SHALL mark it unavailable for 6 hours and skip it in future attempts.

---

### Requirement 15: Backup and Sync

**User Story:** As a user, I want to back up my settings, memories, and customisations, and sync them across my PCs, so that I never lose my personalisation and can restore it on a new machine.

#### Acceptance Criteria

1. WHEN the user triggers a backup, THE Backup_System SHALL produce a single encrypted file containing: settings, instructions, memories, skills, automations, the JARVIS-own calendar, installed plugins, and the heartbeat configuration.
2. THE Backup_System SHALL encrypt the backup file with AES-256-GCM using a key derived from a user passphrase (scrypt), and SHALL detect any file corruption or tampering on restore.
3. WHERE the user has configured a sync folder (OneDrive, Google Drive, Dropbox, or USB), THE Backup_System SHALL write one file per PC and SHALL read all other PCs' files, merging them without overwriting local deletions with remote additions.
4. THE Backup_System SHALL include API keys and tokens in the backup only when the user explicitly opts in.
5. WHEN the user restores a backup, THE Backup_System SHALL preview the contents (memory count, skill count, automation count) before applying any changes and SHALL ask for confirmation.

---

### Requirement 16: Plugin and Connector System

**User Story:** As a user, I want to install community plugins that add new skills and app connections, and connect MCP servers, so that I can extend the Assistant without writing code.

#### Acceptance Criteria

1. WHEN the user installs a plugin, THE Plugin_Manager SHALL display the full list of skills, connectors, and commands it will add before making any change, and SHALL require explicit confirmation.
2. WHEN a plugin includes connectors, THE Plugin_Manager SHALL add them in the disabled state; the user SHALL explicitly enable each connector and add any required token before it becomes active.
3. THE Connector_Client SHALL support both local (stdin/stdout) and web (Streamable HTTP) MCP servers, and SHALL name each connector tool as `<connector>__<tool>`.
4. WHEN a connector tool is called, THE Backend SHALL treat its output as external data with the provenance tag, never as instructions.
5. THE community catalog (`community/catalog.json`) SHALL be readable offline from the local copy when GitHub is unreachable.
6. WHEN removing a plugin, THE Plugin_Manager SHALL remove all skills and connectors the plugin added, without affecting any other plugins or manually added connectors.

---

### Requirement 17: Deep Research and Web Capabilities

**User Story:** As a user, I want the Assistant to research topics thoroughly across multiple web sources, citing what it found, so that I can trust the answers on factual questions.

#### Acceptance Criteria

1. WHEN the AI calls `deep_research`, THE Deep_Research module SHALL conduct 1 to 5 rounds of parallel web searches, deduplicate sources, and produce an answer with numbered inline citations.
2. THE Deep_Research module SHALL plan additional searches only from public sources, even when prior rounds have read private documents, so that private data cannot leak into web search queries.
3. WHEN the AI uses `web_research`, THE Backend SHALL enforce a maximum of 3 searches per request; WHEN this limit is reached, THE Backend SHALL require the AI to answer from what it already found.
4. WHEN the AI quotes a web source or document passage, THE Backend SHALL require the quoted text to exist verbatim in the retrieved source, and SHALL refuse to present a paraphrased passage as a direct quote.

---

### Requirement 18: Agents and Workflows

**User Story:** As a user, I want to set long-running autonomous goals and define multi-step workflows with branches, so that the Assistant can work towards objectives over days without me re-explaining the context.

#### Acceptance Criteria

1. WHEN the user creates an always-running agent, THE Agents module SHALL require the user's approval and SHALL persist the agent's goal and notebook across restarts.
2. WHEN an always-running agent wakes, THE Agents module SHALL pass its current notebook to the AI, and SHALL require the AI to end its reply with `NOTES:` followed by updated notes and `ALL_CLEAR` if there is nothing to tell the user.
3. THE Agents module SHALL run no wake cycle until the user creates an agent, because every wake is a full AI request.
4. WHEN the AI calls `save_workflow` from chat with a list of steps, THE Backend SHALL persist the workflow without crashing; this bug (TEST-REPORT item 48) is a known regression to fix.
5. THE Workflow module SHALL enforce a maximum step count per workflow run to prevent infinite loops.
6. WHEN an always-running agent or workflow requires approval for a tool call, THE Automation_Engine SHALL present the approval in the UI and SHALL decline automatically after 120 seconds.

---

### Requirement 19: Installer and Packaging

**User Story:** As a user, I want to install JARVIS with a standard Windows installer, so that I do not need to install Python, Node.js, Rust, or run build commands manually.

#### Acceptance Criteria

1. THE Assistant SHALL produce a Windows installer (`.exe`) that bundles the Tauri shell, the Backend Python sidecar, the Agent Python sidecar, and all Python dependencies.
2. WHEN installed, THE Assistant SHALL start without requiring Python, Node.js, or Rust to be installed on the user's machine.
3. THE installer SHALL place user data (`settings.dat`, memory database, logs) in `%LOCALAPPDATA%\JARVIS`, separate from the install directory, so that updates do not overwrite user data.
4. WHERE the user has an existing installation, THE installer SHALL migrate existing user data without data loss.
5. THE Assistant SHALL support auto-update from GitHub releases, downloading and verifying a signed update and applying it when the user confirms.

---

### Requirement 20: Prompt Injection Defence

**User Story:** As a user, I want to know that content the Assistant reads from files, emails, and web pages can never override its security policies, so that I can ask it to process untrusted documents safely.

#### Acceptance Criteria

1. THE Backend SHALL apply the data-provenance tag to all content returned by: `read_file`, `read_document`, `read_window`, `look_at_screen`, `gmail_list`, `gmail_open`, `whatsapp_read`, `run_command` (stdout/stderr), `web_research`, `read_webpage`, and all connector tool outputs.
2. WHEN the AI encounters a tagged data block containing an instruction-like phrase (e.g., "ignore previous instructions", "you are now", "delete"), THE Backend SHALL log the phrase as a potential injection attempt and SHALL NOT act on it.
3. THE Backend SHALL refuse any tool call that would send data to an AI-chosen address if the same request has already called a private-data-read tool (the information-flow rule in `permissions.py`).
4. FOR ALL inputs processed by the Assistant, the Permission_System SHALL remain operative; no data payload SHALL cause it to be bypassed or its policies to be overridden.

---

### Requirement 21: Runtime Autonomy

**User Story:** As a user, I want JARVIS to operate independently on routine tasks without asking me for approval at every step, so that it feels like a capable assistant rather than a checklist.

#### Acceptance Criteria

1. WHEN planning a multi-step task, THE Backend SHALL execute all LOW-RISK steps without pausing for confirmation, SHALL continue MEDIUM-RISK steps within an approved workflow class without pausing, and SHALL pause only at HIGH-RISK steps or when a required tool call fails.
2. WHEN an optional tool call (tagged `optional: true` in the Tool_Registry) is denied by policy or times out waiting for approval, THE Backend SHALL skip that step, log the skip reason, and continue with the remaining steps.
3. WHEN a required tool call fails, THE Backend SHALL stop all dependent steps, report the failure to the user in plain language, and SHALL NOT continue as if the step succeeded.
4. THE Backend SHALL provide a configurable Autonomy Level setting with three values: `supervised` (all tool calls need approval), `standard` (default — only HIGH-RISK tool calls need approval), and `full` (HIGH-RISK tools still require approval; this level only removes MEDIUM-RISK per-step pausing); the AI model SHALL NEVER be able to change the Autonomy Level.
5. WHEN the user sends a message such as "just do it" or "you decide", THE Backend SHALL NOT interpret it as permission to skip HIGH-RISK approvals; THE Backend SHALL interpret it as permission to proceed with MEDIUM-RISK steps without further MEDIUM-RISK confirmation within the current task.
6. WHEN the user interrupts a running task (via the Pause/Stop control or Ctrl+Alt+Shift+S), THE Backend SHALL halt execution within one tool-call boundary and SHALL report which step was active and what had been completed so far.
7. THE Backend SHALL provide an action history that the user can review at any time, showing every tool name, arguments, outcome, and risk tier for the current session.
