/** Interactive Three.js 0.180.0 WebGL2 Studio 3D Viewport */

import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { RoomEnvironment } from "three/addons/environments/RoomEnvironment.js";
import { GLTFLoader } from "three/addons/loaders/GLTFLoader.js";
import { DRACOLoader } from "three/addons/loaders/DRACOLoader.js";
import { t } from "./i18n.js";

const Y_UP_EXTS = new Set([".glb", ".gltf"]);

const VIEWER_COLORS = {
  dark: {
    background: 0x0b0f19,
    keyLight: 0xfff8f0,
    fillLight: 0x7dd3fc,
    rimLight: 0xa5b4fc,
    hemiSky: 0xdbeafe,
    hemiGround: 0x0f172a,
    gridMajor: 0x475569,
    gridMinor: 0x1e293b,
    axisX: 0xf43f5e,
    axisZ: 0x38bdf8,
    groundShadowRgb: "3, 7, 18",
    groundShadowAlpha: 0.44,
    bbox: 0x38bdf8,
    pointCloudFallback: 0x38bdf8,
    bedFits: 0x10b981,
    bedOverflow: 0xef4444,
    measureAccent: 0x38bdf8,
    ghostColor: 0x22d3ee,
    ghostEmissive: 0x0891b2,
  },
  light: {
    background: 0xeaf0f6,
    keyLight: 0xfffcf7,
    fillLight: 0xbae6fd,
    rimLight: 0xc7d2fe,
    hemiSky: 0xf8fafc,
    hemiGround: 0xcbd5e1,
    gridMajor: 0x64748b,
    gridMinor: 0xcbd5e1,
    axisX: 0xe11d48,
    axisZ: 0x0284c7,
    groundShadowRgb: "15, 23, 42",
    groundShadowAlpha: 0.22,
    bbox: 0x0284c7,
    pointCloudFallback: 0x0284c7,
    bedFits: 0x059669,
    bedOverflow: 0xdc2626,
    measureAccent: 0x0284c7,
    ghostColor: 0x0891b2,
    ghostEmissive: 0x0e7490,
  },
};

const MATERIAL_PRESETS = {
  pla_matte: { color: 0xcad6e2, metalness: 0.02, roughness: 0.68, clearcoat: 0.0, clearcoatRoughness: 0.7 },
  pla_silk: { color: 0x7dd3fc, metalness: 0.32, roughness: 0.24, clearcoat: 0.45, clearcoatRoughness: 0.22 },
  resin_sla: { color: 0x475569, metalness: 0.04, roughness: 0.26, clearcoat: 0.75, clearcoatRoughness: 0.16 },
  brushed_alu: { color: 0xcbd5e1, metalness: 0.82, roughness: 0.28, clearcoat: 0.1, clearcoatRoughness: 0.3 },
  engineering: { color: 0xb8c4d0, metalness: 0.16, roughness: 0.46, clearcoat: 0.0, clearcoatRoughness: 0.5 },
  titanium: { color: 0x9fb3c8, metalness: 0.52, roughness: 0.30, clearcoat: 0.15, clearcoatRoughness: 0.25 },
  ceramic: { color: 0xe6edf5, metalness: 0.04, roughness: 0.22, clearcoat: 0.65, clearcoatRoughness: 0.12 },
  gold: { color: 0xeab308, metalness: 0.78, roughness: 0.24, clearcoat: 0.2, clearcoatRoughness: 0.18 },
  emerald: { color: 0x10b981, metalness: 0.22, roughness: 0.28, clearcoat: 0.5, clearcoatRoughness: 0.2 },
  wood: { color: 0xb47b49, metalness: 0.0, roughness: 0.74, clearcoat: 0.08, clearcoatRoughness: 0.55 },
};

const LIGHTING_RIGS = {
  studio: { key: 1.75, fill: 0.78, rim: 0.68, hemi: 0.58, exposure: 1.06, keyPos: [110, 175, 115] },
  dramatic: { key: 2.35, fill: 0.35, rim: 1.25, hemi: 0.32, exposure: 1.12, keyPos: [135, 150, 80] },
  cad_bright: { key: 1.55, fill: 1.15, rim: 0.55, hemi: 0.88, exposure: 1.10, keyPos: [90, 200, 130] },
};

const DEFAULT_MATTE_TINT = 0xd2dce7;

const TEXTURE_SLOTS = [
  "map",
  "normalMap",
  "roughnessMap",
  "metalnessMap",
  "aoMap",
  "emissiveMap",
  "alphaMap",
  "bumpMap",
  "displacementMap",
  "envMap",
  "lightMap",
  "clearcoatMap",
  "clearcoatRoughnessMap",
  "clearcoatNormalMap",
  "specularMap",
  "specularColorMap",
  "sheenColorMap",
  "sheenRoughnessMap",
  "transmissionMap",
  "thicknessMap",
];

function isFiniteVec3(v) {
  return Boolean(v && Number.isFinite(v.x) && Number.isFinite(v.y) && Number.isFinite(v.z));
}

function isValidBox(box) {
  if (!box || box.isEmpty()) return false;
  if (!isFiniteVec3(box.min) || !isFiniteVec3(box.max)) return false;
  const dx = box.max.x - box.min.x;
  const dy = box.max.y - box.min.y;
  const dz = box.max.z - box.min.z;
  return Number.isFinite(dx) && Number.isFinite(dy) && Number.isFinite(dz) && Math.max(dx, dy, dz) > 0;
}

function disposeMaterial(mat, seenMats = new Set(), seenTex = new Set()) {
  if (!mat) return;
  const list = Array.isArray(mat) ? mat : [mat];
  for (const m of list) {
    if (!m || seenMats.has(m)) continue;
    seenMats.add(m);
    for (const slot of TEXTURE_SLOTS) {
      const tex = m[slot];
      if (tex && !seenTex.has(tex)) {
        seenTex.add(tex);
        tex.dispose?.();
      }
    }
    m.dispose?.();
  }
}

function disposeObject3D(obj, seenGeoms = new Set(), seenMats = new Set(), seenTex = new Set()) {
  if (!obj) return;
  obj.traverse?.((node) => {
    if (node.geometry && !seenGeoms.has(node.geometry)) {
      seenGeoms.add(node.geometry);
      node.geometry.dispose?.();
    }
    if (node.material) {
      disposeMaterial(node.material, seenMats, seenTex);
    }
  });
}

function createContactShadowTexture(rgbStr, peakAlpha) {
  const size = 128;
  const c = document.createElement("canvas");
  c.width = size;
  c.height = size;
  const ctx = c.getContext("2d");
  if (ctx) {
    const grad = ctx.createRadialGradient(size / 2, size / 2, size * 0.06, size / 2, size / 2, size * 0.5);
    grad.addColorStop(0, `rgba(${rgbStr}, ${peakAlpha})`);
    grad.addColorStop(0.52, `rgba(${rgbStr}, ${peakAlpha * 0.42})`);
    grad.addColorStop(1, `rgba(${rgbStr}, 0)`);
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, size, size);
  }
  const tex = new THREE.CanvasTexture(c);
  tex.needsUpdate = true;
  return tex;
}

