import { useRef, useState } from "react";
import { PingResult, ShellStatus, pingAgent, restartServices } from "../shell";
import type { Connection } from "../shell";
import type { Telemetry } from "../telemetry";
import { Spark, Stat } from "../widgets";

const fmtUptime = (s: number) => {
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  return h > 0 ? `${h}h ${m}m` : m > 0 ? `${m}m ${Math.floor(s % 60)}s` : `${Math.floor(s)}s`;
};

const fmtAgo = (epoch: number | null | undefined) =>
  epoch ? new Date(epoch * 1000).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "—";

export default function SystemPanel({ status, conn, tel }: { status: ShellStatus | null; conn: Connection | null; tel: Telemetry }) {
  const [ping, setPing] = useState<PingResult | null>(null);
  const [busy, setBusy] = useState(false);
  const logStreamRef = useRef<HTMLDivElement>(null);
  const s = tel.agent?.stats ?? {};
  const agentOnline = status?.agent === "online";

  return (
    <div className="system">
      <section className="card">
        <h2>Services</h2>
        <Stat k="Backend" cap v={status?.backend ?? "starting"} tone={status?.backend === "online" ? "ok" : "warn"} />
        <Stat k="Desktop agent" cap v={status?.agent ?? "waiting"} tone={agentOnline ? "ok" : "warn"} />
        <Stat k="Port" v={status?.port ? `${status.port}${status.attached_to_existing ? " (attached)" : ""}` : "—"} />
        <Stat k="Uptime" v={tel.health ? fmtUptime(tel.health.uptime_s) : "—"} />
        <Stat k="Agent heartbeat" v={tel.agent?.heartbeat_age_s != null ? `${tel.agent.heartbeat_age_s.toFixed(1)}s ago` : "—"} />
        {status && (status.backend_restarts > 0 || status.agent_restarts > 0) && (
          <Stat k="Auto-restarts" v={`backend ${status.backend_restarts} · agent ${status.agent_restarts}`} tone="warn" />
        )}
        {status?.detail && <pre className="sys-error">{status.detail}</pre>}
        <div className="sys-actions">
          <button
            type="button"
            disabled={!conn || !agentOnline || busy}
            onClick={async () => {
              if (!conn) return;
              setBusy(true);
              try {
                setPing(await pingAgent(conn));
              } catch (e) {
                setPing({ ok: false, message: (e as Error).message });
              } finally {
                setBusy(false);
              }
            }}
          >
            {busy ? "Pinging…" : "Ping agent"}
          </button>
          {(status?.failed || status?.overall === "degraded") && (
            <button type="button" className="ghost" onClick={() => restartServices()}>Retry startup</button>
          )}
        </div>
        {ping && <p className={ping.ok ? "ok small" : "bad small"}>{ping.ok ? `Round trip ${ping.round_trip_ms} ms` : ping.message}</p>}
      </section>

      <section className="card">
        <h2>Processor</h2>
        <Spark data={tel.cpu} current={s.cpu_percent} unit="%" />
      </section>

      <section className="card">
        <h2>Memory</h2>
        <Spark data={tel.ram} current={s.ram_percent} unit="%" />
        {s.ram_used_gb !== undefined && <div className="dim small">{s.ram_used_gb} / {s.ram_total_gb} GB in use</div>}
      </section>

      <section className="card">
        <h2>Machine</h2>
        <Stat
          k="Storage (C:)"
          v={
            s.disk_percent != null
              ? s.disk_used_gb != null && s.disk_total_gb != null
                ? `${s.disk_used_gb} / ${s.disk_total_gb} GB (${s.disk_percent.toFixed(0)}% used)`
                : `${s.disk_percent.toFixed(0)}% used`
              : "—"
          }
        />
        <Stat k="Battery" v={s.battery_percent != null ? `${s.battery_percent}%${s.battery_plugged ? " (charging)" : ""}` : "none"} />
        <Stat k="Network" v={s.net_down_kbps !== undefined ? `↓ ${s.net_down_kbps} · ↑ ${s.net_up_kbps} KB/s` : "—"} />
      </section>

      <section className="card">
        <h2>Memory Store</h2>
        {!tel.memory ? (
          <div className="skeleton-list" aria-busy="true">
            <div className="skeleton-row" />
            <div className="skeleton-row short" />
          </div>
        ) : (
          <>
            <Stat k="Saved memories" v={tel.memory.total} />
            <Stat k="Last updated" v={fmtAgo(tel.memory.last_updated)} />
            {Object.keys(tel.memory.by_type ?? {}).length > 0 && (
              <div className="mem-stat-pills">
                {Object.entries(tel.memory.by_type).map(([kind, count]) => (
                  <span key={kind} className={`badge t-${kind}`}>
                    {kind}: {count}
                  </span>
                ))}
              </div>
            )}
          </>
        )}
      </section>

      <section className="card">
        <details
          className="optional-panel"
          onToggle={(e) => {
            if (e.currentTarget.open) {
              requestAnimationFrame(() => {
                const el = logStreamRef.current;
                if (el) el.scrollTop = el.scrollHeight;
              });
            }
          }}
        >
          <summary>
            <span>Recent logs (backend)</span>
            <span className="badge">{tel.logs.length}</span>
          </summary>
          <div className="optional-body">
            {tel.logs.length === 0 ? (
              <p className="dim small">No log lines recorded yet.</p>
            ) : (
              <div ref={logStreamRef} className="log-stream" role="log">
                {tel.logs.slice(-30).map((line, i) => (
                  <div key={`${line.ts}-${i}`} className={`log-line lvl-${line.level.toLowerCase()}`}>
                    <span className="log-ts">{line.ts.slice(11, 19) || line.ts}</span>
                    <span className="log-lvl">{line.level}</span>
                    <span className="log-msg">{line.msg}</span>
                  </div>
                ))}
              </div>
            )}
          </div>
        </details>
      </section>
    </div>
  );
}
