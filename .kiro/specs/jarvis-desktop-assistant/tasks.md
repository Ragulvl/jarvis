# Implementation Plan: JARVIS Desktop Assistant

## Overview

This plan converts the approved requirements and design into an ordered series of coding tasks. Each task is scoped to one focused session, identifies exact files to change, lists dependencies, states acceptance criteria, and provides a test command. Tasks are grouped into phases that mirror the development roadmap; each phase ends with a gate task that must pass before the next phase begins.

Flags used throughout:
- **[BUGFIX]** — fixes a known regression
- **[SECURITY]** — security-critical implementation
- **[REQUIRES: API_KEY]** — needs a live provider key to run
- **[REQUIRES: MICROPHONE]** — needs audio hardware
- **[REQUIRES: GPU — optional, CPU fallback available]** — GPU accelerates but is not required

---

## Tasks

### Phase 0 — Repository Audit

- [x] 1. Audit repository layout and produce PROJECT_AUDIT.md
  - Read every top-level directory and each major source file in `backend/jarvis_backend/`, `agent/jarvis_agent/`, `src/`, and `src-tauri/`.
  - Build a dependency table from `pyproject.toml`, `package.json`, `Cargo.toml`, recording package, version, role, and where used.
  - Document the current build procedure (prerequisites → frontend → backend packaging → Tauri build) and run procedure (dev mode vs installed mode, required env vars).
  - Write output to `docs/PROJECT_AUDIT.md` following the structure in design §Phase 0 Deliverables.
  - _Requirements: 1.1_

- [x] 2. Produce ARCHITECTURE.md with data-flow narrative
  - Write a narrative covering the four processes (Shell, Backend, Agent, UI).
  - Include a Mermaid `sequenceDiagram` covering startup and a steady-state request round-trip.
  - Document each communication protocol (HTTP + Bearer, WebSocket + Bearer, stdio).
  - Document the token lifecycle (generation, injection via env, verification).
  - Document the AI provider invocation path (context assembly → LLM call → streaming reply).
  - Write output to `docs/ARCHITECTURE.md`.
  - _Requirements: 1.2_

- [x] 3. Produce FEATURE_STATUS.md
  - Cross-reference every capability named in `README.md` and `TEST-REPORT.md` against the source tree.
  - Tag each capability as `implemented`, `partially-implemented`, or `missing` with one-line evidence.
  - Write output to `docs/FEATURE_STATUS.md` following the table in design §Phase 0 Deliverables.
  - _Requirements: 1.3_

- [x] 4. Produce DEVELOPMENT_ROADMAP.md
  - Map each gap from FEATURE_STATUS.md to a phase (Phase 0–8), affected files, and estimated effort (S/M/L).
  - Write output to `docs/DEVELOPMENT_ROADMAP.md` following the structure in design §Phase 0 Deliverables.
  - _Requirements: 1.4_

- [x] 5. Phase 0 gate — verify audit documents
  - Confirm all four docs files exist: `docs/PROJECT_AUDIT.md`, `docs/ARCHITECTURE.md`, `docs/FEATURE_STATUS.md`, `docs/DEVELOPMENT_ROADMAP.md`.
  - Confirm no existing source file has been modified (use `git diff --name-only` to check).
  - _Requirements: 1.5, 1.6_
  - Ensure all tests pass, ask the user if questions arise.

---

### Phase 1 — Stability and Reliability

- [x] 6. [BUGFIX] Fix save_workflow crash (TEST-REPORT item 48)
  - Reproduce the crash by calling `save_workflow` with a list of steps in `backend/jarvis_backend/workflows.py`.
  - Identify the failing code path (likely a missing `await`, a missing DB column, or a JSON serialisation error).
  - Fix the crash so `save_workflow` persists a workflow and returns its ID without raising.
  - Add a regression test in `backend/tests/test_found_bugs.py`.
  - Files: `backend/jarvis_backend/workflows.py`, `backend/tests/test_found_bugs.py`
  - _Requirements: 18.4_
  - Test command: `python -m pytest backend/tests/test_found_bugs.py -k "workflow" -v`

- [x] 7. Implement runtime.json atomic write in backend startup
  - In `backend/jarvis_backend/main.py`, write `{"port": N, "token": "...", "pid": N}` using the write-to-tmp-then-`os.replace` pattern before `uvicorn` begins accepting connections.
  - Add a `PID_FILE` write to `%LOCALAPPDATA%\JARVIS\shell.pid` on Shell side (note in `src-tauri/src/main.rs` or `supervisor.rs`).
  - Add a stale-file detection check: on startup, read `runtime.json`; if `pid` does not match a live process, overwrite.
  - Files: `backend/jarvis_backend/main.py`, `src-tauri/src/main.rs`
  - _Requirements: 2.5_
  - Test command: `python -m pytest backend/tests/test_api.py -k "runtime_json" -v`

- [x] 8. Implement Supervisor restart policy in Tauri Shell
  - In `src-tauri/src/supervisor.rs` (create if absent), implement the 5-attempts-per-120-second restart window for both Backend and Agent child processes.
  - On the 5th failure within the window, emit a `failed` status event carrying the last 600 characters of stdio.
  - Implement the 45-second healthy-startup timeout that reports `failed` to the UI.
  - Implement the 45-second UI-alive watchdog that calls `window.reload()`.
  - Files: `src-tauri/src/supervisor.rs`, `src-tauri/src/main.rs`
  - _Requirements: 2.1, 2.2, 2.3, 2.4_
  - Test command: `cargo test --manifest-path src-tauri/Cargo.toml -- supervisor`

- [x] 9. Implement localhost-only binding and Bearer token enforcement
  - Ensure `uvicorn` starts with `host="127.0.0.1"` in `backend/jarvis_backend/main.py`.
  - Add a FastAPI dependency `verify_token` that reads `Authorization: Bearer {TOKEN}` and returns HTTP 401 if missing or mismatched. Apply to all routes except `/health`.
  - Generate the token as `secrets.token_urlsafe(32)` in `main.py` and pass it via the `JARVIS_TOKEN` environment variable.
  - Files: `backend/jarvis_backend/main.py`, `backend/jarvis_backend/gateway.py`
  - _Requirements: 2.7_
  - Test command: `python -m pytest backend/tests/test_api.py -k "auth" -v`

- [x] 10. Implement port-collision fallback (8765–8775)
  - In `backend/jarvis_backend/main.py`, attempt to bind starting at port 8765. On `OSError` with "address already in use", increment port and retry up to port 8775.
  - In `src-tauri/src/supervisor.rs`, watch the backend's stdout for the `Address already in use` string and pass the next port in `JARVIS_PORT`.
  - Files: `backend/jarvis_backend/main.py`, `src-tauri/src/supervisor.rs`
  - _Requirements: 2.8_
  - Test command: `python -m pytest backend/tests/test_api.py -k "port_collision" -v`

- [x] 11. Implement GET /health endpoint
  - Add `GET /health` to `backend/jarvis_backend/api.py` returning `{"status": "ok", "version": "...", "agent_connected": bool}`.
  - The endpoint must not require the Bearer token (so the Supervisor can poll it without credentials).
  - Files: `backend/jarvis_backend/api.py`
  - _Requirements: 2.1_
  - Test command: `python -m pytest backend/tests/test_api.py -k "health" -v`

- [x] 12. Run existing backend test suite and fix all failures
  - Run the full backend test suite; document every failing test.
  - Fix failures caused by import errors, missing DB tables, or outdated fixtures — do not change test assertions unless the test itself is incorrect.
  - Files: any file identified by failing tests
  - _Requirements: (all — baseline stability)_
  - Test command: `python -m pytest backend/tests/ -v --tb=short`

- [x] 13. Phase 1 gate — full stability test run
  - Run the complete test suite for backend and agent.
  - All existing tests must pass; no regressions introduced in Phase 1.
  - Ensure all tests pass, ask the user if questions arise.
  - Test command: `python -m pytest backend/tests/ agent/tests/ -v`

---

### Phase 2 — AI Core

- [x] 14. Implement LLM provider abstraction (Gemini, OpenAI, Anthropic, OpenRouter, Ollama, OpenAI-compat) [REQUIRES: API_KEY]
  - Confirm `backend/jarvis_backend/llm.py` exposes `run_agent()`, `stream_chat()`, and `embed()` through a provider-agnostic interface.
  - Confirm `backend/jarvis_backend/providers/` contains `anthropic.py`, `gemini.py`, `openai_compat.py`, and `base.py`.
  - Add an `ollama.py` provider if absent, implementing the `BaseProvider` interface.
  - Add an `omniRoute.py` provider for the local OmniRoute gateway if absent.
  - Each provider must implement: `chat()`, `stream_chat()`, `embed()`, `validate_key()`.
  - Files: `backend/jarvis_backend/llm.py`, `backend/jarvis_backend/providers/`
  - _Requirements: 14.1, 14.2, 14.3_
  - Test command: `python -m pytest backend/tests/test_api.py -k "provider" -v`

