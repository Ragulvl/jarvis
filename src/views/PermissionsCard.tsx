import { useCallback, useEffect, useState } from "react";
import {
  ActionHistoryEntry,
  AutonomyLevel,
  Permission,
  Policy,
  getActionHistory,
  getPermissions,
  putSettings,
} from "../api";
import type { Connection } from "../shell";
import { ArrowRightIcon, RefreshIcon, ShieldLockIcon } from "../components/Icons";

const CHOICES: { id: Policy; label: string }[] = [
  { id: "allow", label: "Allow" },
  { id: "ask", label: "Ask" },
  { id: "block", label: "Block" },
];

const AUTONOMY_TIERS: { id: AutonomyLevel; title: string; detail: string }[] = [
  {
    id: "supervised",
    title: "Supervised",
    detail: "Prompt before every mapped system, file, browser, or external action (blocked ones stay blocked).",
  },
  {
    id: "standard",
    title: "Standard",
    detail: "Read-only checks and downloads run smoothly; file edits, commands, and changes ask first.",
  },
  {
    id: "full",
    title: "Full",
    detail: "Everyday edits, commands, apps, and windows run automatically; HIGH-risk locked actions still ask.",
  },
];

type HistoryFilter = "all" | "denied" | "high";

function formatTs(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 19).replace("T", " ");
  return d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

function summarizeArgs(raw: string, err: string | null): string {
  if (err) return err;
  try {
    const obj = JSON.parse(raw) as Record<string, unknown>;
    const entries = Object.entries(obj).filter(([, v]) => v !== null && v !== undefined && v !== "");
    if (!entries.length) return "—";
    return entries
      .slice(0, 3)
      .map(([k, v]) => `${k}: ${typeof v === "string" ? v : JSON.stringify(v)}`)
      .join(", ");
  } catch {
    return raw || "—";
  }
}

