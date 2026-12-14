/**
 * Full-duplex WebView2 WebRTC AEC3 live audio transport (`AudioWorklet` + `RTCPeerConnection` loopback).
 *
 * Captures mic audio via Chromium's WebRTC AudioProcessingModule (`echoCancellation: true`,
 * `noiseSuppression: true`, `autoGainControl: true`), decimated cleanly to 16 kHz 20 ms int16 PCM,
 * and streams continuously to `/ws/voice-audio` with no upstream mute gate. Gemini's 24 kHz PCM
 * playback passes through an `AudioWorklet` ring buffer -> `RTCPeerConnection` local loopback ->
 * `<audio>` sink so Edge WebView2's C++ AEC3 locks onto the exact hardware playback clock on Windows 11.
 */
import { getVoiceAudioTicket } from "./api";
import type { Connection } from "./shell";

export type AecRoute = "webrtc_loopback" | "audio_element_fallback" | "ctx_destination_fallback";

export interface WebVoiceAudioOptions {
  inputDevice?: string;
  outputDevice?: string;
  noiseSuppression?: boolean;
  autoGainControl?: boolean;
  onUnavailable?: (reason: string) => void;
  onSinkError?: (reason: string) => void;
}

let savedAudioPrefs: { inputDevice?: string; outputDevice?: string } = {};

export function setWebAudioDevices(prefs: { inputDevice?: string; outputDevice?: string }): void {
  savedAudioPrefs = { ...prefs };
}

interface LoopbackHandle {
  route: AecRoute;
  audioEl: HTMLAudioElement;
  initialPlayError?: string;
  getIceState: () => string;
  degradeToDirectElement: () => Promise<{ ok: boolean; error?: string }>;
  setSinkDevice: (deviceId?: string) => Promise<void>;
  close: () => void;
}

async function tryPlayAudio(audioEl: HTMLAudioElement): Promise<{ ok: boolean; error?: string }> {
  try {
    await audioEl.play();
    if (audioEl.paused) {
      return { ok: false, error: "audio_element_paused_after_play" };
    }
    return { ok: true };
  } catch (e) {
    const msg = e instanceof Error ? `${e.name}: ${e.message}` : String(e || "audio_play_failed");
    return { ok: false, error: msg };
  }
}

function boostOpusSdp(sdp: string): string {
  // Keep high clarity and disable DTX so soft syllables never clip across the local loopback.
  return sdp.replace(/a=fmtp:(\d+)\s+([^\r\n]+)/g, (_m, pt, params) => {
    const clean = params.replace(/;?(maxaveragebitrate|usedtx|minptime|cbr)=[^;]*/g, "").replace(/^;|;$/g, "");
    return `a=fmtp:${pt} ${clean ? `${clean};` : ""}minptime=10;useinbandfec=1;usedtx=0;maxaveragebitrate=128000`;
  });
}

const _VIRTUAL_AUDIO_RE = /\b(steam streaming|vb-audio|cable output|voicemeeter|virtual)\b/i;
const _HARDWARE_ARRAY_MIC_RE = /\b(intel|smart\s*sound|microphone\s*array|realtek)\b/i;

function stripDefaultPrefix(label: string): string {
  return label.replace(/^(default|communications)\s*-\s*/i, "").trim().toLowerCase();
}

async function resolveDevice(
  kind: "audioinput" | "audiooutput",
  savedLabel?: string,
): Promise<{ deviceId?: string; label?: string }> {
  if (!navigator.mediaDevices?.enumerateDevices) return {};
  try {
    const list = await navigator.mediaDevices.enumerateDevices();
    const typed = list.filter((d) => d.kind === kind && d.deviceId);
    const target = stripDefaultPrefix(savedLabel || "");
    if (target) {
      const match =
        typed.find((d) => stripDefaultPrefix(d.label) === target) ||
        typed.find((d) => d.label.toLowerCase().includes(target));
      if (match) return { deviceId: match.deviceId, label: match.label };
    }
    if (kind === "audioinput") {
      const def = typed.find((d) => d.deviceId === "default") || typed[0];
      if (def && def.label && _VIRTUAL_AUDIO_RE.test(def.label)) {
        const hw =
          typed.find((d) => d.label && !_VIRTUAL_AUDIO_RE.test(d.label) && _HARDWARE_ARRAY_MIC_RE.test(d.label)) ||
          typed.find((d) => d.label && !_VIRTUAL_AUDIO_RE.test(d.label));
        if (hw) return { deviceId: hw.deviceId, label: hw.label };
      }
      return def ? { label: def.label } : {};
    }
    return {};
  } catch {
    return {};
  }
}

async function resolveDeviceId(kind: "audioinput" | "audiooutput", savedLabel?: string): Promise<string | undefined> {
  return (await resolveDevice(kind, savedLabel)).deviceId;
}