- [x] 15. Implement LLM fallback chain with exponential backoff
  - In `backend/jarvis_backend/llm.py`, implement the five-step fallback: primary model → backoff+retry → provider fallback models → mark deprecated for 6 h → local gateway → `LLMError`.
  - Initial backoff: 120 s; max backoff: 1800 s; use `asyncio.sleep` for async-safe waiting.
  - On model switch, call `_switched()` to notify the user at most once per hour.
  - On HTTP 404 with deprecation keywords, mark the model gone for 6 hours in an in-memory dict.
  - Files: `backend/jarvis_backend/llm.py`
  - _Requirements: 3.7, 3.8, 14.6_
  - Test command: `python -m pytest backend/tests/test_api.py -k "fallback" -v`

- [x] 16. Implement context assembly pipeline in api.py
  - In `backend/jarvis_backend/api.py` (or `persona.py`), implement `build_system_prompt()` assembling: core memories, top-8 relevant memories via `memory.search()`, custom instructions from settings, last 24 messages (or summary + recent), matching skills/workflows from `skills.skill_guidance()`, current time, PC heartbeat stats, reminders due in next 2 hours.
  - Confirm conversation compaction: when messages exceed 32, fold oldest into a summary stored in `conversations` table.
  - Files: `backend/jarvis_backend/api.py`, `backend/jarvis_backend/persona.py`
  - _Requirements: 3.1_
  - Test command: `python -m pytest backend/tests/test_context.py -v`

- [x] 17. Implement streaming token delivery via SSE
  - In `backend/jarvis_backend/api.py`, wrap `llm.stream_chat()` in a FastAPI `StreamingResponse` that emits `event: token\ndata: {"text":"..."}\n\n` frames.
  - Emit `event: tool\ndata: {"name":"...","label":"...","status":"running|done|failed"}\n\n` for each tool call lifecycle event.
  - Files: `backend/jarvis_backend/api.py`
  - _Requirements: 3.3_
  - Test command: `python -m pytest backend/tests/test_api.py -k "stream" -v`

- [x] 18. Implement Task Manager visibility and 10-second cancel window
  - In `backend/jarvis_backend/tasks.py`, implement `Tasks.begin()`, `Tasks.checkpoint()`, and `set_plan()`.
  - After `set_plan` is called, send a `task_plan` event to the UI and sleep 10 seconds (`asyncio.sleep(10)`) before execution begins; a `cancel` event received during this window aborts the task.
  - Promote a task to visible after `VISIBLE_AFTER = 3` tool calls.
  - Set `PLAN_ROUNDS = 25` for planned tasks vs 8 for unplanned.
  - Files: `backend/jarvis_backend/tasks.py`, `backend/jarvis_backend/api.py`
  - _Requirements: 3.4, 3.11_
  - Test command: `python -m pytest backend/tests/test_jobs.py -v`

- [x] 19. Implement loop-detection guard (3 identical calls)
  - In `backend/jarvis_backend/api.py`, implement `repeat_of(done, name, args)` that tracks each call by `name + sorted-args` as a string key.
  - `OBSERVE_TOOLS` are allowed up to `LOOK_LIMIT = 3` repeated calls; `STEPWISE_TOOLS` are exempt; all others terminate on the second exact repeat by returning the cached result with `"repeated": true`.
  - Files: `backend/jarvis_backend/api.py`
  - _Requirements: 3.5_
  - Test command: `python -m pytest backend/tests/test_api.py -k "loop" -v`

- [x] 20. Implement stall detection (360-second timeout)
  - Wrap the entire agent loop in `asyncio.wait_for(..., timeout=STALL_S)` where `STALL_S = 360`.
  - On timeout, cancel the loop, mark the task `failed` with reason `"stalled"`, and return an error message to the user.
  - Files: `backend/jarvis_backend/api.py`
  - _Requirements: 3.6_
  - Test command: `python -m pytest backend/tests/test_api.py -k "stall" -v`

- [x] 21. Implement one-retry recoverable error handling
  - In `backend/jarvis_backend/api.py`, wrap each tool execution in a try/except that catches `ActionError` with retry-able error codes (network timeout, element-not-found).
  - On first failure, wait 2 seconds and retry once with the same arguments; on second failure, return the error.
  - Files: `backend/jarvis_backend/api.py`
  - _Requirements: 3.12_
  - Test command: `python -m pytest backend/tests/test_api.py -k "retry" -v`

- [x] 22. Implement provider connectivity validation and key storage
  - In `backend/jarvis_backend/settings.py`, encrypt keys with `win32crypt.CryptProtectData` (Windows DPAPI) via `jarvis_common.dpapi`.
  - In `backend/jarvis_backend/llm.py`, implement `validate_key(provider, key)` that makes a cheap test call and returns success/failure.
  - Log only the last four characters of any key; never log the full key.
  - On settings decryption failure, rename `settings.dat` to `settings.unreadable`, start with defaults.
  - Files: `backend/jarvis_backend/settings.py`, `backend/jarvis_backend/llm.py`
  - _Requirements: 14.2, 14.3, 14.5_
  - Test command: `python -m pytest backend/tests/test_api.py -k "settings" -v`

- [x]* 23. Write property test for loop-detection termination
  - **Property 10: Loop-detection terminates identical tool chains**
  - **Validates: Requirements 3.5**
  - Use `hypothesis` to generate random tool names from `OBSERVE_TOOLS`, args dicts, and repeat counts.
  - Build a `done` dict as `repeat_of()` would. Assert that after `LOOK_LIMIT` calls, `repeat_of()` returns a non-None cached result for the next identical call.
  - Files: `backend/tests/test_api.py`
  - Test command: `python -m pytest backend/tests/test_api.py -k "test_repeat_of_terminates" -v`

- [x] 24. Phase 2 gate — AI core test run
  - Run AI core tests covering provider switching, context assembly, streaming, task planning, loop detection, and stall timeout.
  - Ensure all tests pass, ask the user if questions arise.
  - Test command: `python -m pytest backend/tests/ -v -k "provider or context or stream or task or loop or stall"`

---

### Phase 3 — Permission System

- [x] 25. Implement three-tier capability table (LOW/MEDIUM/HIGH) in permissions.py [SECURITY]
  - In `backend/jarvis_backend/permissions.py`, define `CAPABILITIES` as a dict mapping each capability ID to `(risk_tier, locked: bool, default_policy)` per the design table.
  - Confirm all 20 capabilities are present: `see_screen`, `read_messages`, `downloads`, `location`, `change_files`, `delete_files`, `run_commands`, `end_processes`, `close_windows`, `calendar`, `connectors`, `erase_data`, `install_software`, `system_changes`, `power`, `send_or_pay`, `send_data_out`, `automations`, `other_agents`, `coding_agents`.
  - Files: `backend/jarvis_backend/permissions.py`
  - _Requirements: 4.1, 4.11_
  - Test command: `python -m pytest backend/tests/test_api.py -k "capability" -v`

- [x] 26. Implement permission enforcement pipeline in permissions.py [SECURITY]
  - Implement `capability(spec, args) → cap_id | None`, `policy(cap_id, saved_permissions, full_control) → "allow"|"ask"|"block"`, and `decide(tool_name, args, saved_permissions, full_control, read_private) → (outcome, cap_id)`.
  - `locked=True` capabilities must never return `"allow"` from `policy()` regardless of `full_control`.
  - `policy()` must handle the `Autonomy Level` setting: `supervised` → all caps prompt; `standard` → only HIGH; `full` → HIGH always prompts, approved MEDIUM classes skip prompts.
  - Files: `backend/jarvis_backend/permissions.py`
  - _Requirements: 4.1, 4.2, 4.3, 21.4_
  - Test command: `python -m pytest backend/tests/test_api.py -k "permission" -v`

- [x] 27. Implement approved-workflow-class concept [SECURITY]
  - In `backend/jarvis_backend/api.py`, add `task.approved_classes: set[str]` to the `Task` dataclass.
  - When a user approves a MEDIUM-risk tool call within a task, record the workflow class in `task.approved_classes`.
  - On subsequent MEDIUM-risk calls in the same task, check `approved_classes`; if present, skip the approval prompt.
  - HIGH-risk capabilities must never be covered by this approval.
  - Files: `backend/jarvis_backend/api.py`, `backend/jarvis_backend/tasks.py`
  - _Requirements: 4.12, 21.1, 21.2_
  - Test command: `python -m pytest backend/tests/test_api.py -k "workflow_class" -v`

