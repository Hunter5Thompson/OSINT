import { expect, test } from "@playwright/test";

const CRT = "worldview_postprocess_crt";
const FLIR = "worldview_postprocess_flir";

test("development StrictMode keeps the requested shader on the active viewer", async ({ page }) => {
  // Token replacement exercises the real Viewer while optional Ion calls remain offline.
  await page.route("https://**/*", route => route.abort());
  await page.goto("/e2e/viewer-shader-fixture.html");
  const state = () => page.evaluate(() => window.viewerShaderState());
  await expect.poll(state).toMatchObject({ acquisitions: 2, stages: [CRT], loops: 1 });

  const renderListeners = (await state()).renderListeners;
  expect(renderListeners).toBeGreaterThan(0);
  await page.getByRole("button", { name: "Change token" }).click();
  await expect.poll(state).toMatchObject({ acquisitions: 3, stages: [CRT], loops: 1, renderListeners });

  await page.locator(".cesium-widget canvas").dispatchEvent("webglcontextlost");
  await page.getByRole("button", { name: "Reload map" }).click();
  await expect.poll(state).toMatchObject({ acquisitions: 4, stages: [CRT], loops: 1, renderListeners });

  const toggle = page.getByRole("button", { name: "Toggle viewer" });
  await toggle.click();
  await expect.poll(state).toMatchObject({ acquisitions: 4, stages: [], loops: 0, renderListeners: renderListeners - 1 });
  await page.getByRole("button", { name: "No shader" }).click();
  await toggle.click();
  await expect.poll(state).toMatchObject({ acquisitions: 6, stages: [], loops: 1, renderListeners });
  await page.getByRole("button", { name: "FLIR" }).click();
  await expect.poll(state).toMatchObject({ acquisitions: 6, stages: [FLIR], loops: 1 });
  await expect(page.locator(".cesium-widget canvas")).toHaveCount(1);
  await expect(page.getByRole("alert")).toHaveCount(0);
});