async function acquireMicStream(
  deviceId?: string,
  knownLabel?: string,
  opts: Pick<WebVoiceAudioOptions, "noiseSuppression" | "autoGainControl"> = {},
): Promise<MediaStream> {
  const isHwArray = Boolean(knownLabel && _HARDWARE_ARRAY_MIC_RE.test(knownLabel));
  // Enable browser noiseSuppression by default so background room/fan hum is attenuated before 16 kHz capture,
  // while leaving sampleRate unconstrained (native 48 kHz) and disabling AGC on hardware mic arrays.
  const ns = opts.noiseSuppression ?? true;
  const agc = opts.autoGainControl ?? !isHwArray;

  // Never force sampleRate: 16000 here: Chromium AudioContext runs at 48 kHz on Windows, so forcing
  // 16 kHz on the track triggers double resampling before our AudioWorklet FIR resampler runs.
  const attempts: MediaStreamConstraints[] = [
    {
      audio: {
        ...(deviceId ? { deviceId: { exact: deviceId } } : {}),
        echoCancellation: true,
        noiseSuppression: ns,
        autoGainControl: agc,
        channelCount: 1,
      },
      video: false,
    },
    {
      audio: {
        echoCancellation: true,
        noiseSuppression: ns,
        autoGainControl: agc,
        channelCount: 1,
      },
      video: false,
    },
    {
      audio: {
        echoCancellation: true,
        noiseSuppression: ns,
        autoGainControl: false,
      },
      video: false,
    },
  ];
  let lastErr: unknown;
  for (const constraints of attempts) {
    try {
      const stream = await navigator.mediaDevices.getUserMedia(constraints);
      const track = stream.getAudioTracks()[0];
      const lbl = track?.label || knownLabel || "";
      if (track?.applyConstraints && opts.autoGainControl === undefined && _HARDWARE_ARRAY_MIC_RE.test(lbl)) {
        const cur = track.getSettings?.() ?? {};
        if (Boolean(cur.autoGainControl) || cur.noiseSuppression !== ns) {
          await track
            .applyConstraints({
              echoCancellation: true,
              noiseSuppression: ns,
              autoGainControl: false,
            })
            .catch(() => { });
        }
      }
      return stream;
    } catch (e) {
      lastErr = e;
    }
  }
  throw lastErr instanceof Error ? lastErr : new Error(String(lastErr || "Microphone permission denied"));
}

