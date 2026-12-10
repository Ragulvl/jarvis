# Provider Comparison — JARVIS Kiro Integration (v2, reassessed)

Evidence levels used throughout:
- **DOCUMENTED**: stated in official Kiro documentation (kiro.dev/docs) or the ACP spec (agentclientprotocol.com)
- **WIRE-VERIFIED**: observed on the wire by the third-party kiro-acp-gateway project (kiro-cli 2.22.0 / 3.8.1) or in the Intel source
- **SOURCE-VERIFIED**: verified in JARVIS or Intel source code
- **ASSUMPTION / UNVERIFIED**: not yet proven; requires the Phase K0 proof-of-concept

---

## 1. Approach A — Official ACP + JARVIS MCP bridge (RECOMMENDED)

**Sources**: kiro.dev/docs/acp/, kiro.dev/docs/cli/acp/, agentclientprotocol.com/protocol/tool-calls, kiro.dev/docs/permissions/, kiro.dev/docs/mcp/, robert-mcdermott/kiro-acp-gateway wire notes.

### Architecture

- JARVIS runs as a **custom ACP client** — explicitly a supported client type ("Custom integrations: purpose-built ACP clients") [DOCUMENTED].
- JARVIS spawns `kiro-cli acp` (V3 engine) as a local subprocess and speaks JSON-RPC 2.0 over stdio [DOCUMENTED].
- JARVIS exposes its capabilities through a **dedicated MCP server** (stdio), passed to the session via `session/new` → `mcpServers` [DOCUMENTED; MCP-servers-in-ACP confirmed by CLI docs "MCP Integration — MCP servers can be passed to ACP sessions"].
- Kiro (cloud agent harness) is the reasoning engine. When it needs to act on the computer, it calls JARVIS MCP tools [that is what MCP is for — DOCUMENTED].
- The MCP handlers run inside the JARVIS backend process and invoke the existing Python permission engine, approval UI, scrub/tag, and action history.
- Kiro's own built-in tools (shell, fs_write, fs_read, powers, skills) are locked down via `permissions.yaml` deny rules, so JARVIS MCP tools are the only route to computer control [mechanism DOCUMENTED; end-to-end enforcement must be proven in the PoC].

### Capability assessment

| Capability | Status | Evidence |
|-----------|--------|----------|
| Streaming | DOCUMENTED | `AgentMessageChunk` session updates; streaming is the core ACP update type |
| Conversation history | DOCUMENTED | `session/load`; `loadSession: true` (v2 and v3 WIRE-VERIFIED) |
| Model selection | WIRE-VERIFIED | v3 `configOptions` → `model` with per-model metadata; `chat.defaultModel` |
| Reasoning effort | WIRE-VERIFIED | v3 `effortLevel` config option; low..max for Claude models |
| Tool-call lifecycle | DOCUMENTED | `ToolCall` / `tool_call_update` updates with pending → in_progress → completed/failed |
| Tool-result continuation | DOCUMENTED | MCP response; the harness continues after MCP tool results |
| **Interactive approval** | DOCUMENTED | `session/request_permission` — agent asks the client; client returns allow/reject once/always. Third-party issue confirms kiro-cli acp sends it |
| Cancellation | DOCUMENTED | `session/cancel`; pending permission requests MUST be answered "cancelled" (ACP spec) |
| Vision | DOCUMENTED | `promptCapabilities.image: true` (v2 and v3 WIRE-VERIFIED) |
| Authentication | DOCUMENTED | `kiro-cli login` (aws-builder-id / aws-iam-identity-center); or `KIRO_API_KEY`. No credential extraction needed |
| Embeddings | NOT AVAILABLE | No embeddings API in Kiro; use a separate embed provider (Gemini/OpenAI) |
| Usage accounting | WIRE-VERIFIED | `session_usage` updates (cumulative credits); per-model rate multipliers |
| Sub-agents | DOCUMENTED | Sub-agent tool calls checked against parent session policy; stricter wins |

### Subscription and usage constraints

Kiro meters usage in credits (WIRE-VERIFIED). Per-model `rateMultiplier` exists. Free-tier vs paid-plan boundaries for ACP use are **UNVERIFIED** — must be checked against the user's Kiro account plan during the PoC.

### Security posture

- No credential exfiltration: kiro-cli manages its own authentication; JARVIS never reads Kiro token files
- No User-Agent spoofing: JARVIS is a legitimate ACP client
- Tool ownership: preserved — Kiro's direct execution routes are denied by permissions.yaml; all computer-control actions flow through JARVIS MCP tools gated by the JARVIS permission engine
- Two independent permission layers: Kiro's permissions.yaml (may it call the tool at all) + JARVIS's engine (what the tool may do)

---

## 2. Approach B — Official Kiro CLI headless + JARVIS MCP bridge

**Source**: kiro.dev/docs/cli/headless/

`kiro-cli chat --no-interactive --output-format stream-json` with the JARVIS MCP server configured.

