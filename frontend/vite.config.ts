import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// The API answers on the same paths in development and production, so the dev server
// forwards them untouched. 127.0.0.1, not localhost, which can resolve to IPv6.
const api = { target: "http://127.0.0.1:8000" };

export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      "/v1": api,
      "/health": api,
    },
  },
});
