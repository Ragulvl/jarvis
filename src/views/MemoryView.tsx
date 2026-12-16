import { ChangeEvent, useCallback, useEffect, useRef, useState } from "react";
import {
  MEMORY_TYPES,
  Memory,
  MemoryType,
  deleteMemory,
  exportMemoriesToFile,
  importMemories,
  listMemories,
  patchMemory,
} from "../api";
import GlassSelect from "../components/GlassSelect";
import type { Connection } from "../shell";

type Note = { tone: "ok" | "bad"; text: string } | null;

const fmtDate = (t: number) => new Date(t * 1000).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });

export default function MemoryView({ conn }: { conn: Connection | null }) {
  const [items, setItems] = useState<Memory[] | null>(null);
  const [type, setType] = useState<MemoryType | "">("");
  const [q, setQ] = useState("");
  const [editing, setEditing] = useState<string | null>(null);
  const [draft, setDraft] = useState<{ type: MemoryType; subject: string; content: string; importance: number } | null>(null);
  const [confirmDelete, setConfirmDelete] = useState<string | null>(null);
  const [note, setNote] = useState<Note>(null);
  const [busy, setBusy] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);

  const load = useCallback(async () => {
    if (!conn) return;
    try {
      setItems(await listMemories(conn, type || undefined, q.trim() || undefined));
    } catch (e) {
      setItems([]);
      setNote({ tone: "bad", text: (e as Error).message });
    }
  }, [conn, type, q]);

  useEffect(() => {
    load();
  }, [load]);

  const startEdit = (m: Memory) => {
    setEditing(m.id);
    setDraft({ type: m.type, subject: m.subject, content: m.content, importance: m.importance });
  };

  const saveEdit = async () => {
    if (!conn || !editing || !draft || busy || !draft.content.trim()) return;
    setBusy(true);
    try {
      await patchMemory(conn, editing, draft);
      setNote({ tone: "ok", text: "Memory updated." });
      setEditing(null);
      await load();
    } catch (e) {
      setNote({ tone: "bad", text: (e as Error).message });
    } finally {
      setBusy(false);
    }
  };

  const remove = async (id: string) => {
    if (!conn || busy) return;
    setBusy(true);
    try {
      await deleteMemory(conn, id);
      setNote({ tone: "ok", text: "Memory deleted permanently." });
      await load();
    } catch (e) {
      setNote({ tone: "bad", text: (e as Error).message });
    } finally {
      setBusy(false);
      setConfirmDelete(null);
    }
  };

  const doExport = async () => {
    if (!conn || busy) return;
    setBusy(true);
    try {
      const r = await exportMemoriesToFile(conn);
      setNote({ tone: "ok", text: `Exported ${r.count} memories to ${r.path}` });
    } catch (e) {
      setNote({ tone: "bad", text: (e as Error).message });
    } finally {
      setBusy(false);
    }
  };

  const doImport = async (e: ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = "";
    if (!conn || !file || busy) return;
    setBusy(true);
    try {
      const parsed = JSON.parse(await file.text());
      const list = Array.isArray(parsed) ? parsed : parsed.memories;
      if (!Array.isArray(list)) throw new Error("That file does not contain a list of memories.");
      const r = await importMemories(conn, list);
      setNote({ tone: "ok", text: `Imported ${r.added}; skipped ${r.skipped} (duplicates or invalid).` });
      await load();
    } catch (err) {
      setNote({ tone: "bad", text: `Import failed: ${(err as Error).message}` });
    } finally {
      setBusy(false);
    }
  };

  if (!conn) return <div className="view-msg">Waiting for the backend to come online…</div>;

  return (
    <div className="memory">
      <div className="toolbar">
        <div className="chips" role="tablist">
          <button type="button" className={type === "" ? "on" : ""} onClick={() => setType("")}>All</button>
          {MEMORY_TYPES.map((t) => (
            <button key={t} type="button" className={type === t ? "on" : ""} onClick={() => setType(t)}>
              {t[0].toUpperCase() + t.slice(1)}
            </button>
          ))}
        </div>
        <input className="search" placeholder="Search memories" value={q} onChange={(e) => setQ(e.target.value)} />
        <button type="button" className="ghost" disabled={busy} onClick={doExport}>Export</button>
        <button type="button" className="ghost" disabled={busy} onClick={() => fileInput.current?.click()}>Import</button>
        <input ref={fileInput} type="file" accept=".json,application/json" hidden onChange={doImport} />
      </div>
      {note && <p className={`notice ${note.tone}`}>{note.text}</p>}

      {items === null ? (
        <div className="skeleton-list" aria-busy="true">
          <div className="skeleton-row" />
          <div className="skeleton-row" />
          <div className="skeleton-row short" />
        </div>
      ) : (
        <ul className="mem-list">
          {items.map((m) =>
            editing === m.id && draft ? (
              <li key={m.id} className="mem editing">
                <div className="grid3">
                  <GlassSelect
                    ariaLabel="Memory type"
                    value={draft.type}
                    options={MEMORY_TYPES.map((t) => ({ value: t, label: t[0].toUpperCase() + t.slice(1) }))}
                    onChange={(val) => setDraft({ ...draft, type: val as MemoryType })}
                  />
                  <input value={draft.subject} onChange={(e) => setDraft({ ...draft, subject: e.target.value })} aria-label="Subject" />
                  <label className="imp">
                    Importance
                    <input
                      type="number" min={0} max={1} step={0.1} value={draft.importance}
                      onChange={(e) => setDraft({ ...draft, importance: Number(e.target.value) })}
                    />
                  </label>
                </div>
                <textarea rows={2} value={draft.content} onChange={(e) => setDraft({ ...draft, content: e.target.value })} aria-label="Content" />
                <div className="row-actions">
                  <button type="button" disabled={busy || !draft.content.trim()} onClick={saveEdit}>{busy ? "Saving…" : "Save"}</button>
                  <button type="button" className="ghost" disabled={busy} onClick={() => setEditing(null)}>Cancel</button>
                </div>
              </li>
            ) : (
              <li key={m.id} className="mem">
                <span className={`tag t-${m.type}`}>{m.type}</span>
                <div className="mem-body">
                  <div className="mem-content">{m.content}</div>
                  <div className="mem-meta">
                    {m.subject} · importance {m.importance.toFixed(1)} · updated {fmtDate(m.updated_at)} · used {m.access_count}×
                  </div>
                </div>
                {confirmDelete === m.id ? (
                  <span className="row-actions">
                    <button type="button" className="danger" disabled={busy} onClick={() => remove(m.id)}>Delete</button>
                    <button type="button" className="ghost" disabled={busy} onClick={() => setConfirmDelete(null)}>Keep</button>
                  </span>
                ) : (
                  <span className="row-actions">
                    <button type="button" className="ghost" disabled={busy} onClick={() => startEdit(m)}>Edit</button>
                    <button type="button" className="ghost" disabled={busy} onClick={() => setConfirmDelete(m.id)}>Delete</button>
                  </span>
                )}
              </li>
            ),
          )}
          {items.length === 0 && (
            <li className="dim">
              {q || type ? "Nothing matches." : "Nothing remembered yet. JARVIS saves durable facts from your conversations."}
            </li>
          )}
        </ul>
      )}
    </div>
  );
}
