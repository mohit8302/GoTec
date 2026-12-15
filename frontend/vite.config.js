import { defineConfig } from "vite";

// JSX is compiled by Vite's built-in esbuild (no Babel plugin needed).
// Dev: the page runs on :5173 and proxies API + WebSocket to FastAPI on :8000
export default defineConfig({
  esbuild: { jsx: "automatic" },
  server: {
    port: 5173,
    proxy: {
      "/api": "http://127.0.0.1:8000",
      "/ws": { target: "ws://127.0.0.1:8000", ws: true },
    },
  },
});
