# Design — JARVIS Kiro Provider Integration (v2, ACP + MCP architecture)

---

## ADR-001 — Architecture Decision Record

**Decision**: Integrate Kiro as JARVIS's primary AI provider using the official
Agent Client Protocol (ACP) with JARVIS acting as a custom ACP client, plus a
dedicated JARVIS MCP server that exposes JARVIS's capabilities to the Kiro agent
harness. The Intel-style direct runtime endpoint is rejected as the primary path.

**Status**: Proposed — awaiting user approval; blocked on Phase K0 proof-of-concept.

**Context**: The v1 design recommended the undocumented Kiro runtime endpoint
reverse-engineered in the Intel project. On reassessment against the official
ACP, MCP, permissions, and headless documentation, an officially supported
integration exists that preserves every JARVIS security property.

**Options considered**:
1. ACP + JARVIS MCP bridge (chosen) — documented, secure, interactive, cancellable
2. Headless CLI + MCP bridge — viable for scripted tasks only (no mid-turn cancel)
3. Direct runtime endpoint — undocumented, requires credential theft + UA spoofing,
   tool-result continuation format unknown; rejected as primary

**Consequences**:
- Kiro runs as a local `kiro-cli acp` subprocess (Node) — moderate CPU/RAM; no local
  inference (all reasoning is cloud), satisfying the no-local-model constraint
- The Kiro conversation path uses the agent harness rather than a raw chat API;
  JARVIS's `_execute` pipeline is invoked from MCP handlers instead of the
  in-process agent loop (same permission code, new call site)
- Embeddings require a second provider (Gemini or OpenAI) — unchanged from v1
- JARVIS must manage a permissions.yaml lockdown for the Kiro side, and prove it

**Unresolved questions** (all gated by Phase K0):
- UQ-1: Does a JARVIS-supplied `mcpServers` entry in `session/new` fully take effect
  (tools available to the harness) with `--agent-engine v3`? The spec allows it and
  the CLI docs reference it, but it is not wire-verified for V3.
- UQ-2: Can Kiro's built-in shell/fs tools be fully denied by permissions.yaml with
  no residual execution path (including sub-agents, powers, skills)?
- UQ-3: Does an MCP `tools/call` handler remain free to block for interactive
  approval (JARVIS UI) without a harness-side timeout killing the call?
- UQ-4: Where does the JARVIS persona/system prompt best live — per-prompt content
  or a custom Kiro agent definition selected at session start?
- UQ-5: Does the user's Kiro account plan permit ACP usage, and what are the
  practical credit/rate limits?

---

## 1. Current JARVIS Architecture (unchanged, preserved)

Tauri 2 shell (Rust supervisor, instance lock) → Python FastAPI backend
(permission engine, provider abstraction, tool registry, memory, action history,
emergency stop) → React UI. Providers implement `Provider`/`ToolSession`; the
agent loop in api.py drives `step()`/`add_results()` with `_execute()` enforcing
permissions per tool call.

The ACP architecture does not replace this. Gemini/OpenRouter/OpenAI/Anthropic
keep working exactly as today; Kiro becomes an additional provider selection whose
implementation is the ACP client + MCP bridge described below.

---

## 2. Target Architecture

```
User (React UI)
   │ SSE / HTTP
   ▼
JARVIS Backend (Python FastAPI)  ─────────────────────────────────────┐
   │                                                                   │
   │  ACP client layer (new)                                           │
   │    spawns: kiro-cli acp --agent-engine v3 --auth-method cli      │
   │    JSON-RPC over stdio (child process)                            │
   │    initialize: clientCapabilities = {}  (NO fs, NO terminal)      │
   │    session/new: mcpServers = [jarvis MCP server entry,           │
   │                                per-session token in env]          │
   │    session/prompt ──► stream AgentMessageChunk → SSE deltas      │
   │    session/update: ToolCall / tool_call_update → tool panel       │
   │    session/request_permission (Kiro's ask-gated actions)          │
   │        → routed to the same JARVIS approval UI                    │
   │    session/cancel ◄── user cancel / emergency stop                │
   │                                                                   │
   │  JARVIS MCP server (new, stdio, spawned by kiro-cli)              │
   │    tools/call ──► token check ──► permissions.decide()            │
   │        ├─ block  → structured denial returned to the model        │
   │        ├─ ask    → approval card in React UI (handler blocks)    │
   │        └─ allow  → _run_tool() → scrub + tag_result              │
   │                    → log_action → MCP result → harness continues  │
   └───────────────────────────────────────────────────────────────────┘
                                        │
                                        ▼
                        Kiro agent harness (AWS cloud)
                        reasoning + tool requests over MCP
```

