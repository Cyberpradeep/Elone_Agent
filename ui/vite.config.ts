/// <reference types="vitest/config" />
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The engine API runs on ENGINE_API_URL (default http://127.0.0.1:8100); the dev server proxies /api to it.
const apiTarget = process.env.ENGINE_API_URL ?? "http://127.0.0.1:8100";

export default defineConfig({
  plugins: [react()],
  server: {
    proxy: { "/api": { target: apiTarget, changeOrigin: false } },
  },
  test: {
    environment: "jsdom",
    exclude: ["node_modules/**", "dist/**", "e2e/**"],
    globals: true,
    setupFiles: ["./src/test/setup.ts"],
  },
});
