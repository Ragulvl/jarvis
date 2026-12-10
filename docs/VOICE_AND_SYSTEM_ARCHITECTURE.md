# JARVIS Canonical System & Full-Duplex Voice Architecture

This document is the architectural specification for **JARVIS** (`C:\Project\jarvis`, Windows 11). All future changes to voice, audio DSP, UI state reporting, desktop safety, or Kiro ACP/MCP integration must preserve these plane boundaries and invariants.

---

## 1. Four-Process Topology & Security Boundaries

| Layer | Process / Directory | Core Responsibilities | Hard Security & Communication Boundaries |
| --- | --- | --- | --- |
| **Layer 1: Shell & Supervisor** | `src-tauri/` (Rust / Tauri 2) | Holds single-instance `fs2` lock (`instance.lock`), scans `8765..8775`, generates per-launch `JARVIS_TOKEN`, spawns hidden Python backend & agent (`JARVIS_PARENT_PID`), runs visible-only 45s `/ui/alive` freeze watchdog, separates dev mode vs. PyInstaller release sidecars (`supervisor.rs`). | Communicates with React UI over Tauri IPC (`get_status`, `get_connection`, `restart_services`). Never exposes tokens outside local IPC. |
| **Layer 2: HUD & UI** | `src/` (React 18 + TS) | Arc Reactor visualization (`Reactor.tsx`, 8 FPS idle / paused when `document.hidden`), Chat + `PermissionCard`, 3-tier Autonomy & `action_history` viewer (`PermissionsCard.tsx`), Live vs. Optional Offline Voice & Interruption Mode settings (`SettingsView.tsx`). | Talks exclusively to `127.0.0.1:{PORT}` REST/SSE/long-poll with `Authorization: Bearer {token}`. **No `/ws/ui` WebSocket exists.** Strictly renders `VoiceSessionFSM` states emitted by backend—never invents transitions. |
| **Layer 3: Brain** | `backend/jarvis_backend/` (FastAPI) | Constant-time Bearer auth (`hmac.compare_digest`), LLM routing (`providers/`, `llm.py`), Kiro ACP V3 + `@jarvis` MCP bridge (`acp/`, `mcpbridge/`), authoritative `VoiceSessionFSM` (`live.py`), capability `permissions.decide()`, SQLite WAL (`db.py`), DPAPI `settings.dat`, `_SECRET_RE` memory guard (`memory.py`), `ActionJournal` & schedulers. | Binds `127.0.0.1` by default. **Never imports `jarvis_agent`.** Dispatches every OS/audio action over `/ws/agent` via `AgentBridge.call()` / `push()`. |
| **Layer 4: Hands & Audio** | `agent/jarvis_agent/` (Python, `ABOVE_NORMAL_PRIORITY_CLASS`) | Win32 HWND tracker (`win.py`), `WM_CLOSE` verification, state-aware fullscreen (`F11`/`Esc`) & UIA tab reuse (`uictl.py`, `actions.py`), Core Audio/WMI pre/post verification, atomic file writes, UIA+Web `SECRET_FIELD` guards, Job-Object sandbox (`sandbox.py`), WASAPI `LiveAudio` + `AudioDSP`, optional lazy offline voice (`wakeword.py`/`asr.py`/`speech.py`). | Pops `JARVIS_TOKEN` immediately at boot (`__main__.py`); never passes `JARVIS_TOKEN` or `JARVIS_PORT` to child processes or MCP servers. |
| **Shared Layer** | `common/jarvis_common/` | Shared `JARVIS_DATA_DIR` / `%LOCALAPPDATA%\JARVIS` path helpers (`paths.py`), process-safe rotating logs (`backend-*`, `agent-*` in `logs.py`), DPAPI/AES helpers (`dpapi.py`), and JSONL voice trace logger (`voice_trace.py`). | Uses `_SafeRotatingFileHandler` scoped per process to prevent Windows rollover `PermissionError` contention. |

---

## 2. Authoritative `VoiceSessionFSM` & `(session_id, turn_id, epoch)` Fencing

