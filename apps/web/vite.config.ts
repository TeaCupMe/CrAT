import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

const cert = process.env.CRAT_WEB_CERT;
const key = process.env.CRAT_WEB_KEY;
if (!!cert !== !!key) throw Error("Укажите одновременно CRAT_WEB_CERT и CRAT_WEB_KEY");

export default defineConfig({
  plugins: [react()],
  publicDir: fileURLToPath(new URL("../../media/web", import.meta.url)),
  build: { assetsInlineLimit: 0 },
  server: {
    https: cert && key ? { cert: readFileSync(cert), key: readFileSync(key) } : undefined,
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
    proxy: { "/api": "http://127.0.0.1:8000" },
  },
});
