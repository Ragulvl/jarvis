import { useEffect, useRef, useState } from "react";
import type { Connection } from "./shell";
import type { MemoryStats } from "./api";

export interface AgentStats {
  cpu_percent: number;
  ram_percent: number;
  ram_used_gb?: number;
  ram_total_gb?: number;
  disk_percent?: number | null;
  disk_used_gb?: number | null;
  disk_total_gb?: number | null;
  disk_free_gb?: number | null;
  battery_percent?: number | null;
  battery_plugged?: boolean | null;
  net_down_kbps?: number;
  net_up_kbps?: number;
}

export interface AgentDetails {
  connected: boolean;
  info: { version?: string; pid?: number; os?: string };
  stats: Partial<AgentStats>;
  heartbeat_age_s: number | null;
}

export interface BackendHealth {
  version: string;
  build_sha?: string;
  build_time?: string;
  frozen?: boolean;
  pid: number;
  uptime_s: number;
  agent_connected: boolean;
}

export interface LogLine {
  ts: string;
  level: string;
  msg: string;
}

export type LogFile = "backend" | "agent" | "error";

const HISTORY = 60;

export interface Telemetry {
  reachable: boolean;
  health: BackendHealth | null;
  agent: AgentDetails | null;
  cpu: number[];
  ram: number[];
  logs: LogLine[];
  memory: MemoryStats | null;
}

const empty: Telemetry = { reachable: false, health: null, agent: null, cpu: [], ram: [], logs: [], memory: null };

/** Polls the backend while visible and online. Only fetches logs/memory when `details` is true (System drawer). */
export function useTelemetry(conn: Connection | null, logFile: LogFile, details = false): Telemetry {
  const [t, setT] = useState<Telemetry>(empty);
  const lastAge = useRef<number | null>(null);
  const logFileRef = useRef(logFile);
  logFileRef.current = logFile;
  const detailsRef = useRef(details);
  detailsRef.current = details;

  useEffect(() => {
    if (!conn) {
      setT(empty);
      lastAge.current = null;
      return;
    }
    let stopped = false;
    const base = `http://127.0.0.1:${conn.port}`;
    const auth = { Authorization: `Bearer ${conn.token}` };

    const tick = async (force = false) => {
      if (stopped || (document.hidden && !force)) return;
      const wantDetails = detailsRef.current;
      try {
        const [h, a, l, m] = await Promise.all([
          fetch(`${base}/health`).then((r) => r.json() as Promise<BackendHealth>),
          fetch(`${base}/api/agent`, { headers: auth }).then((r) => r.json() as Promise<AgentDetails>),
          wantDetails
            ? fetch(`${base}/api/logs?file=${logFileRef.current}&n=60`, { headers: auth }).then(
                (r) => r.json() as Promise<{ lines: LogLine[] }>,
              )
            : Promise.resolve(null),
          wantDetails
            ? fetch(`${base}/api/memories/stats`, { headers: auth }).then((r) =>
                r.ok ? (r.json() as Promise<MemoryStats>) : null,
              )
            : Promise.resolve(null),
        ]);
        if (stopped) return;
        setT((prev) => {
          const age = a.heartbeat_age_s;
          const fresh = a.connected && age !== null && (lastAge.current === null || age < lastAge.current);
          lastAge.current = age;
          const push = (arr: number[], v: number | undefined) =>
            fresh && typeof v === "number" ? [...arr, v].slice(-HISTORY) : arr;
          const nextLogs = l ? l.lines : prev.logs;
          const nextMem = m ?? prev.memory;
          if (
            !wantDetails &&
            !fresh &&
            prev.reachable &&
            prev.agent?.connected === a.connected &&
            prev.agent?.stats?.cpu_percent === a.stats.cpu_percent &&
            prev.agent?.stats?.ram_percent === a.stats.ram_percent &&
            prev.agent?.stats?.disk_percent === a.stats.disk_percent &&
            prev.agent?.stats?.disk_used_gb === a.stats.disk_used_gb &&
            prev.agent?.stats?.ram_used_gb === a.stats.ram_used_gb
          ) {
            return prev;
          }
          return {
            reachable: true,
            health: h,
            agent: a,
            cpu: push(prev.cpu, a.stats.cpu_percent),
            ram: push(prev.ram, a.stats.ram_percent),
            logs: nextLogs,
            memory: nextMem,
          };
        });
      } catch {
        if (!stopped) setT((prev) => (prev.reachable ? { ...prev, reachable: false } : prev));
      }
    };

    tick(true);
    const id = window.setInterval(() => tick(false), 2000);
    const onVis = () => {
      if (!document.hidden) tick(true);
    };
    document.addEventListener("visibilitychange", onVis);
    return () => {
      stopped = true;
      window.clearInterval(id);
      document.removeEventListener("visibilitychange", onVis);
    };
  }, [conn, details]);

  return t;
}
