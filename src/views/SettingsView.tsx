import { useCallback, useEffect, useState } from "react";
import PermissionsCard from "./PermissionsCard";
import SystemCard from "./SystemCard";
import BackupCard from "./BackupCard";
import DeveloperCard from "./DeveloperCard";
import GlassSelect from "../components/GlassSelect";
import { LANGS, setLang, t as tr } from "../i18n";
import { THEMES, setReducedEffects, setTheme, useReducedEffects, useTheme } from "../theme";
import { ApiError, BackendHealthInfo, KiroModelInfo, KiroStatus, ModelInfo, ProviderPreset, Settings, SettingsUpdate, VoiceDevices, VoiceStatus, WakeWordStatus, clearWakeEnrollment, downloadWakeModels, enrollVoice, finishWakeEnrollment, forgetVoice, getHealth, getKiroModels, getModels, getProviders, getSettings, getVoice, getVoiceDevices, getWakeStatus, kiroConnect, kiroDisconnect, kiroStatus, putSettings, recordWakeSample, setVoice, setVoiceMode, startGateway, testEmail } from "../api";
import { UpdateCheckResult, checkForAppUpdate, downloadAndInstallUpdate, getLastUpdateCheck, subscribeUpdateCheck } from "../updater";
import { getVersion } from "@tauri-apps/api/app";
import { MicIcon, RefreshIcon, StarIcon, WaveformIcon } from "../components/Icons";
import { Connection, insideShell, syncShellPrefs } from "../shell";

type Note = { tone: "ok" | "bad"; text: string } | null;
type Tab = "general" | "ai" | "voice" | "permissions" | "backup" | "developers" | "system";
const TABS: { id: Tab; label: string }[] = [
  { id: "general", label: "General" },
  { id: "ai", label: "AI & models" },
  { id: "voice", label: "Voice" },
  { id: "permissions", label: "PC control & safety" },
  { id: "backup", label: "Backup & sync" },
  { id: "developers", label: "Developers" },
  { id: "system", label: "Startup & Maintenance" },
];
const TAB_KEY = "jarvis.settingsTab";
type Section = "provider" | "model" | "appearance" | "language" | "profile" | "proactive" | "voice" | "wake" | "offline_voice" | "email" | "tray";

const CORE_PROVIDER_IDS = new Set(["gateway", "gemini", "openai", "anthropic", "kiro"]);

function wakeBadgeInfo(
  s: Settings,
  voice: VoiceStatus | null,
  wakeStatus: WakeWordStatus | null,
  downloading: boolean,
): { text: string; tone: string; installed: boolean | undefined; ready: boolean; downloadingNow: boolean } {
  const downloadingNow = downloading || !!wakeStatus?.downloading || !!voice?.wake_downloading;
  const installed = wakeStatus ? wakeStatus.models_installed : voice?.wake_models_installed;
  const ready = !!(wakeStatus ? wakeStatus.ready : voice?.wake_ready);
  const enabled = !!s.wake_word_enabled;
  const liveActive = !!(wakeStatus?.live_active ?? voice?.live_active);
  const micError = wakeStatus ? (wakeStatus.mic_error ?? "") : (voice?.mic_error ?? "");
  if (downloadingNow) return { text: "Downloading…", tone: "warn", installed, ready, downloadingNow };
  if (installed === false) return { text: "Models not installed", tone: "warn", installed, ready, downloadingNow };
  if (enabled && liveActive) return { text: "Paused during Live call", tone: "warn", installed, ready, downloadingNow };
  if (enabled && micError) return { text: "Mic unavailable", tone: "bad", installed, ready, downloadingNow };
  if (enabled && ready) return { text: "Listening locally", tone: "ok", installed, ready, downloadingNow };
  if (installed === undefined && !voice && !wakeStatus) return { text: "Checking…", tone: "", installed, ready, downloadingNow };
  return { text: "Disabled", tone: "", installed, ready, downloadingNow };
}

