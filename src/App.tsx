import { ReactNode, useCallback, useEffect, useRef, useState } from "react";
import { CloseIcon, CustomizeIcon, GlobeIcon, HistoryIcon, MemoryIcon, PlusIcon, SettingsIcon, SystemIcon } from "./components/Icons";
import Reactor from "./Reactor";
import type { Activity } from "./fx/activity";
import { useTelemetry } from "./telemetry";
import { setReducedEffects, setTheme, statusCoreColor, useReducedEffects, useTheme } from "./theme";
import { listen } from "@tauri-apps/api/event";
import { Connection, Overall, ShellStatus, getConnection, getStatus, insideShell, onStatus, syncShellPrefs } from "./shell";
import { BROWSER_TOOLS, Quota, VoiceEvent, getQuota, getSettings, getVoiceEvents, getVoiceSeq, listenNow, startBriefing, stopSpeaking, toggleBrowserPanel } from "./api";
import { setWebAudioDevices, webVoiceAudio } from "./voiceAudio";
import { playWakeChime } from "./fx/wakeChime";
import EmergencyStop from "./components/EmergencyStop";
import TaskPanel from "./views/TaskPanel";
import ModelPicker from "./views/ModelPicker";
import Onboarding from "./views/Onboarding";
import ChatView from "./views/ChatView";
import HistoryPanel from "./views/HistoryPanel";
import MemoryView from "./views/MemoryView";
import CustomizeView from "./views/CustomizeView";
import SettingsView from "./views/SettingsView";
import SystemPanel from "./views/SystemPanel";
import BrowserPanel from "./views/BrowserPanel";
import { setLang, t, useLang } from "./i18n";
import { checkForAppUpdate, isUpdaterSupported, subscribeUpdateCheck } from "./updater";

type Drawer = "history" | "memory" | "customize" | "settings" | "system" | null;

const LABEL: Record<Overall, string> = {
  starting: "STARTING",
  online: "ONLINE",
  degraded: "DEGRADED",
  reconnecting: "RECONNECTING",
  failed: "OFFLINE",
};

const ICONS: Record<Exclude<Drawer, null>, ReactNode> = {
  history: <HistoryIcon size={19} />,
  memory: <MemoryIcon size={19} />,
  customize: <CustomizeIcon size={19} />,
  system: <SystemIcon size={19} />,
  settings: <SettingsIcon size={19} />,
};

const TITLES: Record<Exclude<Drawer, null>, string> = {
  history: "Conversations",
  memory: "Memory",
  customize: "Customize",
  system: "System",
  settings: "Settings",
};

function Gauge({ label, value, tip }: { label: string; value: number | undefined; tip?: string }) {
  const v = Math.max(0, Math.min(100, value ?? 0));
  const c = 2 * Math.PI * 17.5;
  const arc = c * (260 / 360);
  return (
    <div className={`gauge ${v > 90 ? "hot" : ""}`} title={tip ?? `${label} ${value === undefined ? "—" : `${v.toFixed(0)}%`}`}>
      <svg viewBox="0 0 42 42">
        <circle cx="21" cy="21" r="17.5" className="g-track" strokeDasharray={`${arc} ${c}`} />
        <circle cx="21" cy="21" r="17.5" className="g-val" strokeDasharray={`${(v / 100) * arc} ${c}`} />
      </svg>
      <span className="g-num">{value === undefined ? "—" : v.toFixed(0)}</span>
      <span className="g-label">{label}</span>
    </div>
  );
}

const clock = (epoch: number) => new Date(epoch * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });

/** Today's free-tier usage as JARVIS counted it. Neither Google nor most gateways report remaining
 *  quota, so limits appear once a provider's own quota error has named them. */
const kilo = (n: number) => (n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1000 ? `${(n / 1000).toFixed(1)}k` : `${n}`);

