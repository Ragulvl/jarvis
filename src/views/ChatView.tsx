import { KeyboardEvent, ReactNode, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { ActionEvent, BROWSER_TOOLS, ConnectionLostError, Message, answerConfirmation, bargeVoice, forSpeech, getMessages, listenNow, speak, stopSpeaking, streamChat, toggleBrowserPanel } from "../api";
import { webVoiceAudio } from "../voiceAudio";
import { AlertCircleIcon, ArrowDownIcon, ArrowRightIcon, BanIcon, CheckIcon, CopyIcon, KeyboardIcon, MicIcon, PhoneOffIcon, StopSquareIcon, WaveformIcon, XCircleIcon } from "../components/Icons";
import Markdown from "../components/Markdown";
import { Activity, emitPulse, emitSend } from "../fx/activity";
import { t } from "../i18n";
import type { Connection } from "../shell";

type Line = Message & { pending?: boolean };

const STARTER_PROMPTS = [
  "Check system health",
  "Summarize what's open",
  "Draft an email",
  "What can you automate?",
];

const ICON: Record<ActionEvent["status"], ReactNode> = {
  running: null,
  awaiting_confirmation: <AlertCircleIcon size={13} />,
  done: <CheckIcon size={13} />,
  failed: <XCircleIcon size={13} />,
  declined: <BanIcon size={13} />,
};

/** One action JARVIS took. Risky ones become an Allow/Deny card until answered. */
function ActionRow({ a, live, onAnswer }: { a: ActionEvent; live: boolean; onAnswer: (ok: boolean) => Promise<void> | void }) {
  const [submitting, setSubmitting] = useState<"allow" | "deny" | null>(null);
  const [answered, setAnswered] = useState(false);
  const choose = async (ok: boolean) => {
    setSubmitting(ok ? "allow" : "deny");
    setAnswered(true);
    try {
      await onAnswer(ok);
    } catch {
      setAnswered(false);
    } finally {
      setSubmitting(null);
    }
  };
  if (a.status === "awaiting_confirmation" && live) {
    return (
      <li className="act confirm-card">
        <div className="confirm-title">
          <span className="confirm-badge">PERMISSION</span> {a.label}
        </div>
        {a.detail && a.detail !== "{}" && (
          <details className="confirm-more">
            <summary>Show details</summary>
            <code className="confirm-detail">{a.detail}</code>
          </details>
        )}
        <div className="confirm-buttons">
          <button className="allow" disabled={answered || submitting !== null} onClick={() => void choose(true)}>
            {submitting === "allow" ? "Allowing…" : "Allow"}
          </button>
          <button className="deny" disabled={answered || submitting !== null} onClick={() => void choose(false)}>
            {submitting === "deny" ? "Denying…" : "Deny"}
          </button>
        </div>
      </li>
    );
  }
  const status = a.status === "awaiting_confirmation" ? "declined" : a.status;
  if (a.quiet) {
    return <li className="act-quiet" title={a.error || undefined}>{a.label}{status === "failed" ? " (failed)" : ""}</li>;
  }
  return (
    <li className={`act ${status}`} title={a.error || undefined}>
      <span className="act-icon">{status === "running" ? <i className="spin-dot" /> : ICON[status]}</span>
      <span className="act-label">{a.label}</span>
      {status === "failed" && a.error && <span className="act-err">{a.error}</span>}
      {status === "declined" && <span className="act-err">not done</span>}
    </li>
  );
}

function CopyReplyButton({ text }: { text: string }) {
  const [copied, setCopied] = useState(false);
  const copy = () => {
    navigator.clipboard?.writeText(text).then(() => {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    }).catch(() => {});
  };
  return (
    <button type="button" className="msg-copy" onClick={copy} aria-label="Copy reply" title={copied ? "Copied!" : "Copy reply"}>
      {copied ? <CheckIcon size={12} /> : <CopyIcon size={12} />}
      <span>{copied ? "Copied" : "Copy"}</span>
    </button>
  );
}
type Notice = { tone: "warn" | "bad" | "dim"; text: string };
type Voice = "off" | "listening" | "transcribing" | "thinking" | "working" | "awaiting_confirm" | "reconnecting" | "speaking" | "connecting" | "live";

const HINT: Record<Voice, string> = {
  off: "Say “Hey JARVIS” · tap mic · or type anytime",
  connecting: "Connecting…",
  reconnecting: "Reconnecting…",
  live: "Listening. Just talk",
  thinking: "Thinking…",
  working: "Working…",
  awaiting_confirm: "Say Yes or Cancel · End Call to hang up",
  speaking: "Speaking · Just talk to interrupt",
  listening: "Listening…",
  transcribing: "Understanding…",
};

const INPUT_KEY = "jarvis.input"; // remembers whether the keyboard was chosen over voice
function prefersText(): boolean {
  try {
    return localStorage.getItem(INPUT_KEY) === "text";
  } catch {
    return false;
  }
}

function greeting(address: string) {
  const h = new Date().getHours();
  const part = h < 5 ? "Working late" : h < 12 ? "Good morning" : h < 17 ? "Good afternoon" : "Good evening";
  return `${part}, ${address}.`;
}

export default function ChatView({
  conn,
  configured,
  address,
  conversationId,
  onConversation,
  onActivity,
  goSettings,
  reload = 0,
  voice = "off",
  voiceHud,
  onStreamingChange,
  onInterruptVoice,
  onTextSubmitStart,
}: {
  conn: Connection | null;
  configured: boolean;
  address: string;
  conversationId: string | null;
  onConversation: (id: string | null, changed: boolean) => void;
  onActivity: (a: Activity) => void;
  goSettings: () => void;
  reload?: number; // bumped when a live voice turn was saved to this conversation
  voice?: Voice;
  voiceHud?: ReactNode;
  onStreamingChange?: (streaming: boolean) => void;
  onInterruptVoice?: () => void;
  onTextSubmitStart?: () => void;
}) {
  const [lines, setLines] = useState<Line[]>([]);
  const [input, setInput] = useState("");
  const [streaming, setStreaming] = useState(false);
  const streamingRef = useRef(false);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [dropped, setDropped] = useState(false); // the stream died mid-reply: offer a resync, never a hanging spinner
  const [showJump, setShowJump] = useState(false);
  const abort = useRef<AbortController | null>(null);
  const setStreamingState = useCallback(
    (on: boolean) => {
      streamingRef.current = on;
      setStreaming(on);
      onStreamingChange?.(on);
    },
    [onStreamingChange],
  );
  const transcriptRef = useRef<HTMLDivElement>(null);
  const bottom = useRef<HTMLDivElement>(null);
  const nearBottomRef = useRef(true);
  const lastScrollTopRef = useRef(0);
  const touchYRef = useRef<number | null>(null);
  const box = useRef<HTMLTextAreaElement>(null);
  // Voice is the normal way to talk to JARVIS; the text box is optional.
  const [typing, setTyping] = useState(prefersText);
  const chooseText = useCallback((on: boolean) => {
    setTyping(on);
    try {
      localStorage.setItem(INPUT_KEY, on ? "text" : "voice");
    } catch {
      /* not remembered; fine */
    }
    if (on) window.setTimeout(() => box.current?.focus(), 0);
  }, []);
  const ownConversation = useRef<string | null>(null);

  // Load a conversation picked from history (but not the one this view just created), or refresh it
  // when a live voice session added to it.
  const lastReload = useRef(reload);
  useEffect(() => {
    if (conversationId === ownConversation.current && reload === lastReload.current) return;
    const sameConvReload = conversationId === ownConversation.current && reload !== lastReload.current;
    if (sameConvReload && streamingRef.current) {
      lastReload.current = reload;
      return;
    }
    if (conversationId !== ownConversation.current && streamingRef.current) {
      abort.current?.abort();
      abort.current = null;
      setStreamingState(false);
    }
    lastReload.current = reload;
    ownConversation.current = conversationId;
    setNotice(null);
    nearBottomRef.current = true;
    lastScrollTopRef.current = 0;
    setShowJump(false);
    if (!conversationId || !conn) {
      setLines([]);
      return;
    }
    let cancelled = false;
    getMessages(conn, conversationId)
      .then((rows) => {
        if (!cancelled) setLines(rows);
      })
      .catch((e) => {
        if (!cancelled) setNotice({ tone: "bad", text: (e as Error).message });
      });
    return () => {
      cancelled = true;
    };
  }, [conversationId, conn, reload, setStreamingState]);

  const onTranscriptScroll = () => {
    const el = transcriptRef.current;
    if (!el) return;
    const prevTop = lastScrollTopRef.current;
    const curTop = el.scrollTop;
    lastScrollTopRef.current = curTop;
    const distFromBottom = el.scrollHeight - curTop - el.clientHeight;
    if (curTop < prevTop - 1 && distFromBottom > 4) {
      nearBottomRef.current = false;
      if (lines.length > 0) setShowJump(true);
      return;
    }
    const near = nearBottomRef.current ? distFromBottom <= 80 : distFromBottom <= 32;
    nearBottomRef.current = near;
    if (near) setShowJump(false);
    else if (lines.length > 0) setShowJump(true);
  };

  useEffect(() => {
    const el = transcriptRef.current;
    if (!el) return;
    if (nearBottomRef.current) {
      if (streaming) el.scrollTop = el.scrollHeight;
      else bottom.current?.scrollIntoView({ block: "end", behavior: "smooth" });
      lastScrollTopRef.current = el.scrollTop;
      setShowJump(false);
    } else if (lines.length > 0) {
      setShowJump(true);
    }
  }, [lines, streaming]);

  const jumpToLatest = () => {
    nearBottomRef.current = true;
    setShowJump(false);
    bottom.current?.scrollIntoView({ block: "end", behavior: "smooth" });
    if (transcriptRef.current) lastScrollTopRef.current = transcriptRef.current.scrollTop;
  };

  // A dropped stream: refetch the conversation instead of re-asking, so nothing is duplicated or lost.
  const resync = () => {
    setDropped(false);
    setNotice(null);
    const id = ownConversation.current ?? conversationId;
    if (id && conn) {
      getMessages(conn, id).then(setLines).catch((e) => setNotice({ tone: "bad", text: (e as Error).message }));
    }
  };

  useLayoutEffect(() => {
    const el = box.current;
    if (!el) return;
    el.style.height = "0px";
    el.style.height = `${Math.min(el.scrollHeight, 140)}px`;
  }, [input, typing]);

  // In voice mode, just starting to type opens the text box with that key.
  useEffect(() => {
    if (typing) return;
    const onKey = (e: globalThis.KeyboardEvent) => {
      const t = e.target as HTMLElement | null;
      if (e.key.length !== 1 || e.ctrlKey || e.metaKey || e.altKey || e.key === " ") return;
      if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.isContentEditable)) return;
      e.preventDefault();
      setInput((v) => v + e.key);
      chooseText(true);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [typing, chooseText]);

  useEffect(() => {
    if (!streaming) onActivity(input.trim() ? "typing" : "idle");
  }, [input, streaming, onActivity]);

  const send = async (spoken?: string) => {
    const text = (spoken ?? input).trim();
    if (!conn || !text || streamingRef.current) return;
    if (spoken === undefined) setInput("");
    const interruptedLiveVoice = voice !== "off";
    const shouldSpeakReply = spoken !== undefined || (!typing && !interruptedLiveVoice);
    if (spoken === undefined) {
      onTextSubmitStart?.();
      if (interruptedLiveVoice) {
        if (onInterruptVoice) {
          onInterruptVoice();
        } else {
          webVoiceAudio.stop();
          void stopSpeaking(conn).catch(() => {});
        }
      }
    }
    setNotice(null);
    setDropped(false);
    emitSend();
    onActivity("thinking");
    const tempUser = `u-${Date.now()}`;
    const tempReply = `r-${Date.now()}`;
    nearBottomRef.current = true;
    setShowJump(false);
    setLines((l) => [...l, { id: tempUser, role: "user", content: text }, { id: tempReply, role: "model", content: "", pending: true }]);
    window.requestAnimationFrame(() => {
      const el = transcriptRef.current;
      if (el) {
        el.scrollTop = el.scrollHeight;
        lastScrollTopRef.current = el.scrollTop;
      }
    });
    setStreamingState(true);
    const ctrl = new AbortController();
    abort.current = ctrl;
    let failed = false;
    let full = "";
    // JARVIS always answers out loud, typed or spoken: each sentence is spoken as soon as it has streamed in, instead of
    // waiting for the whole reply. Everything on screen is spoken, however long; a finished code block is announced
    // ("The code is on screen") and speech carries on after it. A code block still streaming in is waited for.
    let said = 0;
    let firstSpeech = true;
    const sayUpTo = (final: boolean) => {
      if (!conn || !shouldSpeakReply) return;
      const blocks = full.replace(/```[\s\S]*?```/g, "\n⟦code⟧\n");  // finished blocks: stable as the reply grows
      const open = blocks.indexOf("```");  // only a block still streaming in has a bare fence left
      const text = open >= 0 ? blocks.slice(0, open) : blocks;
      const rest = text.slice(said);
      let cut = final ? rest.length : 0;
      if (!final) {
        for (const m of rest.matchAll(/[.!?…](?=\s)|\n/g)) cut = (m.index ?? 0) + m[0].length;
      }
      if (cut <= 0) return;
      said += cut;
      const piece = forSpeech(rest.slice(0, cut).replace(/⟦code⟧/g, " The code is on screen. "));
      if (!piece) return;
      speak(conn, piece, !firstSpeech).catch((e) => setNotice({ tone: "warn", text: `Could not speak the reply: ${(e as Error).message}` }));
      firstSpeech = false;
    };
    // Replies are revealed word by word at a natural pace; the orb pulses with each word.
    let buffer = "";
    let timer: number | undefined;
    let drained: (() => void) | null = null;
    const pump = () => {
      if (!buffer) {
        window.clearInterval(timer);
        timer = undefined;
        drained?.();
        drained = null;
        return;
      }
      let n = Math.max(4, Math.ceil(buffer.length / 45));
      const space = buffer.indexOf(" ", n);
      if (space !== -1 && space - n < 12) n = space + 1;
      const piece = buffer.slice(0, n);
      buffer = buffer.slice(n);
      onActivity("speaking");
      emitPulse();
      setLines((l) => l.map((x) => (x.id === tempReply ? { ...x, content: x.content + piece } : x)));
    };
    const emitRoute = (d: { routed_provider?: string | null; routed_model?: string | null }, refresh = false) => {
      if (!d.routed_provider && !d.routed_model && !refresh) return;
      window.dispatchEvent(
        new CustomEvent("jarvis:route-updated", {
          detail: {
            provider: d.routed_provider ?? undefined,
            model: d.routed_model ?? undefined,
            refresh,
          },
        }),
      );
    };
    try {
      await streamChat(conn, { message: text, conversation_id: conversationId, voice: spoken !== undefined }, ctrl.signal, {
        meta: (d) => {
          emitRoute(d);
          if (d.conversation_id !== ownConversation.current) {
            ownConversation.current = d.conversation_id;
            onConversation(d.conversation_id, true);
          }
          if (d.routed_provider || d.routed_model || d.route_reason) {
            setLines((l) =>
              l.map((x) =>
                x.id === tempReply
                  ? {
                      ...x,
                      routed_provider: d.routed_provider ?? x.routed_provider,
                      routed_model: d.routed_model ?? x.routed_model,
                      route_reason: d.route_reason ?? x.route_reason,
                    }
                  : x,
              ),
            );
          }
        },
        route: (d) => {
          emitRoute(d);
          setLines((l) =>
            l.map((x) =>
              x.id === tempReply
                ? { ...x, routed_provider: d.routed_provider, routed_model: d.routed_model, route_reason: d.route_reason }
                : x,
            ),
          );
        },
        notice: (d) => setNotice({ tone: "warn", text: d.message }),
        delta: (d) => {
          full += d.text;
          sayUpTo(false);
          buffer += d.text;
          if (timer === undefined) timer = window.setInterval(pump, 35);
        },
        done: (d) => {
          emitRoute(d, true);
          if (d.routed_provider || d.routed_model || d.route_reason) {
            setLines((l) =>
              l.map((x) =>
                x.id === tempReply
                  ? {
                      ...x,
                      routed_provider: d.routed_provider ?? x.routed_provider,
                      routed_model: d.routed_model ?? x.routed_model,
                      route_reason: d.route_reason ?? x.route_reason,
                    }
                  : x,
              ),
            );
          }
        },
        error: (d) => {
          failed = true;
          setNotice({ tone: "bad", text: d.message });
        },
        tool: (d) => {
          onActivity(d.status === "awaiting_confirmation" ? "idle" : "thinking");
          if (d.status === "done" && BROWSER_TOOLS[d.tool]) toggleBrowserPanel(BROWSER_TOOLS[d.tool] === "show");
          setLines((l) =>
            l.map((x) => {
              if (x.id !== tempReply) return x;
              const acts = x.actions ?? [];
              const i = acts.findIndex((a) => a.id === d.id);
              return { ...x, actions: i < 0 ? [...acts, d] : acts.map((a, j) => (j === i ? d : a)) };
            }),
          );
        },
      });
    } catch (e) {
      if ((e as Error).name === "AbortError") setNotice({ tone: "dim", text: "Stopped." });
      else if (e instanceof ConnectionLostError) {
        failed = true;
        setDropped(true);
        setNotice({ tone: "bad", text: "Connection lost — the reply may be incomplete." });
      } else {
        failed = true;
        setNotice({ tone: "bad", text: (e as Error).message });
      }
    } finally {
      if (ctrl.signal.aborted && buffer) {
        const rest = buffer;
        buffer = "";
        setLines((l) => l.map((x) => (x.id === tempReply ? { ...x, content: x.content + rest } : x)));
      } else if (timer !== undefined) {
        await new Promise<void>((resolve) => (drained = resolve));
      }
      window.clearInterval(timer);
      const isCurrentStream = abort.current === ctrl;
      if (isCurrentStream) {
        setLines((l) => l.filter((x) => !(x.id === tempReply && !x.content && !x.actions?.length)).map((x) => ({ ...x, pending: false })));
        setStreamingState(false);
        abort.current = null;
        onActivity(failed ? "error" : "idle");
        onConversation(ownConversation.current, true);
        if (!failed && !ctrl.signal.aborted && full.trim()) sayUpTo(true);
        if (typing) box.current?.focus();
      }
    }
  };

  // Push-to-talk: the mic button or Ctrl+Space starts full-duplex WebView2 AEC3 + Live Voice.
  const talk = async () => {
    if (!conn) return;
    if (voice === "off") {
      await webVoiceAudio.start(conn).catch(() => false);
    } else {
      webVoiceAudio.stop();
    }
    listenNow(conn).catch((e) => {
      webVoiceAudio.stop();
      setNotice({ tone: "bad", text: (e as Error).message });
    });
  };
  const talkRef = useRef(talk);
  talkRef.current = talk;
  const voiceRef = useRef(voice);
  voiceRef.current = voice;
  const connRef = useRef(conn);
  connRef.current = conn;
  useEffect(() => {
    const onKey = (e: globalThis.KeyboardEvent) => {
      if (e.ctrlKey && e.code === "Space") {
        e.preventDefault();
        talkRef.current();
        return;
      }
      if (!e.ctrlKey && !e.altKey && !e.metaKey && !e.shiftKey && e.code === "Space" && voiceRef.current === "speaking") {
        const el = e.target as HTMLElement | null;
        const tag = el?.tagName ?? "";
        if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || el?.isContentEditable) return;
        e.preventDefault();
        if (connRef.current) bargeVoice(connRef.current).catch(() => {});
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  // Words heard after the wake word arrive as a window event (see VoiceLink in App).
  const sendRef = useRef(send);
  sendRef.current = send;
  useEffect(() => {
    const onVoice = (e: Event) => sendRef.current((e as CustomEvent<string>).detail);
    window.addEventListener("jarvis:voice-text", onVoice);
    return () => window.removeEventListener("jarvis:voice-text", onVoice);
  }, []);

  const onKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      send();
    }
  };

  const empty = lines.length === 0;

  return (
    <div className={`stage ${empty ? "is-empty" : ""}`}>
      <div
        ref={transcriptRef}
        className="transcript"
        aria-live="polite"
        onScroll={onTranscriptScroll}
        onWheel={(e) => {
          if (e.deltaY < 0) {
            nearBottomRef.current = false;
            if (lines.length > 0) setShowJump(true);
          }
        }}
        onTouchStart={(e) => {
          touchYRef.current = e.touches[0]?.clientY ?? null;
        }}
        onTouchMove={(e) => {
          const y = e.touches[0]?.clientY;
          if (y !== undefined && touchYRef.current !== null && y > touchYRef.current + 2) {
            nearBottomRef.current = false;
            if (lines.length > 0) setShowJump(true);
          }
          if (y !== undefined) touchYRef.current = y;
        }}
      >
        {empty && (
          <div className="hello">
            <div className="hello-line">{greeting(address)}</div>
            <div className="hello-sub">
              {!typing ? "Voice mode. Just talk to me." : configured ? "Systems ready. What do you need?" : "Connect an AI provider in Settings to bring me online."}
            </div>
            {configured && conn && (
              <div className="quick-chips">
                {STARTER_PROMPTS.map((prompt) => (
                  <button key={prompt} type="button" className="quick-chip" disabled={streaming} onClick={() => send(prompt)}>
                    {prompt}
                  </button>
                ))}
              </div>
            )}
          </div>
        )}
        {lines.map((m) => (
          <div key={m.id} className={`msg ${m.role}`}>
            {m.role === "model" && (
              <div className="msg-head">
                <div className="msg-who">
                  <div className="who">JARVIS</div>
                  {m.routed_provider && (
                    <span
                      className={`badge msg-engine p-${m.routed_provider}`}
                      title={m.route_reason || (m.routed_model ? `Answered via ${m.routed_model}` : undefined)}
                    >
                      {m.routed_provider.toUpperCase()}
                    </span>
                  )}
                </div>
                {!m.pending && !!m.content && <CopyReplyButton text={m.content} />}
              </div>
            )}
            {!!m.actions?.length && (
              <ul className="acts">
                {m.actions.map((a) => (
                  <ActionRow
                    key={a.id}
                    a={a}
                    live={!!m.pending}
                    onAnswer={async (ok) => {
                      if (!conn) return;
                      try {
                        await answerConfirmation(conn, a.id, ok);
                      } catch (e) {
                        setNotice({ tone: "bad", text: (e as Error).message });
                        throw e;
                      }
                    }}
                  />
                ))}
              </ul>
            )}
            <div className="text">
              {m.role === "model" ? (
                m.pending && !m.content ? (
                  <span className="thinking" role="status" aria-label="JARVIS is thinking">
                    <span className="thinking-text">Thinking</span>
                    <span className="thinking-bar" />
                  </span>
                ) : (
                  <Markdown text={m.content} trailing={m.pending && m.content ? <span className="cursor" /> : undefined} />
                )
              ) : (
                m.content
              )}
            </div>
          </div>
        ))}
        <div ref={bottom} />
      </div>

      <div className="dock">
        {showJump && (
          <button type="button" className="jump-latest glass" onClick={jumpToLatest}>
            <ArrowDownIcon size={13} />
            <span>{t("Jump to latest")}</span>
          </button>
        )}
        {voiceHud}
        {dropped && (
          <div className="notice bad" role="alert">
            Connection lost.
            <button className="resync" onClick={resync}>Resync conversation</button>
          </div>
        )}
        {notice && <div className={`notice ${notice.tone}`}>{notice.text}</div>}
        {!configured && conn && (
          <button className="connect" onClick={goSettings}>
            <span>Connect an AI provider to start</span>
            <ArrowRightIcon size={14} />
          </button>
        )}
        {!typing ? (
          <div className="voice-dock">
            {voice !== "off" ? (
              <button
                className="end-call"
                disabled={!conn}
                onClick={() => {
                  webVoiceAudio.stop();
                  if (conn) stopSpeaking(conn).catch(() => {});
                }}
                aria-label="End live voice session"
                title="End live voice session"
              >
                <PhoneOffIcon size={16} />
                <span>End Call</span>
              </button>
            ) : (
              <span />
            )}
            <button
              className={`orb-mic v-${voice}`}
              disabled={!conn}
              onClick={talk}
              aria-label={voice === "off" ? "Talk to JARVIS" : "End live voice session"}
              title={voice === "off" ? "Talk (Ctrl+Space)" : "End live voice session"}
            >
              <span className="orb-ring" />
              <span className="orb-ring r2" />
              <MicIcon size={25} />
            </button>
            <button className="kbd" onClick={() => chooseText(true)} aria-label="Type instead" title="Type instead (or just start typing)">
              <KeyboardIcon size={17} />
            </button>
            <div className="voice-hint">{HINT[voice]}</div>
          </div>
        ) : (
        <div className={`composer ${streaming ? "busy" : ""}`}>
          <button className="mic to-voice" onClick={() => chooseText(false)} aria-label="Back to voice" title="Back to voice mode">
            <WaveformIcon size={18} />
          </button>
          <textarea
            ref={box}
            rows={1}
            placeholder={configured ? t("Ask JARVIS…") : t("No AI provider connected")}
            value={input}
            disabled={!configured || !conn}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={onKey}
            aria-label="Message JARVIS"
          />
          {voice !== "off" && (
            <button
              className="end-call compact"
              disabled={!conn}
              onClick={() => conn && stopSpeaking(conn).catch(() => {})}
              aria-label="End live voice session"
              title="End live voice session"
            >
              <PhoneOffIcon size={15} />
            </button>
          )}
          <button className="mic" disabled={!configured || !conn || streaming} onClick={talk} aria-label="Talk to JARVIS" title="Talk (Ctrl+Space)">
            <MicIcon size={18} />
          </button>
          {streaming ? (
            <button className="send stop" onClick={() => abort.current?.abort()} aria-label="Stop generating" title="Stop">
              <StopSquareIcon size={15} />
            </button>
          ) : (
            <button className="send" disabled={!configured || !input.trim()} onClick={() => send()} aria-label="Send" title="Send (Enter)">
              <ArrowRightIcon size={17} />
            </button>
          )}
        </div>
        )}
      </div>
    </div>
  );
}