export default function SettingsView({ conn, onChanged }: { conn: Connection | null; onChanged: () => void }) {
  const [s, setS] = useState<Settings | null>(null);
  const theme = useTheme();
  const reducedEffects = useReducedEffects();
  const [presets, setPresets] = useState<ProviderPreset[]>([]);
  const [key, setKey] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [name, setName] = useState("");
  const [address, setAddress] = useState("");
  const [gmailAddress, setGmailAddress] = useState("");
  const [gmailPassword, setGmailPassword] = useState("");
  const [emailBusy, setEmailBusy] = useState(false);
  const [models, setModels] = useState<{ chat: ModelInfo[]; embed: ModelInfo[] } | null>(null);
  const [busy, setBusy] = useState(false);
  const [loadingModels, setLoadingModels] = useState(false);
  const [notes, setNotes] = useState<Record<Section, Note>>({
    provider: null,
    model: null,
    appearance: null,
    language: null,
    profile: null,
    proactive: null,
    voice: null,
    wake: null,
    offline_voice: null,
    email: null,
    tray: null,
  });
  const [voice, setVoiceStatus] = useState<VoiceStatus | null>(null);
  const [wakeStatus, setWakeStatus] = useState<WakeWordStatus | null>(null);
  const [wakeDownloading, setWakeDownloading] = useState(false);
  const [wakeTraining, setWakeTraining] = useState(false);
  const [wakeEnrollCount, setWakeEnrollCount] = useState(0);
  const [wakeRecording, setWakeRecording] = useState(false);
  const [wakeEnrollBusy, setWakeEnrollBusy] = useState(false);
  const [devices, setDevices] = useState<VoiceDevices | null>(null);
  const [voiceBusy, setVoiceBusy] = useState(false);
  const [kiroInfo, setKiroInfo] = useState<KiroStatus | null>(null);
  const [kiroModels, setKiroModels] = useState<KiroModelInfo[] | null>(null);
  const [loadingKiroModels, setLoadingKiroModels] = useState(false);
  const [health, setHealth] = useState<BackendHealthInfo | null>(null);
  const [appVersion, setAppVersion] = useState<string>(__JARVIS_APP_VERSION__);
  const [updateState, setUpdateState] = useState<UpdateCheckResult | null>(() => getLastUpdateCheck());
  const [checkingUpdate, setCheckingUpdate] = useState(false);
  const [updateBusy, setUpdateBusy] = useState<"download" | "install" | null>(null);
  const [updatePct, setUpdatePct] = useState(0);
  const [updateErr, setUpdateErr] = useState<string | null>(null);
  const note = (k: Section, n: Note) => setNotes((prev) => ({ ...prev, [k]: n }));
  const [tab, setTab] = useState<Tab>(() => {
    try {
      const t = localStorage.getItem(TAB_KEY) as Tab | null;
      return t && TABS.some((x) => x.id === t) ? t : "general";
    } catch {
      return "general";
    }
  });
  const pick = (t: Tab) => {
    setTab(t);
    try {
      localStorage.setItem(TAB_KEY, t);
    } catch {
      /* remembered for this visit only */
    }
  };

  const preset = presets.find((p) => p.id === s?.provider);
  const connected = !!s?.ready;

  const load = useCallback(async () => {
    if (!conn) return;
    try {
      const [fresh, ps, ks, h] = await Promise.all([
        getSettings(conn),
        getProviders(conn),
        kiroStatus(conn).catch(() => null),
        getHealth(conn).catch(() => null),
      ]);
      if (ks) setKiroInfo(ks);
      if (h) setHealth(h);
      setS(fresh);
      setPresets(ps);
      setName(fresh.user_name);
      setAddress(fresh.address);
      setBaseUrl(fresh.base_url);
      setGmailAddress(fresh.gmail_address ?? "");
      if (fresh.ready || fresh.providers_with_keys.includes("gemini")) {
        setLoadingModels(true);
        try {
          setModels(await getModels(conn));
        } catch (e) {
          setModels(null);
          note("model", { tone: "bad", text: (e as Error).message });
        } finally {
          setLoadingModels(false);
        }
      } else {
        setModels(null);
      }
      if (fresh.provider === "kiro" || ks?.installed || ks?.logged_in || ks?.lockdown_active) {
        setLoadingKiroModels(true);
        try {
          const km = await getKiroModels(conn);
          setKiroModels(km.models);
        } catch {
          setKiroModels(null);
        } finally {
          setLoadingKiroModels(false);
        }
      } else {
        setKiroModels(null);
      }
    } catch (e) {
      note("provider", { tone: "bad", text: (e as Error).message });
    }
  }, [conn]);

  useEffect(() => {
    load();
  }, [load]);

  useEffect(() => {
    if (!insideShell()) return;
    getVersion().then((v) => {
      if (v) setAppVersion(v);
    }).catch(() => {});
  }, []);

  useEffect(() => {
    return subscribeUpdateCheck((res) => {
      setUpdateState(res);
      if (res.status === "available" && res.currentVersion) {
        setAppVersion(res.currentVersion);
      }
      setUpdateErr(res.status === "error" ? res.message : null);
    });
  }, []);

  const loadDevices = useCallback(() => {
    if (!conn) return;
    getVoiceDevices(conn).then(setDevices).catch(() => {});
  }, [conn]);

  useEffect(() => {
    if (!conn) return;
    getVoice(conn).then(setVoiceStatus).catch((e) => note("voice", { tone: "bad", text: (e as Error).message }));
    getWakeStatus(conn).then(setWakeStatus).catch(() => {});
    loadDevices();
  }, [conn, loadDevices]);

  const [enrolling, setEnrolling] = useState(0); // seconds left while recording the user's voice
  const teachVoice = async () => {
    if (!conn) return;
    note("offline_voice", null);
    setEnrolling(15);
    const tick = window.setInterval(() => setEnrolling((n) => Math.max(1, n - 1)), 1000);
    try {
      const r = await enrollVoice(conn);
      note("offline_voice", { tone: "ok", text: `Got it. Only your voice wakes JARVIS now (${r.pieces} samples, match ${Math.round((r.consistency ?? 0) * 100)}%).` });
      setVoiceStatus(await getVoice(conn));
    } catch (e) {
      note("offline_voice", { tone: "bad", text: (e as Error).message });
    } finally {
      window.clearInterval(tick);
      setEnrolling(0);
    }
  };
  const forget = async () => {
    if (!conn) return;
    await forgetVoice(conn).catch((e) => note("offline_voice", { tone: "bad", text: (e as Error).message }));
    setVoiceStatus(await getVoice(conn).catch(() => voice));
    note("offline_voice", { tone: "ok", text: "Voiceprint deleted. Anyone saying “Jarvis” can wake it again." });
  };

  const downloadWake = async () => {
    if (!conn) return;
    setWakeDownloading(true);
    note("wake", null);
    try {
      const st = await downloadWakeModels(conn);
      setWakeStatus(st);
      const v = await getVoice(conn).catch(() => null);
      if (v) setVoiceStatus(v);
      if (st.ready) note("wake", { tone: "ok", text: "Hey JARVIS wake word models installed." });
      else note("wake", { tone: "bad", text: st.error ?? `Missing files: ${st.missing.join(", ")}.` });
    } catch (e) {
      note("wake", { tone: "bad", text: (e as Error).message });
    } finally {
      setWakeDownloading(false);
    }
  };

  const captureWakeSample = async () => {
    if (!conn) return;
    setWakeRecording(true);
    note("wake", null);
    try {
      const r = await recordWakeSample(conn);
      if (!r.ok) {
        note("wake", { tone: "bad", text: r.error ?? "Clip was too quiet — say 'Hey JARVIS' naturally and try again." });
        setWakeEnrollCount(r.count ?? wakeEnrollCount);
        return;
      }
      setWakeEnrollCount(r.count);
      if (r.count >= (r.target || 5)) {
        setWakeEnrollBusy(true);
        const fin = await finishWakeEnrollment(conn);
        setWakeStatus(fin);
        const v = await getVoice(conn).catch(() => null);
        if (v) setVoiceStatus(v);
        if (fin.ok) {
          setWakeTraining(false);
          setWakeEnrollCount(0);
          note("wake", { tone: "ok", text: `Voice Match active (${fin.verifier_samples ?? fin.samples ?? r.count} samples).` });
        } else {
          note("wake", { tone: "bad", text: fin.error ?? "Could not save Personal Voice Match." });
        }
      }
    } catch (e) {
      note("wake", { tone: "bad", text: (e as Error).message });
    } finally {
      setWakeRecording(false);
      setWakeEnrollBusy(false);
    }
  };

  const resetWakeEnrollment = async () => {
    if (!conn) return;
    setWakeEnrollBusy(true);
    note("wake", null);
    try {
      const st = await clearWakeEnrollment(conn);
      setWakeStatus(st);
      const v = await getVoice(conn).catch(() => null);
      if (v) setVoiceStatus(v);
      setWakeTraining(false);
      setWakeEnrollCount(0);
      note("wake", { tone: "ok", text: "Personal Voice Match reset." });
    } catch (e) {
      note("wake", { tone: "bad", text: (e as Error).message });
    } finally {
      setWakeEnrollBusy(false);
    }
  };

  const toggleOfflineVoice = async (on: boolean) => {
    if (!conn) return;
    setVoiceBusy(true);
    note("offline_voice", null);
    try {
      const v = await setVoice(conn, on, "local");
      setVoiceStatus(v);
      setS((prev) =>
        prev
          ? {
              ...prev,
              wake_word_enabled: v.wake_word_enabled ?? prev.wake_word_enabled,
            }
          : prev,
      );
      if (on && !v.enabled) note("offline_voice", { tone: "bad", text: v.error ?? `Voice files still missing: ${v.missing.join(", ")}.` });
      else note("offline_voice", { tone: "ok", text: on ? "Offline voice is listening for “Jarvis”." : "Offline voice is off; the microphone is released." });
    } catch (e) {
      note("offline_voice", { tone: "bad", text: (e as Error).message });
    } finally {
      setVoiceBusy(false);
    }
  };

  const save = async (section: Section, body: SettingsUpdate, okText: string, reload = false) => {
    if (!conn) return;
    setBusy(true);
    note(section, null);
    try {
      setS(await putSettings(conn, body));
      note(section, { tone: "ok", text: okText });
      onChanged();
      window.dispatchEvent(new Event("jarvis:models-changed"));
      if (reload) {
        setKey("");
        await load();
      }
    } catch (e) {
      note(section, { tone: "bad", text: e instanceof ApiError ? e.message : String(e) });
    } finally {
      setBusy(false);
    }
  };

  const refreshKiroModels = async () => {
    if (!conn || loadingKiroModels) return;
    setLoadingKiroModels(true);
    try {
      const km = await getKiroModels(conn, true);
      setKiroModels(km.models);
    } catch (e) {
      note("model", { tone: "bad", text: (e as Error).message });
    } finally {
      setLoadingKiroModels(false);
    }
  };
  // The gateway button also starts the gateway's server in the background, so it is ready to answer.
  const pickGateway = async () => {
    if (!conn) return;
    setBusy(true);
    note("provider", { tone: "ok", text: "Starting the gateway in the background… the first start can take 2–3 minutes." });
    try {
      const r = await startGateway(conn);
      if (!r.running) {
        note("provider", { tone: "bad", text: r.error ?? "The gateway did not start." });
        return;
      }
      const ready = r.started ? "Gateway started." : "Gateway is running.";
      if (s?.provider === "gateway") note("provider", { tone: "ok", text: ready });
      else {
        setBusy(false);
        await save("provider", { provider: "gateway" }, `${ready} Switched to it.`, true);
      }
    } catch (e) {
      note("provider", { tone: "bad", text: e instanceof ApiError ? e.message : String(e) });
    } finally {
      setBusy(false);
    }
  };

  const saveTrayPref = (
    key: "close_to_tray" | "minimize_to_tray" | "start_minimized",
    next: boolean,
    okText: string,
  ) => {
    const nextPrefs = {
      close_to_tray: key === "close_to_tray" ? next : Boolean(s?.close_to_tray),
      minimize_to_tray: key === "minimize_to_tray" ? next : Boolean(s?.minimize_to_tray),
      start_minimized: key === "start_minimized" ? next : Boolean(s?.start_minimized),
    };
    void syncShellPrefs(nextPrefs);
    void save("tray", { [key]: next }, okText);
  };

  if (!conn) return <div className="view-msg">Waiting for the backend to come online…</div>;
  if (!s || !preset) {
    return (
      <div className="settings-shell">
        <div className="settings-nav" aria-hidden="true">
          {TABS.map((t) => (
            <div key={t.id} className="skeleton-row skeleton-nav" />
          ))}
        </div>
        <div className="settings">
          <div className="card skeleton-card">
            <div className="skeleton-row skeleton-title" />
            <div className="skeleton-row" />
            <div className="skeleton-row short" />
          </div>
          <div className="card skeleton-card">
            <div className="skeleton-row skeleton-title" />
            <div className="skeleton-row" />
          </div>
        </div>
      </div>
    );
  }

  // Cloud-first: hide ollama unless already active; keep gateway, core cloud providers, Kiro, and saved-key providers visible.
  const visiblePresets = presets.filter((p) => p.id !== "ollama" || p.id === s.provider);
  const shown = visiblePresets.filter(
    (p) => CORE_PROVIDER_IDS.has(p.id) || p.id === s.provider || s.providers_with_keys.includes(p.id) || p.featured,
  );
  const hidden = visiblePresets.filter((p) => !shown.includes(p));
  const showBaseUrl = ["ollama", "custom", "gateway"].includes(preset.id);
  const showKey = preset.needs_key || ["custom", "gateway"].includes(preset.id);
  // Kiro has needs_key=false and no base_url — it's always connectable (uses kiro-cli login)
  const isKiro = preset.id === "kiro";
  const canConnect = !busy && (isKiro ? true : preset.needs_key ? !!key.trim() || (s.has_api_key && baseUrl !== s.base_url) : !!baseUrl.trim());
  const Note = ({ k }: { k: Section }) => (notes[k] ? <p className={`${notes[k]!.tone} small`}>{notes[k]!.text}</p> : null);
  const voiceMode = s.voice_mode ?? "live";

  return (
    <div className="settings-shell">
      <nav className="settings-nav" aria-label="Settings sections">
        {TABS.map((t) => (
          <button key={t.id} className={tab === t.id ? "on" : ""} aria-current={tab === t.id ? "page" : undefined} onClick={() => pick(t.id)}>
            {tr(t.label)}
          </button>
        ))}
      </nav>
      <div className="settings">
        {s.load_error && <div className="banner bad">{s.load_error}</div>}
        {tab === "general" && (
          <>
          <section className="card">
            <h2>{tr("Appearance")}</h2>
            <p className="dim small">{tr("The look of everything around the core. It changes at once and is kept on this PC.")}</p>
            <div className="themes" role="radiogroup" aria-label={tr("Theme")}>
              {THEMES.map((x) => (
                <button key={x.id} role="radio" aria-checked={theme === x.id} className={`theme-tile t-${x.id} ${theme === x.id ? "on" : ""}`}
                  onClick={() => { setTheme(x.id); save("appearance", { theme: x.id }, `${x.label} theme.`); }}>
                  <span className="theme-preview" aria-hidden="true"><i /><i /><i /><b /></span>
                  <span className="theme-name">{tr(x.label)}</span>
                  <span className="theme-hint">{tr(x.hint)}</span>
                </button>
              ))}
            </div>
            <label className="switch switch-multi">
              <input
                type="checkbox"
                checked={reducedEffects}
                onChange={(e) => {
                  const next = e.target.checked;
                  setReducedEffects(next);
                  save("appearance", { reduced_effects: next }, next ? "Lightweight UI enabled." : "Lightweight UI disabled.");
                }}
              />
              <span className="switch-text">
                <span>Lightweight UI</span>
                <span className="dim small">Pause decorative animations and backdrop blur to cut GPU/CPU usage.</span>
              </span>
            </label>
            <Note k="appearance" />
          </section>

          <section className="card">
            <h2>{tr("Tray & Window")}</h2>
            <p className="dim small">
              Control how JARVIS behaves when closed, minimized, or launched. Press <kbd className="kbd-chip">Ctrl+Alt+J</kbd> anytime to show or hide JARVIS.
            </p>
            <label className="switch switch-multi">
              <input
                type="checkbox"
                checked={!!s.close_to_tray}
                disabled={busy}
                onChange={(e) =>
                  saveTrayPref(
                    "close_to_tray",
                    e.target.checked,
                    e.target.checked ? "Closing the window now hides JARVIS to the system tray." : "Closing the window will exit JARVIS.",
                  )
                }
              />
              <span className="switch-text">
                <span>Close button hides to system tray</span>
                <span className="dim small">Keep JARVIS alive in the tray instead of exiting on close.</span>
              </span>
            </label>
            <label className="switch switch-multi">
              <input
                type="checkbox"
                checked={!!s.minimize_to_tray}
                disabled={busy}
                onChange={(e) =>
                  saveTrayPref(
                    "minimize_to_tray",
                    e.target.checked,
                    e.target.checked ? "Minimizing hides JARVIS to the system tray." : "Minimizing keeps JARVIS on the taskbar.",
                  )
                }
              />
              <span className="switch-text">
                <span>Minimize to system tray</span>
                <span className="dim small">Move the window out of the taskbar when minimized.</span>
              </span>
            </label>
            <label className="switch switch-multi">
              <input
                type="checkbox"
                checked={!!s.start_minimized}
                disabled={busy}
                onChange={(e) =>
                  saveTrayPref(
                    "start_minimized",
                    e.target.checked,
                    e.target.checked ? "JARVIS will start hidden in the system tray on next launch." : "JARVIS will open its window on startup.",
                  )
                }
              />
              <span className="switch-text">
                <span>Start minimized to tray</span>
                <span className="dim small">Launch quietly in the background until woken or summoned.</span>
              </span>
            </label>
            <Note k="tray" />
          </section>

          <section className="card">
            <h2>{tr("Language")}</h2>
            <p className="dim small">
              {tr("The interface, JARVIS's replies and the offline voice.")} Defaults to English across chat and Gemini Live; Hindi voice also supports Gemini Live natively.
            </p>
            <div className="chips">
              {LANGS.map((l) => (
                <button key={l.id} className={(s.language ?? "en") === l.id ? "on" : ""} disabled={busy}
                  onClick={() => { setLang(l.id); save("language", { language: l.id }, l.id === "hi" ? "JARVIS अब हिन्दी में बात करेगा।" : "JARVIS speaks English now."); }}>
                  {l.label}
                </button>
              ))}
            </div>
            <Note k="language" />
          </section>

          <section className="card">
            <h2>{tr("Identity")}</h2>
            <p className="dim small">How JARVIS refers to you in conversation and voice greetings.</p>
            <div className="grid2">
              <label>
                <span>{tr("Your name")}</span>
                <input value={name} maxLength={80} onChange={(e) => setName(e.target.value)} />
              </label>
              <label>
                <span>{tr("Form of address")}</span>
                <input value={address} maxLength={40} placeholder="sir" onChange={(e) => setAddress(e.target.value)} />
              </label>
            </div>
            <div className="field-row">
              <button
                disabled={busy || (name === s.user_name && address === s.address)}
                onClick={() => save("profile", { user_name: name.trim(), address: address.trim() || "sir" }, "Saved.")}
              >
                {tr("Save")}
              </button>
            </div>
            <Note k="profile" />
          </section>

          <section className="card">
            <h2>{tr("Proactive behavior")}</h2>
            <p className="dim small">Control when JARVIS speaks up or checks back in automatically.</p>
            <label className="switch switch-multi">
              <input
                type="checkbox"
                checked={s.proactive_alerts}
                disabled={busy}
                onChange={(e) =>
                  save("proactive", { proactive_alerts: e.target.checked },
                    e.target.checked ? "JARVIS will speak up about low battery, a full drive or sustained overload." : "Proactive alerts are off.")
                }
              />
              <span className="switch-text">
                <span>Speak up proactively</span>
                <span className="dim small">Warn about low battery, full drives, or sustained CPU/memory overload.</span>
              </span>
            </label>
            <label className="switch switch-multi">
              <input
                type="checkbox"
                checked={s.presence_greetings ?? true}
                disabled={busy}
                onChange={(e) =>
                  save("proactive", { presence_greetings: e.target.checked },
                    e.target.checked ? "JARVIS will welcome you back after you've been away." : "No welcome back.")
                }
              />
              <span className="switch-text">
                <span>Welcome me back after I've been away</span>
                <span className="dim small">Uses local input idle time and screen lock only.</span>
              </span>
            </label>
            <label className="switch switch-multi">
              <input
                type="checkbox"
                checked={s.followups ?? true}
                disabled={busy}
                onChange={(e) =>
                  save("proactive", { followups: e.target.checked },
                    e.target.checked ? "JARVIS may follow up on a conversation left hanging (at most 3 times an hour)." : "No follow-ups.")
                }
              />
              <span className="switch-text">
                <span>Keep conversations going</span>
                <span className="dim small">Follow up on an open question or unfinished thread, at most 3 times an hour.</span>
              </span>
            </label>
            <Note k="proactive" />
          </section>

          <section className="card">
            <div className="card-head">
              <h2>Email (Gmail)</h2>
              <span className={`badge ${s.gmail_address && s.has_gmail_app_password ? "ok" : ""}`}>
                {s.gmail_address && s.has_gmail_app_password ? "Configured" : "Optional"}
              </span>
            </div>
            <p className="dim small">
              Send directly over Gmail SMTP and verify Sent mail via IMAP using a 16-character Google App Password (encrypted with Windows DPAPI). Without it, JARVIS opens a single pre-filled Gmail draft in your browser instead of sending.
            </p>
            <div className="grid2">
              <label>
                <span>Gmail address</span>
                <input
                  type="email"
                  autoComplete="off"
                  spellCheck={false}
                  placeholder="you@gmail.com"
                  value={gmailAddress}
                  onChange={(e) => setGmailAddress(e.target.value)}
                />
              </label>
              <label>
                <span>Google App Password</span>
                <input
                  type="password"
                  autoComplete="off"
                  spellCheck={false}
                  placeholder={s.has_gmail_app_password ? `Saved (${s.gmail_app_password_hint || "••••"}). Paste to replace.` : "16-character App Password"}
                  value={gmailPassword}
                  onChange={(e) => setGmailPassword(e.target.value)}
                />
              </label>
            </div>
            <div className="field-row">
              <button
                disabled={busy || emailBusy || (!gmailAddress.trim() && !s.gmail_address)}
                onClick={async () => {
                  const update: SettingsUpdate = { gmail_address: gmailAddress.trim() };
                  if (gmailPassword.trim()) update.gmail_app_password = gmailPassword.trim();
                  await save("email", update, "Saved Gmail settings.");
                  setGmailPassword("");
                }}
              >
                {tr("Save")}
              </button>
              <button
                className="ghost"
                disabled={busy || emailBusy || (!gmailAddress.trim() && !s.gmail_address)}
                onClick={async () => {
                  if (!conn) return;
                  setEmailBusy(true);
                  note("email", null);
                  try {
                    const res = await testEmail(conn, {
                      gmail_address: gmailAddress.trim() || undefined,
                      gmail_app_password: gmailPassword.trim() || undefined,
                    });
                    if (res.ok) {
                      note("email", {
                        tone: "ok",
                        text: `Connected to ${res.address} (SMTP & IMAP${res.sent_folder ? ` · ${res.sent_folder}` : ""}).`,
                      });
                    } else {
                      note("email", { tone: "bad", text: res.error || "Gmail connection test failed." });
                    }
                  } catch (e) {
                    note("email", { tone: "bad", text: e instanceof ApiError ? e.message : String(e) });
                  } finally {
                    setEmailBusy(false);
                  }
                }}
              >
                {emailBusy ? "Testing…" : "Test connection"}
              </button>
              {s.has_gmail_app_password && (
                <button
                  className="ghost"
                  disabled={busy || emailBusy}
                  onClick={async () => {
                    await save("email", { gmail_app_password: "" }, "Cleared saved Gmail App Password.");
                    setGmailPassword("");
                  }}
                >
                  Clear password
                </button>
              )}
            </div>
            <Note k="email" />
          </section>

          <section className="card">
            <div className="card-head">
              <h2>App Updates</h2>
              <span className={`badge ${updateState?.status === "available" || updateState?.status === "up_to_date" ? "ok" : ""}`}>
                v{appVersion} · {health?.build_sha ?? __JARVIS_BUILD_SHA__}
              </span>
            </div>
            <p className="dim small">
              Signed releases are checked from GitHub Releases and verified with Ed25519 before upgrading.
            </p>
            <div className="field-row">
              <button
                disabled={checkingUpdate || updateBusy !== null}
                onClick={async () => {
                  setCheckingUpdate(true);
                  setUpdateErr(null);
                  try {
                    const res = await checkForAppUpdate();
                    setUpdateState(res);
                    if (res.status === "error") setUpdateErr(res.message);
                  } finally {
                    setCheckingUpdate(false);
                  }
                }}
              >
                {checkingUpdate ? "Checking…" : "Check for updates"}
              </button>
              {updateState?.status === "available" && (
                <button
                  disabled={checkingUpdate || updateBusy !== null}
                  onClick={async () => {
                    setUpdateErr(null);
                    setUpdatePct(0);
                    setUpdateBusy("download");
                    try {
                      await downloadAndInstallUpdate(updateState.update, (pct) => {
                        setUpdatePct(pct);
                        if (pct >= 100) setUpdateBusy("install");
                      });
                    } catch (e) {
                      setUpdateErr(e instanceof Error ? e.message : String(e || "Update install failed."));
                      setUpdateBusy(null);
                    }
                  }}
                >
                  {updateBusy === "download"
                    ? `Downloading… ${updatePct}%`
                    : updateBusy === "install"
                      ? "Installing…"
                      : `Download & Install v${updateState.version}`}
                </button>
              )}
            </div>
            {updateBusy === "download" && (
              <div className="update-progress">
                <progress className="progress-bar" max={100} value={updatePct} />
              </div>
            )}
            {updateState?.status === "up_to_date" && (
              <p className="ok small update-note">You are running the latest version (v{appVersion}).</p>
            )}
            {updateState?.status === "dev_mode" && (
              <p className="dim small update-note">{updateState.message}</p>
            )}
            {updateState?.status === "available" && (
              <div className="update-note">
                <p className="ok small">
                  Update available: <strong>v{updateState.version}</strong>
                  {updateState.date ? ` (${updateState.date.slice(0, 10)})` : ""}
                </p>
                {updateState.body && (
                  <p className="dim small update-changelog">
                    {updateState.body.length > 400 ? `${updateState.body.slice(0, 400)}…` : updateState.body}
                  </p>
                )}
              </div>
            )}
            {updateErr && (
              <p className="bad small update-note">{updateErr}</p>
            )}
          </section>
          </>
        )}
        {tab === "backup" && <BackupCard conn={conn} />}
        {tab === "developers" && <DeveloperCard conn={conn} />}
        {tab === "ai" && (
          <>
          <section className="card provider-card">
            <h2>AI provider</h2>
            <p className="dim small">Bring your own key. Keys are encrypted with Windows DPAPI and never leave this PC except to call the provider.</p>
            <div className="providers" role="radiogroup" aria-label="AI provider">
              {shown.map((p) => (
                <button
                  key={p.id}
                  role="radio"
                  aria-checked={p.id === s.provider}
                  className={`prov ${p.id === s.provider ? "on" : ""} ${p.featured ? "featured" : ""}`}
                  disabled={busy}
                  onClick={() => (p.id === "gateway" ? pickGateway() : p.id !== s.provider && save("provider", { provider: p.id }, `Switched to ${p.name}.`, true))}
                >
                  <span>
                    {p.featured && <StarIcon size={12} className="star" />}
                    {p.name}
                    {p.badge && <em className="badge accent">{p.badge}</em>}
                  </span>
                  {s.providers_with_keys.includes(p.id) && <span className="status-dot on" title="Key saved" aria-label="Key saved" />}
                </button>
              ))}
            </div>
            {hidden.length > 0 && (
              <details className="more-providers">
                <summary>More providers</summary>
                <div className="more-providers-body">
                  <GlassSelect
                    ariaLabel="Other AI providers"
                    value=""
                    placeholder="Choose another provider…"
                    disabled={busy}
                    options={hidden.map((p) => ({ value: p.id, label: p.name }))}
                    onChange={(val) => {
                      const p = presets.find((x) => x.id === val);
                      if (p) save("provider", { provider: p.id }, `Switched to ${p.name}. Paste its key below.`, true);
                    }}
                  />
                </div>
              </details>
            )}
            <p className="dim small">{preset.key_hint}</p>

            {showBaseUrl && (
              <label>
                <span>Base URL</span>
                <input value={baseUrl} spellCheck={false} placeholder="https://…/v1" onChange={(e) => setBaseUrl(e.target.value)} />
              </label>
            )}
            <div className="field-row">
              {showKey && (
                <input
                  type="password"
                  autoComplete="off"
                  spellCheck={false}
                  placeholder={
                    s.has_api_key
                      ? `Key saved (${s.api_key_hint}). Paste a new one to replace it.`
                      : preset.needs_key
                        ? `Paste your ${preset.name} API key`
                        : "API key (if the server needs one)"
                  }
                  value={key}
                  onChange={(e) => setKey(e.target.value)}
                  aria-label={`${preset.name} API key`}
                />
              )}
              <button
                disabled={!canConnect}
                onClick={async () => {
                  if (preset.id === "kiro") {
                    // Kiro: install agent profile + set defaultAgent, then switch provider
                    setBusy(true);
                    try {
                      await kiroConnect(conn);
                      await save("provider", { provider: "kiro" }, "Connected to Kiro (Amazon Q via ACP).", true);
                      kiroStatus(conn).then(setKiroInfo).catch(() => {});
                    } catch (e) {
                      note("provider", { tone: "bad", text: e instanceof ApiError ? e.message : String(e) });
                    } finally {
                      setBusy(false);
                    }
                    return;
                  }
                  const body: SettingsUpdate = { provider: preset.id };
                  if (key.trim()) body.api_key = key.trim();
                  if (showBaseUrl) body.base_url = baseUrl.trim();
                  save("provider", body, `Connected to ${preset.name}.`, true);
                }}
              >
                {busy ? "Connecting…" : "Connect"}
              </button>
              {s.has_api_key && (
                <button className="ghost" disabled={busy} onClick={() => save("provider", { api_key: "" }, "Key removed.", true)}>
                  Remove key
                </button>
              )}
            </div>
            {isKiro && kiroInfo ? (
              <div className="kiro-status small">
                <p className={`status-line ${kiroInfo.logged_in && kiroInfo.lockdown_active ? "ok" : "dim"}`}>
                  <span className={`status-dot ${kiroInfo.logged_in ? "on" : "off"}`} aria-hidden="true" />
                  <span>
                    {kiroInfo.logged_in ? kiroInfo.account : "Not signed in to Kiro CLI — run kiro-cli login"}
                    {kiroInfo.lockdown_active ? " · lockdown active" : ""}
                  </span>
                </p>
                {s.provider === "kiro" && (
                  <button className="ghost small-btn" disabled={busy} onClick={async () => {
                    setBusy(true);
                    try { await kiroDisconnect(conn); await save("provider", { provider: "gemini" }, "Disconnected from Kiro.", true); }
                    catch (e) { note("provider", { tone: "bad", text: String(e) }); }
                    finally { setBusy(false); }
                  }}>Disconnect Kiro</button>
                )}
              </div>
            ) : (
              <p className={`status-line small ${connected ? "ok" : "dim"}`}>
                <span className={`status-dot ${connected ? "on" : "off"}`} aria-hidden="true" />
                <span>{connected ? `Connected · ${s.chat_model}` : "Not connected yet"}</span>
              </p>
            )}
            <Note k="provider" />
          </section>
          <section className="card">
            <h2>Models</h2>
            <p className="dim small">Choose smart routing, Gemini tier filtering, and your active chat or memory models.</p>
            <label className="switch switch-multi">
              <input
                type="checkbox"
                checked={s.smart_routing ?? true}
                disabled={busy}
                onChange={(e) =>
                  save(
                    "model",
                    { smart_routing: e.target.checked },
                    e.target.checked
                      ? "Smart workload routing enabled (Auto: Gemini + Kiro)."
                      : "Smart workload routing is off; using your pinned provider.",
                  )
                }
              />
              <span className="switch-text">
                <span>Smart workload routing</span>
                <span className="dim small">
                  Automatically send coding, debugging, and repo tasks to Kiro, while keeping general chat, PC actions, and Live voice on Gemini (with automatic failover).
                </span>
              </span>
            </label>
            {(s.provider === "gemini" || s.providers_with_keys.includes("gemini")) && (
              <label className="switch switch-multi">
                <input
                  type="checkbox"
                  checked={s.gemini_free_tier_only ?? true}
                  disabled={busy}
                  onChange={(e) =>
                    save(
                      "model",
                      { gemini_free_tier_only: e.target.checked },
                      e.target.checked
                        ? "Filtered Gemini models to verified Free-Tier chat models."
                        : "Unlocked all available Gemini chat models (billing may apply to paid tiers).",
                      true,
                    )
                  }
                />
                <span className="switch-text">
                  <span>Free-tier Gemini models only</span>
                  <span className="dim small">
                    Hide paid-only, deprecated, and incompatible preview models so only working Free-Tier Gemini models appear.
                  </span>
                </span>
              </label>
            )}
            {(isKiro || kiroInfo?.installed || kiroInfo?.lockdown_active) && (
              <div className="field-block kiro-model-field">
                <div className="field-head">
                  <span className="field-label">Kiro coding model</span>
                  <button
                    type="button"
                    className="ghost small-btn icon-btn"
                    disabled={loadingKiroModels || busy}
                    onClick={() => void refreshKiroModels()}
                    title="Refresh Kiro models"
                    aria-label="Refresh Kiro models"
                  >
                    <RefreshIcon size={12} />
                    <span>{loadingKiroModels ? "Refreshing…" : "Refresh"}</span>
                  </button>
                </div>
                <GlassSelect
                  ariaLabel="Kiro coding model"
                  value={s.kiro_model ?? "auto"}
                  disabled={busy || loadingKiroModels}
                  options={(kiroModels && kiroModels.length > 0
                    ? kiroModels
                    : [{ id: "auto", name: "Auto (Recommended — Free Tier)", credits: "1.00x credits" }]
                  ).map((m) => ({
                    value: m.id,
                    label: m.name,
                    hint: [m.credits, m.description].filter(Boolean).join(" · ") || undefined,
                  }))}
                  onChange={(val) =>
                    save(
                      "model",
                      { kiro_model: val },
                      val === "auto"
                        ? "Kiro coding model set to Auto (Free Tier)."
                        : `Kiro coding model set to ${val}.`,
                    )
                  }
                />
              </div>
            )}
            {!models || (isKiro && models.chat.length === 0) ? (
              <p className="dim small">
                {loadingModels
                  ? "Loading models…"
                  : isKiro
                    ? "Save a Google Gemini key too to choose a Gemini model for general chat and Auto: Gemini + Kiro routing."
                    : "Connect a provider first. The list comes from what your account can access."}
              </p>
            ) : (
              <div className="grid2">
                <label>
                  <span>{isKiro ? "Gemini fallback / general model" : "Chat model"}</span>
                  <GlassSelect
                    ariaLabel="Chat model"
                    value={isKiro ? "" : s.chat_model}
                    disabled={busy}
                    placeholder="Choose…"
                    options={models.chat.map((m) => ({
                      value: m.name,
                      label: m.display_name || m.name,
                      hint: m.display_name && m.display_name !== m.name ? m.name : undefined,
                    }))}
                    onChange={(val) =>
                      save(
                        "model",
                        isKiro ? { provider: "gemini", chat_model: val, smart_routing: false } : { chat_model: val },
                        `Chat model set to ${val}.`,
                      )
                    }
                  />
                </label>
                {preset.embeddings ? (
                  <label>
                    <span>Memory search</span>
                    <GlassSelect
                      ariaLabel="Memory search"
                      value={s.embed_model}
                      disabled={busy}
                      options={[
                        { value: "", label: "Keyword search (no embeddings)" },
                        ...models.embed.map((m) => ({ value: m.name, label: `Semantic · ${m.name}` })),
                      ]}
                      onChange={(val) =>
                        save("model", { embed_model: val }, val ? `Embedding model set to ${val}.` : "Memory will use keyword search.")
                      }
                    />
                  </label>
                ) : (
                  <label>
                    <span>Semantic memory fallback</span>
                    <GlassSelect
                      ariaLabel="Semantic memory fallback"
                      value={s.embed_provider ?? ""}
                      disabled={busy}
                      options={[
                        { value: "", label: "Auto / keyword search" },
                        ...presets
                          .filter((p) => p.embeddings && p.id !== "ollama")
                          .map((p) => ({
                            value: p.id,
                            label: `${p.name}${s.providers_with_keys.includes(p.id) ? " (key saved)" : ""}`,
                          })),
                      ]}
                      onChange={(val) =>
                        save(
                          "model",
                          { embed_provider: val },
                          val
                            ? `Semantic memory uses ${val} embeddings (when a key is saved).`
                            : "Semantic memory will auto-detect a saved key or use keyword search.",
                        )
                      }
                    />
                  </label>
                )}
              </div>
            )}
            <Note k="model" />
          </section>
          </>
        )}
        {tab === "voice" && (
          <>
          <section className="card">
            <h2 className="card-title-row"><WaveformIcon size={16} /><span>Voice engine &amp; audio</span></h2>
            <p className="dim small">
              Real-time speech-to-speech over Gemini Live requires no local voice downloads. Switch to Offline for local Whisper + Piper voice.
            </p>
            <div className="chips" role="radiogroup" aria-label="Voice engine">
              {(["live", "local"] as const).map((m) => (
                <button
                  key={m}
                  role="radio"
                  aria-checked={voiceMode === m}
                  className={voiceMode === m ? "on" : ""}
                  disabled={voiceBusy}
                  onClick={async () => {
                    if (!conn || voiceBusy) return;
                    setVoiceBusy(true);
                    note("voice", null);
                    try {
                      await setVoiceMode(conn, m);
                      setS({ ...s, voice_mode: m });
                      getVoice(conn).then(setVoiceStatus).catch(() => {});
                      getWakeStatus(conn).then(setWakeStatus).catch(() => {});
                      note("voice", { tone: "ok", text: m === "live" ? "Live: natural speech-to-speech with Gemini (needs internet and your Gemini key)." : "Offline: Whisper listens and Piper speaks, all on this PC." });
                    } catch (e) {
                      note("voice", { tone: "bad", text: (e as Error).message });
                    } finally {
                      setVoiceBusy(false);
                    }
                  }}
                >
                  {m === "live" ? "Live (Gemini)" : "Offline"}
                </button>
              ))}
            </div>

            <label className="switch switch-multi">
              <input
                type="checkbox"
                checked={s.startup_briefing}
                disabled={busy}
                onChange={(e) =>
                  save("voice", { startup_briefing: e.target.checked },
                    e.target.checked ? "JARVIS will brief you out loud each time it starts." : "Start-up briefing is off.")
                }
              />
              <span className="switch-text">
                <span>Start-up briefing</span>
                <span className="dim small">Spoken summary of system health, open apps, and processes when JARVIS opens.</span>
              </span>
            </label>

            <label>
              <span>Interruption mode (barge-in)</span>
              <GlassSelect
                ariaLabel="Interruption mode"
                value={s.barge_in_mode ?? (s.voice_barge_in === false ? "manual" : "auto")}
                disabled={busy}
                options={[
                  { value: "auto", label: "Auto (Recommended)" },
                  { value: "sensitive", label: "Headphones (Sensitive)" },
                  { value: "conservative", label: "Speakers (Conservative)" },
                  { value: "manual", label: "Manual Only (Tap / Stop)" },
                ]}
                onChange={(val) => {
                  const mode = val as "auto" | "sensitive" | "conservative" | "manual";
                  const msg =
                    mode === "auto"
                      ? "Auto interruption: calibrates headset vs. laptop speaker coupling automatically."
                      : mode === "sensitive"
                        ? "Headphones (Sensitive): fast low-threshold interruption while JARVIS speaks."
                        : mode === "conservative"
                          ? "Speakers (Conservative): strict laptop-speaker rejection to prevent self-interruption."
                          : "Manual only: wait for JARVIS to finish or tap Stop to interrupt.";
                  save("voice", { barge_in_mode: mode, voice_barge_in: mode !== "manual" }, msg);
                }}
              />
            </label>
            <p className="dim small">
              {(s.barge_in_mode ?? (s.voice_barge_in === false ? "manual" : "auto")) === "conservative"
                ? "Strict speaker bleed protection during playback; zero self-interruption even at high laptop volume."
                : (s.barge_in_mode ?? "auto") === "sensitive"
                  ? "Optimized for headsets: interrupts quickly (~100 ms) when you start speaking."
                  : (s.barge_in_mode ?? (s.voice_barge_in === false ? "manual" : "auto")) === "manual"
                    ? "Automatic voice interruption disabled; mic stays gated while JARVIS speaks."
                    : "Calibrates speaker-to-mic coupling on each reply (~300 ms onset) to pick headphones or speaker protection automatically."}
            </p>
            <label>
              <span>Live idle auto-sleep</span>
              <GlassSelect
                ariaLabel="Live idle auto-sleep"
                value={String(s.live_idle_timeout_s ?? 120)}
                disabled={busy}
                options={[
                  ...(!["60", "120", "300", "900"].includes(String(s.live_idle_timeout_s ?? 120))
                    ? [{ value: String(s.live_idle_timeout_s), label: `${s.live_idle_timeout_s}s (custom)` }]
                    : []),
                  { value: "60", label: "60s" },
                  { value: "120", label: "2 min (Recommended)" },
                  { value: "300", label: "5 min" },
                  { value: "900", label: "15 min" },
                ]}
                onChange={(val) => {
                  const secs = Number(val) || 120;
                  const label = secs < 120 ? `${secs}s` : `${Math.round(secs / 60)} min`;
                  save("voice", { live_idle_timeout_s: secs }, `Live voice will auto-sleep after ${label} of silence.`);
                }}
              />
            </label>
            <p className="dim small">
              Ends the Gemini Live session automatically after quiet inactivity while not speaking or running a tool.
            </p>
            <div className="card-head device-head">
              <h3>Audio devices</h3>
              <button type="button" className="ghost small-btn icon-btn" onClick={loadDevices}>
                <RefreshIcon size={13} />
                <span>Refresh devices</span>
              </button>
            </div>
            <div className="grid2">
              <label>
                <span>Microphone input</span>
                <GlassSelect
                  ariaLabel="Microphone input"
                  value={s.audio_input_device ?? ""}
                  disabled={busy}
                  options={[
                    { value: "", label: "System default microphone" },
                    ...(s.audio_input_device && !(devices?.inputs ?? []).includes(s.audio_input_device)
                      ? [{ value: s.audio_input_device, label: `${s.audio_input_device} (saved)` }]
                      : []),
                    ...(devices?.inputs ?? []).map((n) => ({ value: n, label: n })),
                  ]}
                  onChange={(val) =>
                    save(
                      "voice",
                      { audio_input_device: val },
                      val ? `Microphone set to ${val}.` : "Using system default microphone.",
                    )
                  }
                />
              </label>
              <label>
                <span>Speaker output</span>
                <GlassSelect
                  ariaLabel="Speaker output"
                  value={s.audio_output_device ?? ""}
                  disabled={busy}
                  options={[
                    { value: "", label: "System default speaker" },
                    ...(s.audio_output_device && !(devices?.outputs ?? []).includes(s.audio_output_device)
                      ? [{ value: s.audio_output_device, label: `${s.audio_output_device} (saved)` }]
                      : []),
                    ...(devices?.outputs ?? []).map((n) => ({ value: n, label: n })),
                  ]}
                  onChange={(val) =>
                    save(
                      "voice",
                      { audio_output_device: val },
                      val ? `Speaker set to ${val}.` : "Using system default speaker.",
                    )
                  }
                />
              </label>
            </div>
            <Note k="voice" />
          </section>

          {voiceMode === "live" && (() => {
            const wake = wakeBadgeInfo(s, voice, wakeStatus, wakeDownloading);
            const micErr = s.wake_word_enabled ? (wakeStatus ? (wakeStatus.mic_error ?? "") : (voice?.mic_error ?? "")) : "";
            const wakeErr = wakeStatus?.error || voice?.wake_error || micErr;
            const wakeMissing = wakeStatus?.missing ?? voice?.wake_missing ?? [];
            const thresholdVal = Number(s.wake_word_threshold ?? 0.35).toFixed(2);
            const verifierEnrolled = !!(wakeStatus?.verifier_enrolled ?? voice?.verifier_enrolled);
            const verifierSamples = wakeStatus?.verifier_samples ?? voice?.verifier_samples ?? 0;
            return (
              <section className="card">
                <div className="card-head">
                  <h2>“Hey JARVIS” Wake Word</h2>
                  <span className={`badge ${wake.tone}`}>{wake.text}</span>
                </div>
                <p className="dim small">
                  Runs a lightweight offline ONNX detector (~5 MB) locally so saying “Hey JARVIS” starts a Gemini Live call even while hidden in the tray, without streaming idle audio.
                </p>
                {wakeErr && <p className="bad small">{wakeErr}</p>}
                {wake.installed === false && (
                  <div className="field-row">
                    <button disabled={wake.downloadingNow} onClick={downloadWake}>
                      {wake.downloadingNow ? "Downloading…" : "Download wake models (~5 MB)"}
                    </button>
                    {wakeMissing.length > 0 && (
                      <span className="dim small">Missing: {wakeMissing.join(", ")}</span>
                    )}
                  </div>
                )}
                <label className="switch">
                  <input
                    type="checkbox"
                    checked={!!s.wake_word_enabled}
                    disabled={busy || wake.downloadingNow || wake.installed !== true}
                    onChange={async (e) => {
                      const on = e.target.checked;
                      setS({ ...s, wake_word_enabled: on });
                      await save("wake", { wake_word_enabled: on }, on ? "Hey JARVIS wake word enabled." : "Hey JARVIS wake word disabled.");
                      getWakeStatus(conn!).then(setWakeStatus).catch(() => {});
                      if (on) {
                        window.setTimeout(() => {
                          getWakeStatus(conn!).then(setWakeStatus).catch(() => {});
                        }, 350);
                      }
                    }}
                  />
                  <span>Enable “Hey JARVIS” wake word</span>
                </label>
                <label htmlFor="wake-threshold">
                  <span>Wake sensitivity</span>
                  <GlassSelect
                    id="wake-threshold"
                    ariaLabel="Wake sensitivity"
                    value={thresholdVal}
                    disabled={busy || wake.downloadingNow}
                    options={[
                      { value: "0.25", label: "Extra sensitive (0.25)" },
                      { value: "0.35", label: "Sensitive (0.35 — Recommended)" },
                      { value: "0.50", label: "Balanced (0.50)" },
                      { value: "0.65", label: "Strict (0.65)" },
                      ...(!["0.25", "0.35", "0.50", "0.65"].includes(thresholdVal)
                        ? [{ value: thresholdVal, label: `${thresholdVal} (custom)` }]
                        : []),
                    ]}
                    onChange={async (val) => {
                      const num = parseFloat(val);
                      setS({ ...s, wake_word_threshold: num });
                      await save("wake", { wake_word_threshold: num }, "Wake word sensitivity updated.");
                      getWakeStatus(conn!).then(setWakeStatus).catch(() => {});
                    }}
                  />
                </label>
                <p className="dim small">
                  Lower values trigger more easily on softer wakes; higher values reduce false triggers in noisy rooms.
                </p>
                {wake.installed === true && (
                  <div className="enroll">
                    <div className="enroll-head">
                      <strong>Personal Voice Match</strong>
                      {verifierEnrolled && !wakeTraining && <span className="badge ok">Voice Match active</span>}
                      {wakeTraining && <span className="badge">Sample {Math.min(wakeEnrollCount + 1, 5)} of 5</span>}
                    </div>
                    {wakeTraining ? (
                      <>
                        <p className="dim small">
                          {wakeRecording
                            ? "Listening… say 'Hey JARVIS' naturally"
                            : "Record 5 casual samples of your voice saying “Hey JARVIS” so subtle spoken wakes trigger easily while background noise is ignored."}
                        </p>
                        <div className="field-row">
                          <button disabled={wakeRecording || wakeEnrollBusy} onClick={captureWakeSample}>
                            {wakeRecording ? "Listening…" : wakeEnrollBusy ? "Saving…" : "Record sample (2s)"}
                          </button>
                          <button
                            className="ghost"
                            disabled={wakeRecording || wakeEnrollBusy}
                            onClick={() => { setWakeTraining(false); note("wake", null); }}
                          >
                            Cancel
                          </button>
                        </div>
                      </>
                    ) : verifierEnrolled ? (
                      <>
                        <p className="dim small">
                          Trained on {verifierSamples} sample{verifierSamples === 1 ? "" : "s"} of your natural voice for two-stage wake verification.
                        </p>
                        <div className="field-row">
                          <button
                            disabled={wakeRecording || wakeEnrollBusy}
                            onClick={() => { note("wake", null); setWakeEnrollCount(0); setWakeTraining(true); }}
                          >
                            Re-train
                          </button>
                          <button className="ghost" disabled={wakeRecording || wakeEnrollBusy} onClick={resetWakeEnrollment}>
                            Reset
                          </button>
                        </div>
                      </>
                    ) : (
                      <>
                        <p className="dim small">
                          Optional two-stage personal voice verification: tune “Hey JARVIS” to your natural voice so softer wakes work reliably.
                        </p>
                        <div className="field-row">
                          <button
                            disabled={wakeRecording || wakeEnrollBusy}
                            onClick={() => {
                              note("wake", null);
                              setWakeEnrollCount(wakeStatus?.pending_samples ?? voice?.pending_samples ?? 0);
                              setWakeTraining(true);
                            }}
                          >
                            Train my voice (5 samples)
                          </button>
                        </div>
                      </>
                    )}
                  </div>
                )}
                <Note k="wake" />
              </section>
            );
          })()}

          {voiceMode === "local" && (
            <section className="card">
              <div className="card-head">
                <h2 className="card-title-row"><MicIcon size={15} /><span>Offline voice &amp; wake word</span></h2>
                <span className={`badge ${voice?.ready ? "ok" : "warn"}`}>
                  {!voice ? "Checking" : voice.ready ? "Installed" : "Missing files"}
                </span>
              </div>
              <label className="switch switch-multi">
                <input
                  type="checkbox"
                  checked={!!voice?.enabled}
                  disabled={voiceBusy || !voice}
                  onChange={(e) => toggleOfflineVoice(e.target.checked)}
                />
                <span className="switch-text">
                  <span>Wake when I say “Jarvis” (e.g. “Jarvis, open Spotify”), then answer out loud</span>
                </span>
              </label>
              <p className="dim small">
                {!voice
                  ? "Checking offline voice…"
                  : voice.ready
                    ? `Offline mode runs on this PC: openWakeWord hears “Hey JARVIS”, ${voice.asr?.startsWith("NVIDIA") ? "NVIDIA Parakeet" : "Whisper"} transcribes speech, Piper speaks.`
                    : `Offline voice files still missing: ${voice.missing.join(", ") || "models not unpacked yet"}.`}
              </p>
              {voice?.speaker_model && (
                <div className="enroll">
                  <div className="enroll-head">
                    <strong>Only my voice</strong>
                    <span className={`badge ${voice.voiceprint ? "ok" : ""}`}>{voice.voiceprint ? "On" : "Not set up"}</span>
                  </div>
                  {enrolling > 0 ? (
                    <blockquote className="enroll-read">
                      <span className="enroll-count">{enrolling}s · read this aloud, normally, close to the mic</span>
                      The quick brown fox jumps over the lazy dog. I am setting up my assistant so that it listens to me and
                      nobody else. Today I might ask it to check the weather, play some music, read my messages or open a file
                      on my computer. One, two, three, four, five, six, seven, eight, nine, ten.
                    </blockquote>
                  ) : (
                    <p className="dim small">
                      {voice.voiceprint
                        ? "JARVIS answers only your voice: other people, the TV and background talk are ignored, even if they say “Jarvis”."
                        : "Teach JARVIS your voice (15 seconds of reading aloud) so it ignores everyone else. Stays on this PC."}
                    </p>
                  )}
                  <div className="field-row">
                    <button disabled={enrolling > 0 || voiceBusy} onClick={teachVoice}>
                      {enrolling > 0 ? "Listening…" : voice.voiceprint ? "Re-teach my voice" : "Teach JARVIS my voice"}
                    </button>
                    {voice.voiceprint && enrolling === 0 && (
                      <button className="ghost" onClick={forget}>Forget</button>
                    )}
                  </div>
                </div>
              )}
              <Note k="offline_voice" />
            </section>
          )}
          </>
        )}
        {tab === "permissions" && (
          <PermissionsCard
            conn={conn}
            fullControl={!!s.full_control}
            autonomyLevel={s.autonomy_level ?? "standard"}
            onChanged={() => { onChanged(); load(); }}
          />
        )}
        {tab === "system" && <SystemCard conn={conn} />}
        <footer className="settings-footer dim small">
          Build {health?.build_sha ?? __JARVIS_BUILD_SHA__} · {health?.build_time ?? __JARVIS_BUILD_TIME__}
          {health ? (health.frozen ? " · Release" : " · Dev") : ""}
          {health?.build_sha && health.build_sha !== __JARVIS_BUILD_SHA__ ? ` (UI ${__JARVIS_BUILD_SHA__})` : ""}
        </footer>
      </div>
    </div>
  );
}
