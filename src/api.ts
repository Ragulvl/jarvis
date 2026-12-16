import type { Connection } from "./shell";

export class ApiError extends Error { }
/** The stream dropped before its terminal frame: the reply may be incomplete; resync rather than wait. */
export class ConnectionLostError extends ApiError { }

async function call<T>(conn: Connection, path: string, init: RequestInit = {}): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`http://127.0.0.1:${conn.port}${path}`, {
      ...init,
      headers: { Authorization: `Bearer ${conn.token}`, "Content-Type": "application/json", ...(init.headers ?? {}) },
    });
  } catch (e) {
    throw new ApiError(`Could not reach the backend: ${String(e)}`);
  }
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    const detail = typeof body.detail === "string" ? body.detail : body.message;
    throw new ApiError(detail ?? `Request failed (HTTP ${res.status}).`);
  }
  return body as T;
}

// ---------- settings ----------

export interface Settings {
  user_name: string;
  address: string;
  proactive_alerts: boolean;
  startup_briefing: boolean;
  full_control: boolean;
  autonomy_level?: AutonomyLevel;
  presence_greetings: boolean;
  onboarded: boolean;
  followups: boolean;
  instructions: string;
  language?: "en" | "hi";
  theme?: "scifi" | "dark" | "light";
  reduced_effects?: boolean;
  close_to_tray?: boolean;
  minimize_to_tray?: boolean;
  start_minimized?: boolean;
  calendar_outlook?: boolean;
  gmail_address?: string;
  has_gmail_app_password?: boolean;
  gmail_app_password_hint?: string;
  smtp_host?: string;
  smtp_port?: number;
  imap_host?: string;
  imap_port?: number;
  permissions: Record<string, Policy>;
  provider: string;
  base_url: string;
  chat_model: string;
  embed_model: string;
  has_api_key: boolean;
  ready: boolean;
  voice_mode?: "live" | "local";
  voice_barge_in?: boolean;
  barge_in_mode?: BargeInMode;
  live_idle_timeout_s?: number;
  wake_word_enabled?: boolean;
  wake_word_threshold?: number;
  audio_input_device?: string;
  audio_output_device?: string;
  embed_provider?: string;
  smart_routing?: boolean;
  coding_provider?: string;
  general_provider?: string;
  gemini_free_tier_only?: boolean;
  kiro_model?: string;
  api_key_hint: string;
  providers_with_keys: string[];
  load_error: string | null;
}

export interface ProviderPreset {
  id: string;
  name: string;
  needs_key: boolean;
  base_url: string;
  key_hint: string;
  embeddings: boolean;
  featured?: boolean;
  badge?: string;
}

export interface ModelInfo {
  name: string;
  display_name: string;
  kind: "chat" | "embed";
}

export type SettingsUpdate = Partial<Pick<Settings, "user_name" | "address" | "proactive_alerts" | "startup_briefing" | "full_control" | "autonomy_level" | "permissions" | "presence_greetings" | "followups" | "onboarded" | "instructions" | "language" | "theme" | "reduced_effects" | "close_to_tray" | "minimize_to_tray" | "start_minimized" | "calendar_outlook" | "gmail_address" | "smtp_host" | "smtp_port" | "imap_host" | "imap_port" | "provider" | "base_url" | "chat_model" | "embed_model" | "embed_provider" | "smart_routing" | "coding_provider" | "general_provider" | "gemini_free_tier_only" | "kiro_model" | "voice_barge_in" | "barge_in_mode" | "live_idle_timeout_s" | "wake_word_enabled" | "wake_word_threshold" | "audio_input_device" | "audio_output_device">> & {
  api_key?: string;
  gmail_app_password?: string;
};

export interface EmailTestResult {
  ok: boolean;
  smtp_ok: boolean;
  imap_ok: boolean;
  address?: string;
  sent_folder?: string;
  error?: string;
}

export type BargeInMode = "auto" | "sensitive" | "conservative" | "manual";

export const getSettings = (c: Connection) => call<Settings>(c, "/api/settings");
export const getProviders = (c: Connection) => call<ProviderPreset[]>(c, "/api/providers");
export const putSettings = (c: Connection, body: SettingsUpdate) =>
  call<Settings>(c, "/api/settings", { method: "PUT", body: JSON.stringify(body) });
// ---------- Kiro ACP provider ----------

export interface KiroModelInfo {
  id: string;
  name: string;
  description?: string;
  credits?: string;
  default?: boolean;
}
export const getKiroModels = (c: Connection, refresh = false) =>
  call<{ current: string; models: KiroModelInfo[] }>(c, `/api/kiro/models${refresh ? "?refresh=true" : ""}`);

export interface KiroStatus {
  installed: boolean;
  logged_in: boolean;
  account: string;
  lockdown_active: boolean;
  is_selected: boolean;
  note?: string;
}

export const kiroStatus = (c: Connection) => call<KiroStatus>(c, "/api/kiro/status");
export const kiroConnect = (c: Connection) => call<{ ok: boolean; lockdown_active: boolean }>(c, "/api/kiro/connect", { method: "POST" });
export const kiroDisconnect = (c: Connection) => call<{ ok: boolean; lockdown_active: boolean }>(c, "/api/kiro/disconnect", { method: "POST" });