- One-shot runs: "No mid-session user input is possible" [DOCUMENTED]. A conversation is a sequence of separate process invocations with `--resume-id`.
- Streaming: `--output-format stream-json` emits run events as JSON Lines [DOCUMENTED].
- Trust scoping: `--trust-tools=@jarvis` — trusts only the JARVIS MCP server's tools (the `@server` form is documented) [DOCUMENTED]. `--trust-all-tools` exists and MUST NOT be used by JARVIS.
- Interactive approval: Kiro itself cannot ask (non-interactive denies with "[denied] tool permission approval is not supported in non-interactive mode"). Approval still works **inside JARVIS**: the MCP tool handler blocks on the JARVIS approval card before returning, so the user approves through the JARVIS UI regardless of Kiro's non-interactive mode [ASSUMPTION — MCP handler blocking behavior must be proven in the PoC].
- Cancellation: kill the process (runs are one-shot); no mid-turn cancel.
- Auth: stored login or `KIRO_API_KEY` [DOCUMENTED].

**Verdict**: viable for scripted/CI-style tasks, inferior for an interactive assistant. Useful as a fallback mode and for the PoC's simpler first steps, but Approach A is the interactive architecture.

---

## 3. Approach C — Intel direct runtime endpoint (previous recommendation, now demoted)

(All findings below are SOURCE-VERIFIED from `intel/src-tauri/src/commands/kiro.rs`.)

- Undocumented private API (`runtime.{region}.kiro.dev/generateAssistantResponse`, AmazonCodeWhispererStreamingService target)
- Credential discovery reads Kiro IDE's private stores (SQLite + JSON)
- User-Agent spoofing required (`aws-sdk-js/1.0.27 KiroIDE-0.7.45`)
- Streaming: AWS binary EventStream, lossy-UTF-8 JSON scan (works — Intel uses it in production)
- **Tool calls: not implemented** — Intel discards `{"name":...}` events; the tool-result continuation format is UNVERIFIED
- Vision: reverse-engineered image format (works — Intel uses it)
- Thinking: Sonnet/Opus via `<thinking_mode>` injection
- No documented terms for third-party use

**Verdict**: rejected as the primary architecture. Retained in this document as the evidence record and as a possible last-resort text-only provider, only with explicit user acceptance of security-review.md §1 risks.

---

## 4. Cloud alternatives (unchanged)

| Provider | Tool ownership | Status |
|----------|---------------|--------|
| Gemini | JARVIS owns execution (existing `tool_session`) | SOURCE-VERIFIED, production-ready |
| OpenRouter | JARVIS owns execution (OpenAI-compatible tools) | SOURCE-VERIFIED, production-ready |
| OpenAI | JARVIS owns execution | SOURCE-VERIFIED |
| Anthropic | JARVIS owns execution; no embeddings | SOURCE-VERIFIED |

---

## 5. Full comparison matrix

| Dimension | A: ACP + MCP bridge | B: Headless + MCP | C: Direct runtime | Gemini |
|-----------|:---:|:---:|:---:|:---:|
| Officially documented | ✅ | ✅ | ❌ | ✅ |
| Credential extraction needed | ❌ | ❌ | ✅ (HIGH risk) | ❌ (BYOK) |
| Streaming | ✅ AgentMessageChunk | ✅ stream-json | ✅ binary frames | ✅ |
| History / resume | ✅ session/load | ⚠️ --resume-id per run | ⚠️ client-side only | ✅ |
| Model selection | ✅ | ✅ --model | ✅ | ✅ |
| Tool calls to JARVIS | ✅ MCP | ✅ MCP | ❌ must build | ✅ native |
| Tool-result continuation | ✅ MCP response | ✅ | ❓ UNVERIFIED | ✅ |
| Interactive approval | ✅ request_permission + JARVIS UI | ⚠️ JARVIS UI only | ❌ none | ✅ PermissionCard |
| Mid-turn cancellation | ✅ session/cancel | ❌ | ⚠️ abort stream | ✅ |
| Vision | ✅ image content | ⚠️ file mention rules | ✅ | ✅ |
| Embeddings | ❌ | ❌ | ❌ | ✅ |
| Subscription basis | credits (plan unverified) | credits | Kiro IDE account | API key |
| Maintenance risk | LOW (documented protocol) | LOW | HIGH (undocumented) | LOW |
| Local process footprint | kiro-cli subprocess | kiro-cli per run | none | none |

---

## 6. Recommendation

**Approach A (ACP + JARVIS MCP bridge)** is the recommended architecture.

It is the only Kiro integration that is officially documented, requires no credential exfiltration or UA spoofing, supports streaming, interactive approval, cancellation, and vision, and — critically — preserves JARVIS's ownership of tool authorization and execution by denying Kiro's built-in execution routes and routing all computer-control actions through JARVIS's MCP server and permission engine.

Approach B is a secondary scripted mode. Approach C is rejected as primary.

**Conditions before implementation** (see tasks.md Phase K0):
1. The 7-step proof-of-concept must pass.
2. The user's Kiro account plan must be confirmed to permit ACP/CLI usage.
3. The permissions.yaml lockdown must be demonstrated to block shell/fs even under sub-agents and presets.