async function createLoopbackSink(
  destStream: MediaStream,
  outputDeviceId?: string,
  onSinkIssue?: (reason: string) => void,
): Promise<LoopbackHandle> {
  const audioEl = new Audio();
  audioEl.autoplay = true;
  if (outputDeviceId && "setSinkId" in audioEl) {
    try {
      await (audioEl as HTMLAudioElement & { setSinkId: (id: string) => Promise<void> }).setSinkId(outputDeviceId);
    } catch {
      // Default Windows output device remains active if saved sink disappeared.
    }
  }

  let pc1: RTCPeerConnection | null = null;
  let pc2: RTCPeerConnection | null = null;
  let remoteStream: MediaStream | null = null;
  let closed = false;
  let route: AecRoute = "webrtc_loopback";

  const detachElementListeners = () => {
    audioEl.onpause = null;
    audioEl.onended = null;
    audioEl.onerror = null;
  };

  const attachElementListeners = () => {
    audioEl.onpause = () => {
      if (!closed && audioEl.srcObject) {
        onSinkIssue?.("audio_element_paused");
      }
    };
    audioEl.onended = () => {
      if (!closed && audioEl.srcObject) {
        onSinkIssue?.("audio_element_ended");
      }
    };
    audioEl.onerror = () => {
      if (!closed) {
        const code = audioEl.error?.code;
        onSinkIssue?.(code ? `audio_element_error_${code}` : "audio_element_error");
      }
    };
  };

  const closePeers = () => {
    if (pc1) {
      pc1.onicecandidate = null;
      pc1.oniceconnectionstatechange = null;
      try {
        pc1.close();
      } catch { }
    }
    if (pc2) {
      pc2.onicecandidate = null;
      pc2.oniceconnectionstatechange = null;
      pc2.ontrack = null;
      try {
        pc2.close();
      } catch { }
    }
    pc1 = null;
    pc2 = null;
    if (remoteStream) {
      for (const t of remoteStream.getTracks()) {
        try {
          t.stop();
        } catch { }
      }
      remoteStream = null;
    }
  };

  const close = () => {
    if (closed) return;
    closed = true;
    detachElementListeners();
    try {
      audioEl.pause();
    } catch { }
    try {
      audioEl.srcObject = null;
    } catch { }
    closePeers();
  };

  const setSinkDevice = async (deviceId?: string) => {
    if (closed || !("setSinkId" in audioEl)) return;
    try {
      await (audioEl as HTMLAudioElement & { setSinkId: (id: string) => Promise<void> }).setSinkId(deviceId || "");
    } catch {
      // Ignore if default sink or stale ID
    }
  };

  const getIceState = () => {
    if (!pc1 && !pc2) return "none";
    const s1 = pc1?.iceConnectionState || "none";
    const s2 = pc2?.iceConnectionState || "none";
    if (s1 === "failed" || s2 === "failed") return "failed";
    if (s1 === "disconnected" || s2 === "disconnected") return "disconnected";
    if (s1 === "closed" || s2 === "closed") return "closed";
    return s2 !== "none" ? s2 : s1;
  };

  const degradeToDirectElement = async (): Promise<{ ok: boolean; error?: string }> => {
    if (closed) return { ok: false, error: "sink_closed" };
    closePeers();
    route = "audio_element_fallback";
    audioEl.srcObject = destStream;
    const res = await tryPlayAudio(audioEl);
    if (res.ok) {
      attachElementListeners();
    }
    return res;
  };

  if (typeof RTCPeerConnection !== "undefined") {
    try {
      pc1 = new RTCPeerConnection({ iceServers: [] });
      pc2 = new RTCPeerConnection({ iceServers: [] });
      pc1.onicecandidate = (ev) => {
        if (ev.candidate && pc2 && !closed) void pc2.addIceCandidate(ev.candidate).catch(() => { });
      };
      pc2.onicecandidate = (ev) => {
        if (ev.candidate && pc1 && !closed) void pc1.addIceCandidate(ev.candidate).catch(() => { });
      };

      const onIceChange = (pc: RTCPeerConnection) => () => {
        if (closed || route !== "webrtc_loopback") return;
        const st = pc.iceConnectionState;
        if (st === "disconnected" || st === "failed" || st === "closed") {
          onSinkIssue?.(`ice_${st}`);
        }
      };

      const gotConnected = new Promise<void>((resolve) => {
        const timer = window.setTimeout(resolve, 1200);
        const check = () => {
          if (closed) {
            window.clearTimeout(timer);
            resolve();
            return true;
          }
          const st1 = pc1?.iceConnectionState;
          const st2 = pc2?.iceConnectionState;
          if (st1 === "connected" || st1 === "completed" || st2 === "connected" || st2 === "completed") {
            window.clearTimeout(timer);
            resolve();
            return true;
          }
          return false;
        };
        const wrapIce = (pc: RTCPeerConnection) => () => {
          onIceChange(pc)();
          check();
        };
        if (pc1) pc1.oniceconnectionstatechange = wrapIce(pc1);
        if (pc2) pc2.oniceconnectionstatechange = wrapIce(pc2);
        check();
      });

      const gotTrack = new Promise<MediaStream>((resolve, reject) => {
        const timer = window.setTimeout(() => reject(new Error("loopback timeout")), 1500);
        if (!pc2) return;
        pc2.ontrack = (ev) => {
          window.clearTimeout(timer);
          resolve(ev.streams[0] || new MediaStream([ev.track]));
        };
      });

      for (const track of destStream.getAudioTracks()) {
        pc1.addTrack(track, destStream);
      }
      const offer = await pc1.createOffer();
      const sdpOffer = offer.sdp ? { type: offer.type, sdp: boostOpusSdp(offer.sdp) } : offer;
      await pc1.setLocalDescription(sdpOffer);
      await pc2.setRemoteDescription(sdpOffer);
      const answer = await pc2.createAnswer();
      const sdpAnswer = answer.sdp ? { type: answer.type, sdp: boostOpusSdp(answer.sdp) } : answer;
      await pc2.setLocalDescription(sdpAnswer);
      await pc1.setRemoteDescription(sdpAnswer);

      remoteStream = await gotTrack;
      await gotConnected;
      if (!closed) {
        audioEl.srcObject = remoteStream;
        const playRes = await tryPlayAudio(audioEl);
        if (playRes.ok) {
          attachElementListeners();
          return {
            route: "webrtc_loopback",
            audioEl,
            getIceState,
            degradeToDirectElement,
            setSinkDevice,
            close,
          };
        }
      }
    } catch {
      // Cleanly degrade to <audio> direct MediaStream rendering if peer loopback failed.
    }
  }

  closePeers();
  route = "audio_element_fallback";
  audioEl.srcObject = destStream;
  const fallbackRes = await tryPlayAudio(audioEl);
  if (fallbackRes.ok) {
    attachElementListeners();
  }
  return {
    route,
    audioEl,
    initialPlayError: fallbackRes.ok ? undefined : fallbackRes.error,
    getIceState,
    degradeToDirectElement,
    setSinkDevice,
    close,
  };
}

export class WebVoiceAudioSession {
  private ws: WebSocket | null = null;
  private ctx: AudioContext | null = null;
  private closingCtx: Promise<void> | null = null;
  private micStream: MediaStream | null = null;
  private micSource: MediaStreamAudioSourceNode | null = null;
  private worklet: AudioWorkletNode | null = null;
  private silentGain: GainNode | null = null;
  private dest: MediaStreamAudioDestinationNode | null = null;
  private loopback: LoopbackHandle | null = null;
  private metricsTimer: number | null = null;
  private watchdogTimer: number | null = null;
  private cleanupWatchdogs: (() => void) | null = null;
  private abortConnect: (() => void) | null = null;
  private starting: Promise<boolean> | null = null;
  private reconnectingWs: Promise<void> | null = null;
  private active = false;
  private sessionSeq = 0;
  private recoveringSink = false;
  private opts: WebVoiceAudioOptions = {};

