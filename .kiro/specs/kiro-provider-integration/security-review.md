# Security Review — JARVIS Kiro Provider Integration (v2, ACP + MCP)

The v1 review assessed the Intel direct runtime endpoint. The recommended
architecture has changed to ACP + JARVIS MCP bridge; that endpoint is now
Section 6 (rejected option, retained as evidence).

---

## 1. Tool execution isolation (primary security property)

**Requirement**: Kiro must not independently execute arbitrary local actions.

**Mechanism (all DOCUMENTED from kiro.dev/docs/permissions/)**:

1. User-scoped `~/.kiro/settings/permissions.yaml` denies `shell`, `fs_write`,
   `fs_read`, `power`, `skill`; allows only `mcp` matching `jarvis/*`.
2. Deny-overrides evaluation: deny > ask > allow > evaluate at every scope
   (user, workspace, administration, agent, session). No preset, session rule, or
   client-requested policy can override a deny.
3. Sub-agents: each sub-agent tool call is checked against the parent session's
   policy AND the sub-agent's own; the stricter wins; unknown to the parent →
   prompt. A sub-agent's allow rules never grant more than the parent allows.
4. Policy presets: ACP clients request them via `_meta.kiro.policyPreset`;
   they seed only allow rules (approve-for-me adds evaluate, the weakest). JARVIS
   requests none.
5. Hooks: a blocking PreToolUse hook is final under every trust flag. JARVIS
   may install an additional deny hook as defense in depth.
6. Client capabilities: JARVIS declares NO `fs` and NO `terminal` capabilities in
   `initialize`, so the harness receives no client-side file/terminal callbacks
   from JARVIS.
7. `--trust-all-tools` / `--trust-tools`: chat/headless flags only (V3 ACP
   rejects them — WIRE-VERIFIED). JARVIS never uses them in any mode; headless
   mode, if used, is restricted to `--trust-tools=@jarvis`.

**Residual risks (must be proven in PoC, K0.3)**:
- The full built-in tool catalog of the V3 harness is not publicly enumerated.
  Residual capabilities beyond shell/fs/power/skill (e.g. context, diagnostics,
  sandbox_network) must each be tested and denied as needed.
- An `ask` effect still permits an action if approved. JARVIS routes every
  `session/request_permission` through the JARVIS UI, so approval remains
  human-mediated — but the PoC must confirm kiro-cli acp actually emits
  `session/request_permission` for ask-gated actions (third-party evidence says
  it does; wire-verify).

**Verdict**: the mechanism is documented and layered. Enforcement must be
empirically demonstrated before implementation is trusted (Phase K0).

---

## 2. MCP handler authentication

- Threat: another local process spawns or reuses the JARVIS MCP server.
- Control: per-session 32-byte token passed via the `env` of the `mcpServers`
  entry in `session/new`; every `tools/call` validates it; token rotates per
  session; stdio only (no network listener).
- The token exists only in JARVIS process memory and the kiro-cli child env —
  never on disk, never logged, never in React.
- Failure mode: wrong/missing token → the server returns an error and serves
  nothing.

---

## 3. Credential handling (ACP approach)

**The ACP approach requires no credential extraction.** kiro-cli manages its own
authentication (aws-builder-id / aws-iam-identity-center via `kiro-cli login`,
or `KIRO_API_KEY` for headless). JARVIS:
- never reads Kiro token stores
- never stores Kiro tokens
- only checks authentication state (initialize returns an authentication-required
  error when signed out — DOCUMENTED) and offers the terminal login flow

This eliminates v1 findings 1.1, 1.2, 1.3, 1.4 entirely for the recommended path.

`KIRO_API_KEY` (if the user chooses it for headless mode) is a user-owned
credential stored via the existing DPAPI mechanism and scrubbed like every other
secret.

---

## 4. Data exposure

- All conversation content (context, tool results, images) is processed by the
  Kiro cloud harness under the user's Kiro account. The user must understand
  this and consent (one-time notice, as with any cloud provider).