function buildPrecisionGrid(colors, halfSize = 110, minorStep = 10, majorStep = 50) {
  const group = new THREE.Group();
  const minorVerts = [];
  const majorVerts = [];

  for (let p = -halfSize; p <= halfSize; p += minorStep) {
    const isAxis = p === 0;
    const isMajor = p % majorStep === 0;
    if (isAxis) continue;
    const target = isMajor ? majorVerts : minorVerts;
    target.push(-halfSize, 0, p, halfSize, 0, p);
    target.push(p, 0, -halfSize, p, 0, halfSize);
  }

  const minorGeom = new THREE.BufferGeometry();
  minorGeom.setAttribute("position", new THREE.Float32BufferAttribute(minorVerts, 3));
  const minorMat = new THREE.LineBasicMaterial({
    color: colors.gridMinor,
    transparent: true,
    opacity: 0.65,
  });
  group.add(new THREE.LineSegments(minorGeom, minorMat));

  const majorGeom = new THREE.BufferGeometry();
  majorGeom.setAttribute("position", new THREE.Float32BufferAttribute(majorVerts, 3));
  const majorMat = new THREE.LineBasicMaterial({
    color: colors.gridMajor,
    transparent: true,
    opacity: 0.85,
  });
  group.add(new THREE.LineSegments(majorGeom, majorMat));

  // Center X / Z reference axes on the build plate
  const xGeom = new THREE.BufferGeometry().setFromPoints([
    new THREE.Vector3(-halfSize, 0.01, 0),
    new THREE.Vector3(halfSize, 0.01, 0),
  ]);
  const xMat = new THREE.LineBasicMaterial({ color: colors.axisX, transparent: true, opacity: 0.55 });
  group.add(new THREE.Line(xGeom, xMat));

  const zGeom = new THREE.BufferGeometry().setFromPoints([
    new THREE.Vector3(0, 0.01, -halfSize),
    new THREE.Vector3(0, 0.01, halfSize),
  ]);
  const zMat = new THREE.LineBasicMaterial({ color: colors.axisZ, transparent: true, opacity: 0.55 });
  group.add(new THREE.Line(zGeom, zMat));

  return group;
}

function isNearPureWhiteUntextured(mat) {
  if (!mat || mat.map || mat.vertexColors || !mat.color) return false;
  return mat.color.r > 0.94 && mat.color.g > 0.94 && mat.color.b > 0.94;
}

export class Studio3DViewer {
  constructor(canvas, options = {}) {
    this.canvas = canvas;
    this.theme = options.theme === "light" ? "light" : "dark";
    const colors = VIEWER_COLORS[this.theme];

    this._disposed = false;
    this._loadGen = 0;
    this._ghostGen = 0;
    this._loadAbortController = null;
    this._ghostAbortController = null;

    this.renderer = new THREE.WebGLRenderer({
      canvas,
      antialias: true,
      preserveDrawingBuffer: true,
      alpha: false,
    });
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    this.renderer.toneMapping = THREE.ACESFilmicToneMapping;
    this.renderer.toneMappingExposure = 1.06;
    this.renderer.localClippingEnabled = true;
    this.renderer.shadowMap.enabled = true;
    this.renderer.shadowMap.type = THREE.PCFSoftShadowMap;
    this.lightingRig = "studio";

    this.scene = new THREE.Scene();
    this.scene.background = new THREE.Color(colors.background);

    const pmrem = new THREE.PMREMGenerator(this.renderer);
    const roomEnv = new RoomEnvironment();
    this._pmremRenderTarget = pmrem.fromScene(roomEnv, 0.04);
    this.scene.environment = this._pmremRenderTarget.texture;
    roomEnv.dispose();
    pmrem.dispose();

    this.camera = new THREE.PerspectiveCamera(40, 1, 0.1, 10000);
    this.camera.position.set(120, 90, 120);

    this.controls = new OrbitControls(this.camera, canvas);
    this.controls.enableDamping = true;
    this.controls.dampingFactor = 0.08;
    this._onControlsActivity = () => this._wakeForInteraction();
    this.controls.addEventListener("change", this._onControlsActivity);

    // Three-point studio lighting + hemisphere ambient + real soft shadows
    this.keyLight = new THREE.DirectionalLight(colors.keyLight, 1.75);
    this.keyLight.position.set(110, 175, 115);
    this.keyLight.castShadow = true;
    this.keyLight.shadow.mapSize.width = 2048;
    this.keyLight.shadow.mapSize.height = 2048;
    this.keyLight.shadow.bias = -0.00045;
    this.keyLight.shadow.normalBias = 0.025;
    this.keyLight.shadow.radius = 3.0;
    this.keyLight.shadow.camera.near = 1;
    this.keyLight.shadow.camera.far = 650;
    this.keyLight.shadow.camera.left = -120;
    this.keyLight.shadow.camera.right = 120;
    this.keyLight.shadow.camera.top = 120;
    this.keyLight.shadow.camera.bottom = -120;
    this.scene.add(this.keyLight);
    this.scene.add(this.keyLight.target);

    this.fillLight = new THREE.DirectionalLight(colors.fillLight, 0.72);
    this.fillLight.position.set(-125, 65, -80);
    this.scene.add(this.fillLight);

    this.rimLight = new THREE.DirectionalLight(colors.rimLight, 0.62);
    this.rimLight.position.set(-55, 125, -145);
    this.scene.add(this.rimLight);

    this.hemiLight = new THREE.HemisphereLight(colors.hemiSky, colors.hemiGround, 0.56);
    this.scene.add(this.hemiLight);

    // Precision grid & soft contact shadow ground disc
    this.gridHelper = buildPrecisionGrid(colors);
    this.scene.add(this.gridHelper);

    this._contactShadowTex = createContactShadowTexture(colors.groundShadowRgb, colors.groundShadowAlpha);
    const shadowGeom = new THREE.PlaneGeometry(160, 160);
    shadowGeom.rotateX(-Math.PI / 2);
    const shadowMat = new THREE.MeshBasicMaterial({
      map: this._contactShadowTex,
      transparent: true,
      depthWrite: false,
    });
    this._contactShadowMesh = new THREE.Mesh(shadowGeom, shadowMat);
    this._contactShadowMesh.position.y = -0.05;
    this._contactShadowMesh.renderOrder = -1;
    this.scene.add(this._contactShadowMesh);

    const shadowPlaneGeom = new THREE.PlaneGeometry(420, 420);
    shadowPlaneGeom.rotateX(-Math.PI / 2);
    const shadowPlaneMat = new THREE.ShadowMaterial({
      opacity: this.theme === "light" ? 0.18 : 0.34,
    });
    this._shadowCatcherMesh = new THREE.Mesh(shadowPlaneGeom, shadowPlaneMat);
    this._shadowCatcherMesh.position.y = 0.005;
    this._shadowCatcherMesh.receiveShadow = true;
    this.scene.add(this._shadowCatcherMesh);

    this.rootGroup = new THREE.Group();
    this.scene.add(this.rootGroup);
    this.ghostGroup = new THREE.Group();
    this.scene.add(this.ghostGroup);
    this.measureGroup = new THREE.Group();
    this.measureGroup.renderOrder = 999;
    this.scene.add(this.measureGroup);
    this.bedGroup = null;
    this.bboxHelper = null;

    this.dracoLoader = new DRACOLoader();
    this.dracoLoader.setDecoderPath("/vendor/three/examples/jsm/libs/draco/gltf/");
    this.gltfLoader = new GLTFLoader();
    this.gltfLoader.setDRACOLoader(this.dracoLoader);

    this.clipPlane = new THREE.Plane(new THREE.Vector3(0, -1, 0), 1e6);
    this.clipAxis = "off";
    this.clipRatio = 0.5;
    this.modelRadius = 50;
    this.modelCenter = new THREE.Vector3(0, 25, 0);
    this.modelBox = new THREE.Box3(new THREE.Vector3(-25, 0, -25), new THREE.Vector3(25, 50, 25));
    this.unitScale = 1.0;
    this.loadedObject = null;
    this.meshParts = [];
    this._soloIndex = null;
    this.explodePercent = 0;
    this.currentPrinterSpec = null;

    this.layFlatMode = false;
    this._onLayFlatDone = null;
    this.measureMode = false;
    this._onMeasure = null;
    this._measurePoints = [];
    this._raycaster = new THREE.Raycaster();
    this._pointerDownPos = null;

    this._syncPeer = null;
    this._syncEnabled = false;
    this._syncingCam = false;
    this._onControlsChange = null;

    // Reusable mutable materials (zero-leak appearance toggles)
    this._workingOriginalMaterials = new Map();
    this._presetMaterials = new Map();
    this.materialMode = "original";
    this.wireframe = false;
    this.xray = false;
    this.turntable = false;
    this.showGrid = true;

    this.running = false;
    this._rafId = 0;
    this._inTick = false;
    this._needsRender = true;
    this._dampingFrames = 0;
    this._lastFrameTime = 0;
    this._prefersReducedMotion = Boolean(window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches);

    this._onResize = () => this.resize();
    window.addEventListener("resize", this._onResize);

    this._resizeObserver = null;
    if (typeof ResizeObserver !== "undefined") {
      const target = this.canvas.parentElement || this.canvas;
      this._resizeObserver = new ResizeObserver(() => this.resize());
      this._resizeObserver.observe(target);
    }

    this._onPointerDown = (e) => {
      if (e.button !== undefined && e.button !== 0) return;
      this._pointerDownPos = { x: e.clientX, y: e.clientY };
      this._wakeForInteraction();
    };
    this._onPointerUp = (e) => this._handleCanvasClick(e);
    this._onWheel = () => this._wakeForInteraction();
    this._contextLost = false;
    this._onContextLost = (e) => {
      e.preventDefault();
      this._contextLost = true;
      this.stop();
    };
    this._onContextRestored = () => {
      if (this._disposed) return;
      this._contextLost = false;
      try {
        const pmrem = new THREE.PMREMGenerator(this.renderer);
        const roomEnv = new RoomEnvironment();
        const prevTarget = this._pmremRenderTarget;
        this._pmremRenderTarget = pmrem.fromScene(roomEnv, 0.04);
        this.scene.environment = this._pmremRenderTarget.texture;
        prevTarget?.dispose?.();
        roomEnv.dispose();
        pmrem.dispose();
      } catch {
        // Fallback cleanly if environment rebuild fails
      }
      this.running = true;
      this.resize();
      this._needsRender = true;
      this._renderNow();
      if (this.turntable && !this._prefersReducedMotion) {
        this._scheduleFrame();
      }
    };
    this.canvas.addEventListener("pointerdown", this._onPointerDown);
    this.canvas.addEventListener("pointerup", this._onPointerUp);
    this.canvas.addEventListener("wheel", this._onWheel, { passive: true });
    this.canvas.addEventListener("webglcontextlost", this._onContextLost, false);
    this.canvas.addEventListener("webglcontextrestored", this._onContextRestored, false);
  }

