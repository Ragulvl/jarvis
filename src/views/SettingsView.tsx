import { useCallback, useEffect, useState } from "react";
import PermissionsCard from "./PermissionsCard";
import SystemCard from "./SystemCard";
import BackupCard from "./BackupCard";
import DeveloperCard from "./DeveloperCard";
import { LANGS, setLang, t as tr } from "../i18n";
import { THEMES, setReducedEffects, setTheme, useReducedEffects, useTheme } from "../theme";
import { ApiError, BackendHealthInfo, KiroStatus, ModelInfo, ProviderPreset, Settings, SettingsUpdate, VoiceDevices, VoiceStatus, WakeWordStatus, clearWakeEnrollment, downloadWakeModels, enrollVoice, finishWakeEnrollment, forgetVoice, getHealth, getModels, getProviders, getSettings, getVoice, getVoiceDevices, getWakeStatus, kiroConnect, kiroDisconnect, kiroStatus, putSettings, recordWakeSample, setVoice, setVoiceMode, startGateway, testEmail } from "../api";
import { UpdateCheckResult, checkForAppUpdate, downloadAndInstallUpdate, getLastUpdateCheck, subscribeUpdateCheck } from "../updater";
import { MicIcon, RefreshIcon, StarIcon, WaveformIcon } from "../components/Icons";
import { Connection, syncShellPrefs } from "../shell";