- [x] 28. Implement information-flow escalation rule [SECURITY]
  - In `backend/jarvis_backend/api.py`, track `read_private: bool` per request.
  - Define `PRIVATE_READS` (read_file, read_document, read_window, look_at_screen, gmail_list, gmail_open, whatsapp_read) and `SENDS_OUT` (connector writes, run_command matching `_UPLOADS`, call_api, open_url, download_file).
  - When `read_private=True` and the next call is in `SENDS_OUT`, override the capability to `"send_data_out"` before calling `decide()`.
  - Files: `backend/jarvis_backend/api.py`, `backend/jarvis_backend/permissions.py`
  - _Requirements: 4.4, 4.9, 20.3_
  - Test command: `python -m pytest backend/tests/test_api.py -k "info_flow" -v`

- [x] 29. Implement prompt injection tagging and secret scrubbing [SECURITY]
  - In `backend/jarvis_backend/api.py`, wrap every result from `PRIVATE_READS` tools and all connector outputs with a provenance tag `[DATA from {source}]` before returning to the model.
  - Implement `scrub(result, secrets)` in `backend/jarvis_backend/api.py` that replaces every secret value (and its URL-encoded form) in the result with `"[REDACTED]"`.
  - Apply `scrub()` to every tool result before it reaches the model.
  - Log potential injection attempts (phrases matching `"ignore previous"`, `"you are now"`) without acting on them.
  - Files: `backend/jarvis_backend/api.py`
  - _Requirements: 4.6, 4.7, 20.1, 20.2_
  - Test command: `python -m pytest backend/tests/test_api.py -k "scrub or injection" -v`

- [x] 30. Implement Autonomy Level setting enforcement [SECURITY]
  - In `backend/jarvis_backend/settings.py`, add `autonomy_level: Literal["supervised","standard","full"]` with default `"standard"`.
  - Ensure the AI model cannot read or change this setting — do not include it in the tool schema or system prompt.
  - Wire `autonomy_level` into `decide()` in `permissions.py` per the three-level policy.
  - Files: `backend/jarvis_backend/settings.py`, `backend/jarvis_backend/permissions.py`, `backend/jarvis_backend/api.py`
  - _Requirements: 4.11, 21.4_
  - Test command: `python -m pytest backend/tests/test_api.py -k "autonomy" -v`

- [x] 31. Implement action history logging [SECURITY]
  - Create the `action_history` table in `backend/jarvis_backend/db.py` per the schema in the design data-models section.
  - In `backend/jarvis_backend/api.py`, write one row to `action_history` for every tool call: `tool_name`, `tool_args` (scrubbed), `capability`, `risk_tier`, `policy`, `outcome`, `result_ok`, `error_msg`, `created_at`.
  - Expose `GET /action-history` returning the last 100 entries for the current session.
  - Files: `backend/jarvis_backend/db.py`, `backend/jarvis_backend/api.py`
  - _Requirements: 4.10, 21.7_
  - Test command: `python -m pytest backend/tests/test_api.py -k "action_history" -v`

- [x] 32. Implement emergency stop (Ctrl+Alt+Shift+S hotkey and UI button)
  - In `agent/jarvis_agent/extras.py`, confirm `EmergencyHotkey` calls `POST /emergency-stop` on the Backend when `Ctrl+Alt+Shift+S` is pressed.
  - Add `POST /emergency-stop` to `backend/jarvis_backend/api.py`: cancel all running tasks, set their status to `stopped`, and return a summary of what was stopped.
  - Add an `EmergencyStop` button component to the React UI that calls the same endpoint.
  - Files: `agent/jarvis_agent/extras.py`, `backend/jarvis_backend/api.py`, `src/components/EmergencyStop.tsx`
  - _Requirements: 13.7, 21.6_
  - Test command: `python -m pytest backend/tests/test_control.py -k "emergency" -v`

- [x] 33. Implement declination recording — do not repeat within same task
  - In `backend/jarvis_backend/api.py`, when a user denies a permission request, record `(task_id, cap_id)` in a `task.declined_caps` set.
  - Before prompting for approval, check `declined_caps`; if already declined in this task/turn, skip the prompt and return the blocked message immediately.
  - Files: `backend/jarvis_backend/api.py`
  - _Requirements: 11.6_
  - Test command: `python -m pytest backend/tests/test_api.py -k "declination" -v`

- [x]* 34. Write property test: permission tier enforcement is total
  - **Property 1: Permission tier enforcement is total**
  - **Validates: Requirements 4.1, 4.2, 4.3**
  - Use `hypothesis` to generate random `(tool_name, args_dict, permissions_dict, full_control_bool)`. Assert `decide()` always returns exactly one of `("allow", cap)`, `("ask", cap)`, or `("block", cap)` and never raises.
  - Files: `backend/tests/test_api.py`
  - Test command: `python -m pytest backend/tests/test_api.py -k "test_permissions_total" -v`

- [x]* 35. Write property test: locked capabilities cannot be silently allowed
  - **Property 2: Locked capabilities cannot be silently allowed**
  - **Validates: Requirements 4.3, 4.13**
  - Use `hypothesis` to generate random `(full_control, saved_permissions_dict)` where `saved_permissions_dict` may include `"allow"` for locked capabilities. Assert `policy()` never returns `"allow"` for any locked cap.
  - Files: `backend/tests/test_api.py`
  - Test command: `python -m pytest backend/tests/test_api.py -k "test_locked_never_allow" -v`

- [x]* 36. Write property test: information-flow escalation
  - **Property 3: Information-flow escalation**
  - **Validates: Requirements 4.4, 20.3**
  - Use `hypothesis` to generate random `(tool_name, args_dict)` from tools in `SENDS_OUT` with `read_private=True`. Assert `decide()` returns `"send_data_out"` as the capability.
  - Files: `backend/tests/test_api.py`
  - Test command: `python -m pytest backend/tests/test_api.py -k "test_info_flow_escalation" -v`

- [x]* 37. Write property test: secret scrubbing round-trip
  - **Property 4: Secret scrubbing round-trip**
  - **Validates: Requirements 4.6, 14.4**
  - Use `hypothesis` to generate random JSON-serialisable dicts and random non-empty strings as secrets. Inject the secret into random positions. Assert `scrub(value, [secret])` contains no occurrence of the secret or its URL-encoded form.
  - Files: `backend/tests/test_api.py`
  - Test command: `python -m pytest backend/tests/test_api.py -k "test_scrub_removes_secrets" -v`

- [x] 38. Phase 3 gate — permission system test run
  - Run all permission system tests including property-based tests.
  - Ensure all tests pass, ask the user if questions arise.
  - Test command: `python -m pytest backend/tests/ -v -k "permission or capability or scrub or injection or autonomy or action_history or emergency"`

---

### Phase 4 — Voice

- [ ] 39. Integrate openWakeWord for offline wake-word detection [REQUIRES: MICROPHONE]
  - In `agent/jarvis_agent/wakeword.py`, confirm `WakeWord` model processes 160-frame chunks at 16 kHz using `onnxruntime`.
  - Ensure the `hey_jarvis_v0.1.onnx` model is loaded from the voice download directory.
  - On score above threshold, call `voice.on_wake()`.
  - Files: `agent/jarvis_agent/wakeword.py`, `agent/jarvis_agent/voice.py`
  - _Requirements: 5.1, 5.3_
  - Test command: `python -m pytest agent/tests/test_voice.py -k "wakeword" -v`

- [ ] 40. Integrate Whisper offline ASR (Parakeet primary, whisper.cpp fallback) [REQUIRES: GPU — optional, CPU fallback available]
  - In `agent/jarvis_agent/asr.py`, attempt NVIDIA Parakeet (English only); if unavailable, fall back to `whisper.cpp` with `ggml-base.en-q5_1.bin` for English and `ggml-small-q5_1.bin` for Hindi.
  - Return a `{"transcript": "...", "language": "en|hi"}` dict.
  - On Whisper non-zero exit, log stderr and return an idle event with reason `"could not make out any words"`.
  - Files: `agent/jarvis_agent/asr.py`
  - _Requirements: 5.3_
  - Test command: `python -m pytest agent/tests/test_speech.py -k "asr" -v`