  _getColors() {
    return VIEWER_COLORS[this.theme] || VIEWER_COLORS.dark;
  }

  _scheduleFrame() {
    if (this._disposed || !this.running || this._rafId || this._inTick) return;
    this._lastFrameTime = performance.now();
    this._rafId = requestAnimationFrame((now) => this._tick(now));
  }

  _wakeForInteraction() {
    if (this._disposed) return;
    this._needsRender = true;
    this._dampingFrames = Math.max(this._dampingFrames, 45);
    this._scheduleFrame();
  }

  requestRender() {
    if (this._disposed) return;
    this._needsRender = true;
    this._scheduleFrame();
  }

  _renderNow() {
    if (this._disposed || this._contextLost) return;
    this.renderer.render(this.scene, this.camera);
    this._needsRender = false;
  }

  _tick(now) {
    this._rafId = 0;
    if (!this.running || this._disposed || this._contextLost) return;

    let keepGoing = false;
    this._inTick = true;
    try {
      const dt = this._lastFrameTime ? Math.min(Math.max((now - this._lastFrameTime) / 1000, 0), 0.1) : 0.016;
      this._lastFrameTime = now;

      if (this.turntable && this.rootGroup.children.length > 0 && !this._prefersReducedMotion) {
        this.rootGroup.rotation.y += dt * 0.52;
        this.ghostGroup.rotation.y = this.rootGroup.rotation.y;
        this.measureGroup.rotation.y = this.rootGroup.rotation.y;
        if (this.bboxHelper) {
          this.bboxHelper.rotation.y = this.rootGroup.rotation.y;
        }
        this._needsRender = true;
        keepGoing = true;
      }

      if (this._dampingFrames > 0) {
        this.controls.update();
        this._dampingFrames -= 1;
        this._needsRender = true;
        if (this._dampingFrames > 0) keepGoing = true;
      }

      if (this._needsRender) {
        this._renderNow();
      }
    } finally {
      this._inTick = false;
    }

    if (keepGoing && !this._rafId) {
      this._scheduleFrame();
    }
  }

  start() {
    if (this._disposed) return;
    this.running = true;
    this.resize();
    this._needsRender = true;
    this._renderNow();
    if (this.turntable && !this._prefersReducedMotion) {
      this._scheduleFrame();
    }
  }

  stop() {
    this.running = false;
    if (this._rafId) {
      cancelAnimationFrame(this._rafId);
      this._rafId = 0;
    }
  }

  setTheme(theme) {
    const next = theme === "light" ? "light" : "dark";
    if (this.theme === next || this._disposed) return;
    this.theme = next;
    const colors = this._getColors();

    this.scene.background = new THREE.Color(colors.background);
    this.keyLight.color.setHex(colors.keyLight);
    this.fillLight.color.setHex(colors.fillLight);
    this.rimLight.color.setHex(colors.rimLight);
    this.hemiLight.color.setHex(colors.hemiSky);
    this.hemiLight.groundColor.setHex(colors.hemiGround);

    if (this.gridHelper) {
      const wasVisible = this.gridHelper.visible;
      this.scene.remove(this.gridHelper);
      disposeObject3D(this.gridHelper);
      this.gridHelper = buildPrecisionGrid(colors);
      this.gridHelper.visible = wasVisible;
      this.scene.add(this.gridHelper);
    }

    if (this._contactShadowMesh) {
      const oldTex = this._contactShadowTex;
      this._contactShadowTex = createContactShadowTexture(colors.groundShadowRgb, colors.groundShadowAlpha);
      this._contactShadowMesh.material.map = this._contactShadowTex;
      this._contactShadowMesh.material.needsUpdate = true;
      oldTex?.dispose?.();
    }
    if (this._shadowCatcherMesh && this._shadowCatcherMesh.material) {
      this._shadowCatcherMesh.material.opacity = next === "light" ? 0.18 : 0.34;
      this._shadowCatcherMesh.material.needsUpdate = true;
    }

    if (this.bboxHelper && this.bboxHelper.material) {
      this.bboxHelper.material.color?.setHex?.(colors.bbox);
    }

    if (this.currentPrinterSpec) {
      this.setPrinterBed(this.currentPrinterSpec);
    }

    this._renderNow();
  }