export interface Alert {
  at: number;
  kind: string;
  message: string;
}

export const getAlerts = (c: Connection, since: number) => call<Alert[]>(c, `/api/alerts?since=${since}`);

export interface QuotaModel {
  model: string;
  used: number;
  limit: number | null; // learned from the provider's own quota errors; null until one says
  state: "ready" | "out";
  reason: string | null;
  until: number | null; // epoch seconds
  tokens_in?: number;
  tokens_out?: number;
  tokens_cached?: number; // read from the provider's cache: cheaper and faster
}
export interface Quota {
  provider: string;
  provider_name: string;
  day: string;
  resets_at: number;
  models: QuotaModel[];
  tokens?: { input: number; output: number; cached: number };
}
export const getQuota = (c: Connection) => call<Quota>(c, "/api/quota");

// ---------- voice ----------

export interface VoiceEvent {
  seq: number;
  at: number;
  event:
  | "listening" | "transcribing" | "transcript" | "speaking" | "idle" | "error" | "interrupted" | "barge"
  | "live_connecting" | "live_start" | "live_thinking" | "live_speaking" | "live_state" | "voice_confirm"
  | "user_text" | "jarvis_text" | "live_tool" | "live_turn" | "live_idle" | "live_end" | "briefing" | "levels" | "emergency_stop" | "saying"
  | "sink_error" | "audio_warning";
  session_id?: string;
  origin?: string;
  aec_route?: string;
  question?: string;
  fsm_state?: string;
  epoch?: number;
  turn_id?: number;
  source?: string;
  interrupt_source?: string;
  conversation_id?: string | null;
  duration_s?: number; // "saying": how long this sentence's audio plays
  tool?: string;
  model?: string;
  text?: string;
  message?: string;
  who?: "jarvis" | "user"; // levels: whose voice
  v?: number[]; // levels: loudness 0..1, one per 50 ms
  reason?: string;
  seconds?: number;
}
export interface VoiceStatus {
  enabled: boolean;
  ready: boolean;
  missing: string[];
  error?: string;
  asr?: string; // offline speech recognizer in use, e.g. "NVIDIA sherpa-onnx-nemo-parakeet..." or "Whisper base"
  speaker_model?: boolean; // the speaker-recognition model is downloaded
  voiceprint?: boolean; // the user's voice is enrolled: only it wakes JARVIS
  barge_in?: boolean;
  barge_in_mode?: BargeInMode;
  input_device?: string;
  output_device?: string;
  wake_word_enabled?: boolean;
  wake_word_threshold?: number;
  voice_enabled?: boolean;
  voice_mode?: string;
  wake_ready?: boolean;
  wake_models_installed?: boolean;
  wake_missing?: string[];
  wake_downloading?: boolean;
  wake_error?: string;
  wake_threshold?: number;
  live_active?: boolean;
  mic_open?: boolean;
  mic_error?: string;
  verifier_enrolled?: boolean;
  verifier_samples?: number;
  pending_samples?: number;
}

export interface WakeWordStatus {
  enabled?: boolean;
  ready: boolean;
  models_installed: boolean;
  missing: string[];
  onnxruntime?: boolean;
  downloading: boolean;
  error?: string;
  threshold: number;
  live_active: boolean;
  mic_open?: boolean;
  mic_error?: string;
  verifier_enrolled?: boolean;
  verifier_samples?: number;
  pending_samples?: number;
  wake_word_enabled?: boolean;
  wake_word_threshold?: number;
}

export interface WakeEnrollSampleResult {
  ok: boolean;
  count: number;
  target: number;
  stage1_score: number;
  rms: number;
  error?: string;
}

export type WakeEnrollFinishResult = WakeWordStatus & {
  ok?: boolean;
  enrolled?: boolean;
  samples?: number;
};
export interface VoiceDevices {
  inputs: string[];
  outputs: string[];
  input: string;
  output: string;
}
export interface Enrollment {
  enrolled: boolean;
  pieces?: number;
  consistency?: number;
  threshold?: number;
}
export const getVoiceEvents = (c: Connection, after: number, signal?: AbortSignal) =>
  call<VoiceEvent[]>(c, `/api/voice/events?after=${after}`, { signal });
export const setVoiceMode = (c: Connection, mode: "live" | "local") =>
  call<{ mode: string }>(c, "/api/voice/mode", { method: "POST", body: JSON.stringify({ mode }) });
export const getVoiceSeq = (c: Connection) => call<{ seq: number }>(c, "/api/voice/seq");
export const listenNow = (c: Connection) => call<{ listening: boolean }>(c, "/api/voice/listen", { method: "POST", body: "{}" });
export const getVoiceAudioTicket = (c: Connection) =>
  call<{ ticket: string; expires_in_s: number }>(c, "/api/voice/audio-ticket", { method: "POST", body: "{}" });