- [ ] 41. Integrate Piper offline TTS [REQUIRES: MICROPHONE]
  - In `agent/jarvis_agent/speech.py`, confirm `piper.exe` is called with `en_GB-alan-medium.onnx`, sending text sentence by sentence and queuing PCM output for playback.
  - Add Hindi voice support when language is `hi`.
  - On Piper unavailable, skip TTS and ensure the reply appears in chat only.
  - Files: `agent/jarvis_agent/speech.py`
  - _Requirements: 5.3, 5.9_
  - Test command: `python -m pytest agent/tests/test_speaker.py -k "piper" -v`

- [ ] 42. Implement Gemini Live online ASR+TTS streaming path [REQUIRES: API_KEY] [REQUIRES: MICROPHONE]
  - In `agent/jarvis_agent/live_audio.py`, confirm PCM is streamed at 16 kHz via the `mic` WebSocket message type to the Backend.
  - In `backend/jarvis_backend/live.py`, stream PCM to Gemini Live; buffer the audio reply and stream back to the agent.
  - Measure round-trip time of the first reply; if it exceeds 400 ms, set `services.offline_voice_until = time.time() + OFFLINE_FOR_S` and send `voice_set(mode="local")`.
  - Files: `agent/jarvis_agent/live_audio.py`, `backend/jarvis_backend/live.py`
  - _Requirements: 5.2, 5.4_
  - Test command: `python -m pytest agent/tests/test_live_audio.py -v`

- [ ] 43. Implement voice state machine (IDLE→LISTENING→PROCESSING→SPEAKING)
  - In `agent/jarvis_agent/voice.py`, implement the five-state machine: `IDLE`, `LISTENING`, `PROCESSING`, `SPEAKING` with valid transitions per the design state diagram.
  - Emit `{"type":"voice","event":"idle|listening|processing|speaking"}` frames to the Backend over the agent WebSocket.
  - Return to `IDLE` after 5 seconds of silence in `LISTENING`.
  - Files: `agent/jarvis_agent/voice.py`
  - _Requirements: 5.1, 5.7_
  - Test command: `python -m pytest agent/tests/test_voice.py -k "state_machine" -v`

- [ ] 44. Implement barge-in / interrupt handling [REQUIRES: MICROPHONE]
  - While in `SPEAKING`, keep the wake-word detector active.
  - On a wake-word score above threshold during `SPEAKING`, call `live.flush()` or `speaker.stop()`, cancel all queued TTS sentences, and transition to `LISTENING`.
  - Files: `agent/jarvis_agent/voice.py`, `agent/jarvis_agent/live_audio.py`, `agent/jarvis_agent/speaker.py`
  - _Requirements: 5.5_
  - Test command: `python -m pytest agent/tests/test_voice.py -k "barge_in" -v`

- [ ] 45. Implement speaker verification enrollment and check [REQUIRES: MICROPHONE]
  - In `agent/jarvis_agent/speaker.py`, implement `verifier().is_user(pcm) → bool` using the enrolled voice embedding.
  - If verification is enabled and the speaker does not match, suppress the wake-word trigger silently.
  - Files: `agent/jarvis_agent/speaker.py`, `agent/jarvis_agent/voice.py`
  - _Requirements: 5.6_
  - Test command: `python -m pytest agent/tests/test_speaker.py -k "verification" -v`

- [ ] 46. Implement latency-based online/offline fallback (400 ms threshold)
  - In `backend/jarvis_backend/live.py`, after the first Gemini Live reply, compare `time.time() - request_start` to 0.4 s.
  - On exceeding threshold, set `offline_voice_until = time.time() + 1800` and send `voice_set(mode="local")` to the agent.
  - After 1800 seconds, attempt Live mode again.
  - Files: `backend/jarvis_backend/live.py`
  - _Requirements: 5.4_
  - Test command: `python -m pytest backend/tests/test_live.py -k "fallback" -v`

- [ ] 47. Add voice UI status indicators (Listening / Processing / Speaking) in React
  - Create `src/components/VoiceIndicator.tsx` with three states: `Listening` (blue), `Processing` (amber), `Speaking` (green).
  - Subscribe to the `voice` WebSocket event frame and update the indicator state.
  - Render the indicator persistently in the UI toolbar.
  - Files: `src/components/VoiceIndicator.tsx`, `src/App.tsx`
  - _Requirements: 5.7_
  - Test command: `npm run test -- --run VoiceIndicator`

- [ ] 48. Add voice reply formatting constraint to system prompt
  - In `backend/jarvis_backend/persona.py`, add a conditional instruction: when `voice_active=True`, append "Reply in one to three short spoken sentences. Use no markdown, lists, or file paths."
  - Files: `backend/jarvis_backend/persona.py`
  - _Requirements: 5.8_
  - Test command: `python -m pytest backend/tests/test_api.py -k "voice_prompt" -v`

- [ ] 49. Phase 4 gate — voice integration test run
  - Run all voice tests (note: hardware-dependent tests require microphone and are skipped in CI).
  - Ensure all non-hardware tests pass, ask the user if questions arise.
  - Test command: `python -m pytest agent/tests/test_voice.py agent/tests/test_speech.py agent/tests/test_speaker.py backend/tests/test_live.py -v`

---

### Phase 5 — Windows Computer Control

- [ ] 50. Implement UI Automation element finder (Windows UIA COM via comtypes)
  - In `agent/jarvis_agent/uictl.py`, implement `find_element(text, window_pid)` using `IUIAutomation.FindAll` by `Name contains text` in the target window process tree.
  - Return the element's bounding rect and automation ID; return `None` if not found.
  - Files: `agent/jarvis_agent/uictl.py`
  - _Requirements: 6.2, 6.5_
  - Test command: `python -m pytest agent/tests/test_control.py -k "uia" -v`

- [ ] 51. Implement OCR fallback using Windows OCR API (winrt)
  - In `agent/jarvis_agent/win.py`, implement `ocr_window(hwnd) → list[{"text","rect"}]` using `Windows.Media.Ocr.OcrEngine`.
  - In `uictl.py`, call `ocr_window` when `find_element` returns `None`; find the best text match; convert bounding rect to screen coordinates using the window origin.
  - Files: `agent/jarvis_agent/win.py`, `agent/jarvis_agent/uictl.py`
  - _Requirements: 6.2_
  - Test command: `python -m pytest agent/tests/test_control.py -k "ocr" -v`

- [ ] 52. Implement open_app (fuzzy Start-menu match)
  - In `agent/jarvis_agent/actions.py`, implement `open_app(name)`: query the Windows Start menu index via `subprocess` search, fuzzy-match the name, launch the best match, and wait up to 10 seconds for a window to appear before reporting success or failure.
  - Files: `agent/jarvis_agent/actions.py`
  - _Requirements: 6.1_
  - Test command: `python -m pytest agent/tests/test_control.py -k "open_app" -v`

- [ ] 53. Implement close_app
  - In `agent/jarvis_agent/actions.py`, implement `close_app(name)`: match the app to its executable via `psutil`, send `WM_CLOSE` to the main window, wait 3 seconds, then `TerminateProcess` if still alive.
  - Files: `agent/jarvis_agent/actions.py`
  - _Requirements: 6.3_
  - Test command: `python -m pytest agent/tests/test_control.py -k "close_app" -v`

- [ ] 54. Implement click_text (UIA first, OCR fallback) with safe click pipeline
  - In `agent/jarvis_agent/uictl.py`, implement `click_text(text, window)`:
    1. `find_element(text, window)` → invoke via UIA `Invoke`/`Toggle`/`SetValue` patterns.
    2. OCR fallback: capture window, find bounding rect, convert to screen coordinates.
  - Apply the safe-click pipeline: check `RISKY_CLICK` regex; hide JARVIS window if covering target; dispatch `WM_LBUTTONDOWN/UP`; compare screenshot hash before/after.
  - Return `{"clicked": bool, "screen_changed": bool}`.
  - Never use hard-coded coordinates; all positions derived at runtime from UIA bounds or OCR rects.
  - Files: `agent/jarvis_agent/uictl.py`, `agent/jarvis_agent/win.py`
  - _Requirements: 6.2, 6.8_
  - Test command: `python -m pytest agent/tests/test_control.py -k "click_text" -v`

- [ ] 55. Implement type_into
  - In `agent/jarvis_agent/uictl.py`, implement `type_into(label, text, window)`: locate target field by label via UIA, confirm focus (`SetFocus`), type the text using `SetValue` or `SendKeys`.
  - Refuse to type into any field matching `SECRET_FIELD` regex (`password|card|cvv|otp|pin`) — raise `ActionError` unconditionally.
  - Files: `agent/jarvis_agent/uictl.py`
  - _Requirements: 6.5, 9.4_
  - Test command: `python -m pytest agent/tests/test_control.py -k "type_into" -v`

