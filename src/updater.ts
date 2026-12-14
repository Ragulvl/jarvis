import { check, type DownloadEvent, Update } from "@tauri-apps/plugin-updater";
import { relaunch } from "@tauri-apps/plugin-process";
import { insideShell, prepareForUpdate } from "./shell";

export type UpdateCheckResult =
  | { status: "dev_mode"; message: string }
  | { status: "up_to_date" }
  | { status: "available"; version: string; currentVersion: string; date?: string; body?: string; update: Update }
  | { status: "error"; message: string };

type UpdateListener = (res: UpdateCheckResult) => void;
const listeners = new Set<UpdateListener>();
let lastCheckResult: UpdateCheckResult | null = null;

function publishResult(res: UpdateCheckResult): UpdateCheckResult {
  if (lastCheckResult?.status === "available" && lastCheckResult.update !== (res.status === "available" ? res.update : null)) {
    void lastCheckResult.update.close().catch(() => {});
  }
  lastCheckResult = res;
  for (const fn of listeners) {
    try {
      fn(res);
    } catch { }
  }
  return res;
}

export function getLastUpdateCheck(): UpdateCheckResult | null {
  return lastCheckResult;
}

export function subscribeUpdateCheck(fn: UpdateListener): () => void {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

/** Auto-updater checks apply only inside packaged Tauri release builds. */
export const isUpdaterSupported = (): boolean => insideShell() && !import.meta.env.DEV;

export async function checkForAppUpdate(): Promise<UpdateCheckResult> {
  if (!isUpdaterSupported()) {
    return publishResult({
      status: "dev_mode",
      message: "Dev build — auto-updates run automatically in packaged release installs.",
    });
  }
  try {
    const update = await check({ timeout: 15000 });
    if (!update) {
      return publishResult({ status: "up_to_date" });
    }
    return publishResult({
      status: "available",
      version: update.version,
      currentVersion: update.currentVersion,
      date: update.date,
      body: update.body,
      update,
    });
  } catch (e) {
    const msg = e instanceof Error ? e.message : String(e || "Update check failed");
    return publishResult({ status: "error", message: msg });
  }
}

export async function downloadAndInstallUpdate(
  update: Update,
  onProgress?: (pct: number) => void,
): Promise<void> {
  let total = 0;
  let downloaded = 0;
  await update.download((ev: DownloadEvent) => {
    if (ev.event === "Started") {
      total = ev.data.contentLength ?? 0;
      onProgress?.(0);
    } else if (ev.event === "Progress") {
      downloaded += ev.data.chunkLength;
      if (total > 0) {
        onProgress?.(Math.min(100, Math.round((downloaded / total) * 100)));
      }
    } else if (ev.event === "Finished") {
      onProgress?.(100);
    }
  });
  await prepareForUpdate();
  await update.install({ restartAfterInstall: true });
  await relaunch().catch(() => {});
}
