import { useEffect, useRef, useState } from "react";
import * as Cesium from "cesium";
import "cesium/Build/Cesium/Widgets/widgets.css";
import type { ShaderType } from "../../types";
import { applyCRTShader, applyNightVisionShader, applyFLIRShader, clearShaders } from "../shaders/shaderUtils";
import { applyTilesetPerformanceConfig } from "./tilesetConfig";
import { createBaseLayer } from "./baseLayer";
import { watchViewerHealth, type ViewerFailure } from "./viewerHealth";
import { captureTerrainCacheRelease } from "./terrainCacheCleanup";
import { acquireViewer, parkViewer } from "./viewerLease";

interface GlobeViewerProps {
  onViewerReady: (viewer: Cesium.Viewer) => void;
  cesiumToken: string;
  activeShader: ShaderType;
  showCountryBorders: boolean;
  showCityBuildings: boolean;
  onPhotorealTilesetReady?: (tileset: Cesium.Cesium3DTileset | null) => void;
}

export function GlobeViewer({
  onViewerReady,
  cesiumToken,
  activeShader,
  showCountryBorders,
  showCityBuildings,
  onPhotorealTilesetReady,
}: GlobeViewerProps) {
  const [failure, setFailure] = useState<ViewerFailure | null>(null);
  const [generation, setGeneration] = useState(0);
  const containerRef = useRef<HTMLDivElement>(null);
  const viewerRef = useRef<Cesium.Viewer | null>(null);
  const nightLayerRef = useRef<Cesium.ImageryLayer | null>(null);
  const borderLayerRef = useRef<Cesium.ImageryLayer | null>(null);
  const buildingsTilesetRef = useRef<Cesium.Cesium3DTileset | null>(null);
  const showBordersRef = useRef(showCountryBorders);
  const showBuildingsRef = useRef(showCityBuildings);
  showBordersRef.current = showCountryBorders;
  showBuildingsRef.current = showCityBuildings;

  useEffect(() => {
    if (!containerRef.current || viewerRef.current) return;

    Cesium.Ion.defaultAccessToken = cesiumToken;
    let disposed = false;
    let healthy = true;
    const resource = acquireViewer(cesiumToken, () => {
      const host = document.createElement("div");
      Object.assign(host.style, { width: "100%", height: "100%" });
      // Cesium 1.142 CreditDisplay appends a head style on every construction
      // but never removes it. Capture only this synchronous constructor's styles.
      const previousStyles = new Set(document.head.querySelectorAll("style"));
      const viewer = new Cesium.Viewer(host, {
        baseLayer: createBaseLayer(cesiumToken),
        timeline: false,
        animation: false,
        baseLayerPicker: false,
        geocoder: false,
        homeButton: false,
        sceneModePicker: false,
        navigationHelpButton: false,
        fullscreenButton: false,
        selectionIndicator: false,
        infoBox: false,
        scene3DOnly: true,
        // Conservative WebGL target: avoid multisampled render targets in the
        // long-running map. Native stability is qualified separately from FPS.
        msaaSamples: 1,
        showRenderLoopErrors: false,
      });

      const creditStyles = [...document.head.querySelectorAll("style")].filter(
        style => !previousStyles.has(style) && style.textContent?.includes(".cesium-credit-lightbox-overlay"),
      );
      const releaseCreditStyles = () => creditStyles.forEach(style => style.remove());
      let releaseTerrainCache: () => void;
      try {
        releaseTerrainCache = captureTerrainCacheRelease(viewer);
      } catch (error) {
        viewer.useDefaultRenderLoop = false;
        viewer.destroy();
        releaseCreditStyles();
        throw error;
      }

      return { token: cesiumToken, viewer, host, dispose: () => {
        try {
          if (!viewer.isDestroyed()) viewer.destroy();
        } catch (error) {
          console.warn("[GlobeViewer] teardown failed", error);
        } finally {
          releaseTerrainCache();
          releaseCreditStyles();
        }
      } };
    });
    const viewer = resource.viewer;
    containerRef.current.append(resource.host);
    viewer.useDefaultRenderLoop = true;
    viewer.resize();
    const releaseHealth = watchViewerHealth(viewer, value => {
      healthy = false;
      setFailure(value);
    });

    // Dark atmosphere
    viewer.scene.globe.enableLighting = Boolean(cesiumToken);
    if (viewer.scene.skyAtmosphere) {
      viewer.scene.skyAtmosphere.brightnessShift = -0.3;
    }
    viewer.scene.fog.enabled = true;
    viewer.scene.fog.density = 0.0002;
    viewer.scene.backgroundColor = Cesium.Color.fromCssColorString("#0a0a0a");

    // Remote detail is optional; the bundled reference map needs no services.
    if (cesiumToken) {
      // Cesium World Terrain — relief + bathymetry
      try {
        viewer.scene.setTerrain(
          Cesium.Terrain.fromWorldTerrain({
            requestWaterMask: true,
            requestVertexNormals: true,
          }),
        );
        viewer.scene.verticalExaggeration = 1.5;
      } catch {
        // Terrain unavailable — continue without relief
      }

      // Google Photorealistic 3D Tiles with night-side darkening
      const addBuildingsTileset = (tileset: Cesium.Cesium3DTileset) => {
        if (disposed || viewer.isDestroyed()) { tileset.destroy(); return; }
        applyTilesetPerformanceConfig(tileset);
        tileset.show = showBuildingsRef.current;
        (tileset as unknown as { _odinPhotoreal?: boolean })._odinPhotoreal = true;
        viewer.scene.primitives.add(tileset);
        buildingsTilesetRef.current = tileset;
        onPhotorealTilesetReady?.(tileset);
      };

      // Load Google Photorealistic 3D Tiles via the Cesium ion asset (2275207),
      // NOT createGooglePhotorealistic3DTileset(): since Cesium 1.120 the no-arg
      // helper requires a Google Maps API key (GoogleMaps.defaultApiKey) and
      // rejects without one — we only have an ion token, so the helper silently
      // fell back to OSM buildings. fromIonAssetId brokers the Google session
      // through the ion token (verified working) and is stable across 1.13x.
      void Cesium.Cesium3DTileset.fromIonAssetId(2275207)
        .then((tileset) => {
          tileset.customShader = new Cesium.CustomShader({
            fragmentShaderText: /* glsl */ `
              void fragmentMain(FragmentInput fsInput, inout czm_modelMaterial material) {
                // Darken fragments on the night side of the Earth
                vec3 normalEC = fsInput.attributes.normalEC;
                float NdotL = dot(normalEC, czm_sunDirectionEC);
                // Smooth day-to-night transition at the terminator
                float nightFactor = smoothstep(-0.05, 0.15, -NdotL);
                material.diffuse *= mix(1.0, 0.03, nightFactor);
              }
            `,
          });
          addBuildingsTileset(tileset);
        })
        .catch((e) => {
          if (disposed) return;
          // Surface WHY (the old silent catch hid the Cesium-1.139 key regression),
          // then fall back to OpenStreetMap buildings if Google is unavailable.
          console.warn("[GlobeViewer] Google photoreal 3D tiles unavailable, falling back to OSM:", e);
          void Cesium.createOsmBuildingsAsync()
            .then((tileset) => {
              tileset.style = new Cesium.Cesium3DTileStyle({
                color: "color('rgb(146,158,175)', 0.55)",
              });
              addBuildingsTileset(tileset);
            })
            .catch(() => {
              // No 3D buildings available — continue with terrain-only.
            });
        });

      // Country borders + place labels overlay.
      void Cesium.createWorldImageryAsync({ style: Cesium.IonWorldImageryStyle.ROAD })
        .then((provider) => {
          if (disposed || viewer.isDestroyed()) return;
          const bordersLayer = viewer.imageryLayers.addImageryProvider(provider);
          bordersLayer.show = showBordersRef.current;
          bordersLayer.alpha = 0.45;
          bordersLayer.brightness = 0.9;
          bordersLayer.contrast = 1.15;
          borderLayerRef.current = bordersLayer;
        })
        .catch(() => {
          // Overlay unavailable (token/access) — keep globe running without borders.
        });

      // NASA Black Marble (VIIRS) for night side city lights
      // Cesium ion asset id: 3812
      void Cesium.IonImageryProvider.fromAssetId(3812)
        .then((provider) => {
          if (disposed || viewer.isDestroyed()) return;
          const nightLayer = new Cesium.ImageryLayer(provider, {
            dayAlpha: 0.0,
            nightAlpha: 0.9,
            brightness: 1.2,
            gamma: 1.05,
          });
          viewer.imageryLayers.add(nightLayer);
          nightLayerRef.current = nightLayer;
        })
        .catch(() => {
          // Graceful fallback if token/asset access fails.
        });

    }

    // Initial camera position (Europe overview)
    viewer.camera.setView({
      destination: Cesium.Cartesian3.fromDegrees(15.0, 45.0, 15_000_000),
    });

    viewerRef.current = viewer;
    onViewerReady(viewer);

    return () => {
      disposed = true;
      releaseHealth();
      // Stop the owned render loop before disposal: a throwing primitive can
      // leave Cesium half-destroyed while its next animation frame is queued.
      if (!viewer.isDestroyed()) {
        viewer.useDefaultRenderLoop = false;
        viewer.clock.shouldAnimate = false;
        clearShaders(viewer);
      }
      if (nightLayerRef.current && viewerRef.current && !viewerRef.current.isDestroyed()) {
        viewerRef.current.imageryLayers.remove(nightLayerRef.current, true);
        nightLayerRef.current = null;
      }
      if (borderLayerRef.current && viewerRef.current && !viewerRef.current.isDestroyed()) {
        viewerRef.current.imageryLayers.remove(borderLayerRef.current, true);
        borderLayerRef.current = null;
      }
      if (buildingsTilesetRef.current && viewerRef.current && !viewerRef.current.isDestroyed()) {
        viewerRef.current.scene.primitives.remove(buildingsTilesetRef.current);
        buildingsTilesetRef.current = null;
        onPhotorealTilesetReady?.(null);
      }
      viewerRef.current = null;
      parkViewer(resource, healthy);
    };
  }, [cesiumToken, onViewerReady, onPhotorealTilesetReady, generation]);

  useEffect(() => {
    if (borderLayerRef.current) {
      borderLayerRef.current.show = showCountryBorders;
    }
  }, [showCountryBorders]);

  useEffect(() => {
    if (buildingsTilesetRef.current) {
      buildingsTilesetRef.current.show = showCityBuildings;
    }
  }, [showCityBuildings]);

  // The shader belongs to the viewer acquired by the effect above. Re-run
  // after any acquisition dependency changes, even if the mode stays the same.
  useEffect(() => {
    const viewer = viewerRef.current;
    if (!viewer || viewer.isDestroyed()) return;

    clearShaders(viewer);

    switch (activeShader) {
      case "crt":
        applyCRTShader(viewer);
        break;
      case "nightvision":
        applyNightVisionShader(viewer);
        break;
      case "flir":
        applyFLIRShader(viewer);
        break;
      case "none":
      default:
        break;
    }
  }, [activeShader, cesiumToken, onViewerReady, onPhotorealTilesetReady, generation]);

  return (
    <>
      <div
        ref={containerRef}
        style={{ width: "100%", height: "100%", position: "absolute", top: 0, left: 0 }}
      />
      {failure && <div role="alert" data-testid="globe-render-error" style={{
        position: "absolute", inset: 0, zIndex: 10, display: "grid", placeContent: "center",
        background: "#0a0a0ae6", color: "var(--chalk)", padding: 24, gap: 16,
      }}>
        <p>The map display was interrupted. Reload the map to continue.</p>
        <button type="button" onClick={() => { setFailure(null); setGeneration(value => value + 1); }}
          style={{ minHeight: 44, padding: "8px 16px", border: "1px solid var(--stone)" }}>
          Reload map
        </button>
      </div>}
    </>
  );
}
