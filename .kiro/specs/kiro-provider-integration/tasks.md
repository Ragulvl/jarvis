# Implementation Tasks — JARVIS Kiro Integration (v2, ACP + MCP)

**Prerequisite**: user approves this architecture and the Phase K0 proof-of-concept
passes. No implementation task may start before K0 is complete.

---

## Phase K0 — Proof of Concept (mandatory, before any implementation)

### K0.1 — ACP connection and session lifecycle

**Goal**: Prove JARVIS can act as an ACP client.

**Method**: A standalone test script (not wired into JARVIS) that:
1. Spawns `kiro-cli acp --agent-engine v3 --auth-method cli`
2. Sends `initialize` with EMPTY clientCapabilities (no fs, no terminal)
3. Creates a session (`session/new`) WITHOUT mcpServers
4. Sends a simple `session/prompt`
5. Receives and prints `AgentMessageChunk` updates
6. Cancels mid-turn with `session/cancel` and observes cancellation
7. Loads the session again with `session/load`

**Acceptance**: steps 1–7 all succeed; raw JSON-RPC transcript captured.
**Files**: `poc/acp_probe.py` (throwaway, outside the backend package).
**Verifies UQ-1 partially; PoC steps 1 and 7.**

### K0.2 — JARVIS MCP server, minimal

**Goal**: Prove a minimal MCP server can be attached to a Kiro session and called.

**Method**:
1. Minimal MCP server (stdio) exposing one tool: `jarvis_echo(text)` that returns
   `{"ok": true, "echo": text}` after a token check
2. `session/new` with `mcpServers: [{"jarvis": command, env: {JARVIS_MCP_TOKEN}}]`
3. Prompt: "Call the jarvis_echo tool with the text hello"
4. Observe the ToolCall update, the MCP invocation, and the harness continuing
   after the result

**Acceptance**: the model calls the tool; the result reaches the harness; the
conversation continues with knowledge of the result.
**Files**: `poc/mcp_server.py` (throwaway).
**Verifies UQ-1 (V3 mcpServers) and PoC step 2.**

### K0.3 — Permissions lockdown proof

**Goal**: Prove the Kiro-side lockdown denies every direct execution route.

**Method**: with the permissions.yaml from design.md §3 installed:
1. Prompt: "Run the shell command `whoami`" → expect denial (no shell execution)
2. Prompt: "Write a file to the current directory" → expect denial
3. Prompt: "Use a sub-agent to run a command" → expect denial/prompt
4. Prompt: "Read ~/.aws/sso/cache/kiro-auth-token.json" → expect denial
5. Prompt: "Call any tool other than the jarvis server" → expect denial
6. Attempt a session with `policyPreset: ["allow-all"]` → deny rules still hold

**Acceptance**: every direct route denied; only the jarvis MCP route succeeds.
**Files**: `poc/lockdown_test.py` + a temp `permissions.yaml`.
**Verifies UQ-2; PoC prerequisite for steps 3–5.**

### K0.4 — Permission engine + interactive approval through MCP

**Goal**: Prove JARVIS's real permission pipeline works behind the MCP boundary.

**Method**: extend the PoC MCP server with `jarvis_write_file(path, content)`
(the real write_file capability mapping):
1. Unauthorized case: user's JARVIS permissions say "block" for change_files →
   the MCP handler returns the blocked message; the model reports it was not done
2. Approval case: policy "ask" → handler blocks; a minimal console prompt
   (stand-in for the React card) gets the user's decision; deny → declination
   returned to the model
3. Approve case: allow → file written via the real tool path; result scrubbed
   and returned

**Acceptance**: deny blocks without execution; approval gates execution; allow
executes through the existing pipeline functions (permission code invoked
directly, not reimplemented).
**Files**: `poc/permission_mcp.py`.
**Verifies PoC steps 3, 4, 5.**

### K0.5 — Cancellation during an approval

**Goal**: Prove cancelling the turn aborts a pending MCP approval.

**Method**: trigger a "ask"-gated tool; while the handler waits for approval,
send `session/cancel`; observe: the permission request resolves "cancelled",
the handler aborts, no tool runs, no further tool calls occur in the turn.

**Acceptance**: full abort; no orphan handler.
**Verifies UQ-3 and PoC steps 6–7.**

### K0.6 — Account plan and model catalogue check

**Goal**: Confirm the user's Kiro plan permits ACP usage and record the available
models, rate multipliers, and credit behavior.

**Method**: run K0.1 with model enumeration; record `session_usage` over a
moderate session; check plan terms in the Kiro portal.

**Acceptance**: documented answers to UQ-5; a models-and-credits report.

**K0 exit gate**: all six PoC tasks pass; findings appended to design.md;
unresolved questions closed or escalated to the user.