  dispose() {
    if (this._disposed) return;
    this._disposed = true;
    this._loadGen += 1;
    this._ghostGen += 1;
    this._loadAbortController?.abort();
    this._ghostAbortController?.abort();
    this._loadAbortController = null;
    this._ghostAbortController = null;

    this.stop();
    this.syncCameraTo(null, false);
    this.setLayFlatMode(false);
    this.setMeasureMode(false);

    window.removeEventListener("resize", this._onResize);
    this._resizeObserver?.disconnect();
    this._resizeObserver = null;
    this.canvas.removeEventListener("pointerdown", this._onPointerDown);
    this.canvas.removeEventListener("pointerup", this._onPointerUp);
    this.canvas.removeEventListener("wheel", this._onWheel);
    this.canvas.removeEventListener("webglcontextlost", this._onContextLost, false);
    this.canvas.removeEventListener("webglcontextrestored", this._onContextRestored, false);
    if (this._onControlsActivity) {
      this.controls.removeEventListener("change", this._onControlsActivity);
      this._onControlsActivity = null;
    }

    this.clearModel();

    for (const presetMat of this._presetMaterials.values()) {
      disposeMaterial(presetMat);
    }
    this._presetMaterials.clear();

    if (this.gridHelper) {
      this.scene.remove(this.gridHelper);
      disposeObject3D(this.gridHelper);
      this.gridHelper = null;
    }

    if (this._contactShadowMesh) {
      this.scene.remove(this._contactShadowMesh);
      disposeObject3D(this._contactShadowMesh);
      this._contactShadowMesh = null;
      this._contactShadowTex = null;
    }

    if (this._pmremRenderTarget) {
      this._pmremRenderTarget.dispose();
      this._pmremRenderTarget = null;
    }
    this.scene.environment = null;

    this.dracoLoader?.dispose?.();
    this.controls?.dispose?.();
    this.renderer?.dispose?.();
  }

  resize() {
    if (this._disposed) return;
    const rect = this.canvas.parentElement?.getBoundingClientRect();
    if (!rect || rect.width < 10 || rect.height < 10) return;
    this.camera.aspect = rect.width / rect.height;
    this.camera.updateProjectionMatrix();
    this.renderer.setSize(rect.width, rect.height, false);
    this._renderNow();
  }

  clearModel() {
    this._loadGen += 1;
    this._loadAbortController?.abort();
    this._loadAbortController = null;

    this.rootGroup.rotation.set(0, 0, 0);
    this.measureGroup.rotation.set(0, 0, 0);
    const seenGeoms = new Set();
    const seenMats = new Set();
    const seenTex = new Set();

    // Prevent preset materials from being disposed during model teardown
    for (const pm of this._presetMaterials.values()) {
      seenMats.add(pm);
    }

    while (this.rootGroup.children.length > 0) {
      const obj = this.rootGroup.children.pop();
      disposeObject3D(obj, seenGeoms, seenMats, seenTex);
    }

    for (const mat of this._workingOriginalMaterials.values()) {
      disposeMaterial(mat, seenMats, seenTex);
    }
    this._workingOriginalMaterials.clear();

    if (this.bboxHelper) {
      this.scene.remove(this.bboxHelper);
      disposeObject3D(this.bboxHelper, seenGeoms, seenMats, seenTex);
      this.bboxHelper = null;
    }

    this.loadedObject = null;
    this.meshParts = [];
    this._soloIndex = null;
    this.explodePercent = 0;
    this.clearMeasurements();
    this.setPrinterBed(null);
    this.clearGhostOverlay();
  }

  async loadGlb(url, options = {}) {
    this.clearModel();
    this.resize();
    const gen = ++this._loadGen;
    const ctrl = new AbortController();
    this._loadAbortController = ctrl;

    try {
      const resp = await fetch(url, { signal: ctrl.signal });
      if (!resp.ok) throw new Error(t("viewer_err_model_http", { status: resp.status }));
      const buffer = await resp.arrayBuffer();
      if (this._disposed || gen !== this._loadGen) {
        return { loaded: false, cancelled: true };
      }
      const gltf = await this.gltfLoader.parseAsync(buffer, "");
      if (this._disposed || gen !== this._loadGen) {
        disposeObject3D(gltf.scene);
        return { loaded: false, cancelled: true };
      }
      const ok = this._attachLoadedObject(gltf.scene, { zUp: options.zUp !== false });
      if (!ok) {
        return { loaded: false, reason: "Invalid or empty 3D geometry bounds." };
      }
      return { loaded: true };
    } catch (err) {
      if (err?.name === "AbortError" || this._disposed || gen !== this._loadGen) {
        return { loaded: false, cancelled: true };
      }
      throw err;
    } finally {
      if (this._loadAbortController === ctrl) {
        this._loadAbortController = null;
      }
    }
  }

  async loadModel(model) {
    this.clearModel();
    this.resize();
    if (!model || !model.can_render_3d) {
      return {
        loaded: false,
        reason: t("viewer_unavailable"),
      };
    }

    const ext = String(model.ext || "").toLowerCase();
    const zUp = !Y_UP_EXTS.has(ext);
    const gen = ++this._loadGen;
    const ctrl = new AbortController();
    this._loadAbortController = ctrl;

    try {
      if (model.is_point_cloud) {
        const resp = await fetch(`/api/models/${model.id}/pointcloud.json`, { signal: ctrl.signal });
        if (!resp.ok) throw new Error(t("viewer_err_pointcloud"));
        const data = await resp.json();
        if (this._disposed || gen !== this._loadGen) {
          return { loaded: false, cancelled: true };
        }

        const rawPos = Array.isArray(data.positions) ? data.positions : [];
        const rawCol = Array.isArray(data.colors) && data.colors.length === rawPos.length ? data.colors : null;
        const cleanPos = [];
        const cleanCol = rawCol ? [] : null;
        for (let i = 0; i + 2 < rawPos.length; i += 3) {
          const x = Number(rawPos[i]);
          const y = Number(rawPos[i + 1]);
          const z = Number(rawPos[i + 2]);
          if (Number.isFinite(x) && Number.isFinite(y) && Number.isFinite(z)) {
            cleanPos.push(x, y, z);
            if (cleanCol) {
              const r = Number(rawCol[i]);
              const g = Number(rawCol[i + 1]);
              const b = Number(rawCol[i + 2]);
              cleanCol.push(
                Number.isFinite(r) ? r / 255.0 : 0.22,
                Number.isFinite(g) ? g / 255.0 : 0.74,
                Number.isFinite(b) ? b / 255.0 : 0.97
              );
            }
          }
        }
        if (cleanPos.length === 0) {
          return { loaded: false, reason: "Empty or non-finite point cloud." };
        }

        const geom = new THREE.BufferGeometry();
        geom.setAttribute("position", new THREE.BufferAttribute(new Float32Array(cleanPos), 3));
        const matOpts = { size: 2.2, sizeAttenuation: true };
        if (cleanCol && cleanCol.length === cleanPos.length) {
          geom.setAttribute("color", new THREE.BufferAttribute(new Float32Array(cleanCol), 3));
          matOpts.vertexColors = true;
        } else {
          matOpts.color = this._getColors().pointCloudFallback;
        }
        const pts = new THREE.Points(geom, new THREE.PointsMaterial(matOpts));
        const ok = this._attachLoadedObject(pts, { zUp });
        if (!ok) {
          return { loaded: false, reason: "Invalid point cloud bounds." };
        }
        return { loaded: true };
      }

      const resp = await fetch(`/api/models/${model.id}/preview.glb`, { signal: ctrl.signal });
      if (!resp.ok) throw new Error(t("viewer_err_model_http", { status: resp.status }));
      const buffer = await resp.arrayBuffer();
      if (this._disposed || gen !== this._loadGen) {
        return { loaded: false, cancelled: true };
      }
      const gltf = await this.gltfLoader.parseAsync(buffer, "");
      if (this._disposed || gen !== this._loadGen) {
        disposeObject3D(gltf.scene);
        return { loaded: false, cancelled: true };
      }
      const ok = this._attachLoadedObject(gltf.scene, { zUp });
      if (!ok) {
        return { loaded: false, reason: "Invalid or empty 3D geometry bounds." };
      }
      return { loaded: true };
    } catch (err) {
      if (err?.name === "AbortError" || this._disposed || gen !== this._loadGen) {
        return { loaded: false, cancelled: true };
      }
      throw err;
    } finally {
      if (this._loadAbortController === ctrl) {
        this._loadAbortController = null;
      }
    }
  }

