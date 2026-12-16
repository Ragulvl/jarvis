import { useSyncExternalStore } from "react";
import { Overall, setWindowTheme } from "./shell";

/** The look of everything around the core (Settings > General > Appearance). Kept on this PC, applied before the first paint. */
export type Theme = "scifi" | "dark" | "light";
export const THEMES: { id: Theme; label: string; hint: string }[] = [
  { id: "scifi", label: "Sci-fi", hint: "Holographic glass and light" },
  { id: "dark", label: "Dark", hint: "Quiet graphite, no glow" },
  { id: "light", label: "Light", hint: "Clean paper and ink" },
];
const KEY = "jarvis.theme";
const REDUCED_KEY = "jarvis.reducedEffects";
const listeners = new Set<() => void>();

function stored(): Theme {
  try {
    const t = localStorage.getItem(KEY);
    return THEMES.some((x) => x.id === t) ? (t as Theme) : "scifi";
  } catch {
    return "scifi";
  }
}

function storedReduced(): boolean {
  try {
    return localStorage.getItem(REDUCED_KEY) === "1";
  } catch {
    return false;
  }
}

let current: Theme = stored();
let reducedEffects: boolean = storedReduced();

const STATUS_CORE_COLORS: Record<Theme, Record<Overall, string>> = {
  scifi: {
    starting: "#ffb84d",
    online: "#29d3ff",
    degraded: "#ffb84d",
    reconnecting: "#ffb84d",
    failed: "#ff6b6b",
  },
  dark: {
    starting: "#ffb84d",
    online: "#8fb4ff",
    degraded: "#ffb84d",
    reconnecting: "#ffb84d",
    failed: "#ff6b6b",
  },
  light: {
    starting: "#c27400",
    online: "#1d5bf0",
    degraded: "#c27400",
    reconnecting: "#c27400",
    failed: "#d63c3c",
  },
};

export function statusCoreColor(overall: Overall, theme: Theme): string {
  return STATUS_CORE_COLORS[theme]?.[overall] ?? STATUS_CORE_COLORS.scifi[overall];
}

/** Switch themes; colours cross-fade for a moment instead of jumping. */
export function setTheme(theme: Theme | undefined | null): void {
  const next = THEMES.some((x) => x.id === theme) ? (theme as Theme) : "scifi";
  const root = document.documentElement;
  if (next !== root.dataset.theme && root.dataset.theme) {
    root.classList.add("theming");
    window.setTimeout(() => root.classList.remove("theming"), 600);
  }
  root.dataset.theme = next;
  current = next;
  void setWindowTheme(next === "light" ? "light" : "dark");
  try {
    localStorage.setItem(KEY, next);
  } catch {
    /* remembered for this visit only */
  }
  listeners.forEach((l) => l());
}

export function setReducedEffects(enabled: boolean | undefined | null): void {
  const next = Boolean(enabled);
  reducedEffects = next;
  document.documentElement.classList.toggle("reduced-effects", next);
  try {
    localStorage.setItem(REDUCED_KEY, next ? "1" : "0");
  } catch {
    /* remembered for this visit only */
  }
  listeners.forEach((l) => l());
}

export function initTheme(): void {
  document.documentElement.dataset.theme = current;
  document.documentElement.classList.toggle("reduced-effects", reducedEffects);
  void setWindowTheme(current === "light" ? "light" : "dark");
}

export function useTheme(): Theme {
  return useSyncExternalStore(
    (l) => {
      listeners.add(l);
      return () => listeners.delete(l);
    },
    () => current,
  );
}

export function useReducedEffects(): boolean {
  return useSyncExternalStore(
    (l) => {
      listeners.add(l);
      return () => listeners.delete(l);
    },
    () => reducedEffects,
  );
}