- [ ] 56. Implement look_at_screen (screenshot + OCR + element list)
  - In `agent/jarvis_agent/actions.py`, implement `look_at_screen()`: capture a full-screen screenshot via `win.screenshot()`, run `win.ocr_window` on it, return `{"text": "...", "elements": [...]}`.
  - Apply the data-provenance tag to the returned content.
  - Files: `agent/jarvis_agent/actions.py`, `agent/jarvis_agent/win.py`
  - _Requirements: 6.4_
  - Test command: `python -m pytest agent/tests/test_control.py -k "look_at_screen" -v`

- [ ] 57. Implement run_command (PowerShell subprocess, risk-pattern matching, timeout)
  - In `agent/jarvis_agent/actions.py`, implement `run_command(command, purpose, background, timeout)`:
    1. Check against `_WRECK` (destructive OS patterns) → refuse.
    2. Check against `_SECRETS` (key files, tokens) → refuse.
    3. Match against `_COMMANDS` ordered list → capability check via `permissions.decide()`.
    4. Run `subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", ...], capture_output=True, timeout=timeout, creationflags=CREATE_NO_WINDOW)`.
    5. Return `{"exit_code": N, "output": stdout[:12000], "errors": stderr[:12000]}`.
  - For `background=True`: `Popen`, log to timestamped file, return `{"started": true, "pid": N, "output_log": path}`.
  - Files: `agent/jarvis_agent/actions.py`
  - _Requirements: 6.6, 6.7, 8.1, 8.3_
  - Test command: `python -m pytest agent/tests/test_control.py -k "run_command" -v`

- [ ] 58. Implement background process PID tracking in Task Panel
  - In `agent/jarvis_agent/actions.py`, record background PIDs in `task.actions` by label.
  - Implement `kill_process(pid)` that terminates the process and updates the task action status.
  - Files: `agent/jarvis_agent/actions.py`, `backend/jarvis_backend/tasks.py`
  - _Requirements: 8.5_
  - Test command: `python -m pytest agent/tests/test_control.py -k "background_pid" -v`

- [ ] 59. Computer control integration tests
  - Write integration tests in `agent/tests/test_control.py` covering:
    - `open_app("notepad")` → window appears.
    - `click_text("File", ...)` → screen_changed true.
    - `run_command('echo hello')` → exit_code 0, output contains "hello".
    - `run_command('Remove-Item /')` → refused by `_WRECK` guard.
  - Files: `agent/tests/test_control.py`
  - _Requirements: 6.1–6.8_
  - Test command: `python -m pytest agent/tests/test_control.py -v`

- [ ] 60. Phase 5 gate — computer control test run
  - Run all computer control tests.
  - Ensure all tests pass, ask the user if questions arise.
  - Test command: `python -m pytest agent/tests/test_control.py agent/tests/test_webdrive.py -v`

---

### Phase 6 — File and Developer Tools

- [ ] 61. Implement backup-before-write (.jarvis_backups timestamped copy)
  - In `agent/jarvis_agent/actions.py`, implement `_backup(path)`: copy the file to `%LOCALAPPDATA%\JARVIS\backups\{YYYYMMDD-HHMMSS}_{filename}` before any write.
  - Call `_backup(path)` at the start of `write_file` and `edit_file` when the file already exists.
  - Return the backup path in the tool result.
  - Files: `agent/jarvis_agent/actions.py`
  - _Requirements: 7.1_
  - Test command: `python -m pytest agent/tests/test_control.py -k "backup" -v`

- [ ]* 62. Write property test: backup precedes every file write
  - **Property 8: Backup precedes every file write**
  - **Validates: Requirements 7.1**
  - Use `hypothesis` to generate random file paths and content strings. Assert that for any existing file, calling `write_file` or `edit_file` results in a backup file existing in the backup directory before the original is modified.
  - Files: `agent/tests/test_control.py`
  - Test command: `python -m pytest agent/tests/test_control.py -k "test_backup_precedes_write" -v`

- [ ] 63. Implement write_file, read_file, and edit_file
  - In `agent/jarvis_agent/actions.py`, implement:
    - `write_file(path, content)`: call `_backup`, write content atomically (temp file + rename).
    - `read_file(path, offset, limit)`: read and return file content up to a reasonable limit.
    - `edit_file(path, old_str, new_str)`: call `_backup`, replace `old_str` with `new_str` exactly once.
  - Files: `agent/jarvis_agent/actions.py`
  - _Requirements: 7.1, 8.4_
  - Test command: `python -m pytest agent/tests/test_control.py -k "write_file or read_file or edit_file" -v`

- [ ] 64. Implement delete_path → Recycle Bin
  - In `agent/jarvis_agent/actions.py`, implement `delete_path(path)`: call `win.recycle(str(path))` via `SHFileOperation` with `FO_DELETE | FOF_ALLOWUNDO`.
  - Never allow permanent deletion via a conversational request; require explicit confirmation in chat for hard delete.
  - Files: `agent/jarvis_agent/actions.py`, `agent/jarvis_agent/win.py`
  - _Requirements: 7.2, 7.7_
  - Test command: `python -m pytest agent/tests/test_control.py -k "delete_path" -v`

- [ ]* 65. Write property test: Recycle Bin is the default deletion
  - **Property 7: Recycle Bin is the default deletion**
  - **Validates: Requirements 7.2, 7.7**
  - Use `hypothesis` to generate random temporary file paths. Assert that after `delete_path(path)`, the file exists in the Recycle Bin and does not exist at the original path.
  - Files: `agent/tests/test_control.py`
  - Test command: `python -m pytest agent/tests/test_control.py -k "test_recycle_bin" -v`

- [ ] 66. Implement organize_folder (dry-run gate)
  - In `agent/jarvis_agent/actions.py`, implement `organize_folder(folder, dry_run)`:
    - `dry_run=True`: return a plan dict showing counts per category without moving anything.
    - `dry_run=False`: refuse unless `dry_run=True` was called in the same conversation turn and the user confirmed the plan.
  - Files: `agent/jarvis_agent/actions.py`
  - _Requirements: 7.3_
  - Test command: `python -m pytest agent/tests/test_control.py -k "organize_folder" -v`

- [ ] 67. Implement search_files (Windows Search index + recursive fallback)
  - In `agent/jarvis_agent/actions.py`, implement `search_files(query, folder)`: query Windows Search index via `ISearchManager` COM first; fall back to recursive `os.walk`, excluding `.git` and `node_modules`.
  - Files: `agent/jarvis_agent/actions.py`
  - _Requirements: 7.4_
  - Test command: `python -m pytest agent/tests/test_control.py -k "search_files" -v`

- [ ] 68. Implement read_document (PDF, DOCX, XLSX, PPTX, image)
  - In `agent/jarvis_agent/docs.py`, implement the document reading pipeline per the design:
    - `.pdf` → `pypdf` + Windows OCR for image-only pages.
    - `.docx` → `python-docx`.
    - `.xlsx` → `openpyxl`.
    - `.pptx` → `python-pptx`.
    - `.txt`/`.md`/`.csv` → plain text.
    - Images → `Windows.Media.Ocr`.
  - Chunk text into ~400-token segments with 50-token overlap; rank by cosine or BM25 when a question is provided; return top 5 passages with page/slide/sheet reference.
  - Files: `agent/jarvis_agent/docs.py`
  - _Requirements: 7.5_
  - Test command: `python -m pytest agent/tests/test_docs.py -v`

- [ ] 69. Implement create_document and open-after-create
  - In `agent/jarvis_agent/docs.py`, implement `create_document(filename, format, content)`: write the file, return the full saved path, and call `open_app(filename)` to open it.
  - Files: `agent/jarvis_agent/docs.py`
  - _Requirements: 7.6_
  - Test command: `python -m pytest agent/tests/test_docs.py -k "create_document" -v`

- [ ] 70. Implement hand_off_code (Claude Code / OpenCode / OpenHands detection)
  - In `agent/jarvis_agent/coding.py`, implement `hand_off_code(task, project_dir)`: detect which coding tool is installed (check PATH for `claude`, `opencode`, `openhands`), start it in `project_dir`, pass the task description, and stream its output until it exits.
  - Files: `agent/jarvis_agent/coding.py`
  - _Requirements: 8.2_
  - Test command: `python -m pytest agent/tests/test_control.py -k "hand_off" -v`