/** The spoken start-up briefing; the backend gives it once per launch. */
export const startBriefing = (c: Connection) => call<{ started: boolean; mode?: string; text?: string }>(c, "/api/briefing", { method: "POST", body: "{}" });
export const getVoice = (c: Connection) => call<VoiceStatus>(c, "/api/voice");
export const getVoiceDevices = (c: Connection) => call<VoiceDevices>(c, "/api/voice/devices");
export const setVoice = (c: Connection, enabled: boolean, mode?: "live" | "local") =>
  call<VoiceStatus>(c, "/api/voice", { method: "POST", body: JSON.stringify(mode ? { enabled, mode } : { enabled }) });
export const getWakeStatus = (c: Connection) => call<WakeWordStatus>(c, "/api/voice/wake/status");
export const downloadWakeModels = (c: Connection) =>
  call<WakeWordStatus>(c, "/api/voice/wake/download", { method: "POST", body: "{}" });
export const recordWakeSample = (c: Connection) =>
  call<WakeEnrollSampleResult>(c, "/api/voice/wake/enroll/sample", { method: "POST", body: "{}" });
export const finishWakeEnrollment = (c: Connection) =>
  call<WakeEnrollFinishResult>(c, "/api/voice/wake/enroll/finish", { method: "POST", body: "{}" });
export const clearWakeEnrollment = (c: Connection) =>
  call<WakeEnrollFinishResult>(c, "/api/voice/wake/enroll", { method: "DELETE" });
/** Records 15 s of the user reading aloud and makes their voiceprint. */
export const enrollVoice = (c: Connection) => call<Enrollment>(c, "/api/voice/enroll", { method: "POST", body: "{}" });
export const forgetVoice = (c: Connection) => call<Enrollment>(c, "/api/voice/enroll", { method: "DELETE" });
export interface ApiKeys {
  saved: string[]; // public APIs with a saved key (names only)
  catalog: number; // how many APIs JARVIS can call
  need_key: string[]; // APIs that take an API key, for the name picker
}
export interface TaskView {
  id: string;
  goal: string;
  status: string;
  plan: string[];
  current: number;
  actions: { label: string; status: string }[];
  steps_taken: number;
  thought?: string; // the model's latest reasoning summary
  advice?: string; // the advisor's latest review
}
export interface TaskOffer {
  id: string;
  goal: string;
  plan: string[];
  current: number;
  done_steps: string[];
}
export const getTask = (c: Connection) => call<{ task: TaskView | null; offer: TaskOffer | null }>(c, "/api/task");
export const controlTask = (c: Connection, id: string, what: string) =>
  call<Partial<TaskView> & { prompt?: string }>(c, `/api/task/${encodeURIComponent(id)}/${what}`, { method: "POST" });

export const getAutostart = (c: Connection) => call<{ starts_with_windows: boolean }>(c, "/api/autostart");
export const setAutostart = (c: Connection, enabled: boolean) =>
  call<{ starts_with_windows: boolean }>(c, "/api/autostart", { method: "PUT", body: JSON.stringify({ enabled }) });
export const stopEverything = (c: Connection) => call<{ stopped: boolean }>(c, "/api/stop-all", { method: "POST" });

/** What the emergency stop actually ended: the tasks, the pending approvals, the voice. */
export interface EmergencySummary {
  stopped: boolean;
  tasks_stopped: { id: string; goal: string }[];
  pending_confirmations_cleared: number;
  voice_stopped: boolean;
}
export const emergencyStop = (c: Connection) => call<EmergencySummary>(c, "/api/emergency-stop", { method: "POST", body: "{}" });
export const startGateway = (c: Connection) =>
  call<{ running: boolean; started?: boolean; error?: string }>(c, "/api/gateway/start", { method: "POST" });

export interface ModelStatus {
  name: string;
  display_name: string;
  cooling_s: number;
  recent_failures: number;
  used_today?: number | null;
}
export interface ProviderHealth {
  ready: boolean;
  configured?: boolean;
  installed?: boolean;
  logged_in?: boolean;
  lockdown_active?: boolean;
  cooling_s?: number;
  reason?: string;
}
export interface ModelStatusResponse {
  current: string;
  provider?: string;
  smart_routing?: boolean;
  gemini_free_tier_only?: boolean;
  gemini_chat_model?: string;
  kiro_model?: string;
  dual_ready?: boolean;
  routing?: {
    gemini?: ProviderHealth;
    kiro?: ProviderHealth;
  };
  models: ModelStatus[];
}
export const getModelStatus = (c: Connection) => call<ModelStatusResponse>(c, "/api/models/status");
export const testModel = (c: Connection, model: string) =>
  call<{ model: string; ok: boolean; ms?: number; error?: string }>(c, "/api/models/test", { method: "POST", body: JSON.stringify({ model }) });

