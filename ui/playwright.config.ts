import { randomBytes } from "node:crypto";
import { existsSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { defineConfig } from "@playwright/test";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, "..");
const pythonBin =
  process.env.PYTHON_BIN ||
  (existsSync(path.join(repoRoot, "venv", "Scripts", "python.exe"))
    ? path.join(repoRoot, "venv", "Scripts", "python.exe")
    : existsSync(path.join(repoRoot, "venv", "bin", "python"))
      ? path.join(repoRoot, "venv", "bin", "python")
      : "python");

const e2eSecret = process.env.E2E_JWT_SECRET || randomBytes(32).toString("hex");
process.env.E2E_JWT_SECRET = e2eSecret;
process.env.E2E_PYTHON_BIN = pythonBin;

export default defineConfig({
  testDir: "./e2e",
  timeout: 45_000,
  retries: process.env.CI ? 1 : 0,
  use: {
    baseURL: "http://127.0.0.1:8111",
    headless: true,
    ...(process.platform === "win32" && !process.env.CI ? { channel: "chromium" } : {}),
  },
  webServer: {
    command: `"${pythonBin}" scripts/run_full_console.py --port 8111 --no-seed`,
    cwd: repoRoot,
    url: "http://127.0.0.1:8111/",
    reuseExistingServer: false,
    timeout: 30_000,
    env: {
      ...process.env,
      JWT_SECRET_KEY: e2eSecret,
      ELONE_DISABLE_LIVE_LLM: "1",
    },
  },
});