const stripModelPrefix = (name: string) => name.replace(/^models\//, "");

type RouteInfo = { provider?: string; model?: string; refresh?: boolean };

function QuotaStrip({ conn, activity }: { conn: Connection | null; activity: Activity }) {
  const [q, setQ] = useState<Quota | null>(null);
  const [open, setOpen] = useState(false);
  const [lastRoute, setLastRoute] = useState<{ provider?: string; model?: string } | null>(null);
  const lastJson = useRef("");
  const boxRef = useRef<HTMLDivElement>(null);
  const busy = activity === "thinking" || activity === "speaking";

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (boxRef.current && !boxRef.current.contains(e.target as Node)) setOpen(false);
    };
    window.addEventListener("mousedown", onDown);
    return () => window.removeEventListener("mousedown", onDown);
  }, [open]);

  useEffect(() => {
    if (!conn) return;
    let alive = true;
    const load = (force = false) => {
      if (!alive || (document.hidden && !force)) return;
      getQuota(conn)
        .then((v) => {
          if (!alive) return;
          const raw = JSON.stringify(v);
          if (raw === lastJson.current) return;
          lastJson.current = raw;
          setQ(v);
        })
        .catch(() => { });
    };
    const onVis = () => {
      if (!document.hidden) load(true);
    };
    const onModelsChanged = () => {
      setLastRoute(null);
      load(true);
    };
    const onRouteUpdated = (e: Event) => {
      const detail = (e as CustomEvent<RouteInfo>).detail;
      if (!detail) return;
      if (detail.provider || detail.model) {
        setLastRoute((prev) => ({
          provider: detail.provider ?? prev?.provider,
          model: detail.model ?? prev?.model,
        }));
      }
      if (detail.refresh) load(true);
    };
    load(true);
    const id = window.setInterval(() => load(false), busy ? 5000 : 30000);
    document.addEventListener("visibilitychange", onVis);
    window.addEventListener("jarvis:models-changed", onModelsChanged);
    window.addEventListener("jarvis:route-updated", onRouteUpdated);
    return () => {
      alive = false;
      window.clearInterval(id);
      document.removeEventListener("visibilitychange", onVis);
      window.removeEventListener("jarvis:models-changed", onModelsChanged);
      window.removeEventListener("jarvis:route-updated", onRouteUpdated);
    };
  }, [conn, busy]);

  if (!q || !q.models.length) return null;
  const routedGeminiRow =
    lastRoute?.provider === "gemini" && lastRoute.model
      ? q.models.find((m) => stripModelPrefix(m.model) === stripModelPrefix(lastRoute.model!))
      : undefined;
  const firstRow = q.models[0];
  const activeUsedRow =
    firstRow.used === 0
      ? q.models.find((m) => m.used > 0 && m.state !== "out") ?? q.models.find((m) => m.used > 0)
      : undefined;
  const main = routedGeminiRow ?? activeUsedRow ?? firstRow;
  const modelLabel = stripModelPrefix(main.model);
  const kiroLast = lastRoute?.provider === "kiro";
  const hideStaleZero = kiroLast && main.used === 0 && main.state === "out";
  const out = q.models.filter((m) => m.state === "out").length;
  const pct = main.limit ? Math.min(100, (main.used / main.limit) * 100) : null;
  const tip = kiroLast
    ? `Last reply via Kiro (${lastRoute?.model || "kiro-acp"}) · Click for ${main.model} quota`
    : `Free-tier usage today for ${main.model}, counted by JARVIS`;
  return (
    <div ref={boxRef} className={`quota glass ${main.state === "out" && !kiroLast ? "is-out" : ""}`}>
      <button className="quota-row" onClick={() => setOpen(!open)} aria-expanded={open} title={tip}>
        <span className="quota-label">QUOTA</span>
        <span className="quota-model" title={main.model}>{modelLabel}</span>
        {!hideStaleZero && (
          <span className="quota-num">{main.state === "out" ? "OUT" : main.limit ? `${main.used}/${main.limit}` : `${main.used} today`}</span>
        )}
        {pct !== null && !hideStaleZero && <span className="quota-bar"><i style={{ width: `${pct}%` }} /></span>}
        {kiroLast && <span className="quota-via">KIRO</span>}
        {out > 0 && !kiroLast && <span className="quota-out">{out} out</span>}
      </button>
      {open && (
        <div className="quota-list quota-pop glass">
          <div className="quota-meta">
            via {q.provider_name} · resets {clock(q.resets_at)}
          </div>
          {q.models.map((m) => (
            <div key={m.model} className={`quota-item ${m.state}`}>
              <span>{stripModelPrefix(m.model)}</span>
              <span>
                {m.state === "out" ? `${m.reason ?? "out"} · back ${m.until ? clock(m.until) : "later"}` : m.limit ? `${m.used} / ${m.limit}` : `${m.used} today`}
              </span>
            </div>
          ))}
          {q.tokens && q.tokens.input + q.tokens.output > 0 && (
            <div className="quota-meta">
              Today: {kilo(q.tokens.input)} tokens in, {kilo(q.tokens.output)} out
              {q.tokens.input ? ` · ${Math.round((100 * q.tokens.cached) / q.tokens.input)}% from cache` : ""}
            </div>
          )}
          <div className="quota-note">Counted by JARVIS; limits appear once a quota error names them.</div>
        </div>
      )}
    </div>
  );
}