export interface Connector {
  name: string;
  kind: "local" | "web";
  command?: string;
  args?: string[];
  url?: string;
  enabled: boolean;
  has_token: boolean;
  env_names: string[];
  needs_env?: string[]; // a plugin's connector: values it still needs
  plugin?: string | null;
  state: string; // connected | error | not started | off
  tools?: number;
  server?: string;
  error?: string;
}
export const getConnectors = (c: Connection) => call<Connector[]>(c, "/api/connectors");
export const saveConnector = (c: Connection, body: Record<string, unknown>) =>
  call<{ name: string; state: string; tools?: number; error?: string }>(c, "/api/connectors", { method: "PUT", body: JSON.stringify(body) });
export const retryConnector = (c: Connection, name: string) =>
  call<{ state: string }>(c, `/api/connectors/${encodeURIComponent(name)}/connect`, { method: "POST" });
export const deleteConnector = (c: Connection, name: string) =>
  call<{ removed: string }>(c, `/api/connectors/${encodeURIComponent(name)}`, { method: "DELETE" });

export interface BackgroundJob {
  name: string;
  every_hours: number;
  last_run: number | null;
  next_due: number;
  last_result: string;
}
export const getJobs = (c: Connection) => call<BackgroundJob[]>(c, "/api/jobs");

export type AutonomyLevel = "supervised" | "standard" | "full";
export type Policy = "allow" | "ask" | "block";
export interface Permission {
  id: string;
  label: string;
  locked: boolean; // can be blocked, never allowed without asking
  risk_tier?: "LOW" | "MEDIUM" | "HIGH";
  policy: Policy;
}
export const getPermissions = (c: Connection) => call<Permission[]>(c, "/api/permissions");

export interface ActionHistoryEntry {
  id: number;
  ts: string;
  tool_name: string;
  tool_args: string;
  capability: string | null;
  risk_tier: "LOW" | "MEDIUM" | "HIGH" | null;
  policy: string | null;
  outcome: string;
  result_ok: number | null;
  error_msg: string | null;
  conversation_id?: string | null;
  task_id?: string | null;
}
export const getActionHistory = (
  c: Connection,
  params?: { limit?: number; outcome?: string; risk_tier?: string },
) => {
  const qs = new URLSearchParams();
  if (params?.limit) qs.set("limit", String(params.limit));
  if (params?.outcome) qs.set("outcome", params.outcome);
  if (params?.risk_tier) qs.set("risk_tier", params.risk_tier);
  const query = qs.toString();
  return call<ActionHistoryEntry[]>(c, `/api/action-history${query ? `?${query}` : ""}`);
};

export type MySkill = { id: string; name: string; when_to: string; body: string; enabled: boolean; uses: number; updated_at: number };
export type LearnedSkill = { id: string; goal: string; steps: string[]; successes: number; failures: number; last_used: number };
export const getMySkills = (c: Connection) => call<MySkill[]>(c, "/api/skills/mine");
export const saveMySkill = (c: Connection, s: { id?: string; name: string; when_to: string; body: string; enabled: boolean }) =>
  call<MySkill>(c, "/api/skills/mine", { method: "PUT", body: JSON.stringify(s) });
export const removeMySkill = (c: Connection, id: string) => call<{ removed: string }>(c, `/api/skills/mine/${encodeURIComponent(id)}`, { method: "DELETE" });
export const getLearnedSkills = (c: Connection) => call<LearnedSkill[]>(c, "/api/skills");
export const forgetLearnedSkill = (c: Connection, id: string) => call<{ forgotten: string }>(c, `/api/skills/${encodeURIComponent(id)}`, { method: "DELETE" });

export type Automation = {
  id: string; name: string; prompt: string; kind: "once" | "daily" | "interval"; at: string; days: number[]; every_min: number;
  deliver: "speak"[]; enabled: boolean; schedule: string; next_run: number | null; last_run: number | null;
  last_status: string; last_result: string; runs: number; running: boolean; conv_id: string | null;
};
export type AutomationDraft = Pick<Automation, "name" | "prompt" | "kind" | "at" | "days" | "every_min" | "deliver" | "enabled"> & { id?: string };
export const getAutomations = (c: Connection) => call<Automation[]>(c, "/api/automations");
export const saveAutomation = (c: Connection, a: AutomationDraft) => call<Automation>(c, "/api/automations", { method: "PUT", body: JSON.stringify(a) });
export const setAutomationEnabled = (c: Connection, id: string, enabled: boolean) =>
  call<Automation>(c, `/api/automations/${encodeURIComponent(id)}/enabled`, { method: "POST", body: JSON.stringify({ enabled }) });
export const runAutomation = (c: Connection, id: string) => call<{ started: string }>(c, `/api/automations/${encodeURIComponent(id)}/run`, { method: "POST" });
export const deleteAutomation = (c: Connection, id: string) => call<{ deleted: string }>(c, `/api/automations/${encodeURIComponent(id)}`, { method: "DELETE" });

export const getApiKeys = (c: Connection) => call<ApiKeys>(c, "/api/apikeys");
export const saveApiKey = (c: Connection, service: string, key: string) =>
  call<{ saved: string[] }>(c, "/api/apikeys", { method: "PUT", body: JSON.stringify({ service, key }) });
export const deleteApiKey = (c: Connection, service: string) =>
  call<{ saved: string[] }>(c, `/api/apikeys/${encodeURIComponent(service)}`, { method: "DELETE" });
