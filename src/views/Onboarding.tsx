import { useEffect, useState } from "react";
import { AutonomyLevel, ProviderPreset, Settings, getProviders, getSettings, kiroConnect, putSettings } from "../api";
import GlassSelect from "../components/GlassSelect";
import type { Connection } from "../shell";

type Step = "welcome" | "you" | "ai" | "control" | "voice" | "done";
const ORDER: Step[] = ["welcome", "you", "ai", "control", "voice", "done"];

const AUTONOMY_TIERS: { id: AutonomyLevel; title: string; detail: string }[] = [
  {
    id: "supervised",
    title: "Supervised",
    detail: "Ask before every file edit, command, browser action, or external step.",
  },
  {
    id: "standard",
    title: "Standard",
    detail: "Read-only checks run smoothly; edits, commands, and changes ask first.",
  },
  {
    id: "full",
    title: "Full",
    detail: "Everyday edits, commands, and apps run automatically; HIGH-risk actions still ask.",
  },
];

/** First-run setup for a new install: who you are, the AI key, what JARVIS may do, voice. Shown once (and
 *  again from Settings > Startup & Maintenance). Every step can be skipped; everything is also in Settings. */
export default function Onboarding({ conn, onChanged }: { conn: Connection | null; onChanged: () => void }) {
  const [open, setOpen] = useState(false);
  const [step, setStep] = useState<Step>("welcome");
  const [s, setS] = useState<Settings | null>(null);
  const [presets, setPresets] = useState<ProviderPreset[]>([]);
  const [name, setName] = useState("");
  const [address, setAddress] = useState("sir");
  const [provider, setProvider] = useState("gemini");
  const [key, setKey] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [autonomy, setAutonomy] = useState<AutonomyLevel>("standard");
  const [voiceOn, setVoiceOn] = useState(true);
  const [briefing, setBriefing] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!conn) return;
    Promise.all([getSettings(conn), getProviders(conn)])
      .then(([fresh, ps]) => {
        setS(fresh);
        setPresets(ps);
        setName(fresh.user_name);
        setAddress(fresh.address || "sir");
        setProvider(fresh.provider);
        setBaseUrl(fresh.base_url);
        setAutonomy(fresh.autonomy_level ?? (fresh.full_control ? "full" : "standard"));
        setVoiceOn(fresh.onboarded ? Boolean(fresh.wake_word_enabled) : true);
        setBriefing(fresh.startup_briefing);
        if (!fresh.onboarded) setOpen(true);
      })
      .catch(() => {});
    const again = () => {
      setStep("welcome");
      setOpen(true);
    };
    window.addEventListener("jarvis:onboarding", again);
    return () => window.removeEventListener("jarvis:onboarding", again);
  }, [conn]);

  if (!open || !conn || !s) return null;
  const preset = presets.find((p) => p.id === provider);
  const next = () => setStep(ORDER[Math.min(ORDER.indexOf(step) + 1, ORDER.length - 1)]);
  const back = () => setStep(ORDER[Math.max(ORDER.indexOf(step) - 1, 0)]);
  const run = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    setError(null);
    try {
      await fn();
      onChanged();
      next();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  const finish = async () => {
    await putSettings(conn, { onboarded: true }).catch(() => {});
    onChanged();
    setOpen(false);
  };

  return (
    <div className="onboard-backdrop">
      <div className="onboard glass" role="dialog" aria-label="Set up JARVIS">
        <div className="onboard-steps">{ORDER.map((x) => <i key={x} className={x === step ? "on" : ORDER.indexOf(x) < ORDER.indexOf(step) ? "done" : ""} />)}</div>

        {step === "welcome" && (
          <>
            <h2>Hello. I'm JARVIS.</h2>
            <p>I live on this PC: I talk with you, remember what matters to you, and use your apps, files and the web when you ask. A few quick choices and we're ready. You can change all of it later in Settings.</p>
            <div className="field-row">
              <button type="button" onClick={next}>Let's go</button>
              <button type="button" className="ghost" onClick={finish}>Skip setup</button>
            </div>
          </>
        )}

        {step === "you" && (
          <>
            <h2>Who am I working for?</h2>
            <label><span>Your name</span><input value={name} maxLength={80} onChange={(e) => setName(e.target.value)} /></label>
            <label><span>What should I call you?</span><input value={address} maxLength={40} placeholder="sir" onChange={(e) => setAddress(e.target.value)} /></label>
            <div className="field-row">
              <button type="button" className="ghost" onClick={back}>Back</button>
              <button type="button" disabled={busy} onClick={() => run(() => putSettings(conn, { user_name: name.trim(), address: address.trim() || "sir" }))}>Next</button>
            </div>
          </>
        )}

        {step === "ai" && (
          <>
            <h2>My brain</h2>
            <p className="dim small">I need an AI service to think with. Bring your own cloud AI key (Google Gemini has a free tier at aistudio.google.com), Kiro CLI, or a custom gateway. It's encrypted and stays on this PC.</p>
            <label>
              <span>Service</span>
              <GlassSelect
                ariaLabel="AI service"
                value={provider}
                options={presets
                  .filter((p) => p.id !== "ollama" || p.id === provider)
                  .map((p) => ({ value: p.id, label: p.name }))}
                onChange={(val) => {
                  setProvider(val);
                  setBaseUrl(presets.find((p) => p.id === val)?.base_url ?? "");
                }}
              />
            </label>
            {preset && !preset.needs_key && preset.id !== "kiro" && (
              <label><span>Address</span><input value={baseUrl} spellCheck={false} placeholder="http://127.0.0.1:…/v1" onChange={(e) => setBaseUrl(e.target.value)} /></label>
            )}
            {preset?.id !== "kiro" && (
              <label>
                <span>API key{preset && !preset.needs_key ? " (if it needs one)" : ""}</span>
                <input type="password" autoComplete="off" spellCheck={false} value={key} onChange={(e) => setKey(e.target.value)}
                  placeholder={s.has_api_key && provider === s.provider ? "A key is already saved" : preset?.key_hint ?? ""} />
              </label>
            )}
            <div className="field-row">
              <button type="button" className="ghost" onClick={back}>Back</button>
              <button type="button" className="ghost" onClick={next}>Later</button>
              <button type="button" disabled={busy || (!!preset?.needs_key && !key.trim() && !(s.has_api_key && provider === s.provider))}
                onClick={() => {
                  if (provider === "kiro") {
                    // Kiro uses ACP — call kiroConnect, then set the provider
                    run(async () => {
                      await kiroConnect(conn);
                      await putSettings(conn, { provider: "kiro" });
                    });
                  } else {
                    run(() => putSettings(conn, { provider, ...(key.trim() ? { api_key: key.trim() } : {}), ...(preset && !preset.needs_key ? { base_url: baseUrl.trim() } : {}) }));
                  }
                }}>
                {busy ? "Connecting…" : "Connect"}
              </button>
            </div>
          </>
        )}

        {step === "control" && (
          <>
            <h2>What may I do on this PC?</h2>
            <div className="autonomy-grid onboard-autonomy" role="radiogroup" aria-label="Autonomy level">
              {AUTONOMY_TIERS.map((tier) => (
                <button
                  key={tier.id}
                  type="button"
                  role="radio"
                  aria-checked={autonomy === tier.id}
                  className={`autonomy-tile ${autonomy === tier.id ? "on" : ""}`}
                  onClick={() => setAutonomy(tier.id)}
                >
                  <span className="autonomy-title">{tier.title}</span>
                  <span className="dim small">{tier.detail}</span>
                </button>
              ))}
            </div>
            <p className="dim small">Fine-tune each kind of action later in Settings › PC control &amp; safety.</p>
            <div className="field-row">
              <button type="button" className="ghost" onClick={back}>Back</button>
              <button type="button" disabled={busy} onClick={() => run(() => putSettings(conn, { autonomy_level: autonomy, full_control: autonomy === "full" }))}>Next</button>
            </div>
          </>
        )}

        {step === "voice" && (
          <>
            <h2>Talking</h2>
            <label className="switch switch-multi">
              <input type="checkbox" checked={voiceOn} onChange={(e) => setVoiceOn(e.target.checked)} />
              <span className="switch-text">
                <span>Listen for “Hey JARVIS”</span>
                <span className="dim small">Wake-word listener while Live voice is active.</span>
              </span>
            </label>
            <label className="switch switch-multi">
              <input type="checkbox" checked={briefing} onChange={(e) => setBriefing(e.target.checked)} />
              <span className="switch-text">
                <span>Give me a spoken briefing when JARVIS starts</span>
              </span>
            </label>
            <p className="dim small">Tip: in Settings › Voice, “Personal Voice Match” tunes “Hey JARVIS” to your voice.</p>
            <div className="field-row">
              <button type="button" className="ghost" onClick={back}>Back</button>
              <button type="button" disabled={busy} onClick={() => run(() => putSettings(conn, { startup_briefing: briefing, wake_word_enabled: voiceOn }))}>Next</button>
            </div>
          </>
        )}

        {step === "done" && (
          <>
            <h2>All set{name.trim() ? `, ${name.trim()}` : ""}.</h2>
            <p>Talk to me or type. Ctrl+Alt+Shift+S stops anything I'm doing, from any app.</p>
            <div className="field-row"><button type="button" onClick={finish}>Start</button></div>
          </>
        )}
        {error && <p className="bad small">{error}</p>}
      </div>
    </div>
  );
}
