import { useCallback, useEffect, useState } from "react";
import { AppView, SearchResult, disconnectApp, getApps, saveApp, searchEverything, signInApp, testApp } from "../api";
import { t } from "../i18n";
import type { Connection } from "../shell";

type Note = { tone: "ok" | "bad"; text: string } | null;
const GROUPS = ["Google and files", "Email", "Notes and work", "News", "Health"];

/** Apps JARVIS can read directly, how to connect each one, and one search across all of it. */
export default function AppsCard({ conn }: { conn: Connection | null }) {
  const [apps, setApps] = useState<AppView[] | null>(null);
  const [open, setOpen] = useState("");
  const [values, setValues] = useState<Record<string, string>>({});
  const [query, setQuery] = useState("");
  const [found, setFound] = useState<SearchResult | null>(null);
  const [confirmDisconnect, setConfirmDisconnect] = useState<string | null>(null);
  const [note, setNote] = useState<Note>(null);
  const [busy, setBusy] = useState(false);
  const fail = (e: unknown) => setNote({ tone: "bad", text: (e as Error).message });

  const load = useCallback(async () => {
    if (conn) setApps(await getApps(conn).catch((e) => { fail(e); return []; }));
  }, [conn]);

  useEffect(() => {
    load();
  }, [load]);

  useEffect(() => {  // a sign-in finishes in the browser
    if (!apps?.some((a) => a.status.startsWith("Waiting"))) return;
    const timer = window.setInterval(() => {
      if (document.hidden) return;
      void load();
    }, 3000);
    const onVis = () => {
      if (!document.hidden) void load();
    };
    document.addEventListener("visibilitychange", onVis);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVis);
    };
  }, [apps, load]);

  const act = async (fn: () => Promise<unknown>, done: string) => {
    setBusy(true);
    try {
      await fn();
      setNote({ tone: "ok", text: done });
      await load();
    } catch (e) {
      fail(e);
    } finally {
      setBusy(false);
    }
  };

  const edit = (a: AppView) => {
    setOpen(open === a.id ? "" : a.id);
    setValues(Object.fromEntries(a.fields.map((f) => [f.name, f.value])));
    setConfirmDisconnect(null);
    setNote(null);
  };

  const search = () => {
    if (conn && query.trim()) act(async () => setFound(await searchEverything(conn, query.trim())), "");
  };

  return (
    <section className="card">
      <h2>{t("Apps")}</h2>
      <p className="dim small">
        Apps JARVIS can read by itself. It only reads: nothing here can send, change or delete anything in the app. Keys are stored
        encrypted on this PC and go only to that app.
      </p>

      <div className="field-row">
        <input value={query} placeholder={t("Search everything…")} onChange={(e) => setQuery(e.target.value)} onKeyDown={(e) => e.key === "Enter" && search()} />
        <button type="button" disabled={busy || !query.trim()} onClick={search}>{t("Search")}</button>
      </div>
      {found && (
        <>
          <p className="dim small">{found.results.length} found in {found.searched.join(", ") || "nothing yet"}</p>
          <ul className="skills">
            {found.results.map((x) => (
              <li key={`${x.app}-${x.id}`}>
                <div className="skill-main">
                  <span>{x.title}</span>
                  <span className="dim small">{x.app}{x.when ? ` · ${x.when}` : ""}{x.snippet ? ` · ${x.snippet}` : ""}</span>
                </div>
              </li>
            ))}
          </ul>
          {Object.entries(found.problems).map(([name, why]) => <p key={name} className="bad small">{name}: {why}</p>)}
        </>
      )}

      {apps === null ? (
        <div className="skeleton-list" aria-busy="true">
          <div className="skeleton-row" />
          <div className="skeleton-row" />
          <div className="skeleton-row short" />
        </div>
      ) : (
        GROUPS.map((group) => {
          const groupApps = apps.filter((a) => a.group === group);
          if (!groupApps.length) return null;
          return (
            <div key={group}>
              <h3>{t(group)}</h3>
              <ul className="skills">
                {groupApps.map((a) => (
                  <li key={a.id}>
                    <div className="skill-main">
                      <span>{a.label}</span>
                      <span className={a.connected ? "ok small" : "dim small"}>{a.status || (a.connected ? t("Connected") : t("Not connected"))}</span>
                    </div>
                    <div className="row-actions">
                      {a.connected && <button type="button" className="ghost" disabled={busy} onClick={() => conn && act(() => testApp(conn, a.id), `${a.label} works.`)}>Test</button>}
                      <button type="button" className="ghost" disabled={busy} onClick={() => edit(a)}>{open === a.id ? "Close" : "Set up"}</button>
                    </div>
                    {open === a.id && (
                      <div className="app-setup">
                        <p className="dim small">{a.help}</p>
                        {a.fields.map((f) => (
                          <label key={f.name}>
                            <span>{f.label}</span>
                            {f.name === "feeds" ? (
                              <textarea rows={3} value={values[f.name] ?? ""} onChange={(e) => setValues({ ...values, [f.name]: e.target.value })} />
                            ) : (
                              <input type={f.secret ? "password" : "text"} value={values[f.name] ?? ""} placeholder={f.saved && f.secret ? t("Saved") : ""} autoComplete="off"
                                onChange={(e) => setValues({ ...values, [f.name]: e.target.value })} />
                            )}
                          </label>
                        ))}
                        <div className="field-row">
                          {!!a.fields.length && <button type="button" disabled={busy} onClick={() => conn && act(() => saveApp(conn, a.id, values), "Saved.")}>{t("Save")}</button>}
                          {a.needs === "signin" && (
                            <button type="button" disabled={busy} onClick={() => conn && act(async () => { await saveApp(conn, a.id, values); await signInApp(conn, a.id); }, "Finish signing in in your browser.")}>
                              Sign in
                            </button>
                          )}
                          {(a.connected || a.off) && (
                            a.off ? (
                              <button type="button" className="ghost" disabled={busy} onClick={() => conn && act(() => saveApp(conn, a.id, {}), "Turned on.")}>
                                Turn on
                              </button>
                            ) : confirmDisconnect === a.id ? (
                              <div className="confirm">
                                <span>Disconnect {a.label}?</span>
                                <button
                                  type="button"
                                  className="danger"
                                  disabled={busy}
                                  onClick={() => conn && act(() => disconnectApp(conn, a.id), "Disconnected.").then(() => setConfirmDisconnect(null))}
                                >
                                  Disconnect
                                </button>
                                <button type="button" className="ghost" disabled={busy} onClick={() => setConfirmDisconnect(null)}>Keep</button>
                              </div>
                            ) : (
                              <button type="button" className="ghost" disabled={busy} onClick={() => setConfirmDisconnect(a.id)}>
                                Disconnect
                              </button>
                            )
                          )}
                        </div>
                      </div>
                    )}
                  </li>
                ))}
              </ul>
            </div>
          );
        })
      )}
      {note && note.text && <p className={note.tone}>{note.text}</p>}
    </section>
  );
}