export type VoiceState = "off" | "listening" | "transcribing" | "thinking" | "working" | "awaiting_confirm" | "reconnecting" | "speaking" | "connecting" | "live";

const FSM_TO_VOICE: Record<string, VoiceState> = {
  IDLE: "off",
  CONNECTING: "connecting",
  RECONNECTING: "reconnecting",
  LISTENING: "live",
  THINKING: "thinking",
  WORKING: "working",
  AWAITING_CONFIRMATION: "awaiting_confirm",
  SPEAKING: "speaking",
  FLUSHING: "live",
  STOPPING: "off",
};

const SPEAKING_CPS = 15; // live voice speaks about this many characters a second

/** Subtitles that follow the voice: only the words already spoken are shown, never a sentence ahead of the audio.
 *  Offline speech says how long each sentence plays, so it is revealed over exactly that time. Live voice sends its
 *  reply so far each time new audio starts playing: everything before the new words has been heard by then, so the
 *  reveal catches up to there and carries on at speaking pace. */
class Subtitles {
  private target = "";
  private shown = 0;
  private rate = SPEAKING_CPS;
  private last = 0;
  private timer: number | undefined;

  constructor(private onText: (text: string) => void) { }

  /** A sentence that starts playing now and lasts `seconds`. */
  say(text: string, seconds?: number) {
    this.target = text;
    this.shown = 0;
    this.rate = seconds && seconds > 0.2 ? text.length / seconds : SPEAKING_CPS;
    this.run();
  }

  /** Live voice: the whole reply so far, sent as its newest audio starts playing. */
  follow(text: string) {
    const same = !!this.target && text.startsWith(this.target.slice(0, Math.min(this.target.length, 24)));
    this.shown = same ? Math.max(this.shown, this.target.length) : 0; // the earlier words have been heard by now
    this.target = text;
    this.rate = SPEAKING_CPS;
    this.run();
  }

  /** Text shown whole at once (what the user said, "Working on it…"), or "" to clear. */
  show(text: string) {
    window.clearInterval(this.timer);
    this.timer = undefined;
    this.target = text;
    this.shown = text.length;
    this.onText(text);
  }

  private run() {
    this.last = performance.now();
    this.emit();
    if (this.timer === undefined) this.timer = window.setInterval(() => this.tick(), 50);
  }

  private tick() {
    const now = performance.now();
    this.shown = Math.min(this.target.length, this.shown + ((now - this.last) / 1000) * this.rate);
    this.last = now;
    this.emit();
    if (this.shown >= this.target.length) {
      window.clearInterval(this.timer);
      this.timer = undefined;
    }
  }

  private emit() {
    let end = Math.floor(this.shown);
    if (end < this.target.length) {
      const space = this.target.lastIndexOf(" ", end);
      end = space > 0 ? space : 0; // whole words only: never half a word ahead of the voice
    }
    this.onText(this.target.slice(0, end));
  }
}

let briefingAsked = false; // once per window: the backend also refuses a second briefing per launch

/** Follows the agent's voice events (kept active while hidden in tray): returns the HUD caption element
 *  to dock cleanly above the input bar without overlapping multi-line text. */
type VoiceTurnKind = "live_turn" | "live_idle" | "live_end";

