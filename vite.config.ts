import { execSync } from "node:child_process";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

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

const buildStamp = resolveBuildStamp();

export default defineConfig({
  plugins: [react()],
  clearScreen: false,
  server: { port: 1420, strictPort: true },
  build: { target: "es2021", sourcemap: false },
  define: {
    __JARVIS_BUILD_SHA__: JSON.stringify(buildStamp.sha),
    __JARVIS_BUILD_TIME__: JSON.stringify(buildStamp.time),
  },
});