  _attachLoadedObject(obj, options = {}) {
    if (options.zUp) {
      obj.rotation.x = -Math.PI / 2;
    }
    obj.updateMatrixWorld(true);
    const box = new THREE.Box3().setFromObject(obj);
    if (!isValidBox(box)) {
      disposeObject3D(obj);
      return false;
    }

    const size = box.getSize(new THREE.Vector3());
    const center = box.getCenter(new THREE.Vector3());
    const maxDim = Math.max(size.x, size.y, size.z);
    if (!Number.isFinite(maxDim) || maxDim <= 1e-9) {
      disposeObject3D(obj);
      return false;
    }

    // Normalize model to comfortable ~100-unit studio scale sitting on Y=0 grid
    const scale = 100.0 / maxDim;
    this.unitScale = scale;
    this.loadedObject = obj;
    obj.scale.setScalar(scale);
    obj.position.set(-center.x * scale, -box.min.y * scale, -center.z * scale);

    const discoveredMeshes = [];
    obj.traverse((node) => {
      if (node.isMesh) {
        if (node.material) {
          const mats = Array.isArray(node.material) ? node.material : [node.material];
          for (const m of mats) {
            if (isNearPureWhiteUntextured(m)) {
              m.color.setHex(DEFAULT_MATTE_TINT);
              if (typeof m.roughness === "number") m.roughness = Math.max(m.roughness, 0.44);
              if (typeof m.metalness === "number") m.metalness = Math.min(Math.max(m.metalness, 0.08), 0.22);
            }
          }
          this._workingOriginalMaterials.set(node.uuid, node.material);
        }
        discoveredMeshes.push(node);
      }
    });

    this.rootGroup.add(obj);
    this.rootGroup.updateMatrixWorld(true);

    const normBox = new THREE.Box3().setFromObject(this.rootGroup);
    if (!isValidBox(normBox)) {
      this.clearModel();
      return false;
    }

    this.modelBox.copy(normBox);
    const asmCenterWorld = normBox.getCenter(new THREE.Vector3());

    this.meshParts = discoveredMeshes.map((mesh, index) => {
      const parent = mesh.parent || obj;
      const partBox = new THREE.Box3().setFromObject(mesh);
      const partCenterWorld = isValidBox(partBox)
        ? partBox.getCenter(new THREE.Vector3())
        : asmCenterWorld.clone();
      const localPartCenter = parent.worldToLocal(partCenterWorld.clone());
      const localAsmCenter = parent.worldToLocal(asmCenterWorld.clone());
      const radial = localPartCenter.sub(localAsmCenter);
      const dirVec = radial.lengthSq() > 1e-8 ? radial.normalize() : new THREE.Vector3(0, 1, 0);
      const geom = mesh.geometry;
      const faces = geom
        ? geom.index
          ? Math.floor(geom.index.count / 3)
          : Math.floor((geom.attributes?.position?.count || 0) / 3)
        : 0;
      const rawName =
        (mesh.name && mesh.name.trim()) ||
        (mesh.parent && mesh.parent !== obj && mesh.parent.name && mesh.parent.name.trim()) ||
        `Part ${index + 1}`;
      return {
        index,
        name: rawName,
        mesh,
        basePos: mesh.position.clone(),
        dirVec,
        faces,
      };
    });
    this._soloIndex = null;
    this.explodePercent = 0;

    if (this._contactShadowMesh) {
      const normSize = normBox.getSize(new THREE.Vector3());
      const footprint = Math.max(normSize.x, normSize.z, 36) * 1.45;
      this._contactShadowMesh.scale.set(footprint / 160, 1, footprint / 160);
      this._contactShadowMesh.visible = true;
    }

    this.bboxHelper = new THREE.Box3Helper(normBox, this._getColors().bbox);
    this.bboxHelper.visible = this.showGrid;
    this.scene.add(this.bboxHelper);

    const sphere = normBox.getBoundingSphere(new THREE.Sphere());
    this.modelRadius = Math.max(Number.isFinite(sphere.radius) ? sphere.radius : 50, 10);
    this.modelCenter.copy(isFiniteVec3(sphere.center) ? sphere.center : new THREE.Vector3(0, 25, 0));

    this.rootGroup.traverse((node) => {
      if (node.isMesh) {
        node.castShadow = true;
        node.receiveShadow = true;
      }
    });
    this._fitShadowFrustum();

    this.applyAppearance();
    this.setCameraPreset("iso");
    this._renderNow();
    return true;
  }

  _fitShadowFrustum() {
    if (!this.keyLight || !this.keyLight.shadow) return;
    const r = Math.max(20, this.modelRadius * 1.45);
    const c = this.modelCenter;
    const rig = LIGHTING_RIGS[this.lightingRig] || LIGHTING_RIGS.studio;
    const kDir = new THREE.Vector3(...rig.keyPos).normalize();
    this.keyLight.position.copy(c).addScaledVector(kDir, r * 2.6);
    this.keyLight.target.position.copy(c);
    this.keyLight.target.updateMatrixWorld();
    const sc = this.keyLight.shadow.camera;
    sc.left = -r;
    sc.right = r;
    sc.top = r;
    sc.bottom = -r;
    sc.near = Math.max(0.5, r * 0.25);
    sc.far = r * 6.5;
    sc.updateProjectionMatrix();
    if (this._shadowCatcherMesh) {
      const s = Math.max(1, (r * 3.2) / 420);
      this._shadowCatcherMesh.scale.set(s, 1, s);
    }
  }

  setLightingRig(preset) {
    const key = LIGHTING_RIGS[preset] ? preset : "studio";
    this.lightingRig = key;
    const rig = LIGHTING_RIGS[key];
    this.keyLight.intensity = rig.key;
    this.fillLight.intensity = rig.fill;
    this.rimLight.intensity = rig.rim;
    this.hemiLight.intensity = rig.hemi;
    this.renderer.toneMappingExposure = rig.exposure;
    this._fitShadowFrustum();
    this._renderNow();
  }

