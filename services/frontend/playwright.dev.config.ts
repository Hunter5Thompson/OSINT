import { defineConfig } from "@playwright/test";
import base from "./playwright.config";

const port = Number(process.env.ODIN_BROWSER_PORT ?? "15175");
if (!Number.isInteger(port) || port < 1024 || port > 65535) {
  throw new Error("ODIN_BROWSER_PORT must be an unprivileged TCP port");
}
const url = `http://127.0.0.1:${port}`;

export default defineConfig({
  ...base,
  testMatch: /viewer-shader\.dev\.ts$/,
  use: { ...base.use, baseURL: url },
  webServer: {
    ...base.webServer,
    url,
    command: `npm run dev -- --host 127.0.0.1 --port ${port} --strictPort`,
  },
});
