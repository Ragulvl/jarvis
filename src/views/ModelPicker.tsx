import { useEffect, useRef, useState } from "react";
import { CpuChipIcon } from "../components/Icons";
import { ModelStatus, ProviderHealth, getModelStatus, putSettings, testModel } from "../api";
import type { Connection } from "../shell";

const short = (name: string) => name.replace(/^models\//, "").replace(/^[a-z-]+\//, "");

/** Header button: which model JARVIS thinks with. Open it to switch, toggle Smart Routing,
 *  see which models are resting after failures, and test one. */
export default function ModelPicker({ conn, onChanged }: { conn: Connection | null; onChanged: () => void }) {
  const [open, setOpen] = useState(false);
  const [current, setCurrent] = useState("");
  const [provider, setProvider] = useState("gemini");
  const [smartRouting, setSmartRouting] = useState(true);
  const [geminiChatModel, setGeminiChatModel] = useState("");
  const [kiroModel, setKiroModel] = useState("auto");
  const [routing, setRouting] = useState<{ gemini?: ProviderHealth; kiro?: ProviderHealth } | null>(null);
  const [models, setModels] = useState<ModelStatus[] | null>(null);
  const [tests, setTests] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const box = useRef<HTMLDivElement>(null);

  const load = () => {
    if (!conn) return;
    getModelStatus(conn)
      .then((r) => {
        setCurrent(r.current);
        if (r.provider) setProvider(r.provider);
        if (typeof r.smart_routing === "boolean") setSmartRouting(r.smart_routing);
        setGeminiChatModel(r.gemini_chat_model || (r.provider === "gemini" ? r.current : ""));
        setKiroModel(r.kiro_model || "auto");
        setRouting(r.routing ?? null);
        setModels(r.models);
        setError(null);
      })
      .catch((e) => setError((e as Error).message));
  };
  useEffect(load, [conn]);
  useEffect(() => {
    const onModelsChanged = () => load();
    const onRouteUpdated = (e: Event) => {
      if ((e as CustomEvent<{ refresh?: boolean }>).detail?.refresh) load();
    };
    window.addEventListener("jarvis:models-changed", onModelsChanged);
    window.addEventListener("jarvis:route-updated", onRouteUpdated);
    return () => {
      window.removeEventListener("jarvis:models-changed", onModelsChanged);
      window.removeEventListener("jarvis:route-updated", onRouteUpdated);
    };
  }, [conn]);
  useEffect(() => {
    if (!open) return;
    load();
    const close = (e: MouseEvent) => box.current && !box.current.contains(e.target as Node) && setOpen(false);
    window.addEventListener("mousedown", close);
    return () => window.removeEventListener("mousedown", close);
  }, [open]);

  const toggleSmart = async () => {
    if (!conn || busy) return;
    const next = !smartRouting;
    setBusy(true);
    try {
      await putSettings(conn, { smart_routing: next });
      setSmartRouting(next);
      onChanged();
      load();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const choose = async (name: string) => {
    if (!conn || busy) return;
    setBusy(true);
    try {
      const body = provider === "kiro"
        ? { provider: "gemini", chat_model: name, smart_routing: false }
        : { chat_model: name, smart_routing: false };
      await putSettings(conn, body);
      if (provider === "kiro") setProvider("gemini");
      setCurrent(name);
      setGeminiChatModel(name);
      setSmartRouting(false);
      onChanged();
      load();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const test = async (name: string) => {
    if (!conn) return;
    setTests((t) => ({ ...t, [name]: "testing…" }));
    const r = await testModel(conn, name).catch((e) => ({ ok: false, error: (e as Error).message, ms: undefined }));
    setTests((t) => ({ ...t, [name]: r.ok ? `answered in ${((r.ms ?? 0) / 1000).toFixed(1)} s` : `failed: ${r.error}` }));
    load();
  };

  if (!conn) return null;
  const geminiReady = !!routing?.gemini?.ready;
  const kiroReady = !!routing?.kiro?.ready;
  const autoActive = smartRouting && (geminiReady || kiroReady) && (provider === "gemini" || provider === "kiro");
  const buttonLabel = autoActive && geminiReady && kiroReady
    ? "Auto: Gemini + Kiro"
    : current
      ? short(current)
      : "model";
  const pairText = `Gemini: ${geminiChatModel ? short(geminiChatModel) : "—"} · Kiro: ${kiroModel || "auto"}`;

  return (
    <div className="model-picker" ref={box}>
      <button
        className="model-btn"
        onClick={() => setOpen((o) => !o)}
        title={autoActive ? `Smart workload routing (${pairText})` : "The model JARVIS thinks with"}
        aria-expanded={open}
      >
        <span className="model-glyph"><CpuChipIcon size={14} /></span>
        <span className="model-btn-text">{buttonLabel}</span>
      </button>
      {open && (
        <div className="model-pop glass" role="dialog" aria-label="Choose a model or routing mode">
          <button
            type="button"
            className={`model-auto-row ${smartRouting ? "on" : ""}`}
            aria-pressed={smartRouting}
            disabled={busy}
            onClick={toggleSmart}
          >
            <span className="model-auto-main">
              <span className="model-auto-title">Auto: Gemini + Kiro</span>
              <span className="model-auto-sub">Code &amp; repo → Kiro · General, PC &amp; Voice → Gemini</span>
              <span className="model-auto-pair">{pairText}</span>
            </span>
            <span className="model-auto-dots" aria-label="Provider readiness">
              <span className="model-auto-dot" title={routing?.gemini?.reason || (geminiReady ? "Gemini ready" : "Gemini unavailable")}>
                <i className={`dot ${geminiReady ? "ready" : "cool"}`} /> Gemini
              </span>
              <span className="model-auto-dot" title={routing?.kiro?.reason || (kiroReady ? "Kiro ready" : "Kiro unavailable")}>
                <i className={`dot ${kiroReady ? "ready" : "cool"}`} /> Kiro
              </span>
            </span>
          </button>
          {error && <p className="bad small">{error}</p>}
          {!models && !error && <p className="dim small">Loading models…</p>}
          {models && models.length > 0 && (
            <ul>
              {models.map((m) => (
                <li key={m.name} className={m.name === current && !smartRouting ? "on" : ""}>
                  <button className="model-name" onClick={() => choose(m.name)} title={`Pin ${m.name}`}>
                    <i className={`dot ${m.cooling_s ? "cool" : "ready"}`} />
                    {m.display_name === m.name ? short(m.name) : m.display_name}
                  </button>
                  <span className="dim small model-meta">
                    {tests[m.name] ?? (m.cooling_s ? `resting ${Math.ceil(m.cooling_s / 60)} min after errors` : m.used_today ? `${m.used_today} today` : "")}
                  </span>
                  <button className="ghost model-test" onClick={() => test(m.name)}>Test</button>
                </li>
              ))}
            </ul>
          )}
          <p className="dim small">
            {smartRouting
              ? "Auto routes coding tasks to Kiro when ready; click any model below to pin it manually."
              : "Manual pin active. If the chosen model is busy or out of quota, JARVIS falls back automatically."}
          </p>
        </div>
      )}
    </div>
  );
}