/** queue: follow on from what is already being said (a reply spoken sentence by sentence as it streams). */
export const speak = (c: Connection, text: string, queue = false) =>
  call<{ spoken: boolean }>(c, "/api/voice/speak", { method: "POST", body: JSON.stringify({ text, queue }) });
export const stopSpeaking = (c: Connection) => call<{ stopped: boolean }>(c, "/api/voice/stop", { method: "POST", body: "{}" });
export const bargeVoice = (c: Connection) => call<{ barged: boolean; live?: boolean }>(c, "/api/voice/barge", { method: "POST", body: "{}" });

/** A reply as it should sound: the whole of it, without markdown symbols, link targets or list bullets.
 *  A code block is not read out symbol by symbol; it is announced instead. */
const HOME_FOLDERS = ["Desktop", "Documents", "Downloads", "Pictures", "Music", "Videos"];

/** A Windows path the way a person would say it: "fibonacci.py in your user folder on the C drive",
 *  never "C colon backslash Users backslash…". Only the file, the folder it's in and the drive are said. */
export function sayPath(path: string): string {
  const m = /^([A-Za-z]):[\\/]*(.*)$/.exec(path.replace(/[\\/]+$/, ""));
  if (!m) return path;
  const drive = `the ${m[1].toUpperCase()} drive`;
  const parts = m[2].split(/[\\/]+/).filter(Boolean);
  if (!parts.length) return drive;
  const last = parts[parts.length - 1];
  const file = /\.[A-Za-z0-9]{1,8}$/.test(last) ? last : "";
  const dirs = file ? parts.slice(0, -1) : parts;
  const folder = dirs[dirs.length - 1];
  const where = !folder
    ? ""
    : dirs.length === 2 && dirs[0].toLowerCase() === "users"
      ? "your user folder"
      : HOME_FOLDERS.find((h) => h.toLowerCase() === folder.toLowerCase()) && dirs[0].toLowerCase() === "users"
        ? `your ${folder} folder`
        : `the ${folder} folder`;
  if (file) return where ? `${file} in ${where} on ${drive}` : `${file} on ${drive}`;
  return `${where} on ${drive}`;
}

export function forSpeech(text: string): string {
  return text
    .replace(/```[\s\S]*?```/g, " The code is on screen. ")
    .replace(/`([A-Za-z]:[\\/][^`\n]*)`/g, (_m, p: string) => sayPath(p))  // a quoted path, spaces and all
    .replace(/\b([A-Za-z]:[\\/][^\s`"'<>|*?,;]*[^\s`"'<>|*?,;.:)\\/])/g, (_m, p: string) => sayPath(p))
    .replace(/\b([A-Za-z]):[\\/](?=[\s.,;)]|$)/g, "$1")  // "Drive C:\ is full" -> "Drive C is full"
    .replace(/\\/g, " ")  // a backslash is never read out
    .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1")
    .replace(/https?:\/\/\S+/g, "")
    .replace(/^#+\s*/gm, "")
    .replace(/^\s*[-*•]\s+/gm, "")
    .replace(/[*_`>#|]/g, "")
    .replace(/\s+/g, " ")
    .trim();
}

export const getModels = (c: Connection) => call<{ chat: ModelInfo[]; embed: ModelInfo[] }>(c, "/api/models");

// ---------- conversations ----------

export interface Conversation {
  id: string;
  title: string;
  updated_at: number;
  pinned: number;
}

export type ActionStatus = "running" | "awaiting_confirmation" | "done" | "failed" | "declined";

/** One thing JARVIS did (or asked to do) on the PC while answering. */
export interface ActionEvent {
  id: string;
  tool: string;
  label: string;
  status: ActionStatus;
  error?: string;
  detail?: string;
  quiet?: boolean; // an API lookup: shown as a light "via ..." line
}

export interface Message {
  id: string;
  role: "user" | "model";
  content: string;
  actions?: ActionEvent[];
  routed_provider?: string | null;
  routed_model?: string | null;
  route_reason?: string | null;
}

export const listConversations = (c: Connection, q?: string) =>
  call<Conversation[]>(c, `/api/conversations${q ? `?q=${encodeURIComponent(q)}` : ""}`);
export const getMessages = async (c: Connection, id: string): Promise<Message[]> => {
  const rows = await call<(Omit<Message, "actions"> & { actions: string | null })[]>(c, `/api/conversations/${id}/messages`);
  return rows.map((r) => ({ ...r, actions: r.actions ? (JSON.parse(r.actions) as ActionEvent[]) : undefined }));
};
export const answerConfirmation = (c: Connection, id: string, approve: boolean) =>
  call<{ ok: boolean }>(c, `/api/confirm/${id}`, { method: "POST", body: JSON.stringify({ approve }) });
export const patchConversation = (c: Connection, id: string, body: { title?: string; pinned?: boolean }) =>
  call<Conversation>(c, `/api/conversations/${id}`, { method: "PATCH", body: JSON.stringify(body) });
export const deleteConversation = (c: Connection, id: string) =>
  call<{ ok: boolean }>(c, `/api/conversations/${id}`, { method: "DELETE" });

export interface RouteMeta {
  routed_provider: string;
  routed_model?: string;
  route_reason?: string;
}

export interface ChatHandlers {
  meta?: (d: { conversation_id: string; user_message_id: string; reply_id: string } & Partial<RouteMeta>) => void;
  route?: (d: RouteMeta) => void;
  memory?: (d: { core: number; relevant: number }) => void;
  notice?: (d: { message: string }) => void;
  delta?: (d: { text: string }) => void;
  done?: (d: { reply_id: string } & Partial<RouteMeta>) => void;
  error?: (d: { message: string }) => void;
  tool?: (d: ActionEvent) => void;
}

/** Streams a reply over server-sent events. Abort the signal to stop generation. */
export async function streamChat(
  c: Connection,
  body: { message: string; conversation_id?: string | null; voice?: boolean; provider?: string; model?: string },
  signal: AbortSignal,
  on: ChatHandlers,
): Promise<void> {
  let res: Response;
  try {
    res = await fetch(`http://127.0.0.1:${c.port}/api/chat`, {
      method: "POST",
      headers: { Authorization: `Bearer ${c.token}`, "Content-Type": "application/json" },
      body: JSON.stringify(body),
      signal,
    });
  } catch (e) {
    if ((e as Error).name === "AbortError") throw e;
    throw new ConnectionLostError(`Could not reach the backend: ${String(e)}`);
  }
  if (!res.ok || !res.body) {
    const j = await res.json().catch(() => ({}));
    throw new ApiError(j.message ?? (typeof j.detail === "string" ? j.detail : `Chat failed (HTTP ${res.status}).`));
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  let terminal = false; // a done or error frame arrived: the reply is complete (or explained), not just cut off
  for (; ;) {
    const { value, done } = await reader.read().catch((e: unknown) => {
      if ((e as Error).name === "AbortError") throw e;
      throw new ConnectionLostError("The connection was lost before the reply finished.");
    });
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let i: number;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const block = buf.slice(0, i);
      buf = buf.slice(i + 2);
      let event = "message";
      let data = "";
      for (const line of block.split("\n")) {
        if (line.startsWith("event: ")) event = line.slice(7);
        else if (line.startsWith("data: ")) data += line.slice(6);
      }
      if (event === "done" || event === "error") terminal = true;
      const handler = (on as Record<string, ((d: unknown) => void) | undefined>)[event];
      if (handler && data) handler(JSON.parse(data));
    }
  }
  if (!terminal) throw new ConnectionLostError("The reply stream ended before it was finished.");
}