  private framesSinceReport = 0;
  private sumRms = 0;
  private peakRms = 0;
  private playbackSumRms = 0;
  private playbackFrames = 0;
  private silenceSumRms = 0;
  private silenceFrames = 0;
  private isPlaying = false;
  private aecRoute: AecRoute = "webrtc_loopback";
  private levelBuf: number[] = [];
  private rxAudioBytes = 0;
  private samplesPlayed = 0;
  private queuedSamples = 0;
  private prevWatchRxBytes = 0;
  private prevWatchSamplesPlayed = 0;
  private stalledTicks = 0;
  private lastWsRxAt = 0;
  private droppedAudioPackets = 0;
  private lastSinkError: string | null = null;
  private reportedSinkErrors = new Set<string>();

  get running(): boolean {
    return this.active || this.starting !== null;
  }

  private sendAecRoute(reason = ""): void {
    if (this.ws?.readyState === WebSocket.OPEN) {
      try {
        this.ws.send(JSON.stringify({ type: "aec_route", aec_route: this.aecRoute, reason }));
      } catch { }
    }
  }

  private emitSinkError(reason: string): void {
    this.lastSinkError = reason;
    if (!this.reportedSinkErrors.has(reason)) {
      this.reportedSinkErrors.add(reason);
      if (this.ws?.readyState === WebSocket.OPEN) {
        try {
          this.ws.send(JSON.stringify({ type: "sink_error", reason, aec_route: this.aecRoute }));
        } catch { }
      }
      this.opts.onSinkError?.(reason);
    }
  }

  async start(conn: Connection, opts: WebVoiceAudioOptions = {}): Promise<boolean> {
    if (this.active && this.ws?.readyState === WebSocket.OPEN) return true;
    if (this.starting) return this.starting;
    const pending = this._startImpl(conn, opts).finally(() => {
      if (this.starting === pending) this.starting = null;
    });
    this.starting = pending;
    return pending;
  }

  private async _connectAudioWs(conn: Connection, seq: number, ticket: string): Promise<WebSocket> {
    const ws = new WebSocket(`ws://127.0.0.1:${conn.port}/ws/voice-audio`, ["jarvis-audio", ticket]);
    ws.binaryType = "arraybuffer";
    this.ws = ws;
    await new Promise<void>((resolve, reject) => {
      let settled = false;
      const finish = (fn: () => void) => {
        if (settled) return;
        settled = true;
        window.clearTimeout(timer);
        if (this.abortConnect === cancel) this.abortConnect = null;
        fn();
      };
      const cancel = () => finish(() => reject(new Error("voice_ws_aborted")));
      this.abortConnect = cancel;
      const timer = window.setTimeout(() => finish(() => reject(new Error("voice_ws_timeout"))), 5000);
      ws.onopen = () => finish(resolve);
      ws.onerror = () => finish(() => reject(new Error("voice_ws_failed")));
      ws.onclose = (ev) => finish(() => reject(new Error(`voice_ws_closed_${ev.code}`)));
    });
    if (seq !== this.sessionSeq) {
      try {
        ws.close();
      } catch { }
      throw new Error("voice_ws_superseded");
    }
    return ws;
  }

  private _wireAudioWs(
    ws: WebSocket,
    conn: Connection,
    seq: number,
    readyMeta: Record<string, unknown>,
  ): void {
    this.lastWsRxAt = Date.now();
    ws.send(
      JSON.stringify({
        type: "ready",
        ...readyMeta,
        aec_route: this.aecRoute,
      }),
    );

    ws.onmessage = (ev) => {
      if (seq !== this.sessionSeq || this.ws !== ws) return;
      this.lastWsRxAt = Date.now();
      if (typeof ev.data === "string") {
        try {
          const ctrl = JSON.parse(ev.data);
          if (ctrl.type === "ping") {
            if (ws.readyState === WebSocket.OPEN) {
              ws.send(JSON.stringify({ type: "pong", ts: ctrl.ts ?? Date.now() }));
            }
          } else if (ctrl.type === "pong") {
            return;
          } else if (ctrl.type === "flush") {
            this.worklet?.port.postMessage({
              type: "flush",
              minEpoch: Number(ctrl.generation ?? ctrl.epoch ?? 0),
              reset: Boolean(ctrl.reset),
            });
            this.isPlaying = false;
            this.queuedSamples = 0;
            this.stalledTicks = 0;
          } else if (ctrl.type === "sync") {
            this.worklet?.port.postMessage({
              type: "sync",
              minEpoch: Number(ctrl.generation ?? ctrl.epoch ?? 0),
              reset: Boolean(ctrl.reset),
              authoritative: Boolean(ctrl.authoritative),
            });
            if (ctrl.reset) {
              this.rxAudioBytes = 0;
              this.samplesPlayed = 0;
              this.queuedSamples = 0;
              this.prevWatchRxBytes = 0;
              this.prevWatchSamplesPlayed = 0;
              this.stalledTicks = 0;
              this.droppedAudioPackets = 0;
              this.isPlaying = false;
            }
          } else if (ctrl.type === "stop") {
            if (this.ws === ws) this.stop();
          }
        } catch {
          // Ignore malformed control frame
        }
        return;
      }
      if (ev.data instanceof ArrayBuffer && ev.data.byteLength > 8) {
        const view = new DataView(ev.data);
        const epoch = view.getUint32(0, true);
        const pcmSlice = ev.data.slice(8);
        this.worklet?.port.postMessage({ type: "audio", pcm: pcmSlice, epoch }, [pcmSlice]);
      }
    };

    const onDrop = () => {
      if (seq !== this.sessionSeq || this.ws !== ws) return;
      ws.onmessage = null;
      ws.onclose = null;
      ws.onerror = null;
      this.ws = null;
      if (this.active) {
        void this._reconnectLocalWs(conn, seq, readyMeta);
      }
    };
    ws.onclose = onDrop;
    ws.onerror = onDrop;
  }