/** Allow / Ask / Block + 3-tier Autonomy + Action Audit History. Locked HIGH-risk capabilities never auto-allow. */
export default function PermissionsCard({
  conn,
  fullControl = false,
  autonomyLevel = "standard",
  onChanged,
}: {
  conn: Connection | null;
  fullControl?: boolean;
  autonomyLevel?: AutonomyLevel;
  onChanged: () => void;
}) {
  const [rows, setRows] = useState<Permission[] | null>(null);
  const [history, setHistory] = useState<ActionHistoryEntry[] | null>(null);
  const [filter, setFilter] = useState<HistoryFilter>("all");
  const [historyOpen, setHistoryOpen] = useState(false);
  const [note, setNote] = useState<{ tone: "ok" | "bad"; text: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [loadingHistory, setLoadingHistory] = useState(false);

  const loadPermissions = useCallback(() => {
    if (!conn) return;
    getPermissions(conn)
      .then(setRows)
      .catch((e) => setNote({ tone: "bad", text: (e as Error).message }));
  }, [conn]);

  const loadHistory = useCallback(() => {
    if (!conn) return;
    setLoadingHistory(true);
    const params =
      filter === "high"
        ? { limit: 100, risk_tier: "HIGH" }
        : { limit: 100 };
    getActionHistory(conn, params)
      .then(setHistory)
      .catch((e) => setNote({ tone: "bad", text: (e as Error).message }))
      .finally(() => setLoadingHistory(false));
  }, [conn, filter]);

  useEffect(() => {
    loadPermissions();
  }, [loadPermissions, fullControl, autonomyLevel]);

  useEffect(() => {
    if (historyOpen) loadHistory();
  }, [historyOpen, loadHistory]);

  const set = async (body: Parameters<typeof putSettings>[1], okText: string) => {
    if (!conn) return;
    setBusy(true);
    try {
      await putSettings(conn, body);
      setNote({ tone: "ok", text: okText });
      onChanged();
      loadPermissions();
    } catch (e) {
      setNote({ tone: "bad", text: (e as Error).message });
    } finally {
      setBusy(false);
    }
  };

  const activeTier: AutonomyLevel = autonomyLevel || (fullControl ? "full" : "standard");
  const visibleHistory = (history ?? []).filter((entry) => {
    if (filter === "denied") return entry.outcome === "denied" || entry.outcome === "blocked";
    if (filter === "high") return entry.risk_tier === "HIGH";
    return true;
  });

  return (
    <>
      <section className="card">
        <h2 className="card-title-row"><ShieldLockIcon size={16} /><span>Autonomy &amp; Permissions</span></h2>
        <p className="dim small">
          Choose how much JARVIS may do automatically. Locked HIGH-risk capabilities always ask for confirmation at every
          autonomy level.
        </p>

        <div className="autonomy-grid" role="radiogroup" aria-label="Autonomy level">
          {AUTONOMY_TIERS.map((tier) => {
            const on = activeTier === tier.id;
            return (
              <button
                key={tier.id}
                type="button"
                role="radio"
                aria-checked={on}
                disabled={busy}
                className={`autonomy-tile ${on ? "on" : ""}`}
                onClick={() =>
                  tier.id !== activeTier &&
                  set(
                    { autonomy_level: tier.id, full_control: tier.id === "full" },
                    `Autonomy set to ${tier.title}. Locked HIGH-risk capabilities still ask.`,
                  )
                }
              >
                <span className="autonomy-title">{tier.title}</span>
                <span className="dim small">{tier.detail}</span>
              </button>
            );
          })}
        </div>

        {rows === null ? (
          <div className="skeleton-list" aria-busy="true">
            <div className="skeleton-row" />
            <div className="skeleton-row" />
            <div className="skeleton-row short" />
          </div>
        ) : (
          <ul className="perms">
            {rows.map((p) => (
              <li key={p.id}>
                <span className="perm-label">
                  {p.label}
                  {p.risk_tier && <em className={`perm-tier tier-${p.risk_tier.toLowerCase()}`}>{p.risk_tier}</em>}
                  {p.locked && <em className="perm-lock" title="Can be blocked, never allowed without asking">always asks</em>}
                </span>
                <span className="seg" role="radiogroup" aria-label={p.label}>
                  {CHOICES.map((c) => (
                    <button
                      key={c.id}
                      role="radio"
                      aria-checked={p.policy === c.id}
                      className={p.policy === c.id ? "on" : ""}
                      disabled={busy || (p.locked && c.id === "allow")}
                      onClick={() => p.policy !== c.id && set({ permissions: { [p.id]: c.id } }, `${p.label}: ${c.label}.`)}
                    >
                      {c.label}
                    </button>
                  ))}
                </span>
              </li>
            ))}
          </ul>
        )}
        {note && <p className={`${note.tone} small`}>{note.text}</p>}
      </section>

      <section className="card">
        <div className="card-head">
          <h2>Action History</h2>
          <div className="row-actions">
            {historyOpen && (
              <button
                type="button"
                className="ghost small-btn icon-btn"
                disabled={!conn || loadingHistory}
                onClick={loadHistory}
              >
                <RefreshIcon size={13} />
                <span>{loadingHistory ? "Refreshing…" : "Refresh"}</span>
              </button>
            )}
            <button
              type="button"
              className="ghost small-btn"
              onClick={() => setHistoryOpen((v) => !v)}
            >
              {historyOpen ? "Hide history" : "Show history"}
            </button>
          </div>
        </div>
        <p className="dim small">Audit log of tool calls, risk tiers, and approval outcomes (newest first; secrets scrubbed).</p>
        {historyOpen && (
          <>
            <div className="chips history-filters" role="group" aria-label="Filter action history">
              {(
                [
                  { id: "all", label: "All" },
                  { id: "denied", label: "Denied / Blocked" },
                  { id: "high", label: "High Risk" },
                ] as { id: HistoryFilter; label: string }[]
              ).map((f) => (
                <button
                  key={f.id}
                  type="button"
                  className={filter === f.id ? "on" : ""}
                  onClick={() => setFilter(f.id)}
                >
                  {f.label}
                </button>
              ))}
            </div>
            {loadingHistory && history === null ? (
              <div className="skeleton-list" aria-busy="true">
                <div className="skeleton-row" />
                <div className="skeleton-row" />
                <div className="skeleton-row short" />
              </div>
            ) : visibleHistory.length === 0 ? (
              <p className="dim small">No matching action history recorded yet.</p>
            ) : (
              <ul className="audit-list">
                {visibleHistory.map((item) => (
                  <li key={item.id} className="audit-row">
                    <div className="audit-top">
                      <span className="audit-tool">{item.tool_name}</span>
                      <span className="audit-meta">
                        {item.capability && <span className="audit-cap">{item.capability}</span>}
                        {item.risk_tier && (
                          <em className={`perm-tier tier-${item.risk_tier.toLowerCase()}`}>{item.risk_tier}</em>
                        )}
                        <span className={`audit-outcome out-${item.outcome}`}>
                          {item.policy ? (
                            <>
                              {item.policy} <ArrowRightIcon size={11} /> {item.outcome}
                            </>
                          ) : (
                            item.outcome
                          )}
                        </span>
                      </span>
                    </div>
                    <div className="audit-sub">
                      <span className="audit-summary" title={summarizeArgs(item.tool_args, item.error_msg)}>
                        {summarizeArgs(item.tool_args, item.error_msg)}
                      </span>
                      <span className="audit-ts">{formatTs(item.ts)}</span>
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </>
        )}
      </section>
    </>
  );
}