function useVoiceLink(
  conn: Connection | null,
  onState: (s: VoiceState) => void,
  onTurn: (conversationId: string, kind: VoiceTurnKind) => void,
  onLiveSessionStart?: (origin?: string) => void,
): ReactNode {
  const [state, setState] = useState<VoiceState>("off");
  const [caption, setCaption] = useState<string>("");
  const [subText, setSubText] = useState<string>(""); // the words of the caption already spoken
  const [subs] = useState(() => new Subtitles(setSubText));
  const [heard, setHeard] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);

  useEffect(() => {
    if (!conn) return;
    const ctrl = new AbortController();
    let after = -1;
    let inLive = false;
    let liveSessionId: string | null = null;
    let chimedWakeSession: string | null = null;
    const put = (s: VoiceState) => {
      setState(s);
      onState(s);
    };
    (async () => {
      while (!ctrl.signal.aborted) {
        if (after < 0) {
          try {
            const seq = (await getVoiceSeq(conn)).seq; // start from now: old events are history
            if (ctrl.signal.aborted) break;
            after = seq;
            if (!briefingAsked) {
              briefingAsked = true; // JARVIS speaks first: the start-up briefing
              startBriefing(conn).catch(() => { });
            }
          } catch {
            if (ctrl.signal.aborted) break;
            await new Promise((r) => setTimeout(r, 2000));
            continue;
          }
        }
        let events: VoiceEvent[] = [];
        try {
          events = await getVoiceEvents(conn, after, ctrl.signal);
        } catch {
          await new Promise((r) => setTimeout(r, 2000));
          continue;
        }
        for (const e of events) {
          after = Math.max(after, e.seq);
          if (e.event === "levels") {
            // the voice's loudness, 50 ms apart: the arc reactor pulses with it
            window.dispatchEvent(new CustomEvent("jarvis:levels", { detail: { who: e.who, v: e.v } }));
            continue;
          }
          if (e.event === "listening") {
            setHeard(null);
            setNote(null);
            put("listening");
          } else if (e.event === "transcribing") put("transcribing");
          else if (e.event === "speaking") put("speaking");
          else if (e.event === "briefing" && e.text) put("speaking"); // its sentences arrive one by one as they are spoken
          else if (e.event === "saying" && e.text) {
            // offline voice: this sentence starts playing now; reveal it over exactly as long as its audio lasts
            subs.say(e.text, e.duration_s);
            put("speaking");
          }
          else if (e.event === "transcript" && e.text) {
            setHeard(e.text);
            put("off");
            window.dispatchEvent(new CustomEvent("jarvis:voice-text", { detail: e.text }));
          } else if (e.event === "emergency_stop") {
            inLive = false;
            liveSessionId = null;
            chimedWakeSession = null;
            webVoiceAudio.stop();
            setCaption("");
            subs.show("");
            setNote("Stopped everything");
            put("off");
          } else if (e.event === "idle") {
            if (inLive && (!e.session_id || e.session_id !== liveSessionId)) continue;
            inLive = false;
            liveSessionId = null;
            chimedWakeSession = null;
            webVoiceAudio.stop();
            setCaption("");
            subs.show("");
            if (e.reason && e.reason !== "spoken" && e.reason !== "interrupted") setNote(e.reason);
            put("off");
          } else if (e.event === "sink_error" || e.event === "audio_warning") {
            if (e.session_id && liveSessionId && e.session_id !== liveSessionId) continue;
            if (e.message) setNote(e.message);
          } else if (e.event === "interrupted" || e.event === "barge") {
            if (e.session_id && liveSessionId && e.session_id !== liveSessionId) continue;
            webVoiceAudio.flush(e.epoch ?? 0);
            setCaption("");
            subs.show("");
            put(inLive ? (FSM_TO_VOICE[e.fsm_state ?? ""] ?? "live") : "off");
          } else if (e.event === "live_connecting") {
            inLive = true;
            if (e.session_id) liveSessionId = e.session_id;
            if (e.origin !== "briefing") onLiveSessionStart?.(e.origin);
            if (e.origin === "wake") {
              const sid = e.session_id ?? "__wake__";
              if (chimedWakeSession !== sid) {
                chimedWakeSession = sid;
                playWakeChime();
              }
            }
            if (!webVoiceAudio.running) {
              void webVoiceAudio.start(conn, {
                onUnavailable: (r) => setNote(`Audio fallback (${r})`),
                onSinkError: (r) => setNote(`Speaker recovery (${r})`),
              }).catch(() => { });
            }
            const reconnecting = e.origin === "reconnect" || e.fsm_state === "RECONNECTING";
            const msg = reconnecting ? "Reconnecting…" : "";
            setCaption(msg);
            subs.show(msg);
            setNote(null);
            put(FSM_TO_VOICE[e.fsm_state ?? ""] ?? (reconnecting ? "reconnecting" : "connecting"));
          } else if (e.event === "live_start") {
            inLive = true;
            if (e.session_id) liveSessionId = e.session_id;
            if (e.origin !== "briefing") onLiveSessionStart?.(e.origin);
            if (e.origin === "wake") {
              const sid = e.session_id ?? "__wake__";
              if (chimedWakeSession !== sid) {
                chimedWakeSession = sid;
                playWakeChime();
              }
            }
            if (!webVoiceAudio.running) {
              void webVoiceAudio.start(conn, {
                onUnavailable: (r) => setNote(`Audio fallback (${r})`),
                onSinkError: (r) => setNote(`Speaker recovery (${r})`),
              }).catch(() => { });
            }
            put(FSM_TO_VOICE[e.fsm_state ?? ""] ?? "live");
          } else if (e.event === "live_thinking") {
            if (inLive) {
              setCaption("Thinking…");
              subs.show("Thinking…");
              put(FSM_TO_VOICE[e.fsm_state ?? ""] ?? "thinking");
            }
          } else if (e.event === "live_speaking") {
            if (inLive) put(FSM_TO_VOICE[e.fsm_state ?? ""] ?? "speaking");
          } else if (e.event === "live_state") {
            if (inLive && e.fsm_state && FSM_TO_VOICE[e.fsm_state]) {
              put(FSM_TO_VOICE[e.fsm_state]);
            }
          } else if (e.event === "voice_confirm" && e.question) {
            const promptText = `Confirm: ${e.question} (say Yes or Cancel)`;
            setCaption(promptText);
            subs.show(promptText);
            if (inLive) put(FSM_TO_VOICE[e.fsm_state ?? ""] ?? "awaiting_confirm");
          } else if (e.event === "user_text" && e.text) {
            setCaption(`You: ${e.text}`);
            subs.show(`You: ${e.text}`);
            if (inLive) put(FSM_TO_VOICE[e.fsm_state ?? ""] ?? "live");
          } else if (e.event === "jarvis_text" && e.text) {
            // live voice: the reply so far, sent as its audio starts playing; new words are revealed at speaking pace
            if (!inLive) continue;
            subs.follow(e.text);
            setCaption(e.text);
            put(FSM_TO_VOICE[e.fsm_state ?? ""] ?? "speaking");
          } else if (e.event === "live_tool") {
            if (e.tool && BROWSER_TOOLS[e.tool]) toggleBrowserPanel(BROWSER_TOOLS[e.tool] === "show");
            const working = `Working on it… (${(e.tool ?? "").replace(/_/g, " ")})`;
            setCaption(working);
            subs.show(working);
            if (inLive) put(FSM_TO_VOICE[e.fsm_state ?? ""] ?? "working");
          }
          else if (e.event === "live_turn" && e.conversation_id) {
            onTurn(e.conversation_id, "live_turn");
          } else if (e.event === "live_idle") {
            if (e.conversation_id) onTurn(e.conversation_id, "live_idle");
            if (e.fsm_state !== "AWAITING_CONFIRMATION") {
              setCaption("");
              subs.show("");
            }
            put(inLive ? (FSM_TO_VOICE[e.fsm_state ?? ""] ?? "live") : "off");
          } else if (e.event === "live_end") {
            if (e.session_id && liveSessionId && e.session_id !== liveSessionId) continue;
            inLive = false;
            liveSessionId = null;
            chimedWakeSession = null;
            webVoiceAudio.stop();
            setCaption("");
            subs.show("");
            if (e.conversation_id) onTurn(e.conversation_id, "live_end");
            put("off");
          } else if (e.event === "error") {
            if (e.session_id && liveSessionId && e.session_id !== liveSessionId) continue;
            inLive = false;
            liveSessionId = null;
            chimedWakeSession = null;
            webVoiceAudio.stop();
            setCaption("");
            subs.show("");
            setNote(e.message ?? "voice error");
            put("off");
          }
        }
      }
    })();
    return () => {
      ctrl.abort();
      webVoiceAudio.stop();
    };
  }, [conn, onState, onTurn, onLiveSessionStart, subs]);

  useEffect(() => {
    if (!heard && !note) return;
    const t = window.setTimeout(() => {
      setHeard(null);
      setNote(null);
    }, 6000);
    return () => window.clearTimeout(t);
  }, [heard, note]);

  if (state === "off" && !heard && !note) return null;
  const live = state === "connecting" || state === "reconnecting" || state === "thinking" || state === "working" || state === "awaiting_confirm" || state === "live" || (state === "speaking" && !!caption);
  const plain = live || state === "speaking"; // subtitles: just the words, no box
  const spoken = plain && subText ? nowSaying(subText) : "";
  const label =
    state === "connecting" ? "Connecting"
      : state === "reconnecting" ? "Reconnecting…"
        : state === "awaiting_confirm" ? (spoken || caption || "Awaiting confirmation…")
          : state === "working" ? (spoken || caption || "Working…")
            : state === "thinking" ? "Thinking…"
              : spoken ? spoken
                : state === "live" ? "Live · listening"
                  : state === "listening" ? "Listening" : state === "transcribing" ? "Understanding" : "";  // speaking: only the words as they're said
  const canClickStop = state === "speaking" && !live;
  return (
    <div
      className={`voice-hud ${plain ? "caption" : "pill glass"} ${state}${canClickStop ? " is-clickable" : ""}`}
      role="status"
      onClick={canClickStop ? () => conn && stopSpeaking(conn).catch(() => { }) : undefined}
      title={live ? "Just speak to interrupt · End Call to hang up" : canClickStop ? "Click to stop" : undefined}
    >
      {state !== "off" && (
        <span className="voice-bars" aria-hidden="true"><i /><i /><i /><i /><i /></span>
      )}
      <span>{(label || (heard ? `“${heard}”` : note))}{label && note ? ` · ${note}` : ""}</span>
    </div>
  );
}