  private async _reconnectLocalWs(
    conn: Connection,
    seq: number,
    readyMeta: Record<string, unknown>,
  ): Promise<void> {
    if (this.reconnectingWs) return this.reconnectingWs;
    const job = (async () => {
      const delays = [250, 500, 1000, 1000, 1000, 1000];
      for (const delayMs of delays) {
        await new Promise<void>((resolve) => window.setTimeout(resolve, delayMs));
        if (seq !== this.sessionSeq || !this.active) return;
        try {
          const ticketRes = await getVoiceAudioTicket(conn);
          if (seq !== this.sessionSeq || !this.active) return;
          const nextWs = await this._connectAudioWs(conn, seq, ticketRes.ticket);
          if (seq !== this.sessionSeq || !this.active) {
            try {
              nextWs.close();
            } catch { }
            return;
          }
          this._wireAudioWs(nextWs, conn, seq, readyMeta);
          return;
        } catch {
          // Retry with bounded backoff while keeping WebView2 audio graph alive.
        }
      }
      if (seq === this.sessionSeq && this.active) {
        this.stop();
        this.opts.onUnavailable?.("voice_ws_reconnect_failed");
      }
    })().finally(() => {
      if (this.reconnectingWs === job) this.reconnectingWs = null;
    });
    this.reconnectingWs = job;
    return job;
  }

