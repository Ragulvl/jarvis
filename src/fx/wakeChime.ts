/** Soft, short rising two-tone Web Audio wake chime (~120 ms) with automatic AudioContext cleanup. */

let lastChimeAt = 0;

export function playWakeChime(): void {
  const nowMs = Date.now();
  if (nowMs - lastChimeAt < 500) return;
  lastChimeAt = nowMs;

  try {
    const AudioCtx = window.AudioContext || (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
    if (!AudioCtx) return;

    const ctx = new AudioCtx();
    void ctx.resume().catch(() => {});

    let closed = false;
    const finish = () => {
      if (closed) return;
      closed = true;
      void ctx.close().catch(() => {});
    };

    const master = ctx.createGain();
    master.gain.value = 0.08;
    master.connect(ctx.destination);

    const t0 = ctx.currentTime + 0.005;

    // Tone 1: D5 (587.33 Hz) for ~55 ms
    const osc1 = ctx.createOscillator();
    const g1 = ctx.createGain();
    osc1.type = "sine";
    osc1.frequency.setValueAtTime(587.33, t0);
    g1.gain.setValueAtTime(0.0001, t0);
    g1.gain.linearRampToValueAtTime(1.0, t0 + 0.01);
    g1.gain.exponentialRampToValueAtTime(0.001, t0 + 0.058);
    osc1.connect(g1);
    g1.connect(master);
    osc1.start(t0);
    osc1.stop(t0 + 0.06);

    // Tone 2: A5 (880 Hz) starting at ~52 ms, decaying smoothly through ~120 ms
    const t1 = t0 + 0.052;
    const osc2 = ctx.createOscillator();
    const g2 = ctx.createGain();
    osc2.type = "sine";
    osc2.frequency.setValueAtTime(880.0, t1);
    g2.gain.setValueAtTime(0.0001, t1);
    g2.gain.linearRampToValueAtTime(1.0, t1 + 0.01);
    g2.gain.exponentialRampToValueAtTime(0.001, t1 + 0.068);
    osc2.connect(g2);
    g2.connect(master);
    osc2.onended = finish;
    osc2.start(t1);
    osc2.stop(t1 + 0.072);

    window.setTimeout(finish, 240);
  } catch {
    // Web Audio unavailable or blocked in non-interactive environment: silent no-op.
  }
}
