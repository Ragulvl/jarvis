import { useEffect, useState } from "react";
import type { Connection } from "../shell";
import { emergencyStop } from "../api";
import { EmergencyStopIcon } from "./Icons";

/** The red STOP button: stops every task, pending approval and all speech, now.
 *  Same thing Ctrl+Alt+Shift+S does from any app. */
export default function EmergencyStop({ conn }: { conn: Connection | null }) {
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(false);

  useEffect(() => {
    if (!done) return;
    const t = window.setTimeout(() => setDone(false), 2500);
    return () => window.clearTimeout(t);
  }, [done]);

  const stop = () => {
    if (!conn || busy) return;
    setBusy(true);
    emergencyStop(conn)
      .catch(() => {}) // even unreachable, the hotkey and the voice channel still work
      .finally(() => {
        setBusy(false);
        setDone(true);
      });
  };

  return (
    <button
      className={`stop-btn ${done ? "done" : ""}`}
      onClick={stop}
      disabled={!conn || busy}
      title="Stop everything now (Ctrl+Alt+Shift+S)"
      aria-label="Emergency stop"
    >
      <EmergencyStopIcon size={13} />
      <span>{done ? "Stopped" : "STOP"}</span>
    </button>
  );
}