  private async _startImpl(conn: Connection, opts: WebVoiceAudioOptions): Promise<boolean> {
    this.stop();
    this.opts = opts;
    const seq = this.sessionSeq;
    if (!navigator.mediaDevices?.getUserMedia || typeof AudioContext === "undefined") {
      opts.onUnavailable?.("web_audio_unsupported");
      return false;
    }

    if (this.closingCtx) {
      await Promise.race([
        this.closingCtx,
        new Promise<void>((resolve) => window.setTimeout(resolve, 350)),
      ]);
      if (seq !== this.sessionSeq) return false;
    }

    let ticket = "";
    try {
      const [inResolved, outId, ticketRes] = await Promise.all([
        resolveDevice("audioinput", opts.inputDevice ?? savedAudioPrefs.inputDevice),
        resolveDeviceId("audiooutput", opts.outputDevice ?? savedAudioPrefs.outputDevice),
        getVoiceAudioTicket(conn),
      ]);
      if (seq !== this.sessionSeq) return false;
      ticket = ticketRes.ticket;

      const micStream = await acquireMicStream(inResolved.deviceId, inResolved.label, {
        noiseSuppression: opts.noiseSuppression,
        autoGainControl: opts.autoGainControl,
      });
      if (seq !== this.sessionSeq) {
        for (const t of micStream.getTracks()) {
          try {
            t.stop();
          } catch { }
        }
        return false;
      }
      this.micStream = micStream;

      const ctx = new AudioContext();
      this.ctx = ctx;
      if (ctx.state === "suspended") {
        await Promise.race([
          ctx.resume().catch(() => { }),
          new Promise<void>((resolve) => window.setTimeout(resolve, 400)),
        ]);
      }
      if (seq !== this.sessionSeq) {
        void ctx.close().catch(() => { });
        return false;
      }
      if (ctx.state !== "running") {
        throw new Error(`autoplay_${ctx.state}`);
      }

      const workletUrl =
        typeof window !== "undefined" && window.location?.href
          ? new URL("./voice-worklet.js", window.location.href).href
          : "/voice-worklet.js";
      await ctx.audioWorklet.addModule(workletUrl);
      if (seq !== this.sessionSeq) return false;

      const worklet = new AudioWorkletNode(ctx, "jarvis-voice-worklet", {
        numberOfInputs: 1,
        numberOfOutputs: 1,
        outputChannelCount: [1],
        processorOptions: {
          targetMicRate: 16000,
          speakerRate: 24000,
          micFrameSamples: 320,
        },
      });
      this.worklet = worklet;

      const micSource = ctx.createMediaStreamSource(micStream);
      this.micSource = micSource;
      micSource.connect(worklet);

      // Keep AudioWorklet clocked continuously via a muted sink while real speaker audio flows through RTCPeerConnection.
      const silentGain = ctx.createGain();
      silentGain.gain.value = 0;
      this.silentGain = silentGain;
      worklet.connect(silentGain);
      silentGain.connect(ctx.destination);

      const dest = ctx.createMediaStreamDestination();
      this.dest = dest;
      worklet.connect(dest);

      const handleSinkIssue = (reason: string) => {
        if (seq !== this.sessionSeq || !this.active || this.recoveringSink) return;
        this.recoveringSink = true;
        void (async () => {
          try {
            if (seq !== this.sessionSeq || !this.active) return;
            if (this.ctx && this.ctx.state !== "running") {
              try {
                await this.ctx.resume();
              } catch { }
            }
            const lb = this.loopback;
            if (lb && reason === "audio_element_paused") {
              const retry = await tryPlayAudio(lb.audioEl);
              if (retry.ok) return;
            }
            if (lb && this.aecRoute === "webrtc_loopback") {
              const degraded = await lb.degradeToDirectElement();
              if (degraded.ok) {
                this.aecRoute = "audio_element_fallback";
                this.sendAecRoute(`loopback_degraded_${reason}`);
                this.emitSinkError(`loopback_degraded_${reason}`);
                return;
              }
            }
            if (this.silentGain && this.aecRoute !== "ctx_destination_fallback") {
              this.silentGain.gain.value = 1;
              this.aecRoute = "ctx_destination_fallback";
              this.sendAecRoute(reason);
            }
            this.emitSinkError(reason);
          } finally {
            this.recoveringSink = false;
          }
        })();
      };

      const loopback = await createLoopbackSink(dest.stream, outId, handleSinkIssue);
      if (seq !== this.sessionSeq) {
        loopback.close();
        return false;
      }
      this.loopback = loopback;
      this.aecRoute = loopback.route;
      let startupSinkError: string | null = null;
      if (loopback.initialPlayError) {
        // Fallback immediately to AudioContext destination so playback is never silently muted.
        silentGain.gain.value = 1;
        this.aecRoute = "ctx_destination_fallback";
        startupSinkError = `sink_play_failed:${loopback.initialPlayError}`;
      }

      // Send a ~70 ms silent PCM pulse through the open sink so Windows Realtek WASAPI and
      // Chromium WebRTC loopback lock clocks cleanly before Turn 1 speech begins.
      try {
        const primeFrames = Math.max(1, Math.round(ctx.sampleRate * 0.07));
        const primeBuf = ctx.createBuffer(1, primeFrames, ctx.sampleRate);
        const primeSrc = ctx.createBufferSource();
        primeSrc.buffer = primeBuf;
        primeSrc.connect(dest);
        if (this.aecRoute === "ctx_destination_fallback") {
          primeSrc.connect(silentGain);
        }
        primeSrc.start();
        await new Promise<void>((resolve) => window.setTimeout(resolve, 75));
        try {
          primeSrc.disconnect();
        } catch { }
      } catch { }
      if (seq !== this.sessionSeq) return false;

      const ws = await this._connectAudioWs(conn, seq, ticket);

      const onCtxStateChange = () => {
        if (seq !== this.sessionSeq || !this.active) return;
        const st = ctx.state as string;
        if (st === "suspended" || st === "interrupted") {
          void ctx.resume().catch(() => {
            if (seq === this.sessionSeq && this.active) {
              this.emitSinkError(`ctx_${st}_resume_failed`);
            }
          });
        }
      };
      ctx.onstatechange = onCtxStateChange;

      const onDeviceChange = () => {
        if (seq !== this.sessionSeq || !this.active) return;
        void (async () => {
          if (seq !== this.sessionSeq || !this.active) return;
          const nextOutId = await resolveDeviceId("audiooutput", this.opts.outputDevice ?? savedAudioPrefs.outputDevice);
          if (seq !== this.sessionSeq || !this.active) return;
          await this.loopback?.setSinkDevice(nextOutId);
          if (this.ctx && this.ctx.state !== "running") {
            await this.ctx.resume().catch(() => { });
          }
          if (this.loopback && this.loopback.audioEl.paused && this.aecRoute !== "ctx_destination_fallback") {
            const res = await tryPlayAudio(this.loopback.audioEl);
            if (!res.ok) handleSinkIssue(res.error || "devicechange_play_failed");
          }
        })();
      };
      navigator.mediaDevices?.addEventListener?.("devicechange", onDeviceChange);
      this.cleanupWatchdogs = () => {
        ctx.onstatechange = null;
        navigator.mediaDevices?.removeEventListener?.("devicechange", onDeviceChange);
      };

      this.active = true;
      const track = micStream.getAudioTracks()[0];
      const trackSettings = track?.getSettings?.() ?? {};
      const readyMeta = {
        sample_rate: ctx.sampleRate,
        track_sample_rate: trackSettings.sampleRate ?? null,
        track_channel_count: trackSettings.channelCount ?? null,
        device_label: track?.label ?? "",
        echo_cancellation: Boolean(trackSettings.echoCancellation ?? true),
        noise_suppression: Boolean(trackSettings.noiseSuppression ?? (opts.noiseSuppression ?? true)),
        auto_gain_control: Boolean(trackSettings.autoGainControl ?? false),
      };
      this._wireAudioWs(ws, conn, seq, readyMeta);
      if (startupSinkError) {
        this.emitSinkError(startupSinkError);
      }

      worklet.port.onmessage = (ev) => {
        const msg = ev.data;
        if (!msg) return;
        if (typeof msg.rxAudioBytes === "number") {
          this.rxAudioBytes = msg.rxAudioBytes;
        }
        if (typeof msg.samplesPlayed === "number") {
          this.samplesPlayed = msg.samplesPlayed;
        }
        if (typeof msg.queuedSamples === "number") {
          this.queuedSamples = msg.queuedSamples;
        }
        if (typeof msg.droppedAudioPackets === "number") {
          this.droppedAudioPackets = msg.droppedAudioPackets;
        }
        if (msg.type === "playback_state") {
          this.isPlaying = Boolean(msg.playing);
          return;
        }
        if (msg.type === "mic_frame" && msg.pcm) {
          const rms = Number(msg.rms) || 0;
          const playingNow = Boolean(msg.playing);
          this.isPlaying = playingNow;
          this.framesSinceReport += 1;
          this.sumRms += rms;
          if (rms > this.peakRms) this.peakRms = rms;
          if (playingNow) {
            this.playbackSumRms += rms;
            this.playbackFrames += 1;
          } else {
            this.silenceSumRms += rms;
            this.silenceFrames += 1;
          }
          if (!playingNow) {
            this.levelBuf.push(Math.min(1, rms / 4000));
            if (this.levelBuf.length >= 3) {
              const lvl = this.levelBuf.splice(0, this.levelBuf.length);
              window.dispatchEvent(new CustomEvent("jarvis:levels", { detail: { who: "user", v: lvl } }));
            }
          }
          if (this.ws?.readyState === WebSocket.OPEN) {
            this.ws.send(msg.pcm as ArrayBuffer);
          }
        }
      };

      // Active 500 ms throughput watchdog: catches silent Windows WASAPI / loopback stalls even when DOM events don't fire,
      // requiring >= 2000 ms (4 consecutive stalled ticks) after audio arrives before degrading WebRTC AEC3 loopback.
      this.prevWatchRxBytes = this.rxAudioBytes;
      this.prevWatchSamplesPlayed = this.samplesPlayed;
      this.stalledTicks = 0;
      this.watchdogTimer = window.setInterval(() => {
        if (seq !== this.sessionSeq || !this.active || this.recoveringSink) return;
        const rxAdvanced = this.rxAudioBytes > this.prevWatchRxBytes;
        const playedAdvanced = this.samplesPlayed > this.prevWatchSamplesPlayed;
        const hasAudio = this.rxAudioBytes > 0;
        const ctxDead = (this.isPlaying || this.queuedSamples > 0) && (this.ctx?.state ?? "closed") !== "running";
        const queueStalled = hasAudio && (rxAdvanced || this.isPlaying) && this.queuedSamples > 0 && !playedAdvanced;
        this.prevWatchRxBytes = this.rxAudioBytes;
        this.prevWatchSamplesPlayed = this.samplesPlayed;

        if (!queueStalled && !ctxDead) {
          if (playedAdvanced || this.queuedSamples === 0) {
            this.stalledTicks = 0;
          }
          return;
        }
        if (!hasAudio) {
          this.stalledTicks = 0;
          return;
        }
        this.stalledTicks += 1;
        if (this.stalledTicks < 4) {
          if (this.stalledTicks === 1) {
            this.emitSinkError("playback_stalled_recovering");
          }
          void (async () => {
            if (seq !== this.sessionSeq || !this.active) return;
            if (this.ctx && this.ctx.state !== "running") {
              await this.ctx.resume().catch(() => { });
            }
            if (this.loopback && this.aecRoute !== "ctx_destination_fallback") {
              await tryPlayAudio(this.loopback.audioEl).catch(() => { });
            }
          })();
          return;
        }
        this.stalledTicks = 0;
        handleSinkIssue("playback_stalled_failover");
      }, 500);

      this.metricsTimer = window.setInterval(() => {
        if (this.ws?.readyState !== WebSocket.OPEN) return;
        if (Date.now() - this.lastWsRxAt >= 5000) {
          try {
            this.ws.send(JSON.stringify({ type: "ping", ts: Date.now() }));
          } catch { }
        }
        if (this.framesSinceReport === 0) return;
        const avgMic = this.sumRms / this.framesSinceReport;
        const playMic = this.playbackFrames > 0 ? this.playbackSumRms / this.playbackFrames : null;
        const idleMic = this.silenceFrames > 0 ? this.silenceSumRms / this.silenceFrames : null;
        this.ws.send(
          JSON.stringify({
            type: "metrics",
            aec_route: this.aecRoute,
            speaking: this.isPlaying,
            mic_rms: Math.round(avgMic * 10) / 10,
            peak_rms: Math.round(this.peakRms * 10) / 10,
            playback_mic_rms: playMic === null ? null : Math.round(playMic * 10) / 10,
            silence_mic_rms: idleMic === null ? null : Math.round(idleMic * 10) / 10,
            frames: this.framesSinceReport,
            ctx_state: this.ctx?.state ?? "closed",
            sink_paused: this.aecRoute === "ctx_destination_fallback" ? false : Boolean(this.loopback?.audioEl.paused ?? true),
            ice_state: this.loopback ? this.loopback.getIceState() : "none",
            rx_audio_bytes: this.rxAudioBytes,
            samples_played: this.samplesPlayed,
            dropped_audio_packets: this.droppedAudioPackets,
            sink_error: this.lastSinkError,
          }),
        );
        this.framesSinceReport = 0;
        this.sumRms = 0;
        this.peakRms = 0;
        this.playbackSumRms = 0;
        this.playbackFrames = 0;
        this.silenceSumRms = 0;
        this.silenceFrames = 0;
      }, 1000);

      return true;
    } catch (e) {
      const reason = e instanceof Error ? e.message : String(e || "web_audio_unavailable");
      if (seq === this.sessionSeq) {
        this.stop();
        opts.onUnavailable?.(reason);
      }
      return false;
    }
  }