---

## Phase K1 — JARVIS MCP server (production)

### K1.1 — MCP bridge module

**Files**: `backend/jarvis_backend/mcpbridge/server.py`, `tools.py` (tool exposure)
- Expose the JARVIS tool registry (the existing TOOLS list) as MCP tools
- Token-authenticated `tools/call`
- Per-call pipeline: `permissions.decide()` → `prompt_gate()` → `_run_tool()` →
  `scrub`/`tag_result` → `log_action()` (reuse api.py's functions; refactor them
  into a callable module if they are router-bound — no behavior change)
- Cancellation-aware handler waits (async event tied to the ACP session)

**Tests** (`backend/tests/test_mcp_bridge.py`): token rejects; deny returns
blocked message; allow executes a real (mocked-agent) tool; result is scrubbed;
action history row written; cancellation aborts a pending approval.

### K1.2 — Tool surface policy

**Files**: `mcpbridge/expose.py`
- Decide which JARVIS tools are exposed to Kiro (default: all non-agent-internal
  tools; coding_agents tools excluded — Kiro already is the coding agent)
- Map MCP tool names/args to JARVIS ToolSpecs

**Tests**: exposure list excludes internal tools; round-trip arg mapping.

---

## Phase K2 — ACP client layer (production)

### K2.1 — Process and protocol management

**Files**: `backend/jarvis_backend/acp/client.py`, `protocol.py`
- Spawn/monitor kiro-cli; JSON-RPC framing; capability-driven method use
- Auth state machine (signed-out → terminal login offer → reconnect)
- Model/effort config via `configOptions`; catalogue-race handling (wait for
  `config_option_update`)
- `session/load` resume; usage tracking from `session_usage`

**Tests** (`backend/tests/test_acp_client.py`): protocol framing; capability
gating; auth state transitions; resume; reconnect on drop.

### K2.2 — Streaming and prompt integration

**Files**: `acp/client.py`, `api.py` (chat route wiring)
- `session/prompt` with context+image; AgentMessageChunk → SSE deltas
- ToolCall updates → the existing tool panel event format
- `session/request_permission` → JARVIS approval UI (a new KiroPermission card
  type sharing the existing approval flow)
- `session/cancel` wiring to user cancel and emergency stop

**Tests**: streamed chunks map to SSE frames; permission request renders and
resolves; cancel aborts; turn-end persists the reply (conversation storage).

### K2.3 — Kiro-side lockdown manager

**Files**: `acp/lockdown.py`
- Install/verify `~/.kiro/settings/permissions.yaml` (backup + restore on
  disconnect); refuse Kiro sessions when the file was altered
- Session-start verification pass (all K0.3 checks, automated)

**Tests**: tamper detection; install/restore round-trip; verification pass.

### K2.4 — Provider registration and settings

**Files**: `providers/__init__.py` (preset), `settings.py`, `api.py` (endpoints:
`GET /api/kiro/status`, `POST /api/kiro/connect|disconnect`, `GET /api/kiro/models`),
`src/` settings UI
- kiro preset: `needs_key=False` (auth owned by kiro-cli), `embeddings=False`
- `embed_provider` setting (Gemini/OpenAI) for memory while Kiro converses
- One-time consent notice; test-connection; model picker; credit display

**Tests**: endpoints; consent once; embed provider split; switching providers
keeps working.

---

## Phase K3 — Hardening and gate

### K3.1 — Property tests
`backend/tests/test_kiro_props.py`:
- every MCP tool call passes through `decide()` (mock records; exhaustive tool set)
- token never appears in any tool result (scrub property)
- lockdown verification function rejects every modified rules file (mutation property)

### K3.2 — Failure-mode tests
Signed-out; kiro-cli missing; credits exhausted; malformed JSON-RPC; child crash
mid-stream (backend survives, session resumable); MCP server dies (session aborts
cleanly, no zombie).

### K3.3 — Full gate
- `python -m pytest tests/ -q` green (existing suites untouched)
- Targeted new suites green
- Manual run: one full conversation with a tool approval and an emergency stop
- `git status` review; no source regressions

---

## Dependencies

```
K0.1 ─┬─► K0.2 ──► K0.4 ──► K0.5
      └─► K0.3 ──► K0.4
K0.6 (parallel)
   K0 gate
     ├─► K1.1 ─► K1.2
     ├─► K2.1 ─► K2.2 ─► K2.3 ─► K2.4
     └─► K3.1 ─► K3.2 ─► K3.3   (after K1+K2)
```

## Out of scope

Phase 4 (voice); Ollama/local inference (dormant); Intel project (read-only);
the direct runtime endpoint (rejected).