// ---------- memory ----------

export const MEMORY_TYPES = ["identity", "preference", "goal", "project", "relationship", "event", "behavior"] as const;
export type MemoryType = (typeof MEMORY_TYPES)[number];

export interface Memory {
  id: string;
  type: MemoryType;
  subject: string;
  content: string;
  importance: number;
  source: string | null;
  created_at: number;
  updated_at: number;
  access_count: number;
}

export interface MemoryStats {
  total: number;
  by_type: Record<MemoryType, number>;
  last_updated: number | null;
}

export const listMemories = (c: Connection, type?: string, q?: string) => {
  const p = new URLSearchParams();
  if (type) p.set("type", type);
  if (q) p.set("q", q);
  return call<Memory[]>(c, `/api/memories?${p}`);
};
export const memoryStats = (c: Connection) => call<MemoryStats>(c, "/api/memories/stats");
export const patchMemory = (c: Connection, id: string, body: Partial<Pick<Memory, "type" | "subject" | "content" | "importance">>) =>
  call<Memory>(c, `/api/memories/${id}`, { method: "PATCH", body: JSON.stringify(body) });
export const deleteMemory = (c: Connection, id: string) => call<{ ok: boolean }>(c, `/api/memories/${id}`, { method: "DELETE" });
export const exportMemoriesToFile = (c: Connection) =>
  call<{ path: string; count: number }>(c, "/api/memories/export-file", { method: "POST" });
export const importMemories = (c: Connection, memories: unknown[]) =>
  call<{ added: number; skipped: number }>(c, "/api/memories/import", { method: "POST", body: JSON.stringify({ memories }) });

// ---------- calendar ----------

export type CalendarEvent = { id?: string; title: string; start: string; end: string; all_day: boolean; location: string; calendar: string };
export type CalendarView = { events: CalendarEvent[]; problems: string[]; linked: { name: string; has_link: boolean }[]; outlook: boolean };
export type NewEvent = {
  title: string; start: string; end?: string; all_day: boolean; location: string; notes: string;
  calendar: "jarvis" | "outlook" | "google" | "outlook_web"; remind_minutes: number | null;
};
export const getCalendar = (c: Connection) => call<CalendarView>(c, "/api/calendar");
export const addEvent = (c: Connection, e: NewEvent) => call<Record<string, unknown>>(c, "/api/calendar/events", { method: "POST", body: JSON.stringify(e) });
export const deleteEvent = (c: Connection, id: string) => call<{ deleted: string }>(c, `/api/calendar/events/${encodeURIComponent(id)}`, { method: "DELETE" });
export const linkCalendar = (c: Connection, name: string, url: string) =>
  call<{ name: string }[]>(c, "/api/calendar/linked", { method: "PUT", body: JSON.stringify({ name, url }) });