  flush(epoch = 0, reset = false): void {
    this.worklet?.port.postMessage({ type: "flush", minEpoch: epoch, reset });
    this.isPlaying = false;
  }

  stop(): void {
    this.sessionSeq += 1;
    this.starting = null;
    this.reconnectingWs = null;
    this.active = false;
    this.isPlaying = false;
    this.recoveringSink = false;
    const abort = this.abortConnect;
    this.abortConnect = null;
    if (abort) {
      try {
        abort();
      } catch { }
    }
    try {
      this.cleanupWatchdogs?.();
    } catch { }
    this.cleanupWatchdogs = null;
    if (this.metricsTimer !== null) {
      window.clearInterval(this.metricsTimer);
      this.metricsTimer = null;
    }
    if (this.watchdogTimer !== null) {
      window.clearInterval(this.watchdogTimer);
      this.watchdogTimer = null;
    }
    const ws = this.ws;
    this.ws = null;
    if (ws) {
      ws.onmessage = null;
      ws.onclose = null;
      ws.onerror = null;
      try {
        if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: "stop" }));
      } catch { }
      try {
        ws.close();
      } catch { }
    }
    if (this.worklet) {
      try {
        this.worklet.port.postMessage({ type: "flush", minEpoch: 0, reset: true });
      } catch { }
      try {
        this.worklet.port.onmessage = null;
        this.worklet.disconnect();
      } catch { }
      this.worklet = null;
    }
    try {
      this.micSource?.disconnect();
    } catch { }
    this.micSource = null;
    try {
      this.silentGain?.disconnect();
    } catch { }
    this.silentGain = null;
    if (this.dest) {
      for (const t of this.dest.stream.getTracks()) {
        try {
          t.stop();
        } catch { }
      }
      try {
        this.dest.disconnect();
      } catch { }
      this.dest = null;
    }
    try {
      this.loopback?.close();
    } catch { }
    this.loopback = null;
    if (this.micStream) {
      for (const t of this.micStream.getTracks()) {
        try {
          t.stop();
        } catch { }
      }
      this.micStream = null;
    }
    const ctx = this.ctx;
    this.ctx = null;
    if (ctx) {
      const closing = ctx
        .close()
        .catch(() => { })
        .finally(() => {
          if (this.closingCtx === closing) this.closingCtx = null;
        });
      this.closingCtx = closing;
    }
    this.framesSinceReport = 0;
    this.sumRms = 0;
    this.peakRms = 0;
    this.playbackSumRms = 0;
    this.playbackFrames = 0;
    this.silenceSumRms = 0;
    this.silenceFrames = 0;
    this.rxAudioBytes = 0;
    this.samplesPlayed = 0;
    this.queuedSamples = 0;
    this.prevWatchRxBytes = 0;
    this.prevWatchSamplesPlayed = 0;
    this.stalledTicks = 0;
    this.lastWsRxAt = 0;
    this.droppedAudioPackets = 0;
    this.lastSinkError = null;
    this.reportedSinkErrors.clear();
    this.levelBuf = [];
  }
}

export const webVoiceAudio = new WebVoiceAudioSession();