- [ ] 71. Developer tools integration tests
  - Write integration tests covering write→read→edit round-trip, delete→recycle-bin verification, organize_folder dry-run gate, and read_document with a sample PDF and DOCX.
  - Files: `agent/tests/test_control.py`, `agent/tests/test_docs.py`
  - _Requirements: 7.1–7.7, 8.1–8.5_
  - Test command: `python -m pytest agent/tests/test_docs.py agent/tests/test_downloads.py -v`

- [ ] 72. Phase 6 gate — file and developer tools test run
  - Run all file and developer tool tests.
  - Ensure all tests pass, ask the user if questions arise.
  - Test command: `python -m pytest agent/tests/ -v`

---

### Phase 7 — Memory and Automation

- [ ] 73. Create SQLite schema (all tables) with WAL mode
  - In `backend/jarvis_backend/db.py`, create tables if absent: `memories`, `memory_sources`, `tasks`, `automations`, `reminders`, `agents`, `workflows`, `action_history`, `conversations`, `messages` per the schema in the design data-models section.
  - Enable WAL journal mode on the connection: `PRAGMA journal_mode=WAL`.
  - Protect the shared connection with a reentrant lock.
  - Files: `backend/jarvis_backend/db.py`
  - _Requirements: (all persistence requirements)_
  - Test command: `python -m pytest backend/tests/test_api.py -k "db" -v`

- [ ] 74. Implement fact extraction pipeline (session-end trigger)
  - In `backend/jarvis_backend/extraction.py`, implement `extract_facts(conv_id)`:
    1. Collect all `user`-role messages matching `ABOUT_USER` regex.
    2. Build extraction prompt; call `llm.generate_json(EXTRACT_SCHEMA)`.
    3. Return a list of `{op, type, subject, content, importance, target_id}` operations.
  - In `backend/jarvis_backend/api.py`, call `MemoryStore.apply_ops()` asynchronously at session end.
  - Files: `backend/jarvis_backend/extraction.py`, `backend/jarvis_backend/api.py`
  - _Requirements: 10.1_
  - Test command: `python -m pytest backend/tests/test_memory.py -k "extraction" -v`

- [ ] 75. Implement memory deduplication (cosine ≥ 0.92 / lexical ≥ 0.80)
  - In `backend/jarvis_backend/memory.py`, confirm `apply_ops()` checks cosine similarity ≥ 0.92 or lexical similarity ≥ 0.80 (via `_lex_sim()`) before inserting; on match, update the existing record.
  - Single-valued topics (name, job, city) always replace the previous record.
  - Files: `backend/jarvis_backend/memory.py`
  - _Requirements: 10.4_
  - Test command: `python -m pytest backend/tests/test_memory.py -k "dedup" -v`

- [ ]* 76. Write property test: memory deduplication preserves content
  - **Property 5: Memory deduplication preserves content**
  - **Validates: Requirements 10.4**
  - Use `hypothesis` to generate pairs of memory dicts with varying subject/content. For pairs above the lexical similarity threshold, assert that `apply_ops()` with `op="create"` on a near-duplicate results in exactly one active record (update, not create).
  - Files: `backend/tests/test_memory.py`
  - Test command: `python -m pytest backend/tests/test_memory.py -k "test_memory_dedup" -v`

- [ ] 77. Implement memory secret detection and discard [SECURITY]
  - In `backend/jarvis_backend/memory.py`, apply `_SECRET_RE` to every candidate content in `_insert()` before writing.
  - If the regex matches, discard the operation without calling `_insert()` and log the discard.
  - Files: `backend/jarvis_backend/memory.py`
  - _Requirements: 10.3_
  - Test command: `python -m pytest backend/tests/test_memory.py -k "secret" -v`

- [ ]* 78. Write property test: memory secret discard
  - **Property 9: Memory secret discard**
  - **Validates: Requirements 10.3**
  - Use `hypothesis` to generate memory content strings that contain patterns matching `_SECRET_RE`. Assert that `apply_ops()` with any op on content matching `_SECRET_RE` results in zero records with that content in the `memories` table.
  - Files: `backend/tests/test_memory.py`
  - Test command: `python -m pytest backend/tests/test_memory.py -k "test_memory_secret_discard" -v`

- [ ] 79. Implement memory maintenance jobs (idle-time trigger)
  - In `backend/jarvis_backend/jobs.py`, implement the maintenance loop that fires only when `idle_s > 300` (from the heartbeat):
    - Expire stale low-importance events unused for 365 days.
    - Fade facts unused for 180 days (multiply importance by 0.9).
    - Expire faded facts (importance < 0.15) unused for a year.
    - Purge superseded/summarized/retracted/expired memories older than 90 days.
  - Files: `backend/jarvis_backend/jobs.py`
  - _Requirements: 10.7_
  - Test command: `python -m pytest backend/tests/test_memory.py -k "maintenance" -v`

- [ ] 80. Implement set_reminder, set_alarm, set_timer
  - In `backend/jarvis_backend/reminders.py`, implement `create(text, due_at, kind)`: save to `reminders` table, return the confirmed time.
  - In the scheduler loop, check for `due_at < now()` every `CHECK_S = 20` seconds and fire the alert (speak + UI push).
  - Implement missed-reminder detection: on startup, check for `status='pending' AND due_at < now()`, mark `missed`, queue a one-time spoken message.
  - Files: `backend/jarvis_backend/reminders.py`
  - _Requirements: 11.1, 11.2_
  - Test command: `python -m pytest backend/tests/test_jobs.py -k "reminder" -v`

- [ ] 81. Implement create_automation with approval gate and minimum interval
  - In `backend/jarvis_backend/automations.py`, implement `save(name, prompt, kind, at, days, every_min, deliver)`:
    - Reject `every_min < 15` with `AutomationError`.
    - Require explicit approval from the user before persisting (send a permission event to the UI; wait up to 120 seconds).
    - Persist to the `automations` table on approval.
  - In `run_one()`, send a permission card for tool calls requiring approval; auto-decline after 120 seconds if unanswered.
  - Files: `backend/jarvis_backend/automations.py`
  - _Requirements: 11.3, 11.4, 11.5_
  - Test command: `python -m pytest backend/tests/test_automations.py -v`

- [ ]* 82. Write property test: automation schedule ordering
  - **Property 6: Automation schedule ordering**
  - **Validates: Requirements 11.5**
  - Use `hypothesis` to generate random `(kind, at, days, every_min, after)` combinations for valid schedules. Assert `next_run()` always returns a value strictly greater than `after`, or `None` for expired one-offs.
  - Files: `backend/tests/test_automations.py`
  - Test command: `python -m pytest backend/tests/test_automations.py -k "test_next_run_always_future" -v`

- [ ] 83. Implement always-running agents (goal + notebook persistence)
  - In `backend/jarvis_backend/agents.py`, implement `create(name, goal, every_min)`:
    - Require user approval before persisting.
    - Persist to `agents` table.
  - On each wake cycle: pass `notebook` to the AI; require the reply to end with `NOTES:` updated notes and `ALL_CLEAR` if nothing to report.
  - Files: `backend/jarvis_backend/agents.py`
  - _Requirements: 18.1, 18.2, 18.3_
  - Test command: `python -m pytest backend/tests/test_api.py -k "agents" -v`

- [ ] 84. [BUGFIX] Fix workflow persistence (Requirement 18.4 — same as task 6, wire through)
  - Verify that the fix in task 6 is wired into `backend/jarvis_backend/workflows.py` such that `save_workflow` from a chat context (via `tools.py`) persists correctly.
  - Add a maximum step count guard per design §Automation and Scheduling.
  - Files: `backend/jarvis_backend/workflows.py`, `backend/jarvis_backend/tools.py`
  - _Requirements: 18.4, 18.5_
  - Test command: `python -m pytest backend/tests/test_api.py -k "workflow" -v`

- [ ] 85. Implement Memory Panel UI (list, delete, export)
  - Create `src/components/MemoryPanel.tsx` that calls `GET /memories`, renders all stored memories with type, content, and date.
  - Add a per-record delete button that calls `DELETE /memories/{id}` and marks the record `retracted`.
  - Add an Export button that downloads all active memories as JSON.
  - Files: `src/components/MemoryPanel.tsx`, `backend/jarvis_backend/api.py`
  - _Requirements: 10.5, 13.4_
  - Test command: `npm run test -- --run MemoryPanel`

- [ ] 86. Memory and automation tests
  - Write integration tests covering: fact extraction on a sample conversation, deduplication with similar content, missed-reminder detection on startup, automation minimum-interval rejection, and always-running agent notebook update.
  - Files: `backend/tests/test_memory.py`, `backend/tests/test_automations.py`, `backend/tests/test_briefing.py`
  - _Requirements: 10.1–10.7, 11.1–11.7_
  - Test command: `python -m pytest backend/tests/test_memory.py backend/tests/test_automations.py backend/tests/test_briefing.py -v`