### Component responsibilities

| Component | New/Existing | Responsibility |
|-----------|--------------|----------------|
| ACP client layer | New (`backend/jarvis_backend/acp/`) | Spawn/manage kiro-cli, JSON-RPC, sessions, prompt streaming, permission requests, cancellation |
| JARVIS MCP server | New (`backend/jarvis_backend/mcpbridge/`) | Expose JARVIS tools over MCP stdio; enforce per-session token; run permission pipeline per call |
| permissions.yaml manager | New | Install/verify the Kiro-side lockdown rules; detect tampering |
| Permission engine, approval UI, scrub/tag, action history, emergency stop, instance lock | Existing | Unchanged; invoked from MCP handlers |
| Provider registry | Existing +1 | `"kiro"` selection maps to the ACP-backed conversation service |

---

## 3. Kiro-side lockdown (mandatory security requirement)

JARVIS installs and verifies a user-scoped `~/.kiro/settings/permissions.yaml`:

```yaml
rules:
  # JARVIS MCP tools are the ONLY execution route
  - capability: shell
    effect: deny
  - capability: fs_write
    effect: deny
  - capability: fs_read
    effect: deny
  - capability: power
    effect: deny
  - capability: skill
    effect: deny
  - capability: subagent
    effect: ask        # sub-agents inherit parent policy; ask routes to JARVIS
  - capability: web_fetch
    effect: ask        # surfaced via session/request_permission
  - capability: web_search
    effect: ask
  - capability: mcp
    match: ["jarvis/*"]
    effect: allow
  - capability: mcp
    effect: deny       # every other MCP server
```

Why this holds (all DOCUMENTED):
- **Deny-overrides**: deny > ask > allow > evaluate at every scope; no preset or
  session rule can override a deny
- **Sub-agents**: a sub-agent's call is checked against BOTH policies; the
  stricter wins; parent-unknown → prompt
- **Policy presets**: requested via `_meta.kiro.policyPreset` cannot lift denies;
  JARVIS will request none (or only read-workspace if ever needed)
- **Kiro-scope invariants**: separate hard-denies for Kiro's own state stores
- **Hooks**: a PreToolUse Hook that blocks is final under every trust flag —
  JARVIS may additionally install a deny-all-shell hook as defense in depth

Residual risks (must be proven in PoC): the harness's complete built-in tool
catalog is not publicly enumerated; the PoC must attempt a shell call, a file
write, a sub-agent, and a power activation, and observe each being denied.

---

## 4. MCP handler authentication

Threat model: any local process could spawn the JARVIS MCP server command if it
knew it. Mitigation:
1. JARVIS generates a 32-byte random token per ACP session
2. The token is passed only via the `env` map of the `mcpServers` entry in
   `session/new` (stdio child env; never on disk, never in logs)
3. The MCP server validates `JARVIS_MCP_TOKEN` on every `tools/call`; on mismatch
   it returns an error and refuses to serve
4. Token rotates every session; the MCP server rejects stale tokens

The stdio transport means no network exposure; the token prevents another local
process from reusing the server. This is sufficient for the local threat model.

---

## 5. Tool-request lifecycle (end to end)

```
1. session/prompt (user message + JARVIS-assembled context)
2. Kiro harness reasons; decides it needs a computer action
3. Kiro's permission layer: shell denied, mcp jarvis/* allowed → calls a jarvis MCP tool
4. JARVIS MCP handler:
   a. token check
   b. permissions.decide(spec, args, saved, full_control, read_private, autonomy)
   c. "block" → return {ok:false, error: blocked_message(cap)} to the model
   d. "ask"   → approval card in React UI; handler awaits the user (blocks)
                deny → return the declination message to the model
                allow → proceed (MEDIUM caps record approved_classes for the task)
   e. "allow" → _run_tool(spec, args)
   f. scrub(result, secrets) → tag_result(spec, result) → log_action(...)
   g. MCP result returned
5. Harness receives the result and continues reasoning (tool_call_update: completed)
6. AgentMessageChunk stream continues; TurnEnd / prompt response settles the turn
```