- MCP tool results carry only scrubbed+tagged content (existing pipeline).
- JARVIS's system prompt and memories are sent as prompt content — same exposure
  class as Gemini/OpenRouter today.
- No per-request correlation concern equivalent to the Intel endpoint's
  conversationId privacy issue: ACP session IDs are managed by the harness;
  sessions are resumable by design (that is a feature, not a leak — document in
  the consent notice).

---

## 5. Cancellation and emergency stop

- `session/cancel` cancels the current prompt turn (DOCUMENTED); the ACP spec
  REQUIRES pending `session/request_permission` requests to be answered
  "cancelled" — no stuck approvals.
- JARVIS emergency stop: cancel + terminate the kiro-cli child + existing
  `stop_all()` (tasks, pending confirmations, voice).
- MCP handlers must observe cancellation: when the turn is cancelled, any
  blocked handler awaiting UI approval must abort (handler cancellation token
  tied to the session) — **ASSUMPTION, PoC step 7**.

---

## 6. Rejected option: Intel direct runtime endpoint (v1 evidence, retained)

| Finding | Severity | Status under ACP architecture |
|---------|----------|------------------------------|
| Undocumented private API | HIGH | Eliminated — not used |
| Credential exfiltration from Kiro IDE stores | HIGH | Eliminated — not used |
| User-Agent spoofing (KiroIDE-0.7.45) | MEDIUM | Eliminated — not used |
| Writing refreshed tokens back to Kiro IDE files | MEDIUM | Eliminated — not used |
| Tool-call interception absent (Intel discards events) | HIGH | Not applicable — ACP/MCP path handles tools natively |
| `x-amzn-codewhisperer-optout` training-data opt-out | MEDIUM | Not applicable to ACP path; account-level data settings apply |

If the user ever re-activates this path, all v1 conditions (explicit consent,
DPAPI isolation, no write-back, opt-out header, ephemeral conversation IDs)
remain mandatory.

---

## 7. External dependency risks (ACP approach)

| Risk | Severity | Mitigation |
|------|----------|-----------|
| kiro-cli absent/outdated | MEDIUM | Version check at startup; setup guide; fallback providers |
| ACP protocol change (v2→v3 migration precedent exists) | MEDIUM | Capability-driven client (docs mandate: read `initialize`, don't infer); pin engine version; monitor |
| Model catalogue race (1-in-4 cold starts list one model — WIRE-VERIFIED) | LOW | Client waits for `config_option_update` before model calls |
| V3 auth stall if `_kiro/auth/getAccessToken` unanswered | LOW | Launch with `--auth-method cli` (WIRE-VERIFIED as the v3 default) |
| Credits exhausted mid-task | MEDIUM | `session_usage` monitoring; user notification; provider fallback with consent |
| kiro-cli subprocess leak on crash | MEDIUM | Supervisor reaps backend children; ACP layer registers atexit + job-object kill |
| permissions.yaml tampered (user or malware) | MEDIUM | JARVIS verifies the lockdown rules at every session start; refuses to start a Kiro session with a modified file (and re-offers to restore) |

---

## 8. Security requirements checklist (binding for implementation)

1. Kiro's shell/fs/power/skill capabilities denied; JARVIS MCP the only allow-listed MCP server — verified at session start.
2. No `--trust-all-tools` in any mode, ever.
3. No fs/terminal client capabilities declared to the harness.
4. MCP handler token authentication on every call.
5. Every tool call passes through `permissions.decide()` before execution.
6. HIGH-risk tools always prompt in the JARVIS UI.
7. `session/request_permission` routed to the JARVIS UI (never auto-allowed).
8. Emergency stop cancels turn, kills child, aborts handlers.
9. Secrets (including any KIRO_API_KEY) scrubbed from all tool results.
10. No credential reading from Kiro IDE stores.
11. One-time consent notice before first Kiro session (data exposure + account).
12. All of the above proven by the Phase K0 PoC before any production code.