type Note = { tone: "ok" | "bad"; text: string } | null;
type Tab = "general" | "ai" | "voice" | "permissions" | "backup" | "developers" | "system";
const TABS: { id: Tab; label: string }[] = [
  { id: "general", label: "General" },
  { id: "ai", label: "AI & models" },
  { id: "voice", label: "Voice" },
  { id: "permissions", label: "PC control & safety" },
  { id: "backup", label: "Backup & sync" },
  { id: "developers", label: "Developers" },
  { id: "system", label: "System" },
];
const TAB_KEY = "jarvis.settingsTab";
type Section = "provider" | "model" | "profile" | "voice" | "wake" | "email" | "tray";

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
  if (downloadingNow) return { text: "Downloading...", tone: "warn", installed, ready, downloadingNow };
  if (installed === false) return { text: "Models not installed", tone: "warn", installed, ready, downloadingNow };
  if (enabled && liveActive) return { text: "Paused during Live call", tone: "warn", installed, ready, downloadingNow };
  if (enabled && micError) return { text: "Mic unavailable", tone: "bad", installed, ready, downloadingNow };
  if (enabled && ready) return { text: "Listening locally", tone: "ok", installed, ready, downloadingNow };
  if (installed === undefined && !voice && !wakeStatus) return { text: "Checking...", tone: "", installed, ready, downloadingNow };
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
  const [notes, setNotes] = useState<Record<Section, Note>>({ provider: null, model: null, profile: null, voice: null, wake: null, email: null, tray: null });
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
  const [health, setHealth] = useState<BackendHealthInfo | null>(null);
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
      if (fresh.ready) {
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
    } catch (e) {
      note("provider", { tone: "bad", text: (e as Error).message });
    }
  }, [conn]);

  useEffect(() => {
    load();
  }, [load]);

  useEffect(() => {
    return subscribeUpdateCheck((res) => {
      setUpdateState(res);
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
    note("voice", null);
    setEnrolling(15);
    const tick = window.setInterval(() => setEnrolling((n) => Math.max(1, n - 1)), 1000);
    try {
      const r = await enrollVoice(conn);
      note("voice", { tone: "ok", text: `Got it. Only your voice wakes JARVIS now (${r.pieces} samples, match ${Math.round((r.consistency ?? 0) * 100)}%).` });
      setVoiceStatus(await getVoice(conn));
    } catch (e) {
      note("voice", { tone: "bad", text: (e as Error).message });
    } finally {
      window.clearInterval(tick);
      setEnrolling(0);
    }
  };
  const forget = async () => {
    if (!conn) return;
    await forgetVoice(conn).catch((e) => note("voice", { tone: "bad", text: (e as Error).message }));
    setVoiceStatus(await getVoice(conn).catch(() => voice));
    note("voice", { tone: "ok", text: "Voiceprint deleted. Anyone saying “Jarvis” can wake it again." });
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

  const toggleVoice = async (on: boolean) => {
    if (!conn) return;
    setVoiceBusy(true);
    note("voice", null);
    try {
      const v = await setVoice(conn, on);
      setVoiceStatus(v);
      if (on && !v.enabled) note("voice", { tone: "bad", text: v.error ?? `Voice files still missing: ${v.missing.join(", ")}.` });
      else note("voice", { tone: "ok", text: on ? "Listening for “Hey JARVIS”. Say it, wait for the chime, then your request." : "Voice is off; the microphone is released." });
    } catch (e) {
      note("voice", { tone: "bad", text: (e as Error).message });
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
  if (!s || !preset) return <div className="view-msg">Loading settings…</div>;

  // Cloud-first: hide ollama unless already active; keep gateway, current provider, saved keys, and key-free featured providers visible.
  const visiblePresets = presets.filter((p) => p.id !== "ollama" || p.id === s.provider);
  const shown = visiblePresets.filter((p) => p.id === "gateway" || p.id === s.provider || s.providers_with_keys.includes(p.id) || (p.featured && !p.needs_key && !p.base_url));
  const hidden = visiblePresets.filter((p) => !shown.includes(p));
  const showBaseUrl = ["ollama", "custom", "gateway"].includes(preset.id);
  const showKey = preset.needs_key || ["custom", "gateway"].includes(preset.id);
  // Kiro has needs_key=false and no base_url — it's always connectable (uses kiro-cli login)
  const isKiro = preset.id === "kiro";
  const canConnect = !busy && (isKiro ? true : preset.needs_key ? !!key.trim() || (s.has_api_key && baseUrl !== s.base_url) : !!baseUrl.trim());
  const Note = ({ k }: { k: Section }) => (notes[k] ? <p className={notes[k]!.tone}>{notes[k]!.text}</p> : null);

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
                  onClick={() => { setTheme(x.id); save("profile", { theme: x.id }, `${x.label} theme.`); }}>
                  <span className="theme-preview" aria-hidden="true"><i /><i /><i /><b /></span>
                  <span className="theme-name">{tr(x.label)}</span>
                  <span className="theme-hint">{tr(x.hint)}</span>
                </button>
              ))}
            </div>
            <label className="switch" style={{ marginTop: 12 }}>
              <input
                type="checkbox"
                checked={reducedEffects}
                onChange={(e) => {
                  const next = e.target.checked;
                  setReducedEffects(next);
                  save("profile", { reduced_effects: next }, next ? "Lightweight UI enabled." : "Lightweight UI disabled.");
                }}
              />
              <span>
                <strong>Lightweight UI</strong>
                <small style={{ display: "block", opacity: 0.7 }}>
                  Pause decorative animations and backdrop blur to cut GPU/CPU usage.
                </small>
              </span>
            </label>
          </section>
          <section className="card">
            <h2>{tr("Tray & Window")}</h2>
            <p className="dim small">
              Control how JARVIS behaves when closed, minimized, or launched. Press <code>Ctrl+Alt+J</code> anytime from any app to show or hide JARVIS.
            </p>
            <label className="switch">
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
              <span>Close button hides to system tray</span>
            </label>
            <label className="switch">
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
              <span>Minimize to system tray</span>
            </label>
            <label className="switch">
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
              <span>Start minimized to tray</span>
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
                  onClick={() => { setLang(l.id); save("profile", { language: l.id }, l.id === "hi" ? "JARVIS अब हिन्दी में बात करेगा।" : "JARVIS speaks English now."); }}>
                  {l.label}
                </button>
              ))}
            </div>
          </section>
          <section className="card">
            <h2>{tr("How JARVIS addresses you")}</h2>
            <div className="grid2">
              <label>
                <span>{tr("Your name")}</span>
                <input value={name} maxLength={80} onChange={(e) => setName(e.target.value)} />
              </label>
              <label>
                <span>Form of address</span>
                <input value={address} maxLength={40} placeholder="sir" onChange={(e) => setAddress(e.target.value)} />
              </label>
            </div>
            <label className="switch">
              <input
                type="checkbox"
                checked={s.proactive_alerts}
                disabled={busy}
                onChange={(e) =>
                  save("profile", { proactive_alerts: e.target.checked },
                    e.target.checked ? "JARVIS will speak up about low battery, a full drive or sustained overload." : "Proactive alerts are off.")
                }
              />
              <span>Speak up proactively (low battery, full drive, sustained CPU or memory overload)</span>
            </label>
            <label className="switch">
              <input
                type="checkbox"
                checked={s.startup_briefing}
                disabled={busy}
                onChange={(e) =>
                  save("profile", { startup_briefing: e.target.checked },
                    e.target.checked ? "JARVIS will brief you out loud each time it starts." : "Start-up briefing is off.")
                }
              />
              <span>Start-up briefing: system health, open apps and processes, spoken when JARVIS opens</span>
            </label>
            <label className="switch">
              <input
                type="checkbox"
                checked={s.presence_greetings ?? true}
                disabled={busy}
                onChange={(e) =>
                  save("profile", { presence_greetings: e.target.checked },
                    e.target.checked ? "JARVIS will welcome you back after you've been away." : "No welcome back.")
                }
              />
              <span>Welcome me back after I've been away (uses mouse and keyboard idle time and screen lock, nothing else)</span>
            </label>
            <label className="switch">
              <input
                type="checkbox"
                checked={s.followups ?? true}
                disabled={busy}
                onChange={(e) =>
                  save("profile", { followups: e.target.checked },
                    e.target.checked ? "JARVIS may follow up on a conversation left hanging (at most 3 times an hour)." : "No follow-ups.")
                }
              />
              <span>Keep conversations going: follow up on an open question or unfinished thread, at most 3 times an hour</span>
            </label>
            <div className="field-row">
              <button
                disabled={busy || (name === s.user_name && address === s.address)}
                onClick={() => save("profile", { user_name: name.trim(), address: address.trim() || "sir" }, "Saved.")}
              >
                SAVE
              </button>
            </div>
            <Note k="profile" />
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
                SAVE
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
                v{health?.version ?? "0.1.0"} · {health?.build_sha ?? __JARVIS_BUILD_SHA__}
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
              <div style={{ marginTop: 10 }}>
                <progress max={100} value={updatePct} style={{ width: "100%", height: 8 }} />
              </div>
            )}
            {updateState?.status === "up_to_date" && (
              <p className="ok small" style={{ marginTop: 10 }}>You are running the latest version (v{health?.version ?? "0.1.0"}).</p>
            )}
            {updateState?.status === "dev_mode" && (
              <p className="dim small" style={{ marginTop: 10 }}>{updateState.message}</p>
            )}
            {updateState?.status === "available" && (
              <div style={{ marginTop: 10 }}>
                <p className="ok small">
                  Update available: <strong>v{updateState.version}</strong>
                  {updateState.date ? ` (${updateState.date.slice(0, 10)})` : ""}
                </p>
                {updateState.body && (
                  <p className="dim small" style={{ whiteSpace: "pre-wrap", marginTop: 4 }}>
                    {updateState.body.length > 400 ? `${updateState.body.slice(0, 400)}…` : updateState.body}
                  </p>
                )}
              </div>
            )}
            {updateErr && (
              <p className="bad small" style={{ marginTop: 10 }}>{updateErr}</p>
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
                    {p.badge && <em className="badge">{p.badge}</em>}
                  </span>
                  {s.providers_with_keys.includes(p.id) && <span className="status-dot on" title="Key saved" aria-label="Key saved" />}
                </button>
              ))}
            </div>
            {hidden.length > 0 && (
              <details className="more-providers">
                <summary>Use another provider</summary>
                <select
                  value=""
                  disabled={busy}
                  aria-label="Other AI providers"
                  onChange={(e) => {
                    const p = presets.find((x) => x.id === e.target.value);
                    if (p) save("provider", { provider: p.id }, `Switched to ${p.name}. Paste its key below.`, true);
                  }}
                >
                  <option value="">Choose…</option>
                  {hidden.map((p) => (
                    <option key={p.id} value={p.id}>{p.name}</option>
                  ))}
                </select>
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
                {busy ? "CONNECTING…" : "CONNECT"}
              </button>
              {s.has_api_key && (
                <button className="ghost" disabled={busy} onClick={() => save("provider", { api_key: "" }, "Key removed.", true)}>
                  REMOVE KEY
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
                  <button className="ghost small" disabled={busy} onClick={async () => {
                    setBusy(true);
                    try { await kiroDisconnect(conn); await save("provider", { provider: "gemini" }, "Disconnected from Kiro.", true); }
                    catch (e) { note("provider", { tone: "bad", text: String(e) }); }
                    finally { setBusy(false); }
                  }}>DISCONNECT KIRO</button>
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
            {!models ? (
              <p className="dim">{loadingModels ? "Loading models…" : "Connect a provider first. The list comes from what your account can access."}</p>
            ) : (
              <div className="grid2">
                <label>
                  <span>Chat model</span>
                  <select
                    value={s.chat_model}
                    disabled={busy}
                    onChange={(e) => save("model", { chat_model: e.target.value }, `Chat model set to ${e.target.value}.`)}
                  >
                    {!s.chat_model && <option value="">Choose…</option>}
                    {models.chat.map((m) => (
                      <option key={m.name} value={m.name}>
                        {m.display_name === m.name ? m.name : `${m.display_name} (${m.name})`}
                      </option>
                    ))}
                  </select>
                </label>
                {preset.embeddings ? (
                  <label>
                    <span>Memory search</span>
                    <select
                      value={s.embed_model}
                      disabled={busy}
                      onChange={(e) =>
                        save("model", { embed_model: e.target.value }, e.target.value ? `Embedding model set to ${e.target.value}.` : "Memory will use keyword search.")
                      }
                    >
                      <option value="">Keyword search (no embeddings)</option>
                      {models.embed.map((m) => (
                        <option key={m.name} value={m.name}>
                          Semantic · {m.name}
                        </option>
                      ))}
                    </select>
                  </label>
                ) : (
                  <label>
                    <span>Semantic memory fallback</span>
                    <select
                      value={s.embed_provider ?? ""}
                      disabled={busy}
                      onChange={(e) =>
                        save(
                          "model",
                          { embed_provider: e.target.value },
                          e.target.value
                            ? `Semantic memory uses ${e.target.value} embeddings (when a key is saved).`
                            : "Semantic memory will auto-detect a saved key or use keyword search.",
                        )
                      }
                    >
                      <option value="">Auto / keyword search</option>
                      {presets
                        .filter((p) => p.embeddings && p.id !== "ollama")
                        .map((p) => (
                          <option key={p.id} value={p.id}>
                            {p.name}
                            {s.providers_with_keys.includes(p.id) ? " (key saved)" : ""}
                          </option>
                        ))}
                    </select>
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
            <h2 className="card-title-row"><WaveformIcon size={16} /><span>Live voice (Gemini Live)</span></h2>
            <p className="dim small">
              Real-time speech-to-speech over Gemini Live. No local voice downloads are required in Live mode.
            </p>
            <div className="chips" role="radiogroup" aria-label="Voice engine">
              {(["live", "local"] as const).map((m) => (
                <button
                  key={m}
                  role="radio"
                  aria-checked={(s.voice_mode ?? "live") === m}
                  className={(s.voice_mode ?? "live") === m ? "on" : ""}
                  disabled={voiceBusy}
                  onClick={async () => {
                    if (!conn) return;
                    await setVoiceMode(conn, m).catch((e) => note("voice", { tone: "bad", text: (e as Error).message }));
                    setS({ ...s, voice_mode: m });
                    note("voice", { tone: "ok", text: m === "live" ? "Live: natural speech-to-speech with Gemini (needs internet and your Gemini key)." : "Offline: Whisper listens and Piper speaks, all on this PC." });
                  }}
                >
                  {m === "live" ? "Live (Gemini)" : "Offline"}
                </button>
              ))}
            </div>
            <label>
              <span>Interruption mode (barge-in)</span>
              <select
                value={s.barge_in_mode ?? (s.voice_barge_in === false ? "manual" : "auto")}
                disabled={busy}
                onChange={(e) => {
                  const mode = e.target.value as "auto" | "sensitive" | "conservative" | "manual";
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
              >
                <option value="auto">Auto (Recommended)</option>
                <option value="sensitive">Headphones (Sensitive)</option>
                <option value="conservative">Speakers (Conservative)</option>
                <option value="manual">Manual Only (Tap / Stop)</option>
              </select>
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
              <select
                value={String(s.live_idle_timeout_s ?? 120)}
                disabled={busy}
                onChange={(e) => {
                  const secs = Number(e.target.value) || 120;
                  const label = secs < 120 ? `${secs}s` : `${Math.round(secs / 60)} min`;
                  save("voice", { live_idle_timeout_s: secs }, `Live voice will auto-sleep after ${label} of silence.`);
                }}
              >
                {![60, 120, 300, 900].includes(s.live_idle_timeout_s ?? 120) && (
                  <option value={String(s.live_idle_timeout_s)}>{s.live_idle_timeout_s}s (custom)</option>
                )}
                <option value="60">60s</option>
                <option value="120">2 min (Recommended)</option>
                <option value="300">5 min</option>
                <option value="900">15 min</option>
              </select>
            </label>
            <p className="dim small">
              Ends the Gemini Live session automatically after quiet inactivity while not speaking or running a tool.
            </p>
            <div className="card-head">
              <span className="dim small">Audio devices</span>
              <button type="button" className="ghost small-btn icon-btn" onClick={loadDevices}>
                <RefreshIcon size={13} />
                <span>Refresh devices</span>
              </button>
            </div>
            <div className="grid2">
              <label>
                <span>Microphone input</span>
                <select
                  value={s.audio_input_device ?? ""}
                  disabled={busy}
                  onChange={(e) =>
                    save(
                      "voice",
                      { audio_input_device: e.target.value },
                      e.target.value ? `Microphone set to ${e.target.value}.` : "Using system default microphone.",
                    )
                  }
                >
                  <option value="">System default microphone</option>
                  {s.audio_input_device && !(devices?.inputs ?? []).includes(s.audio_input_device) && (
                    <option value={s.audio_input_device}>{s.audio_input_device} (saved)</option>
                  )}
                  {(devices?.inputs ?? []).map((name) => (
                    <option key={name} value={name}>
                      {name}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                <span>Speaker output</span>
                <select
                  value={s.audio_output_device ?? ""}
                  disabled={busy}
                  onChange={(e) =>
                    save(
                      "voice",
                      { audio_output_device: e.target.value },
                      e.target.value ? `Speaker set to ${e.target.value}.` : "Using system default speaker.",
                    )
                  }
                >
                  <option value="">System default speaker</option>
                  {s.audio_output_device && !(devices?.outputs ?? []).includes(s.audio_output_device) && (
                    <option value={s.audio_output_device}>{s.audio_output_device} (saved)</option>
                  )}
                  {(devices?.outputs ?? []).map((name) => (
                    <option key={name} value={name}>
                      {name}
                    </option>
                  ))}
                </select>
              </label>
            </div>
            <Note k="voice" />
          </section>

          {(() => {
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
                {wakeErr && <p className="bad">{wakeErr}</p>}
                {wake.installed === false && (
                  <div className="field-row">
                    <button disabled={wake.downloadingNow} onClick={downloadWake}>
                      {wake.downloadingNow ? "Downloading..." : "Download wake models (~5 MB)"}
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
                <label htmlFor="wake-threshold">Wake sensitivity</label>
                <select
                  id="wake-threshold"
                  value={thresholdVal}
                  disabled={busy || wake.downloadingNow}
                  onChange={async (e) => {
                    const val = parseFloat(e.target.value);
                    setS({ ...s, wake_word_threshold: val });
                    await save("wake", { wake_word_threshold: val }, "Wake word sensitivity updated.");
                    getWakeStatus(conn!).then(setWakeStatus).catch(() => {});
                  }}
                >
                  <option value="0.25">Extra sensitive (0.25)</option>
                  <option value="0.35">Sensitive (0.35 — Recommended)</option>
                  <option value="0.50">Balanced (0.50)</option>
                  <option value="0.65">Strict (0.65)</option>
                  {!["0.25", "0.35", "0.50", "0.65"].includes(thresholdVal) && (
                    <option value={thresholdVal}>{thresholdVal} (custom)</option>
                  )}
                </select>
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
                            ? "Listening... say 'Hey JARVIS' naturally"
                            : "Record 5 casual samples of your voice saying “Hey JARVIS” so subtle spoken wakes trigger easily while background noise is ignored."}
                        </p>
                        <div className="field-row">
                          <button disabled={wakeRecording || wakeEnrollBusy} onClick={captureWakeSample}>
                            {wakeRecording ? "Listening..." : wakeEnrollBusy ? "Saving..." : "Record sample (2s)"}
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

          <details className="card optional-panel" open={(s.voice_mode ?? "live") === "local" || !!voice?.enabled}>
            <summary>
              <span className="card-title-row">
                <MicIcon size={15} />
                <span>Optional offline voice &amp; wake word</span>
              </span>
              <span className={`badge ${voice?.ready ? "ok" : ""}`}>
                {!voice ? "Checking" : voice.ready ? "Installed" : (s.voice_mode ?? "live") === "local" ? "Missing files" : "Optional"}
              </span>
            </summary>
            <div className="optional-body">
              <label className="switch">
                <input type="checkbox" checked={!!voice?.enabled} disabled={voiceBusy || !voice} onChange={(e) => toggleVoice(e.target.checked)} />
                <span>Wake when I say “Jarvis” (e.g. “Jarvis, open Spotify”), then answer out loud</span>
              </label>
              <p className="dim small">
                {!voice
                  ? "Checking optional offline voice…"
                  : voice.ready
                    ? `Offline mode runs on this PC: openWakeWord hears “Hey JARVIS”, ${voice.asr?.startsWith("NVIDIA") ? "NVIDIA Parakeet" : "Whisper"} transcribes speech, Piper speaks.`
                    : (s.voice_mode ?? "live") === "live"
                      ? "Optional local models are not installed — Cloud Gemini Live voice works without them."
                      : `Offline voice files still missing: ${voice.missing.join(", ") || "models not unpacked yet"}.`}
              </p>
              {voice?.speaker_model && (
                <div className="enroll">
                  <div className="enroll-head">
                    <strong>Only my voice</strong>
                    <span className={`badge ${voice.voiceprint ? "ok" : ""}`}>{voice.voiceprint ? "ON" : "NOT SET UP"}</span>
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
                      {enrolling > 0 ? "LISTENING…" : voice.voiceprint ? "RE-TEACH MY VOICE" : "TEACH JARVIS MY VOICE"}
                    </button>
                    {voice.voiceprint && enrolling === 0 && (
                      <button className="ghost" onClick={forget}>FORGET</button>
                    )}
                  </div>
                </div>
              )}
            </div>
          </details>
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
        <footer className="dim small" style={{ marginTop: 12, textAlign: "right" }}>
          Build {health?.build_sha ?? __JARVIS_BUILD_SHA__} · {health?.build_time ?? __JARVIS_BUILD_TIME__}
          {health ? (health.frozen ? " · Release" : " · Dev") : ""}
          {health?.build_sha && health.build_sha !== __JARVIS_BUILD_SHA__ ? ` (UI ${__JARVIS_BUILD_SHA__})` : ""}
        </footer>
      </div>
    </div>
  );
}
