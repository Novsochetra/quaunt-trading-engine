import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

const API_URL = "http://127.0.0.1:8710";
const API_ROUTES = [
  "/health",
  "/live",
  "/market",
  "/news",
  "/regimes",
  "/research",
  "/strategies",
  "/validation",
  "/risk",
  "/execution",
  "/ai",
];

export default defineConfig({
  base: "/app/",
  plugins: [react()],
  // The API forbids inline content (CSP), so small assets must stay separate files.
  build: { assetsInlineLimit: 0 },
  server: { proxy: Object.fromEntries(API_ROUTES.map((route) => [route, API_URL])) },
  test: { include: ["test/**/*.test.{ts,tsx}"] },
});