export const unlinkCalendar = (c: Connection, name: string) =>
  call<{ name: string }[]>(c, `/api/calendar/linked/${encodeURIComponent(name)}`, { method: "DELETE" });

// ---------- heartbeat ----------

export type HeartbeatConfig = { enabled: boolean; every_min: number; checks: string[]; quiet_from: string; quiet_to: string };
export type HeartbeatView = HeartbeatConfig & {
  running: boolean; last_beat: number | null; next_beat: number | null; waiting: string | null; examples: string[];
  last: { at?: number; status?: "clear" | "alert" | "failed"; text?: string }; told: { at: number; text: string }[];
};
export const getHeartbeat = (c: Connection) => call<HeartbeatView>(c, "/api/heartbeat");
export const saveHeartbeat = (c: Connection, h: HeartbeatConfig) => call<HeartbeatView>(c, "/api/heartbeat", { method: "PUT", body: JSON.stringify(h) });
export const runHeartbeat = (c: Connection) => call<{ started: boolean }>(c, "/api/heartbeat/run", { method: "POST" });

// ---------- plugins ----------

export type PluginSource = { catalog_id?: string; text?: string };
export type CatalogPlugin = { id: string; name: string; description: string; author: string; has: string[]; installed: boolean };
export type InstalledPlugin = {
  id: string; name: string; version: string; description: string; author: string; source: string; installed_at: number;
  skills: string[]; connectors: string[]; homepage: string;
};
export type PluginPreview = {
  id: string; name: string; version: string; description: string; author: string; homepage: string; installed: boolean;
  skills: { name: string; when_to: string; body: string }[];
  commands: { connector: string; runs: string; env_names: string[]; needs_token: boolean }[];
  clashes: string[];
};
export const getPlugins = (c: Connection) => call<InstalledPlugin[]>(c, "/api/plugins");
export const getCatalog = (c: Connection) => call<CatalogPlugin[]>(c, "/api/plugins/catalog");
export const previewPlugin = (c: Connection, s: PluginSource) => call<PluginPreview>(c, "/api/plugins/preview", { method: "POST", body: JSON.stringify(s) });
export const installPlugin = (c: Connection, s: PluginSource) => call<InstalledPlugin>(c, "/api/plugins/install", { method: "POST", body: JSON.stringify(s) });
export const removePlugin = (c: Connection, id: string) => call<{ removed: string }>(c, `/api/plugins/${encodeURIComponent(id)}`, { method: "DELETE" });
export const exportSkills = (c: Connection, name: string) =>
  call<{ path: string; skills: number }>(c, "/api/plugins/export", { method: "POST", body: JSON.stringify({ name }) });

// ---------- encrypted backup and sync ----------

export type BackupView = {
  enabled: boolean; folder: string; include_secrets: boolean; has_passphrase: boolean; device: { id: string; name: string };
  last: { at?: number; error?: string; brought?: Record<string, number>; wrote?: boolean; other_pcs?: string[] }; suggested: string[];
};
export const getBackup = (c: Connection) => call<BackupView>(c, "/api/backup");
export const exportBackup = (c: Connection, passphrase: string, include_secrets: boolean) =>
  call<{ path: string; memories: number; skills: number; automations: number; events: number; plugins: number }>(
    c, "/api/backup/export", { method: "POST", body: JSON.stringify({ passphrase, include_secrets }) });
export const restoreBackup = (c: Connection, data_b64: string, passphrase: string) =>
  call<{ restored: Record<string, number>; from: string | null }>(c, "/api/backup/restore", { method: "POST", body: JSON.stringify({ data_b64, passphrase }) });
export const saveSync = (c: Connection, body: { enabled: boolean; folder: string; include_secrets: boolean; passphrase?: string }) =>
  call<BackupView>(c, "/api/sync", { method: "PUT", body: JSON.stringify(body) });
export const syncNow = (c: Connection) => call<BackupView["last"]>(c, "/api/sync/now", { method: "POST" });

// ---------- apps, search, agents, workflows, developers ----------

export type AppField = { name: string; label: string; secret: boolean; value: string; saved: boolean };
export type AppView = {
  id: string; label: string; group: string; needs: "ready" | "key" | "signin"; help: string; fields: AppField[];
  connected: boolean; off: boolean; status: string;
};
export type SearchItem = { app: string; id: string; title: string; snippet: string; when: string; url: string };
export type SearchResult = { query: string; searched: string[]; results: SearchItem[]; problems: Record<string, string> };
export const getApps = (c: Connection) => call<AppView[]>(c, "/api/apps");
export const saveApp = (c: Connection, app: string, values: Record<string, string>) =>
  call<AppView[]>(c, `/api/apps/${app}`, { method: "PUT", body: JSON.stringify({ values }) });