Live voice sessions are governed by a single authoritative finite state machine (`VoiceSessionFSM` + `VoiceState` enum in `backend/jarvis_backend/live.py`). Agent and React UI obey backend `(session_id, turn_id, epoch)` state rather than maintaining independent state booleans.

### States & Transitions

```text
IDLE ──(start/wake)──► CONNECTING ──(live_mic synced)──► LISTENING
   ▲                        ▲                               │ ▲
   │                        │ (transient drop / go_away)    │ │ (idle / turn drained)
   │                    RECONNECTING ◄──────────────────────┼─┴──────────────────┐
   │                        │                               ▼                    │
(live_end)                  └──────(resumed)───────────► THINKING ──► SPEAKING ──┤
   │                                                        │  ▲         │       │
   │                                            (tool_call) ▼  │         │ (barge / stop)
   │                                                     WORKING         ▼       │
   │                                                        │         FLUSHING ──┘
   │                                       (ask permission) ▼       (epoch += 1,
   │                                             AWAITING_CONFIRMATION  out.abort(),
   └──────────────(stop / Emergency Stop)◄────────────── STOPPING       send pre-roll)
```

- **`VoiceState` values:** `IDLE`, `CONNECTING`, `LISTENING`, `THINKING`, `WORKING`, `AWAITING_CONFIRMATION`, `SPEAKING`, `FLUSHING`, `RECONNECTING`, `STOPPING`.
- **Correlation tuple:**
  - `session_id`: 12-char hex UUID shared with agent (`live_mic` → `LiveAudio.set_mic`) for correlated logs.
  - `turn_id`: monotonic turn counter starting at `1`, incrementing cleanly on each completed turn.
  - `epoch`: monotonic generation fence incremented on every barge-in, spoken `"stop"`/`"cancel"`, Emergency Stop, completed turn boundary, or reconnect.
- **Strict Epoch Fencing:** Every outbound `"speaker"` PCM chunk (`gen` & `epoch`), scheduled caption timer (`_emit_if_gen`), scheduled `live_idle` transition, and background tool execution task (`_exec_tool_calls`) validates `expected_epoch == self.fsm.epoch`. Any late frame, timer, or tool response from an older epoch is immediately dropped and logged as `stale_event_discarded`.
- **Interrupt Source Attribution:** Every interruption records explicit `interrupt_source` in both events and traces: `"agent_barge_in"`, `"gemini_server_vad"`, `"spoken_stop_word"`, `"ui_stop"`, or `"emergency_stop"`.
- **Single-Connection Multi-Turn Receive Invariant:** `LiveVoice._run()` iterates `while not self._stop.is_set(): async for msg in session.receive():` so per-turn `turn_complete` exits from `google.genai.live.AsyncSession.receive()` never trigger false `"refresh"` reconnects. `session.send_realtime_input` coalesces up to 3 buffered 20 ms PCM chunks (`<= 1920 B`) with a `3.0 s` `asyncio.wait_for` timeout and bounded 30-frame drop-oldest `_mic` queue.

---

## 3. Hardware-Truth Full-Duplex Acoustic Engine (`AudioDSP` & `LiveAudio`)

Windows 11 laptop audio hardware (e.g., Intel Smart Sound Technology mic arrays + Realtek APO speakers) introduces non-linear phase distortion, AGC gain surges, and acoustic room reverberation. Relying on linear correlation alone fails under APO distortion and leaks echo upstream to Gemini Live.

### Core Acoustic Invariants (`agent/jarvis_agent/audio_dsp.py`, `live_audio.py`, `speech.py`)

1. **Windows WASAPI Shared Mode (`speech.py`):**
   - Enumerates deduplicated devices ranked `Windows WASAPI` → `DirectSound` → `MME` (upgrading legacy 31-character MME names to full WASAPI devices cleanly).
   - Opens WASAPI shared streams (`exclusive=False, auto_convert=True`) with native-rate capture + Blackman anti-aliased `StreamResampler` → `16 kHz` `20 ms` (`320`-sample / `640 B`) frames.
