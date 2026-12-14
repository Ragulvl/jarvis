// Shared frame pacing for the Arc Reactor canvas/SVG loop.
// Keeps idle CPU minimal (8 fps), smoothly steps up to 24 fps during active voice/thinking/interactions,
// and stops completely when hidden or when Lightweight UI (reduced_effects) is enabled.

export const ACTIVE_FRAME_MS = 1000 / 24;
export const QUIET_FRAME_MS = 1000 / 8;
const BOOST_MS = 1200;

let boostUntil = 0;
const boost = () => {
  boostUntil = performance.now() + BOOST_MS;
};
// Never boost on pointermove so hovering/moving the mouse stays low-CPU; never boost on levels so audio owns CPU.
for (const ev of ["pointerdown", "keydown", "jarvis:send", "jarvis:pulse"]) {
  window.addEventListener(ev, boost, { passive: true });
}

/** Whether a loop should draw on this animation frame, capped at 24 fps active / 8 fps idle. */
export function frameDue(now: number, lastSlot: { v: number }, frameMs = ACTIVE_FRAME_MS): boolean {
  const effectiveMs = now < boostUntil ? Math.min(frameMs, ACTIVE_FRAME_MS) : frameMs;
  const slot = Math.floor(now / effectiveMs);
  if (slot === lastSlot.v) return false;
  lastSlot.v = slot;
  return true;
}