export const disconnectApp = (c: Connection, app: string) => call<AppView[]>(c, `/api/apps/${app}`, { method: "DELETE" });
export const signInApp = (c: Connection, app: string) => call<{ opened: boolean }>(c, `/api/apps/${app}/sign-in`, { method: "POST", body: "{}" });
export const testApp = (c: Connection, app: string) => call<{ ok: boolean }>(c, `/api/apps/${app}/test`, { method: "POST", body: "{}" });
export const searchEverything = (c: Connection, q: string) => call<SearchResult>(c, `/api/search?q=${encodeURIComponent(q)}`);

export type AgentView = {
  id: string; name: string; goal: string; every_min: number; enabled: boolean; notebook: string; last_run: number | null;
  last_text: string; last_status: string; wakes: number; running: boolean;
};
export const getAgents = (c: Connection) => call<AgentView[]>(c, "/api/agents");
export const saveAgent = (c: Connection, a: { name: string; goal: string; every_min: number }, id?: string) =>
  call<AgentView>(c, id ? `/api/agents/${id}` : "/api/agents", { method: id ? "PUT" : "POST", body: JSON.stringify({ name: a.name, goal: a.goal, every_min: a.every_min }) });
export const toggleAgent = (c: Connection, id: string, enabled: boolean) =>
  call<{ ok: boolean }>(c, `/api/agents/${id}/enabled`, { method: "POST", body: JSON.stringify({ enabled }) });
export const wakeAgent = (c: Connection, id: string) => call<{ status: string }>(c, `/api/agents/${id}/wake`, { method: "POST", body: "{}" });
export const forgetAgent = (c: Connection, id: string) => call<{ ok: boolean }>(c, `/api/agents/${id}/forget`, { method: "POST", body: "{}" });
export const deleteAgent = (c: Connection, id: string) => call<{ ok: boolean }>(c, `/api/agents/${id}`, { method: "DELETE" });

export type WorkflowStep = { id: string; kind: "ask" | "check" | "say" | "wait" | "stop"; text: string; seconds?: number; next?: string; yes?: string; no?: string };
export type WorkflowView = {
  id: string; name: string; steps: WorkflowStep[]; last_status: string; last_trail: { id: string; kind: string; result: string }[]; running: boolean;
};
export const getWorkflows = (c: Connection) => call<WorkflowView[]>(c, "/api/workflows");
export const saveWorkflow = (c: Connection, w: { name: string; steps: WorkflowStep[] }, id?: string) =>
  call<WorkflowView>(c, id ? `/api/workflows/${id}` : "/api/workflows", { method: id ? "PUT" : "POST", body: JSON.stringify({ name: w.name, steps: w.steps }) });
export const runWorkflow = (c: Connection, id: string, input = "") =>
  call<{ status: string; result: string }>(c, `/api/workflows/${id}/run`, { method: "POST", body: JSON.stringify({ input }) });
export const deleteWorkflow = (c: Connection, id: string) => call<{ ok: boolean }>(c, `/api/workflows/${id}`, { method: "DELETE" });

export type DeveloperView = {
  a2a_on: boolean; a2a_key: boolean; a2a_url: string; python: string; sdk: string;
  mcp: { command: string; args: string[]; env: Record<string, string> };
};
export const getDeveloper = (c: Connection) => call<DeveloperView>(c, "/api/developer");
export const setA2A = (c: Connection, enabled: boolean) =>
  call<{ on: boolean; key?: string }>(c, "/api/developer/a2a", { method: "POST", body: JSON.stringify({ enabled }) });

// ---------- JARVIS's background browser (shown in the app's browser panel) ----------

export type BrowserTab = { id: string; title: string; url: string; ws: string };
export type BrowserTabs = { running: boolean; tabs: BrowserTab[] };
export const getBrowserTabs = (c: Connection) => call<BrowserTabs>(c, "/api/browser");
export const startBrowser = (c: Connection) => call<BrowserTabs>(c, "/api/browser/start", { method: "POST" });

/** Opens or closes the in-app browser panel: JARVIS's show_browser / hide_browser tools, from chat or voice. */
export const BROWSER_TOOLS: Record<string, "show" | "hide"> = { show_browser: "show", hide_browser: "hide" };
export const testEmail = (
  c: Connection,
  body: { gmail_address?: string; gmail_app_password?: string; smtp_host?: string; smtp_port?: number; imap_host?: string; imap_port?: number } = {},
) => call<EmailTestResult>(c, "/api/email/test", { method: "POST", body: JSON.stringify(body) });

export type BackendHealthInfo = {
  service: string;
  status: string;
  version: string;
  build_sha?: string;
  build_time?: string;
  frozen?: boolean;
  pid: number;
  uptime_s: number;
  agent_connected: boolean;
};
export const getHealth = (c: Connection) => call<BackendHealthInfo>(c, "/api/health");

export const toggleBrowserPanel = (open: boolean) =>
  window.dispatchEvent(new CustomEvent("jarvis:browser", { detail: open }));