2. **Strict Zero-Leak Upstream Gate (`SPEAKING` + `REVERB_TAIL_S = 0.38`):**
   - While speaker output is playing (`_playing_until`) or within the post-playback reverberation tail (`REVERB_TAIL_S = 0.38s` after the last `out.write()`), outbound frames from `AudioDSP.process_mic_frame()` are **strictly zeroed (`upstream_muted = True`)** unless genuine near-end barge-in has just been locally confirmed (`barge_trigger = True`).
   - Result: speaker echo cannot leak into `send_realtime_input`, preventing accidental Gemini server-side VAD self-interruption (`sc.interrupted`).
3. **300 ms Local Pre-Roll Ring Buffer (`live_audio.py`):**
   - While the upstream gate holds `upstream_muted = True`, `20 ms` capture frames rotate continuously through a 15-frame (`300 ms`) local pre-roll ring buffer.
   - The instant local barge-in confirms, `LiveAudio.flush()` invokes `out.abort()`, zeroes speaker reference timers immediately (`clear_on_flush()` clears `tail_until = 0.0` + `reset_turn()`), emits `"barge"` with coupling telemetry, and burst-transmits the 300 ms pre-roll + live frames so initial syllables are never clipped.
4. **400 ms Rolling Far-End Envelope + 300 ms Onset Coupling Calibration:**
   - Far-end speaker reference (`push_speaker_24k`) is tapped **strictly at PortAudio `out.write()` submission** inside `_play_loop()` (never when frames enter `_play`).
   - `ReferenceRingBuffer` and `EchoCancellerNLMS` track a **400 ms rolling peak envelope (`ENVELOPE_WINDOW_S = 0.40s`, `ref_env_rms`)** so short inter-syllable dips in instantaneous `ref_rms` do not create artificial coupling spikes.
   - During each playback turn's **`300 ms` onset calibration window (`ONSET_CALIBRATION_FRAMES = 15`)**, physical speaker-to-mic bleed ratio (`mic_rms / max(ref_env_rms, 1.0)`) is measured:
     - **Headphone Regime (`coupling < 0.25`):** Fast responsive barge-in (`~100 ms` / `5` frames above ambient floor).
     - **Speaker Regime (`coupling >= 0.25`):** Holds onset locked for 300 ms to capture full laptop APO burst, computes `echo_ceiling = max(950.0, ref_env_rms * max(calibrated_coupling, 1.0) * safety_margin + 320.0)` (higher margin above `8000` RMS), pauses streak growth on upward speaker surges (`_surge_hold`), and requires sustained `~200–220 ms` (`10–11` frames) decisively above `echo_ceiling` before confirming barge-in.
   - **Energy-growth safety clamp:** Residual NLMS output energy never exceeds raw HPF mic input (`if res_rms > mic_rms: err = mic`).
5. **Four Interruption Policies (`barge_in_mode`):**
   - Persisted cleanly in `settings.dat` and synced with `voice_barge_in: bool`:
     - `"auto"` (default): calibrates headset vs. laptop-speaker regime automatically on each utterance.
     - `"sensitive"`: low-threshold headphone barge-in (`~100 ms`).
     - `"conservative"`: strict speaker-regime protection (`1.48x–1.70x` margin, `220 ms` hold, 300 ms onset lock) eliminating false interrupts at high speaker volume.
     - `"manual"`: zero automatic speaker barge-in (`voice_barge_in = False`); interrupt only via UI button, spoken `"stop"` (post-drain), or Emergency Stop.

---

## 4. Desktop Control Safety Pipeline & Kiro Isolation