/** The sentence being spoken now: live voice sends its whole reply so far, the offline voice one sentence at a time. */
function nowSaying(text: string): string {
  const parts = text.trim().split(/(?<=[.!?])\s+/).filter(Boolean);
  return parts[parts.length - 1] ?? "";
}

export default function App() {
  useLang(); // re-render everything in the chosen language
  const shell = insideShell();
  const [status, setStatus] = useState<ShellStatus | null>(null);
  const [conn, setConn] = useState<Connection | null>(null);
  const [drawer, setDrawer] = useState<Drawer>(null);
  const [browserOpen, setBrowserOpen] = useState(false);
  const [configured, setConfigured] = useState(false);
  const [address, setAddress] = useState("sir");
  const [activity, setActivity] = useState<Activity>("idle");
  const [conversation, setConversation] = useState<string | null>(null);
  const [historyVersion, setHistoryVersion] = useState(0);
  const tel = useTelemetry(conn, "backend", drawer === "system");
  const [wake, setWake] = useState(1);

  useEffect(() => {
    const syncVis = () => document.documentElement.classList.toggle("app-hidden", document.hidden);
    syncVis();
    document.addEventListener("visibilitychange", syncVis);
    return () => {
      document.removeEventListener("visibilitychange", syncVis);
      document.documentElement.classList.remove("app-hidden");
    };
  }, []);
  const [voice, setVoiceState] = useState<VoiceState>("off");
  const [reload, setReload] = useState(0);
  const [availableUpdate, setAvailableUpdate] = useState<string | null>(null);
  const bgUpdateCheckedRef = useRef(false);
  const reducedEffects = useReducedEffects();
  const activeTheme = useTheme();
  const conversationRef = useRef<string | null>(conversation);
  conversationRef.current = conversation;
  const textStreamingRef = useRef(false);
  const textTakeoverRef = useRef<{ activeConvId: string | null; until: number }>({ activeConvId: null, until: 0 });
  const onTurn = useCallback((id: string, kind: VoiceTurnKind) => {
    setHistoryVersion((v) => v + 1);
    const curConv = conversationRef.current;
    const takeoverActive =
      textStreamingRef.current ||
      Date.now() < textTakeoverRef.current.until ||
      ((kind === "live_idle" || kind === "live_end") &&
        Boolean(curConv) &&
        curConv !== id &&
        textTakeoverRef.current.activeConvId === curConv);
    if (takeoverActive) return;
    setConversation(id);
    setReload((n) => n + 1);
  }, []); // bumps replay the aurora sweep: on launch and on every new chat
  const onLiveSessionStart = useCallback(() => {
    textTakeoverRef.current = { activeConvId: null, until: 0 };
  }, []);

  useEffect(() => {
    if (!shell) return;
    let unlisten: (() => void) | undefined;
    getStatus().then(setStatus);
    onStatus(setStatus).then((u) => (unlisten = u));
    return () => unlisten?.();
  }, [shell]);

  useEffect(() => {
    if (!shell || status?.backend !== "online") {
      setConn(null);
      return;
    }
    getConnection().then(setConn);
  }, [shell, status?.backend, status?.port]);

  const refreshSettings = useCallback(() => {
    if (!conn) return setConfigured(false);
    getSettings(conn)
      .then((s) => {
        setConfigured(s.ready);
        setAddress(s.address || "sir");
        setLang(s.language);
        setWebAudioDevices({ inputDevice: s.audio_input_device, outputDevice: s.audio_output_device });
        if (s.theme) setTheme(s.theme);
        if (s.reduced_effects !== undefined) setReducedEffects(s.reduced_effects);
        void syncShellPrefs({
          close_to_tray: Boolean(s.close_to_tray),
          minimize_to_tray: Boolean(s.minimize_to_tray),
          start_minimized: Boolean(s.start_minimized),
        });
      })
      .catch(() => setConfigured(false));
  }, [conn]);

  useEffect(() => {
    refreshSettings();
  }, [refreshSettings]);

  const connRef = useRef<Connection | null>(null);
  connRef.current = conn;
  const voiceRef = useRef<VoiceState>("off");
  voiceRef.current = voice;

  useEffect(() => {
    if (!shell) return;
    let unlisten: (() => void) | undefined;
    listen("tray-voice-listen", () => {
      const c = connRef.current;
      if (!c) return;
      if (voiceRef.current === "off") {
        void webVoiceAudio.start(c).catch(() => false);
        void listenNow(c).catch(() => webVoiceAudio.stop());
      }
    }).then((u) => {
      unlisten = u;
    });
    return () => unlisten?.();
  }, [shell]);

  useEffect(() => {
    return subscribeUpdateCheck((res) => {
      if (res.status === "available") setAvailableUpdate(res.version);
      else if (res.status === "up_to_date") setAvailableUpdate(null);
    });
  }, []);

  useEffect(() => {
    if (!shell || !isUpdaterSupported() || bgUpdateCheckedRef.current) return;
    if (status?.overall !== "online" || voice !== "off") return;
    const timer = window.setTimeout(() => {
      if (bgUpdateCheckedRef.current) return;
      bgUpdateCheckedRef.current = true;
      void checkForAppUpdate().catch(() => {});
    }, 6000);
    return () => window.clearTimeout(timer);
  }, [shell, status?.overall, voice]);

  useEffect(() => {
    const onBrowser = (e: Event) => setBrowserOpen(Boolean((e as CustomEvent<boolean>).detail));
    window.addEventListener("jarvis:browser", onBrowser);
    return () => window.removeEventListener("jarvis:browser", onBrowser);
  }, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setDrawer(null);
        setBrowserOpen(false);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const voiceHud = useVoiceLink(conn, setVoiceState, onTurn, onLiveSessionStart);

  const onTextSubmitStart = useCallback(() => {
    textTakeoverRef.current = { activeConvId: conversationRef.current, until: Date.now() + 15000 };
  }, []);

  const onStreamingChange = useCallback((streaming: boolean) => {
    textStreamingRef.current = streaming;
  }, []);

  const onInterruptVoice = useCallback(() => {
    textTakeoverRef.current = { activeConvId: conversationRef.current, until: Date.now() + 15000 };
    webVoiceAudio.stop();
    if (connRef.current) void stopSpeaking(connRef.current).catch(() => {});
  }, []);

  const onConversation = useCallback((id: string | null, changed: boolean) => {
    conversationRef.current = id;
    if (id) {
      textTakeoverRef.current = { ...textTakeoverRef.current, activeConvId: id };
    }
    setConversation(id);
    if (changed) setHistoryVersion((v) => v + 1);
  }, []);

  if (!shell) {
    return (
      <main className="not-shell">
        <h1>J.A.R.V.I.S</h1>
        <p>JARVIS is a desktop application. Open it from JARVIS.exe.</p>
      </main>
    );
  }

  const overall: Overall = status?.overall ?? "starting";
  const baseActivity: Activity = overall === "failed" ? "offline" : overall !== "online" && activity === "idle" ? "thinking" : activity;
  const coreActivity: Activity =
    voice === "listening" || voice === "live" || voice === "awaiting_confirm" ? "listening"
      : voice === "transcribing" || voice === "connecting" || voice === "reconnecting" || voice === "thinking" || voice === "working" ? "thinking"
        : voice === "speaking" ? "speaking" : baseActivity;
  const s = tel.agent?.stats ?? {};

  return (
    <div className={`app ${overall} act-${coreActivity}`} style={{ ["--core" as string]: statusCoreColor(overall, activeTheme) }}>
      <div className="grid" aria-hidden="true" />
      <Reactor activity={coreActivity} label={LABEL[overall]} reducedEffects={reducedEffects} />
      <div className="aurora" aria-hidden="true"><i /><i /><i /></div>
      <div key={wake} className="aurora wake" aria-hidden="true"><i /><i /><i /></div>

      <header className="topbar">
        <button className="status-chip" onClick={() => setDrawer(drawer === "system" ? null : "system")} title="System details">
          <span className="dot" />
          <span className="brand">J.A.R.V.I.S</span>
          <span className="state">{LABEL[overall]}</span>
        </button>
        <div className="topbar-right">
          {availableUpdate && (
            <button
              className="status-chip update-chip"
              onClick={() => setDrawer("settings")}
              title={`JARVIS v${availableUpdate} is available — click to install in Settings`}
            >
              <span className="dot" />
              <span>Update v{availableUpdate}</span>
            </button>
          )}
          <ModelPicker conn={conn} onChanged={() => { void refreshSettings(); }} />
          <QuotaStrip conn={conn} activity={coreActivity} />
          <div
            className="gauges"
            onClick={() => setDrawer(drawer === "system" ? null : "system")}
            onKeyDown={(e) => {
              if (e.key === "Enter" || e.key === " ") {
                e.preventDefault();
                setDrawer(drawer === "system" ? null : "system");
              }
            }}
            role="button"
            tabIndex={0}
            aria-label="Open system details"
          >
            <Gauge label="CPU" value={s.cpu_percent} tip={s.cpu_percent === undefined ? "CPU —" : `CPU utilization: ${s.cpu_percent.toFixed(1)}%`} />
            <Gauge
              label="RAM"
              value={s.ram_percent}
              tip={s.ram_percent === undefined ? "RAM —" : `Memory in use: ${s.ram_used_gb ?? "?"} / ${s.ram_total_gb ?? "?"} GB (${s.ram_percent.toFixed(1)}%)`}
            />
            <Gauge
              label="STOR"
              value={s.disk_percent ?? undefined}
              tip={
                s.disk_percent == null
                  ? "Storage —"
                  : `System drive used: ${s.disk_used_gb ?? "?"} / ${s.disk_total_gb ?? "?"} GB (${s.disk_percent.toFixed(1)}%)`
              }
            />
          </div>
          <EmergencyStop conn={conn} />
        </div>
      </header>

      <nav className="rail" aria-label="Panels">
        {(Object.keys(ICONS) as Exclude<Drawer, null>[]).map((d) => (
          <button key={d} className={drawer === d ? "on" : ""} onClick={() => setDrawer(drawer === d ? null : d)} aria-label={t(TITLES[d])}>
            {ICONS[d]}
          </button>
        ))}
        <button className={browserOpen ? "on" : ""} onClick={() => setBrowserOpen((o) => !o)} aria-label={t("JARVIS's browser")}>
          <GlobeIcon size={19} />
        </button>
        <button
          className="rail-new"
          aria-label={t("New conversation")}
          onClick={() => {
            textTakeoverRef.current = { activeConvId: null, until: 0 };
            setConversation(null);
            setDrawer(null);
            setWake((w) => w + 1);
          }}
        >
          <PlusIcon size={19} />
        </button>
      </nav>

      <main className="front">
        <TaskPanel conn={conn} />
        <ChatView
          conn={conn}
          configured={configured}
          address={address}
          conversationId={conversation}
          onConversation={onConversation}
          onActivity={setActivity}
          goSettings={() => setDrawer("settings")}
          reload={reload}
          voice={voice}
          voiceHud={voiceHud}
          onStreamingChange={onStreamingChange}
          onInterruptVoice={onInterruptVoice}
          onTextSubmitStart={onTextSubmitStart}
        />
      </main>

      <Onboarding conn={conn} onChanged={() => setReload((n) => n + 1)} />

      {browserOpen && <BrowserPanel conn={conn} onClose={() => setBrowserOpen(false)} />}

      {drawer && <div className="scrim" onClick={() => setDrawer(null)} />}
      <aside className={`glass drawer ${drawer ? "open" : ""} ${drawer === "memory" ? "wide" : ""} ${drawer === "settings" || drawer === "customize" ? "xwide" : ""}`} aria-hidden={!drawer}>
        {drawer && (
          <>
            <header className="drawer-head">
              <h2>{t(TITLES[drawer])}</h2>
              <button className="close" onClick={() => setDrawer(null)} aria-label="Close panel">
                <CloseIcon size={16} />
              </button>
            </header>
            <div className="drawer-body">
              {drawer === "history" && (
                <HistoryPanel
                  conn={conn}
                  current={conversation}
                  version={historyVersion}
                  onOpen={(id) => {
                    setConversation(id);
                    setDrawer(null);
                  }}
                />
              )}
              {drawer === "memory" && <MemoryView conn={conn} />}
              {drawer === "customize" && <CustomizeView conn={conn} />}
              {drawer === "settings" && <SettingsView conn={conn} onChanged={refreshSettings} />}
              {drawer === "system" && <SystemPanel status={status} conn={conn} tel={tel} />}
            </div>
          </>
        )}
      </aside>
    </div>
  );
}
