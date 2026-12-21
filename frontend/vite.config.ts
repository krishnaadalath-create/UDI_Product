/// <reference types="vitest/config" />
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The dev server proxies /api to the FastAPI backend, so the browser sees one origin (no CORS needed). changeOrigin is FALSE on purpose: the backend must see the
// browser's own Host (localhost:5173) - it refuses state-changing requests whose Origin differs from Host (cross-site request defence), and single sign-on builds its
// redirect address and cookie from it. A production reverse proxy must likewise pass the Host header through (or set UDI_TRUST_PROXY=1 and X-Forwarded-Host).
export default defineConfig({
  plugins: [react()],
  server: { port: 5173, proxy: { "/api": { target: process.env.UDI_API_URL ?? "http://127.0.0.1:8000", changeOrigin: false } } },
  test: { environment: "node" },
});