Emergency stop at any point: `session/cancel` (spec: pending permission requests
must be answered "cancelled") + terminate the kiro-cli child + `svc.emergency_stop()`
(existing: stops all tasks, clears pending confirmations) + MCP handlers abort.

---

## 6. Session lifecycle

- One long-lived ACP session per conversation (session/load to resume across
  JARVIS restarts — loadSession is advertised by both engines, WIRE-VERIFIED)
- `initialize` without fs/terminal client capabilities: Kiro gets no client-side
  file or terminal callbacks from JARVIS
- Model and effort set via V3 `configOptions` (model / effortLevel), with
  `chat.defaultModel` as the persisted default
- Usage accounting: `session_usage` credit updates surfaced in JARVIS's model
  health panel
- Process lifecycle: kiro-cli child terminated on JARVIS shutdown/crash (child of
  the backend process; supervisor already reaps backend children)

---

## 7. Vision

`promptCapabilities.image: true` (WIRE-VERIFIED v2+v3). Images are sent as content
blocks in `session/prompt`. Same UI flow as today (screenshot attach).

---

## 8. Voice and embeddings (unchanged from v1)

- Voice: Gemini Live (online) or Whisper+Piper (offline, Phase 4). Kiro provides
  no speech API. A Gemini key remains required for online voice.
- Embeddings: `embed_provider` setting (Gemini or OpenAI) used for memory while
  Kiro serves conversation; keyword fallback when no embed provider is configured.

---

## 9. Error handling

| Failure | Behavior |
|---------|----------|
| kiro-cli not installed | Setup guide; offer alternative providers |
| Signed out | Initialize returns authentication-required (DOCUMENTED); JARVIS offers terminal login (`clientCapabilities.auth.terminal` — three declaration forms accepted) or directs the user to `kiro-cli login` |
| Credits exhausted / throttling | V3 `runError`/display_error records; `ThrottlingException` classification (WIRE-VERIFIED); surface + cool-down, no infinite retry |
| Stream malformed | ACP is JSON-RPC; unknown methods must be answered with explicit errors (DOCUMENTED client rule); JARVIS logs and surfaces |
| MCP server fails to start | `--require-mcp-startup` equivalent: JARVIS aborts the session rather than running without its tools |
| Tool denied by permissions | Structured denial returned to the model (it can re-plan), action history row recorded |
| Handler stall | Existing STALL_S loop timeout applies; approval cards time out (120s, existing) |
| Emergency stop | session/cancel + child termination + stop_all |
| Network down | Terminal error record; JARVIS LLMError guidance |

Retry policy: max 2 in-call retries for transient transport errors (matching
existing JARVIS policy); no retries on auth or permission failures.

---

## 10. Data flow (conversation)

```
React UI → POST /api/chat (Bearer)
  → api.py: build context (memories via embed provider, reminders, skills)
  → ACP layer: session/prompt [context + user text; image if attached]
  → AgentMessageChunk stream → SSE delta frames → UI
  → (optional) ToolCall updates → tool panel rows
  → (optional) jarvis MCP tools/call → permission pipeline → result
  → turn settles → reply persisted (existing conversation storage)
```

---

## 11. Deployment and packaging

- kiro-cli is an external prerequisite (transparent setup instruction; never
  auto-installed by JARVIS)
- No new Rust dependencies; new Python modules only (acp client, MCP bridge)
- No model files, no local inference — cloud reasoning only
- Windows packaging unchanged (PyInstaller sidecars bundle the new modules)

---

## 12. What is deliberately NOT built

- No Ollama/local model activation (existing code untouched, dormant)
- No credential reading of Kiro IDE stores (that was the Intel approach — rejected)
- No parallel permission system (Kiro's permissions.yaml is a lockdown fence, not
  the decision engine; JARVIS's engine remains authoritative)
- No modification to the Intel project
