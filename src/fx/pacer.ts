// Shared frame pacing for the ambient background (particles, scan, core).
// The glass panels blur whatever is behind them, so every background frame costs a full
// re-blur. While nothing is happening the background drifts slowly and 30 fps is visually
// identical; any interaction switches back to full rate for a moment.

const IDLE_FRAME_MS = 1000 / 30;
export const QUIET_FRAME_MS = 1000 / 8;
const BOOST_MS = 1500;

let boostUntil = 0;
const boost = () => {
  boostUntil = performance.now() + BOOST_MS;
};
// Voice levels deliberately do not boost: while JARVIS talks, the CPU belongs to the audio, and the core's
// 20 level steps a second look the same at 30 fps.
for (const ev of ["pointermove", "pointerdown", "keydown", "jarvis:send", "jarvis:pulse"]) {
  window.addEventListener(ev, boost, { passive: true });
}

/** Whether a loop should draw on this animation frame. When `frameMs` is overridden (e.g. QUIET_FRAME_MS
 *  while completely idle), loops throttle down cleanly while staying responsive on interaction boosts. */
export function frameDue(now: number, lastSlot: { v: number }, frameMs = IDLE_FRAME_MS): boolean {
  if (now < boostUntil) return true;
  const slot = Math.floor(now / frameMs);
  if (slot === lastSlot.v) return false;
  lastSlot.v = slot;
  return true;
}
