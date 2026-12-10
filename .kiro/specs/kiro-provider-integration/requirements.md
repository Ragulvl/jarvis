# Requirements — JARVIS Kiro Provider Integration (v2, ACP + MCP)

Changes from v1 are confined to: authentication (now kiro-cli-owned), tool
execution (now MCP-mediated), interactive approval, cancellation, and the
lockdown requirements. All other v1 requirements carry over unchanged and are
restated where the wording must reflect the ACP architecture.

---

## 1. Functional

- FR-01: The user can select Kiro as the primary AI provider in Settings.
- FR-02: Kiro conversations run through the official ACP protocol
  (`kiro-cli acp`, engine V3), with JARVIS as a custom ACP client.
- FR-03: JARVIS exposes its tool registry to Kiro through a dedicated JARVIS
  MCP server attached to the ACP session.
- FR-04: Streaming: ACP `AgentMessageChunk` updates are delivered to the UI as
  SSE deltas, as with other providers.
- FR-05: Conversation history persists and sessions are resumable via
  `session/load` across JARVIS restarts.
- FR-06: Model and reasoning-effort selection via V3 `configOptions`
  (model, effortLevel) with a persisted default.
- FR-07: Vision: images can be sent as prompt content
  (`promptCapabilities.image`).
- FR-08: Usage (credits) from `session_usage` is shown in the model health panel.

## 2. Authentication

- FR-09: Authentication is owned by kiro-cli (`kiro-cli login`; or
  `KIRO_API_KEY` for headless). JARVIS NEVER reads Kiro IDE/CLI token stores.
- FR-10: When the agent is signed out, JARVIS detects the
  authentication-required state and offers the terminal login flow (declaring
  `clientCapabilities.auth.terminal`) or directs the user to `kiro-cli login`.
- FR-11: If used, `KIRO_API_KEY` is stored DPAPI-encrypted, never logged, never
  shown in the UI beyond a masked hint.
- FR-12: "Disconnect Kiro" removes JARVIS's Kiro configuration and restores the
  pre-lockdown `permissions.yaml`; it does not touch the user's kiro-cli login.

## 3. Tool execution (security-critical)

- FR-13: JARVIS MCP tools are the ONLY permitted route from Kiro to
  computer-control actions. Kiro's `shell`, `fs_write`, `fs_read`, `power`, and
  `skill` capabilities are denied in the Kiro-side `permissions.yaml`, which
  JARVIS installs, verifies at every session start, and refuses to bypass if
  tampered with.
- FR-14: No `--trust-all-tools` is ever used, in any mode. Headless mode, if
  used, is restricted to `--trust-tools=@jarvis`.
- FR-15: JARVIS declares NO `fs` and NO `terminal` client capabilities in ACP
  `initialize`.
- FR-16: Every `tools/call` on the JARVIS MCP server authenticates with the
  per-session token before any processing.
- FR-17: Every tool call passes through the existing permission engine
  (`permissions.decide()` + `prompt_gate()`), the approval UI, `scrub`/`tag_result`,
  and `log_action` — the same pipeline as every other provider, invoked from the
  MCP handlers.
- FR-18: HIGH-risk (locked) capabilities always prompt in the JARVIS UI,
  regardless of provider.
- FR-19: A denied or blocked tool returns a structured message to the model
  (it may re-plan); the declination is recorded in action history.
- FR-20: `session/request_permission` (Kiro-side asks) is routed to the JARVIS
  approval UI; JARVIS never auto-approves.

## 4. Cancellation and emergency stop

- FR-21: User cancel and the emergency stop invoke `session/cancel`, answer any
  pending permission request "cancelled", abort blocked MCP handlers, and
  terminate the kiro-cli child process.
- FR-22: The emergency stop remains effective regardless of provider state,
  including mid-approval.

## 5. Failure handling

- FR-23: Signed-out, missing kiro-cli, exhausted credits, malformed messages,
  child crash, and MCP-server death each have defined handling (see design.md
  §9); none crashes the desktop app; no unlimited retries (max 2 transient
  retries).
- FR-24: If the MCP server cannot start, JARVIS aborts the Kiro session rather
  than running without its tools.

## 6. Non-functional

- FR-25: No local model inference, no model downloads, no local inference
  server (mandatory hardware constraint). kiro-cli is a thin local client; all
  reasoning is cloud.
- FR-26: The kiro-cli child process is reaped on backend shutdown/crash.
- FR-27: Existing providers (Gemini, OpenRouter, OpenAI, Anthropic, custom)
  continue to work unchanged; Ollama code stays dormant, never a dependency.
- FR-28: Embeddings come from a separate `embed_provider` (Gemini or
  OpenAI-compatible) while Kiro converses; keyword fallback otherwise.
- FR-29: Online voice continues to use Gemini Live; Kiro provides no speech.

## 7. Settings and UX

- FR-30: Kiro settings show: installed/version, signed-in state, current model,
  test-connection, credits, and the secondary provider configuration.
- FR-31: A one-time consent notice explains that Kiro processes conversations
  under the user's Kiro/AWS account before the first session.
- FR-32: JARVIS never silently switches providers; unavailability surfaces an
  explanation and a choice.

## 8. Acceptance criteria

- AC-01..AC-12 from v1 remain, reinterpreted for ACP; in addition:
- AC-13: With the lockdown installed, a prompt asking Kiro to run a shell
  command is denied, and the same action succeeds only via a JARVIS MCP tool
  with the appropriate permission.
- AC-14: A HIGH-risk MCP tool waits for UI approval; deny leaves the system
  untouched and the model informed.
- AC-15: `session/cancel` during an approval aborts everything: no tool runs,
  no further tool calls in the turn.
- AC-16: Tampering with the Kiro-side `permissions.yaml` blocks Kiro sessions
  until restored.
- AC-17: All Phase K0 PoC steps (the 7-step proof) pass before any production
  code is written.