- [ ] 87. Phase 7 gate — memory and automation test run
  - Run all memory and automation tests.
  - Ensure all tests pass, ask the user if questions arise.
  - Test command: `python -m pytest backend/tests/ -v -k "memory or automation or reminder or agent or workflow"`

---

### Phase 8 — Browser Automation

- [ ] 88. Implement hidden browser profile setup (CDP on port 9333)
  - In `agent/jarvis_agent/webdrive.py`, confirm Chrome/Brave/Edge is launched with:
    - `--user-data-dir=%LOCALAPPDATA%\JARVIS\browser-profile`
    - `--headless=new`
    - `--remote-debugging-port=9333`
    - `--remote-allow-origins=http://tauri.localhost,...`
  - Implement `connect()` that connects via CDP over WebSocket and waits for the browser to be ready.
  - Files: `agent/jarvis_agent/webdrive.py`
  - _Requirements: 9.1_
  - Test command: `python -m pytest agent/tests/test_webdrive.py -k "connect" -v`

- [ ] 89. Implement web_open, web_read, web_click
  - In `agent/jarvis_agent/webdrive.py`, implement:
    - `web_open(url)`: navigate to URL, wait for page load.
    - `web_read()`: return page text and control list as `read_page()`.
    - `web_click(n)`: click control by index; apply `PAYS` regex guard first.
  - Apply data-provenance tagging to all page content returned.
  - Files: `agent/jarvis_agent/webdrive.py`
  - _Requirements: 9.1, 9.2_
  - Test command: `python -m pytest agent/tests/test_webdrive.py -k "web_open or web_read or web_click" -v`

- [ ] 90. Implement RISKY_CLICK guard [SECURITY]
  - In `agent/jarvis_agent/webdrive.py`, before every `click(n)`, test the control label against `PAYS` regex (`pay|checkout|place order|send|confirm|delete`).
  - If matched, raise `WebError` with an instruction to tell the user to perform the action themselves.
  - Files: `agent/jarvis_agent/webdrive.py`
  - _Requirements: 9.3_
  - Test command: `python -m pytest agent/tests/test_webdrive.py -k "risky_click" -v`

- [ ] 91. Implement password/OTP/card field hard-refuse [SECURITY]
  - In `agent/jarvis_agent/webdrive.py`, in `type_into(n, text)`, check the control's attribute string against `SECRET_FIELD` regex (`password|card|cvv|otp|pin`).
  - On match, raise `WebError` unconditionally — this is not a capability check, it is a hard refusal.
  - Files: `agent/jarvis_agent/webdrive.py`
  - _Requirements: 9.4_
  - Test command: `python -m pytest agent/tests/test_webdrive.py -k "secret_field" -v`

- [ ] 92. Implement cart-stop rule and show_browser / hide_browser
  - In `agent/jarvis_agent/webdrive.py`, enforce cart-stop: after adding items, call `web_read()` to find the cart total, report it to the user, and return without navigating to checkout.
  - Implement `show_browser()` and `hide_browser()`: send `show_browser` / `hide_browser` events to the UI over the agent WebSocket.
  - Files: `agent/jarvis_agent/webdrive.py`, `backend/jarvis_backend/api.py`
  - _Requirements: 9.2, 9.5_
  - Test command: `python -m pytest agent/tests/test_webdrive.py -k "cart_stop or show_browser" -v`

- [ ] 93. Implement CAPTCHA detection → show_browser
  - In `agent/jarvis_agent/webdrive.py`, in `read_page()`, scan for CAPTCHA-related text (`"I'm not a robot"`, `"verify you are human"`, `"reCAPTCHA"`, `"hCaptcha"`).
  - If found, return `{"captcha_detected": true}`; the backend translates this to a `show_browser` call and a user message.
  - Files: `agent/jarvis_agent/webdrive.py`, `backend/jarvis_backend/api.py`
  - _Requirements: 9.6_
  - Test command: `python -m pytest agent/tests/test_webdrive.py -k "captcha" -v`

- [ ] 94. Implement web_research (User-Agent, 403 fallback)
  - In `backend/jarvis_backend/research.py`, set `User-Agent: Mozilla/5.0 (compatible; JARVIS-research)`.
  - On HTTP 403, fall back to `read_webpage` via the agent's browser with the full browser UA.
  - Enforce a maximum of 3 searches per request; require the AI to answer from what it found once the limit is reached.
  - Files: `backend/jarvis_backend/research.py`
  - _Requirements: 9.7, 17.3_
  - Test command: `python -m pytest backend/tests/test_api.py -k "research" -v`

- [ ] 95. Browser automation integration tests
  - Write integration tests covering: `web_open` → page title returned; `RISKY_CLICK` guard blocks checkout button; `type_into` on a password field raises `WebError`; CAPTCHA text triggers `captcha_detected`.
  - Files: `agent/tests/test_webdrive.py`
  - _Requirements: 9.1–9.7_
  - Test command: `python -m pytest agent/tests/test_webdrive.py -v`

- [ ] 96. Phase 8 gate — browser automation test run
  - Run all browser automation tests.
  - Ensure all tests pass, ask the user if questions arise.
  - Test command: `python -m pytest agent/tests/test_webdrive.py backend/tests/test_api.py -k "browser or research" -v`

---

### Phase 9 — UI Polish and Integration

- [ ] 97. Build ConversationPanel with streaming tokens and tool-call status rows
  - Create or update `src/components/ConversationPanel.tsx` to:
    - Subscribe to the SSE stream and append token chunks in real time.
    - Render each tool call as an action row with status icon: running `⟳`, awaiting `?`, done `✓`, failed `✕`, declined `⊘`.
  - Files: `src/components/ConversationPanel.tsx`
  - _Requirements: 13.1_
  - Test command: `npm run test -- --run ConversationPanel`

- [ ] 98. Build PermissionCard (inline Allow/Deny)
  - Create `src/components/PermissionCard.tsx` that renders an inline Allow/Deny card with the action label and a detail disclosure toggle.
  - On Allow/Deny, call `POST /permissions/respond` with the decision.
  - Files: `src/components/PermissionCard.tsx`, `backend/jarvis_backend/api.py`
  - _Requirements: 13.2_
  - Test command: `npm run test -- --run PermissionCard`

- [ ] 99. Build TaskPanel (step list, Pause/Take-over/Stop)
  - Create or update `src/components/TaskPanel.tsx` to display:
    - The step list from `task.plan` with the current step highlighted.
    - Pause, Take-over, and Stop buttons calling the corresponding backend endpoints.
    - The 10-second cancel window countdown when a new plan is received.
  - Files: `src/components/TaskPanel.tsx`, `backend/jarvis_backend/api.py`
  - _Requirements: 13.3_
  - Test command: `npm run test -- --run TaskPanel`

- [ ] 100. Build SystemPanel (live CPU/RAM/disk/battery/network)
  - Create `src/components/SystemPanel.tsx` that subscribes to `heartbeat` WebSocket frames and renders live CPU, RAM, disk, battery, and network readings.
  - Files: `src/components/SystemPanel.tsx`
  - _Requirements: 13.6_
  - Test command: `npm run test -- --run SystemPanel`

- [ ] 101. Build SettingsView (provider, voice, permissions, language, appearance)
  - Create or update `src/components/SettingsView.tsx` with sections:
    - **AI Provider**: provider selector, model selector, key entry (shows last 4 chars only), connectivity test.
    - **Voice**: enable/disable, wake-word sensitivity, language selector (English/Hindi).
    - **Permissions**: per-capability policy dropdowns, Autonomy Level selector.
    - **Appearance**: dark/light/system theme.
    - **Developer**: A2A toggle, MCP connector management.
  - The UI must never display a full API key; show only the last 4 characters.
  - Files: `src/components/SettingsView.tsx`, `backend/jarvis_backend/api.py`
  - _Requirements: 13.5, 14.4_
  - Test command: `npm run test -- --run SettingsView`

- [ ] 102. Add English + Hindi locale (i18n)
  - Add `src/locales/en.json` and `src/locales/hi.json` with translated strings for all UI labels.
  - Wire a language selector in SettingsView that switches locale without restarting.
  - Files: `src/locales/en.json`, `src/locales/hi.json`, `src/i18n.ts`, `src/components/SettingsView.tsx`
  - _Requirements: 13.9_
  - Test command: `npm run test -- --run i18n`