- **Desktop Safety Pipeline:** Every UI/desktop action obeys:
  `Understand -> Resolve target -> Check preconditions -> permissions.decide() -> prompt_gate() -> Execute -> Verify -> Respond`
  - **Window identity & close safety (`win.py`, `actions.py`, `uictl.py`):** Enumerates `hwnd`, `pid`, `process_name`, `title`, `class_name`, `launched_by_jarvis`, `opened_at`; ambiguity aborts cleanly without acting; closes specific `hwnd` via `WM_CLOSE` and verifies disappearance (`closed` vs. `still_open`) while verifying sibling windows survive.
  - **State-aware window & browser controls:** `get_window_state()` inspects monitor vs. work-area rects before fullscreen (`F11` then `Escape` fallback for HTML5 fullscreen); browser opens check existing UIA/CDP tabs before spawning duplicates; volume/brightness/focus controls verify OS before/after state.
  - **Security guards:** Atomic `os.replace()` file writes, `SECRET_FIELD` blocks on both DOM and UIA (`IsPassword` / OTP / CVV / UPI), `PRIVATE_READS` → `SENDS_OUT` taint escalation, `_SECRET_RE` memory filtering, and immutable `HIGH`-risk capability locks.
- **Kiro ACP V3 Isolation (`acp/`, `mcpbridge/`):**
  - Scoped strictly to `%USERPROFILE%\.kiro\agents\jarvis.json` (`tools: ["@jarvis"]`, `includeMcpJson: false`) with exact `chat.defaultAgent` restoration (`acp/lockdown.py`). Never reads or modifies `%USERPROFILE%\.kiro\settings\permissions.yaml`. Never passes `--trust-all-tools`.
  - Uses a single unified tool catalog (`mcpbridge/expose.py`) and registers active per-turn `McpContext` sessions into `_mcp_sessions` so `"ask"`-gated tools render live `PermissionCard` prompts and obey Emergency Stop cancellation.

---

## 5. Correlated Voice Trace JSONL Schema & Debugging Playbook

Both processes emit scrubbed JSONL events to `%LOCALAPPDATA%\JARVIS\logs\`:
- `agent-voice-trace.jsonl`: `mic_stream_open`, `mic_speech_start`, `mic_speech_end`, `aec_barge_in`, `mic_frames_dropped`, `speaker_first_chunk`, `speaker_flush`, `speaker_turn_drain`, `stale_event_discarded`.
- `backend-voice-trace.jsonl`: `live_session_start`, `fsm_transition`, `turn_start`, `audio_rx_first`, `audio_tx_gemini_summary`, `gemini_input_transcript`, `gemini_first_audio_rx`, `gemini_output_transcript`, `gemini_tool_call`, `permission_wait_start`, `permission_wait_end`, `turn_interrupted`, `turn_complete`, `stale_event_discarded`, `live_session_reconnect`, `live_session_end`.

### JSONL Record Envelope

```json
{
  "ts_utc": "2026-12-10T01:30:12.415Z",
  "mono_ms": 827450129,
  "component": "backend | agent",
  "session_id": "813466d3e25b",
  "turn_id": 2,
  "epoch": 3,
  "fsm_state": "SPEAKING",
  "stage": "aec_barge_in",
  "data": {
    "mic_rms": 12450.2,
    "ref_rms": 5100.0,
    "ref_env_rms": 5420.1,
    "coupling_ratio": 2.297,
    "echo_ceiling": 7257.7,
    "barge_in_mode": "auto",
    "upstream_muted": false,
    "regime": "speakers"
  }
}
```

### Quick Inspection Endpoints & Checks
1. **Merged timeline view:** Query `GET /api/voice/trace?n=100` (or `GET /api/logs?file=voice_trace&n=100`) for timestamp-sorted backend + agent trace entries.
2. **Diagnosing self-interruption:** Search `aec_barge_in` or `turn_interrupted`:
   - If `aec_barge_in` appears while silent, inspect `coupling_ratio`, `ref_env_rms`, `echo_ceiling`, and `regime`; switch Settings → Live voice → **Interruption mode** to `Speakers (Conservative)` or `Manual Only`.
   - Confirm `upstream_muted` stays `true` (`gate_state: "echo_suppressed"`) throughout speaker playback so `gemini_server_vad` cannot fire spontaneously.
3. **Diagnosing turn desync / dropped audio:** Check `fsm_transition`, `permission_wait_start`/`end`, `stale_event_discarded`, and `send_stalled` under the shared `session_id` and `epoch`.
