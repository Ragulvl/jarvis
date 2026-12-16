import { useEffect, useState } from "react";
import { TaskOffer, TaskView, controlTask, getTask } from "../api";
import { ChevronDownIcon } from "../components/Icons";
import type { Connection } from "../shell";

const STATUS: Record<string, string> = {
  running: "Working",
  paused: "Paused",
  taken_over: "Your turn: JARVIS is waiting",
};

/** The running task: its plan, the step JARVIS is on, the last few actions, and the user's controls.
 *  After a restart, an interrupted task is offered here instead. */
export default function TaskPanel({ conn }: { conn: Connection | null }) {
  const [task, setTask] = useState<TaskView | null>(null);
  const [offer, setOffer] = useState<TaskOffer | null>(null);
  const [busy, setBusy] = useState(false);
  const [collapsed, setCollapsed] = useState(false);

  useEffect(() => {
    if (!task && !offer) setCollapsed(false);
  }, [task, offer]);

  useEffect(() => {
    if (!conn) return;
    let alive = true;
    let timer: number | undefined;
    let lastTaskJson = "null";
    let lastOfferJson = "null";

    const schedule = (delayMs: number) => {
      if (!alive) return;
      window.clearTimeout(timer);
      timer = window.setTimeout(() => void poll(), delayMs);
    };

    const poll = async () => {
      if (!alive) return;
      if (document.hidden) {
        schedule(5000);
        return;
      }
      let nextDelay = 5000;
      try {
        const r = await getTask(conn);
        if (!alive) return;
        const taskJson = JSON.stringify(r.task ?? null);
        const offerJson = JSON.stringify(r.offer ?? null);
        if (taskJson !== lastTaskJson) {
          lastTaskJson = taskJson;
          setTask(r.task);
        }
        if (offerJson !== lastOfferJson) {
          lastOfferJson = offerJson;
          setOffer(r.offer);
        }
        if (r.task) nextDelay = 1200;
      } catch {
        /* backend restarting */
      }
      schedule(nextDelay);
    };

    const onVis = () => {
      if (!document.hidden && alive) void poll();
    };
    document.addEventListener("visibilitychange", onVis);
    void poll();
    return () => {
      alive = false;
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVis);
    };
  }, [conn]);

  const act = async (id: string, what: string) => {
    if (!conn) return;
    setBusy(true);
    try {
      const r = await controlTask(conn, id, what);
      if (what === "continue" && r.prompt) {
        setOffer(null);
        window.dispatchEvent(new CustomEvent("jarvis:voice-text", { detail: r.prompt }));
      } else if (what === "dismiss") setOffer(null);
      else if (r.id) setTask(r as TaskView);
    } catch {
      /* the task ended meanwhile; the next poll shows that */
    } finally {
      setBusy(false);
    }
  };

  if (task) {
    const t = task;
    if (collapsed) {
      return (
        <aside className="task-panel task-panel-collapsed glass" aria-label="Task">
          <button
            type="button"
            className="task-collapse-pill"
            onClick={() => setCollapsed(false)}
            aria-expanded={false}
            title={`${t.goal} — Click to expand`}
          >
            <span className={`task-dot ${t.status}`} />
            <span className="task-pill-label">Task {t.status === "running" ? "running" : (STATUS[t.status] ?? t.status).toLowerCase()}</span>
            <span className="dim small">{t.steps_taken} steps · Expand</span>
            <ChevronDownIcon size={13} className="task-chev" />
          </button>
        </aside>
      );
    }
    return (
      <aside className="task-panel glass" aria-label="Task">
        <div className="task-head">
          <span className={`task-dot ${t.status}`} />
          <strong>{STATUS[t.status] ?? t.status}</strong>
          <span className="dim small">{t.steps_taken} steps</span>
          <button
            type="button"
            className="task-toggle"
            onClick={() => setCollapsed(true)}
            aria-expanded={true}
            aria-label="Collapse task panel"
            title="Collapse task panel"
          >
            <ChevronDownIcon size={13} className="task-chev open" />
          </button>
        </div>
        <div className="task-goal">{t.goal}</div>
        {t.plan.length > 0 && (
          <ol className="task-plan">
            {t.plan.map((s, i) => (
              <li key={i} className={i < t.current ? "done" : i === t.current ? "now" : ""}>{s}</li>
            ))}
          </ol>
        )}
        {t.thought && <p className="task-thought" title={t.thought}>{t.thought}</p>}
        {t.advice && <p className="task-advice" title={t.advice}>Advisor: {t.advice}</p>}
        {t.actions.length > 0 && (
          <ul className="task-acts">
            {t.actions.slice(-3).map((a, i) => (
              <li key={i} className={a.status}>{a.label}</li>
            ))}
          </ul>
        )}
        <div className="task-buttons">
          {t.status === "running" && <button disabled={busy} onClick={() => act(t.id, "pause")}>Pause</button>}
          {t.status === "paused" && <button disabled={busy} onClick={() => act(t.id, "resume")}>Resume</button>}
          {t.status === "taken_over"
            ? <button disabled={busy} onClick={() => act(t.id, "hand_back")}>Hand back</button>
            : <button className="ghost" disabled={busy} onClick={() => act(t.id, "take_over")}>Take over</button>}
          <button className="danger" disabled={busy} onClick={() => act(t.id, "stop")}>Stop</button>
        </div>
        <p className="dim small">Ctrl+Alt+Shift+S stops everything.</p>
      </aside>
    );
  }
  if (offer) {
    if (collapsed) {
      return (
        <aside className="task-panel task-panel-collapsed glass" aria-label="Interrupted task">
          <button
            type="button"
            className="task-collapse-pill"
            onClick={() => setCollapsed(false)}
            aria-expanded={false}
            title={`${offer.goal} — Click to expand`}
          >
            <span className="task-dot paused" />
            <span className="task-pill-label">Interrupted task</span>
            <span className="dim small">Expand</span>
            <ChevronDownIcon size={13} className="task-chev" />
          </button>
        </aside>
      );
    }
    return (
      <aside className="task-panel glass" aria-label="Interrupted task">
        <div className="task-head">
          <strong>Interrupted when JARVIS closed</strong>
          <button
            type="button"
            className="task-toggle"
            onClick={() => setCollapsed(true)}
            aria-expanded={true}
            aria-label="Collapse task panel"
            title="Collapse task panel"
          >
            <ChevronDownIcon size={13} className="task-chev open" />
          </button>
        </div>
        <div className="task-goal">{offer.goal}</div>
        {offer.done_steps.length > 0 && <p className="dim small">{offer.done_steps.length} steps were done.</p>}
        <div className="task-buttons">
          <button disabled={busy} onClick={() => act(offer.id, "continue")}>Continue</button>
          <button className="ghost" disabled={busy} onClick={() => act(offer.id, "dismiss")}>Dismiss</button>
        </div>
      </aside>
    );
  }
  return null;
}
