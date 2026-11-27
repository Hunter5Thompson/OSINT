import { StrictMode, useCallback, useState } from "react";
import { createRoot } from "react-dom/client";
import type { Viewer } from "cesium";
import { GlobeViewer } from "../src/components/globe/GlobeViewer";
import type { ShaderType } from "../src/types";

const mounted: Viewer[] = [];
let active: Viewer | undefined;
let acquisitions = 0;

declare global {
  interface Window {
    viewerShaderState: () => {
      acquisitions: number;
      stages: string[];
      loops: number;
      renderListeners: number;
    };
  }
}
window.viewerShaderState = () => {
  const stages = active && !active.isDestroyed() ? active.scene.postProcessStages : undefined;
  return {
    acquisitions,
    stages: Array.from({ length: stages?.length ?? 0 }, (_, index) => stages!.get(index).name),
    renderListeners: active && !active.isDestroyed() ? active.scene.renderError.numberOfListeners : 0,
    loops: mounted.filter(viewer => !viewer.isDestroyed() && viewer.useDefaultRenderLoop).length,
  };
};

function Fixture() {
  const [visible, setVisible] = useState(true);
  const [token, setToken] = useState("");
  const [shader, setShader] = useState<ShaderType>("crt");
  const ready = useCallback((viewer: Viewer) => {
    acquisitions++;
    active = viewer;
    if (!mounted.includes(viewer)) mounted.push(viewer);
  }, []);
  return <>
    <button onClick={() => setVisible(value => !value)}>Toggle viewer</button>
    <button onClick={() => setToken("fixture-token")}>Change token</button>
    <button onClick={() => setShader("none")}>No shader</button>
    <button onClick={() => setShader("flir")}>FLIR</button>
    <div style={{ position: "relative", width: 700, height: 500 }}>
      {visible && <GlobeViewer onViewerReady={ready} activeShader={shader}
        cesiumToken={token} showCountryBorders={false} showCityBuildings={false} />}
    </div>
  </>;
}

createRoot(document.getElementById("root")!).render(<StrictMode><Fixture /></StrictMode>);