- [ ] 103. Implement show_browser inline panel in React UI
  - Create `src/components/BrowserPanel.tsx` that renders an iframe or webview pointed at `http://127.0.0.1:9333` when a `show_browser` event is received; hides on `hide_browser`.
  - Files: `src/components/BrowserPanel.tsx`, `src/App.tsx`
  - _Requirements: 9.2_
  - Test command: `npm run test -- --run BrowserPanel`

- [ ] 104. Implement Shell failed-status full-screen error UI
  - In the React UI, handle the `failed` status event from the Supervisor by rendering a full-screen error state with failure detail and a Retry button that calls the Supervisor's restart endpoint.
  - Files: `src/components/ErrorScreen.tsx`, `src/App.tsx`
  - _Requirements: 13.8_
  - Test command: `npm run test -- --run ErrorScreen`

- [ ] 105. End-to-end integration tests (Phase 9 — full workflow)
  - Write end-to-end tests in `backend/tests/test_features.py` covering the 12 key acceptance flows:
    1. Send a chat message → SSE tokens received.
    2. Trigger a tool call that is LOW risk → executed without approval.
    3. Trigger a tool call that is HIGH risk → PermissionCard shown.
    4. Approve HIGH-risk call → tool executes and result returned.
    5. Deny HIGH-risk call → blocked message returned, declination recorded.
    6. Create a reminder → confirmed time returned; fires at due_at.
    7. Create an automation → approval required; persists after restart.
    8. Write a file → backup created before write.
    9. Delete a file → Recycle Bin, not permanent.
    10. Memory extraction at session end → facts stored in `memories` table.
    11. Emergency stop → running task cancelled within one tool-call boundary.
    12. Voice state machine transitions from IDLE → LISTENING on wake word.
  - Files: `backend/tests/test_features.py`, `backend/tests/test_more_features.py`
  - Test command: `python -m pytest backend/tests/test_features.py backend/tests/test_more_features.py -v`

- [ ] 106. Phase 9 gate — UI and integration test run
  - Run all React component tests and backend integration tests.
  - Ensure all tests pass, ask the user if questions arise.
  - Test command: `npm run test -- --run && python -m pytest backend/tests/test_features.py backend/tests/test_more_features.py -v`

---

### Phase 10 — Installer and Packaging

- [ ] 107. Write PyInstaller build scripts for Backend and Agent sidecars
  - Create `backend/build.spec` and `agent/build.spec` defining one-file bundles including all Python dependencies, `piper.exe`, ONNX models, and voice files.
  - Add a `scripts/build_sidecars.ps1` PowerShell script that runs both PyInstaller builds and places the resulting `.exe` files in `src-tauri/binaries/`.
  - Files: `backend/build.spec`, `agent/build.spec`, `scripts/build_sidecars.ps1`
  - _Requirements: 19.1, 19.2_
  - Test command: `powershell -File scripts/build_sidecars.ps1`

- [ ] 108. Configure Tauri sidecar bundling (Backend + Agent)
  - In `src-tauri/tauri.conf.json`, declare the two sidecars in `bundle.externalBin` pointing to the PyInstaller-built executables.
  - In `src-tauri/src/main.rs`, update the supervisor to spawn the sidecar paths at runtime.
  - Files: `src-tauri/tauri.conf.json`, `src-tauri/src/main.rs`
  - _Requirements: 19.1, 19.2_
  - Test command: `cargo tauri build --debug`

- [ ] 109. Implement %LOCALAPPDATA%\JARVIS user data isolation
  - Confirm all runtime data (`settings.dat`, `jarvis.db`, logs, backups, browser profile) is written to `%LOCALAPPDATA%\JARVIS\`, not the install directory.
  - Add a migration script `scripts/migrate_userdata.py` that moves data from any legacy location to the new path.
  - Files: `backend/jarvis_backend/main.py`, `backend/jarvis_backend/db.py`, `scripts/migrate_userdata.py`
  - _Requirements: 19.3, 19.4_
  - Test command: `python scripts/migrate_userdata.py --dry-run`

- [ ] 110. Build Windows installer (.exe) via NSIS or WiX
  - Create `installer/jarvis.nsi` (NSIS) or `installer/jarvis.wxs` (WiX) that bundles the Tauri-produced `.exe`, the sidecar binaries, and all static assets.
  - The installer must not require Python, Node.js, or Rust on the target machine.
  - Files: `installer/jarvis.nsi` (or `.wxs`), `scripts/build_installer.ps1`
  - _Requirements: 19.1, 19.2_
  - Test command: `powershell -File scripts/build_installer.ps1`

- [ ] 111. Implement auto-update from GitHub releases
  - In `src-tauri/tauri.conf.json`, configure the Tauri updater with the GitHub releases endpoint and the public key for signature verification.
  - Add a CI workflow step (`.github/workflows/release.yml`) that builds, signs, and uploads the installer to a GitHub release.
  - Files: `src-tauri/tauri.conf.json`, `.github/workflows/release.yml`
  - _Requirements: 19.5_
  - Test command: `cargo tauri build -- --features updater`

- [ ] 112. Phase 10 gate — installer smoke test
  - Run the installer on a clean Windows 11 VM; verify JARVIS starts, connects to the Backend, shows the UI, and passes `GET /health`.
  - Ensure all tests pass, ask the user if questions arise.

---

## Notes

- Tasks marked with `*` are optional and can be skipped for a faster MVP; they implement property-based tests that validate universal correctness properties.
- Each phase ends with a gate task; do not advance to the next phase until the gate passes.
- Property tests (tasks 23, 34–37, 62, 65, 76, 78, 82) require the `hypothesis` library (`pip install hypothesis`).
- Tasks flagged `[REQUIRES: API_KEY]` need a real provider key in environment or settings; they will be skipped in CI unless the key is available.
- Tasks flagged `[REQUIRES: MICROPHONE]` require audio hardware and are skipped in headless CI environments.
- Tasks flagged `[REQUIRES: GPU — optional, CPU fallback available]` run on CPU in CI; GPU is used automatically if present.
- Security tasks (`[SECURITY]`) must be reviewed by a second pair of eyes before merging.
- Bug-fix tasks (`[BUGFIX]`) must include a regression test that fails before the fix and passes after.

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1", "2", "3", "4"] },
    { "id": 1, "tasks": ["5"] },
    { "id": 2, "tasks": ["6", "7", "8", "9", "10", "11", "12"] },
    { "id": 3, "tasks": ["13"] },
    { "id": 4, "tasks": ["14", "16"] },
    { "id": 5, "tasks": ["15", "17", "18", "19", "20", "21", "22"] },
    { "id": 6, "tasks": ["23"] },
    { "id": 7, "tasks": ["24"] },
    { "id": 8, "tasks": ["25"] },
    { "id": 9, "tasks": ["26", "27", "28", "29", "30", "31", "32", "33"] },
    { "id": 10, "tasks": ["34", "35", "36", "37"] },
    { "id": 11, "tasks": ["38"] },
    { "id": 12, "tasks": ["39", "40", "41", "42", "43"] },
    { "id": 13, "tasks": ["44", "45", "46", "47", "48"] },
    { "id": 14, "tasks": ["49"] },
    { "id": 15, "tasks": ["50", "51"] },
    { "id": 16, "tasks": ["52", "53", "55", "56"] },
    { "id": 17, "tasks": ["54", "57"] },
    { "id": 18, "tasks": ["58", "59"] },
    { "id": 19, "tasks": ["60"] },
    { "id": 20, "tasks": ["61", "63"] },
    { "id": 21, "tasks": ["62", "64", "66", "67", "68"] },
    { "id": 22, "tasks": ["65", "69", "70", "71"] },
    { "id": 23, "tasks": ["72"] },
    { "id": 24, "tasks": ["73"] },
    { "id": 25, "tasks": ["74", "75", "77", "80", "81", "83", "84"] },
    { "id": 26, "tasks": ["76", "78", "79", "82", "85", "86"] },
    { "id": 27, "tasks": ["87"] },
    { "id": 28, "tasks": ["88"] },
    { "id": 29, "tasks": ["89", "90", "91", "93", "94"] },
    { "id": 30, "tasks": ["92", "95"] },
    { "id": 31, "tasks": ["96"] },
    { "id": 32, "tasks": ["97", "98", "99", "100", "101", "102", "103", "104"] },
    { "id": 33, "tasks": ["105"] },
    { "id": 34, "tasks": ["106"] },
    { "id": 35, "tasks": ["107"] },
    { "id": 36, "tasks": ["108", "109"] },
    { "id": 37, "tasks": ["110", "111"] },
    { "id": 38, "tasks": ["112"] }
  ]
}
```
