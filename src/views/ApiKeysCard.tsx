import { useEffect, useState } from "react";
import { ApiKeys, deleteApiKey, getApiKeys, saveApiKey } from "../api";
import type { Connection } from "../shell";

const POPULAR_APIS = ["OpenWeatherMap", "NewsAPI", "NASA", "Alpha Vantage", "Giphy", "TMDB"];

/** Keys for public APIs JARVIS can call (weather, news, ...). Stored encrypted; JARVIS uses them but never sees them. */
export default function ApiKeysCard({ conn }: { conn: Connection | null }) {
  const [info, setInfo] = useState<ApiKeys | null>(null);
  const [service, setService] = useState("");
  const [key, setKey] = useState("");
  const [confirmRemove, setConfirmRemove] = useState<string | null>(null);
  const [note, setNote] = useState<{ tone: "ok" | "bad"; text: string } | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (conn) getApiKeys(conn).then(setInfo).catch((e) => setNote({ tone: "bad", text: (e as Error).message }));
  }, [conn]);

  const save = async () => {
    if (!conn || !service.trim() || !key.trim()) return;
    setBusy(true);
    try {
      const r = await saveApiKey(conn, service.trim(), key.trim());
      setInfo(info && { ...info, saved: r.saved });
      setNote({ tone: "ok", text: `Saved. JARVIS can now use ${service.trim()}.` });
      setService("");
      setKey("");
    } catch (e) {
      setNote({ tone: "bad", text: (e as Error).message });
    } finally {
      setBusy(false);
    }
  };

  const remove = async (name: string) => {
    if (!conn || busy) return;
    setBusy(true);
    try {
      const r = await deleteApiKey(conn, name);
      setInfo(info && { ...info, saved: r.saved });
    } catch (e) {
      setNote({ tone: "bad", text: (e as Error).message });
    } finally {
      setBusy(false);
    }
  };

  const qService = service.trim().toLowerCase();
  const allNeedKey = info?.need_key ?? [];
  const exactMatch = qService !== "" && allNeedKey.some((n) => n.toLowerCase() === qService);
  const suggestions = exactMatch
    ? []
    : qService
      ? [
          ...allNeedKey.filter((n) => n.toLowerCase().startsWith(qService)),
          ...allNeedKey.filter((n) => !n.toLowerCase().startsWith(qService) && n.toLowerCase().includes(qService)),
        ].slice(0, 8)
      : [
          ...POPULAR_APIS.filter((p) => allNeedKey.includes(p)),
          ...allNeedKey.filter((n) => !POPULAR_APIS.includes(n)),
        ].slice(0, 6);

  return (
    <section className="card">
      <h2>API keys</h2>
      <p className="dim small">
        JARVIS can use all {info ? info.catalog.toLocaleString() : "~2,200"} APIs from the public-apis list. About half need no key; for the
        others, get a free key from the API's site and save it here. Keys are encrypted on this PC and never shown to the AI.
      </p>
      {info === null ? (
        <div className="skeleton-list" aria-busy="true">
          <div className="skeleton-row" />
          <div className="skeleton-row short" />
        </div>
      ) : (
        !!info.saved.length && (
          <ul className="keys">
            {info.saved.map((name) => (
              <li key={name}>
                <span>{name}</span>
                {confirmRemove === name ? (
                  <div className="confirm">
                    <button type="button" className="danger" disabled={busy} onClick={() => remove(name).then(() => setConfirmRemove(null))}>Remove</button>
                    <button type="button" className="ghost" disabled={busy} onClick={() => setConfirmRemove(null)}>Keep</button>
                  </div>
                ) : (
                  <button type="button" className="ghost" disabled={busy} onClick={() => setConfirmRemove(name)} aria-label={`Remove the ${name} key`}>Remove</button>
                )}
              </li>
            ))}
          </ul>
        )
      )}
      <div className="field-row keys-add">
        <input placeholder="API name, e.g. OpenWeatherMap" value={service} onChange={(e) => setService(e.target.value)} />
        <input type="password" placeholder="Key" value={key} autoComplete="off" onChange={(e) => setKey(e.target.value)} />
        <button type="button" disabled={busy || !service.trim() || !key.trim()} onClick={save}>Save</button>
      </div>
      {!!suggestions.length && (
        <div className="chips api-chips" role="group" aria-label="Suggested public APIs">
          {suggestions.map((n) => (
            <button key={n} type="button" className="ghost" onClick={() => setService(n)}>
              {n}
            </button>
          ))}
        </div>
      )}
      {note && <p className={note.tone}>{note.text}</p>}
    </section>
  );
}
