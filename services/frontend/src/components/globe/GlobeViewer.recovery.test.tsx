import { act, fireEvent, render, screen } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { applyCRTShader, clearShaders } from "../shaders/shaderUtils";
import { GlobeViewer } from "./GlobeViewer";
import { disposeParkedViewer } from "./viewerLease";

const state = vi.hoisted(() => ({ viewers: [] as {
  canvas: HTMLCanvasElement; useDefaultRenderLoop: boolean; destroy: ReturnType<typeof vi.fn>;
}[] }));
vi.mock("cesium", () => ({
  Ion: {},
  Terrain: { fromWorldTerrain: () => ({}) },
  Cesium3DTileset: { fromIonAssetId: () => Promise.reject(new Error("offline")) },
  createOsmBuildingsAsync: () => Promise.reject(new Error("offline")),
  IonWorldImageryStyle: { ROAD: 1 },
  createWorldImageryAsync: () => Promise.reject(new Error("offline")),
  IonImageryProvider: { fromAssetId: () => Promise.reject(new Error("offline")) },
  Viewer: class {
    constructor(container: HTMLElement, options: { showRenderLoopErrors: boolean }) {
      expect(options.showRenderLoopErrors).toBe(false);
      let destroyed = false;
      const canvas = document.createElement("canvas"); container.append(canvas);
      const viewer = {
        canvas, useDefaultRenderLoop: true, clock: { shouldAnimate: true },
        scene: { canvas, globe: {}, fog: {}, setTerrain: vi.fn(), renderError: { addEventListener: () => () => {} } },
        camera: { setView: vi.fn() }, resize: vi.fn(), isDestroyed: () => destroyed,
        destroy: vi.fn(() => { destroyed = true; canvas.remove(); }),
      };
      state.viewers.push(viewer); return viewer;
    }
  },
  Color: { fromCssColorString: () => ({}) }, Cartesian3: { fromDegrees: () => ({}) },
}));
vi.mock("./terrainCacheCleanup", () => ({ captureTerrainCacheRelease: () => () => {} }));
vi.mock("./baseLayer", () => ({ createBaseLayer: () => undefined }));
vi.mock("../shaders/shaderUtils", () => ({
  clearShaders: vi.fn(), applyCRTShader: vi.fn(), applyNightVisionShader: vi.fn(), applyFLIRShader: vi.fn(),
}));

it("rebuilds the owned viewer after failure and ignores the old canvas", () => {
  const ready = vi.fn();
  const view = render(<GlobeViewer onViewerReady={ready} cesiumToken="" activeShader="crt" showCountryBorders={false} showCityBuildings={false} />);
  const first = state.viewers[0]!;
  act(() => first.canvas.dispatchEvent(new Event("webglcontextlost", { cancelable: true })));
  expect(screen.getByRole("alert")).toHaveTextContent("map display was interrupted");
  expect(first.useDefaultRenderLoop).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "Reload map" }));
  expect(first.destroy).toHaveBeenCalledOnce();
  expect(first.canvas.isConnected).toBe(false);
  expect(state.viewers).toHaveLength(2);
  expect(ready).toHaveBeenCalledTimes(2);
  expect(applyCRTShader).toHaveBeenNthCalledWith(2, state.viewers[1]);
  expect(screen.queryByRole("alert")).toBeNull();
  act(() => first.canvas.dispatchEvent(new Event("webglcontextlost", { cancelable: true })));
  expect(screen.queryByRole("alert")).toBeNull();
  view.unmount();
  expect(state.viewers[1]!.destroy).not.toHaveBeenCalled();
  disposeParkedViewer();
  expect(state.viewers[1]!.destroy).toHaveBeenCalledOnce();
});


beforeEach(() => { state.viewers.length = 0; vi.clearAllMocks(); });
afterEach(disposeParkedViewer);

it("reapplies CRT when the viewer token changes while the shader is unchanged", () => {
  const ready = vi.fn();
  const view = render(<GlobeViewer onViewerReady={ready} cesiumToken="" activeShader="crt" showCountryBorders={false} showCityBuildings={false} />);
  const first = state.viewers[0]!;
  view.rerender(<GlobeViewer onViewerReady={ready} cesiumToken="fixture-token" activeShader="crt" showCountryBorders={false} showCityBuildings={false} />);
  expect(first.destroy).toHaveBeenCalledOnce();
  expect(applyCRTShader).toHaveBeenNthCalledWith(2, state.viewers[1]);
  view.unmount();
});

it("cleans the parked shader on StrictMode cleanup and reuse with none", () => {
  const ready = vi.fn();
  const view = render(<StrictMode><GlobeViewer onViewerReady={ready} cesiumToken="" activeShader="crt" showCountryBorders={false} showCityBuildings={false} /></StrictMode>);
  const viewer = state.viewers[0]!;
  expect(state.viewers).toHaveLength(1);
  expect(ready).toHaveBeenCalledTimes(2);
  view.unmount();
  expect(viewer.useDefaultRenderLoop).toBe(false);
  expect(clearShaders).toHaveBeenCalledTimes(4);
  const next = render(<GlobeViewer onViewerReady={ready} cesiumToken="" activeShader="none" showCountryBorders={false} showCityBuildings={false} />);
  expect(state.viewers).toHaveLength(1);
  expect(applyCRTShader).toHaveBeenCalledTimes(2);
  next.unmount();
});