  getGpuRendererInfo() {
    try {
      const gl = this.renderer.getContext();
      const ext = gl?.getExtension?.("WEBGL_debug_renderer_info");
      if (ext) {
        return {
          vendor: String(gl.getParameter(ext.UNMASKED_VENDOR_WEBGL) || ""),
          renderer: String(gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) || ""),
        };
      }
      return {
        vendor: String(gl?.getParameter?.(gl.VENDOR) || ""),
        renderer: String(gl?.getParameter?.(gl.RENDERER) || "WebGL2"),
      };
    } catch {
      return { vendor: "", renderer: "WebGL2" };
    }
  }

  getPartsList() {
    return this.meshParts.map((p) => ({
      index: p.index,
      name: p.name,
      visible: Boolean(p.mesh.visible),
      faces: p.faces,
    }));
  }

  setPartVisible(index, visible) {
    const idx = Number(index);
    const part = this.meshParts.find((p) => p.index === idx);
    if (part) {
      part.mesh.visible = Boolean(visible);
      this._soloIndex = null;
      this._renderNow();
    }
    return this.getPartsList();
  }

  soloPart(index) {
    const idx = Number(index);
    if (!this.meshParts.some((p) => p.index === idx)) {
      return this.getPartsList();
    }
    const alreadySoloed =
      (this.meshParts.length > 1 &&
        this.meshParts.every((p) => (p.index === idx ? p.mesh.visible : !p.mesh.visible))) ||
      (this.meshParts.length === 1 && this._soloIndex === idx);

    if (alreadySoloed) {
      for (const p of this.meshParts) p.mesh.visible = true;
      this._soloIndex = null;
    } else {
      for (const p of this.meshParts) p.mesh.visible = p.index === idx;
      this._soloIndex = idx;
    }
    this._renderNow();
    return this.getPartsList();
  }

  setExplodeFactor(percent) {
    const pct = Math.max(0, Math.min(100, Number(percent) || 0));
    this.explodePercent = pct;
    const scaleX = this.loadedObject?.scale?.x || 1;
    const dist = ((pct / 100) * this.modelRadius * 0.85) / scaleX;
    for (const part of this.meshParts) {
      part.mesh.position.copy(part.basePos).addScaledVector(part.dirVec, dist);
    }
    this._renderNow();
  }

  setPrinterBed(printerSpec) {
    this.currentPrinterSpec = printerSpec || null;
    if (this.bedGroup) {
      this.scene.remove(this.bedGroup);
      disposeObject3D(this.bedGroup);
      this.bedGroup = null;
    }

    if (!printerSpec || !this.loadedObject || this.rootGroup.children.length === 0) {
      this._renderNow();
      return null;
    }

    const scale = this.unitScale || 1.0;
    const bedX = Number(printerSpec.dim_x);
    const bedY = Number(printerSpec.dim_y);
    const bedZ = Number(printerSpec.dim_z);
    if (!Number.isFinite(bedX) || !Number.isFinite(bedY) || !Number.isFinite(bedZ) || bedX <= 0 || bedY <= 0 || bedZ <= 0) {
      this._renderNow();
      return null;
    }

    this.rootGroup.updateMatrixWorld(true);
    const box = new THREE.Box3().setFromObject(this.rootGroup);
    if (!isValidBox(box)) {
      this._renderNow();
      return null;
    }

    const size = box.getSize(new THREE.Vector3());
    const partW = Math.round((size.x / scale) * 100) / 100;
    const partD = Math.round((size.z / scale) * 100) / 100;
    const partH = Math.round((size.y / scale) * 100) / 100;
    if (!Number.isFinite(partW) || !Number.isFinite(partD) || !Number.isFinite(partH) || Math.max(partW, partD, partH) <= 0) {
      this._renderNow();
      return null;
    }

    const w = bedX * scale;
    const d = bedY * scale;
    const h = bedZ * scale;

    const overflowX = Math.max(0, Math.round((partW - bedX) * 10) / 10);
    const overflowY = Math.max(0, Math.round((partD - bedY) * 10) / 10);
    const overflowZ = Math.max(0, Math.round((partH - bedZ) * 10) / 10);

    const fits = partW <= bedX + 0.25 && partD <= bedY + 0.25 && partH <= bedZ + 0.25;
    const colors = this._getColors();
    const color = fits ? colors.bedFits : colors.bedOverflow;

    this.bedGroup = new THREE.Group();

    const plateGeom = new THREE.PlaneGeometry(w, d);
    plateGeom.rotateX(-Math.PI / 2);
    const plateMat = new THREE.MeshBasicMaterial({
      color,
      transparent: true,
      opacity: 0.14,
      side: THREE.DoubleSide,
      depthWrite: false,
    });
    const plateMesh = new THREE.Mesh(plateGeom, plateMat);
    plateMesh.position.set(0, 0.02, 0);
    this.bedGroup.add(plateMesh);

    const volGeom = new THREE.BoxGeometry(w, h, d);
    const edgesGeom = new THREE.EdgesGeometry(volGeom);
    volGeom.dispose();
    const edgesMat = new THREE.LineBasicMaterial({
      color,
      transparent: true,
      opacity: 0.85,
    });
    const cage = new THREE.LineSegments(edgesGeom, edgesMat);
    cage.position.set(0, h / 2, 0);
    this.bedGroup.add(cage);

    this.scene.add(this.bedGroup);

    const neededFar = Math.hypot(w, d, h) * 4;
    if (neededFar > this.camera.far) {
      this.camera.far = neededFar;
      this.camera.updateProjectionMatrix();
    }

    this._renderNow();
    return { fits, partW, partD, partH, overflowX, overflowY, overflowZ };
  }

  setLayFlatMode(enabled, onDone) {
    this.layFlatMode = Boolean(enabled);
    this._onLayFlatDone = onDone || null;
    if (this.layFlatMode) {
      this.measureMode = false;
    }
    this.canvas.style.cursor = this.layFlatMode || this.measureMode ? "crosshair" : "";
  }

  setMeasureMode(enabled, onMeasure) {
    this.measureMode = Boolean(enabled);
    this._onMeasure = onMeasure || null;
    if (this.measureMode) {
      this.layFlatMode = false;
    }
    this.canvas.style.cursor = this.layFlatMode || this.measureMode ? "crosshair" : "";
  }

  clearMeasurements() {
    this._measurePoints = [];
    while (this.measureGroup.children.length > 0) {
      const child = this.measureGroup.children.pop();
      disposeObject3D(child);
    }
    this._renderNow();
  }

  _handleCanvasClick(e) {
    if (!this._pointerDownPos) return;
    const dx = e.clientX - this._pointerDownPos.x;
    const dy = e.clientY - this._pointerDownPos.y;
    this._pointerDownPos = null;
    if (Math.hypot(dx, dy) > 5) return;
    if (!this.layFlatMode && !this.measureMode) return;
    if (this.rootGroup.children.length === 0) return;

    const rect = this.canvas.getBoundingClientRect();
    if (!rect || rect.width <= 0 || rect.height <= 0) return;

    const ndc = new THREE.Vector2(
      ((e.clientX - rect.left) / rect.width) * 2 - 1,
      -((e.clientY - rect.top) / rect.height) * 2 + 1
    );
    this._raycaster.setFromCamera(ndc, this.camera);
    const hits = this._raycaster
      .intersectObjects(this.rootGroup.children, true)
      .filter((h) => h.object.visible);
    if (!hits.length) return;
    const hit = hits[0];

    if (this.layFlatMode && this.loadedObject) {
      if (
        this.rootGroup.rotation.x !== 0 ||
        this.rootGroup.rotation.y !== 0 ||
        this.rootGroup.rotation.z !== 0
      ) {
        this.loadedObject.quaternion.premultiply(this.rootGroup.quaternion);
        this.rootGroup.rotation.set(0, 0, 0);
        this.ghostGroup.rotation.set(0, 0, 0);
        this.measureGroup.rotation.set(0, 0, 0);
        if (this.bboxHelper) this.bboxHelper.rotation.set(0, 0, 0);
        this.rootGroup.updateMatrixWorld(true);
      }
      this.clearMeasurements();

      const normalMatrix = new THREE.Matrix3().getNormalMatrix(hit.object.matrixWorld);
      const rawNormal = hit.face
        ? hit.face.normal.clone()
        : hit.normal
          ? hit.normal.clone()
          : new THREE.Vector3(0, 1, 0);
      const n = rawNormal.applyMatrix3(normalMatrix).normalize();
      if (n.dot(this._raycaster.ray.direction) > 0) {
        n.negate();
      }

      const qAlign = new THREE.Quaternion().setFromUnitVectors(n, new THREE.Vector3(0, -1, 0));
      this.loadedObject.quaternion.premultiply(qAlign);
      this.rootGroup.updateMatrixWorld(true);

      const rotatedBox = new THREE.Box3().setFromObject(this.loadedObject);
      if (isValidBox(rotatedBox)) {
        const rotatedCenter = rotatedBox.getCenter(new THREE.Vector3());
        this.loadedObject.position.x -= rotatedCenter.x;
        this.loadedObject.position.y -= rotatedBox.min.y;
        this.loadedObject.position.z -= rotatedCenter.z;
        this.rootGroup.updateMatrixWorld(true);
      }

      const normBox = new THREE.Box3().setFromObject(this.rootGroup);
      if (isValidBox(normBox)) {
        this.modelBox.copy(normBox);
        if (this.bboxHelper) {
          this.bboxHelper.box.copy(normBox);
        }
        const sphere = normBox.getBoundingSphere(new THREE.Sphere());
        this.modelRadius = Math.max(Number.isFinite(sphere.radius) ? sphere.radius : 50, 10);
        this.modelCenter.copy(sphere.center);
      }
      this._updateClipPlane();

      const fitInfo = this.setPrinterBed(this.currentPrinterSpec);
      const doneCb = this._onLayFlatDone;
      this.setLayFlatMode(false, null);
      this._renderNow();
      doneCb?.(fitInfo);
      return;
    }

    if (this.measureMode) {
      if (this._measurePoints.length >= 2) {
        this.clearMeasurements();
      }

      this.measureGroup.rotation.y = this.rootGroup.rotation.y;
      this.measureGroup.updateMatrixWorld(true);
      const pt = this.measureGroup.worldToLocal(hit.point.clone());
      this._measurePoints.push(pt);

      const accent = this._getColors().measureAccent;
      const markerRadius = Math.max(this.modelRadius * 0.018, 0.45);
      const sphereGeom = new THREE.SphereGeometry(markerRadius, 16, 16);
      const sphereMat = new THREE.MeshBasicMaterial({
        color: accent,
        depthTest: false,
        transparent: true,
        opacity: 0.95,
      });
      const sphereMesh = new THREE.Mesh(sphereGeom, sphereMat);
      sphereMesh.renderOrder = 999;
      sphereMesh.position.copy(pt);
      this.measureGroup.add(sphereMesh);

      if (this._measurePoints.length === 2) {
        const [ptA, ptB] = this._measurePoints;
        const lineGeom = new THREE.BufferGeometry().setFromPoints([ptA, ptB]);
        const lineMat = new THREE.LineBasicMaterial({
          color: accent,
          depthTest: false,
          transparent: true,
          opacity: 0.95,
        });
        const line = new THREE.Line(lineGeom, lineMat);
        line.renderOrder = 998;
        this.measureGroup.add(line);

        const scale = this.unitScale || 1.0;
        const delta = ptB.clone().sub(ptA);
        const distance_mm = Math.round((delta.length() / scale) * 100) / 100;
        const dx_mm = Math.round((Math.abs(delta.x) / scale) * 100) / 100;
        const dy_mm = Math.round((Math.abs(delta.y) / scale) * 100) / 100;
        const dz_mm = Math.round((Math.abs(delta.z) / scale) * 100) / 100;

        this._renderNow();
        this._onMeasure?.({ distance_mm, dx_mm, dy_mm, dz_mm });
      } else {
        this._renderNow();
      }
    }
  }

  syncCameraTo(peerViewer, enabled = true) {
    if (this._onControlsChange) {
      this.controls.removeEventListener("change", this._onControlsChange);
      this._onControlsChange = null;
    }
    this._syncPeer = enabled ? peerViewer : null;
    this._syncEnabled = Boolean(enabled && peerViewer);
    if (!this._syncEnabled) return;

    this._onControlsChange = () => {
      if (this._syncingCam || !this._syncEnabled || !this._syncPeer) return;
      const peer = this._syncPeer;
      if (peer._syncingCam || peer._disposed) return;

      const myRadius = Math.max(this.modelRadius, 1e-3);
      const peerRadius = Math.max(peer.modelRadius, 1e-3);
      const targetOffset = this.controls.target
        .clone()
        .sub(this.modelCenter)
        .divideScalar(myRadius);
      const camOffset = this.camera.position
        .clone()
        .sub(this.controls.target)
        .divideScalar(myRadius);

      peer._syncingCam = true;
      try {
        peer.controls.target.copy(peer.modelCenter).addScaledVector(targetOffset, peerRadius);
        peer.camera.position.copy(peer.controls.target).addScaledVector(camOffset, peerRadius);
        peer.camera.up.copy(this.camera.up);
        peer.camera.lookAt(peer.controls.target);
        peer.controls.update();
        peer._renderNow();
      } finally {
        peer._syncingCam = false;
      }
    };
    this.controls.addEventListener("change", this._onControlsChange);
  }

  clearGhost() {
    this.clearGhostOverlay();
  }

  clearGhostOverlay() {
    this._ghostGen += 1;
    this._ghostAbortController?.abort();
    this._ghostAbortController = null;

    this.ghostGroup.rotation.set(0, 0, 0);
    while (this.ghostGroup.children.length > 0) {
      const obj = this.ghostGroup.children.pop();
      disposeObject3D(obj);
    }
    this._renderNow();
  }

  async loadGhostModel(model) {
    return this.loadGhostOverlay(model);
  }

  async loadGhostOverlay(model) {
    this.clearGhostOverlay();
    if (!model || model.can_render_3d === false) {
      return { loaded: false, reason: "Ghost overlay unavailable for this format." };
    }

    const gen = ++this._ghostGen;
    const ctrl = new AbortController();
    this._ghostAbortController = ctrl;

    try {
      const resp = await fetch(`/api/models/${model.id}/preview.glb`, { signal: ctrl.signal });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const buffer = await resp.arrayBuffer();
      if (this._disposed || gen !== this._ghostGen) {
        return { loaded: false, cancelled: true };
      }

      const gltf = await this.gltfLoader.parseAsync(buffer, "");
      const ghostObj = gltf.scene;
      if (this._disposed || gen !== this._ghostGen) {
        disposeObject3D(ghostObj);
        return { loaded: false, cancelled: true };
      }

      const ext = String(model.ext || "").toLowerCase();
      if (!Y_UP_EXTS.has(ext)) {
        ghostObj.rotation.x = -Math.PI / 2;
      }
      ghostObj.updateMatrixWorld(true);
      const box = new THREE.Box3().setFromObject(ghostObj);
      if (!isValidBox(box)) {
        disposeObject3D(ghostObj);
        return { loaded: false, reason: "Invalid ghost geometry bounds." };
      }

      const size = box.getSize(new THREE.Vector3());
      const center = box.getCenter(new THREE.Vector3());
      const fallbackScale = 100.0 / Math.max(size.x, size.y, size.z, 1e-3);
      const scale = this.loadedObject ? this.unitScale : fallbackScale;

      ghostObj.scale.setScalar(scale);
      ghostObj.position.set(-center.x * scale, -box.min.y * scale, -center.z * scale);

      const colors = this._getColors();
      const planes = this.clipAxis === "off" ? [] : [this.clipPlane];
      const ghostMat = new THREE.MeshStandardMaterial({
        color: colors.ghostColor,
        emissive: colors.ghostEmissive,
        emissiveIntensity: 0.3,
        metalness: 0.1,
        roughness: 0.35,
        opacity: 0.36,
        transparent: true,
        depthWrite: false,
        side: THREE.DoubleSide,
        clippingPlanes: planes,
      });

      const seenReplacedMats = new Set();
      const seenReplacedTex = new Set();
      const ghostMeshes = [];
      ghostObj.traverse((node) => {
        if (!node.isMesh) return;
        if (node.material) {
          disposeMaterial(node.material, seenReplacedMats, seenReplacedTex);
        }
        node.material = ghostMat;
        node.renderOrder = 2;
        ghostMeshes.push(node);
      });

      const edgeMat = new THREE.LineBasicMaterial({
        color: colors.ghostColor,
        opacity: 0.52,
        transparent: true,
        depthWrite: false,
      });
      for (const mesh of ghostMeshes) {
        if (mesh.geometry) {
          const edgeGeom = new THREE.EdgesGeometry(mesh.geometry, 28);
          const edgeLines = new THREE.LineSegments(edgeGeom, edgeMat);
          edgeLines.renderOrder = 3;
          mesh.add(edgeLines);
        }
      }

      this.ghostGroup.rotation.y = this.rootGroup.rotation.y;
      this.ghostGroup.add(ghostObj);
      this._renderNow();
      return { loaded: true };
    } catch (err) {
      if (err?.name === "AbortError" || this._disposed || gen !== this._ghostGen) {
        return { loaded: false, cancelled: true };
      }
      throw err;
    } finally {
      if (this._ghostAbortController === ctrl) {
        this._ghostAbortController = null;
      }
    }
  }

  _computeFitDistance() {
    const aspect = Math.max(this.camera.aspect || 1, 0.25);
    const vFov = THREE.MathUtils.degToRad(this.camera.fov);
    const hFov = 2 * Math.atan(Math.tan(vFov / 2) * aspect);
    const limitingHalfFov = Math.min(vFov, hFov) / 2;
    const sinHalf = Math.max(Math.sin(limitingHalfFov), 0.15);
    // Comfortable 1.18x padding so tall or wide meshes never clip on desktop or mobile
    return (this.modelRadius / sinHalf) * 1.18;
  }

  setCameraPreset(preset) {
    const dist = this._computeFitDistance();
    const c = this.modelCenter;
    this.controls.target.copy(c);

    if (preset === "front") {
      this.camera.position.set(c.x, c.y, c.z + dist);
    } else if (preset === "top") {
      this.camera.position.set(c.x, c.y + dist, c.z + 0.01);
    } else if (preset === "right") {
      this.camera.position.set(c.x + dist, c.y, c.z);
    } else {
      const norm = Math.hypot(0.72, 0.54, 0.72);
      this.camera.position.set(
        c.x + (dist * 0.72) / norm,
        c.y + (dist * 0.54) / norm,
        c.z + (dist * 0.72) / norm
      );
    }
    this.camera.near = Math.max(0.05, dist / 500);
    this.camera.far = Math.max(dist * 25, 2000);
    this.camera.updateProjectionMatrix();
    this.controls.update();
    this._renderNow();
  }

  setMaterialMode(mode) {
    this.materialMode = mode || "original";
    this.applyAppearance();
  }

  setWireframe(enabled) {
    this.wireframe = Boolean(enabled);
    this.applyAppearance();
  }

  setXRay(enabled) {
    this.xray = Boolean(enabled);
    this.applyAppearance();
  }

  setGridVisible(visible) {
    this.showGrid = Boolean(visible);
    if (this.gridHelper) this.gridHelper.visible = this.showGrid;
    if (this._contactShadowMesh) this._contactShadowMesh.visible = this.showGrid && Boolean(this.loadedObject);
    if (this.bboxHelper) this.bboxHelper.visible = this.showGrid;
    this._renderNow();
  }

  setTurntable(enabled) {
    this.turntable = Boolean(enabled);
    if (this.turntable && !this._prefersReducedMotion) {
      this._scheduleFrame();
    }
  }

  setSectionCut(axis, sliderVal) {
    this.clipAxis = axis;
    this.clipRatio = Number(sliderVal) / 50.0; // -1 .. +1
    this._updateClipPlane();
    this.applyAppearance();
  }

  _updateClipPlane() {
    if (this.clipAxis === "off") return;
    const extent = this.modelRadius * 1.15;
    const offset = this.clipRatio * extent;
    if (this.clipAxis === "x") {
      this.clipPlane.set(new THREE.Vector3(-1, 0, 0), this.modelCenter.x + offset);
    } else if (this.clipAxis === "y") {
      this.clipPlane.set(new THREE.Vector3(0, -1, 0), this.modelCenter.y + offset);
    } else if (this.clipAxis === "z") {
      this.clipPlane.set(new THREE.Vector3(0, 0, -1), this.modelCenter.z + offset);
    }
  }

  _getOrCreatePresetMaterial(mode) {
    const preset = MATERIAL_PRESETS[mode];
    if (!preset) return null;
    let mat = this._presetMaterials.get(mode);
    if (!mat) {
      mat = new THREE.MeshPhysicalMaterial({
        color: preset.color,
        metalness: preset.metalness,
        roughness: preset.roughness,
        clearcoat: preset.clearcoat || 0.0,
        clearcoatRoughness: preset.clearcoatRoughness ?? 0.3,
        side: THREE.DoubleSide,
      });
      this._presetMaterials.set(mode, mat);
    }
    return mat;
  }

  applyAppearance() {
    const planes = this.clipAxis === "off" ? [] : [this.clipPlane];
    const presetMat = this._getOrCreatePresetMaterial(this.materialMode);

    if (presetMat) {
      presetMat.wireframe = this.wireframe;
      presetMat.transparent = this.xray;
      presetMat.opacity = this.xray ? 0.36 : 1.0;
      presetMat.depthWrite = !this.xray;
      presetMat.clippingPlanes = planes;
      presetMat.clipShadows = true;
      presetMat.side = THREE.DoubleSide;
      presetMat.needsUpdate = true;
    }

    const updatedMats = new Set();
    this.rootGroup.traverse((node) => {
      if (!node.isMesh) return;
      if (presetMat) {
        node.material = presetMat;
        return;
      }
      const orig = this._workingOriginalMaterials.get(node.uuid);
      if (orig) {
        node.material = orig;
      }
      const list = Array.isArray(node.material) ? node.material : node.material ? [node.material] : [];
      for (const m of list) {
        if (updatedMats.has(m)) continue;
        updatedMats.add(m);
        m.wireframe = this.wireframe;
        m.transparent = this.xray;
        m.opacity = this.xray ? 0.36 : 1.0;
        m.depthWrite = !this.xray;
        m.clippingPlanes = planes;
        m.clipShadows = true;
        m.side = THREE.DoubleSide;
        m.needsUpdate = true;
      }
    });

    const updatedGhostMats = new Set();
    this.ghostGroup.traverse((node) => {
      if (node.isMesh && node.material && !updatedGhostMats.has(node.material)) {
        updatedGhostMats.add(node.material);
        node.material.clippingPlanes = planes;
        node.material.needsUpdate = true;
      }
    });

    this._renderNow();
  }

  captureThumbnailDataURL() {
    this._renderNow();
    return this.canvas.toDataURL("image/png");
  }

  captureStudioPngDataUrl(hideHelpers = true) {
    const prevGrid = this.gridHelper ? this.gridHelper.visible : false;
    const prevBbox = this.bboxHelper ? this.bboxHelper.visible : false;
    const prevBed = this.bedGroup ? this.bedGroup.visible : false;
    if (hideHelpers) {
      if (this.gridHelper) this.gridHelper.visible = false;
      if (this.bboxHelper) this.bboxHelper.visible = false;
      if (this.bedGroup) this.bedGroup.visible = false;
    }
    try {
      this._renderNow();
      return this.canvas.toDataURL("image/png");
    } finally {
      if (hideHelpers) {
        if (this.gridHelper) this.gridHelper.visible = prevGrid;
        if (this.bboxHelper) this.bboxHelper.visible = prevBbox;
        if (this.bedGroup) this.bedGroup.visible = prevBed;
        this._renderNow();
      }
    }
  }
}
