import { execSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

function resolveAppVersion(): string {
  try {
    const pkg = JSON.parse(readFileSync(new URL("./package.json", import.meta.url), "utf8")) as { version?: string };
    return (pkg.version || "").trim() || "0.2.1";
  } catch {
    return "0.2.1";
  }
}

function resolveBuildStamp() {
  let sha = (process.env.JARVIS_BUILD_SHA || "").trim();
  if (!sha) {
    try {
      sha = execSync("git rev-parse --short HEAD", { stdio: ["ignore", "pipe", "ignore"] }).toString().trim();
    } catch {
      sha = "dev";
    }
  }
  const time = (process.env.JARVIS_BUILD_TIME || "").trim() || "dev";
  return { sha: sha || "dev", time };
}

const appVersion = resolveAppVersion();
const buildStamp = resolveBuildStamp();

export default defineConfig({
  plugins: [react()],
  clearScreen: false,
  server: { port: 1420, strictPort: true },
  build: { target: "es2021", sourcemap: false },
  define: {
    __JARVIS_APP_VERSION__: JSON.stringify(appVersion),
    __JARVIS_BUILD_SHA__: JSON.stringify(buildStamp.sha),
    __JARVIS_BUILD_TIME__: JSON.stringify(buildStamp.time),
  },
});
