/** Interactive Three.js 0.180.0 WebGL2 Studio 3D Viewport */

import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { RoomEnvironment } from "three/addons/environments/RoomEnvironment.js";
import { GLTFLoader } from "three/addons/loaders/GLTFLoader.js";
import { DRACOLoader } from "three/addons/loaders/DRACOLoader.js";

const MATERIAL_PRESETS = {
  titanium: { color: 0x9fb3c8, metalness: 0.45, roughness: 0.34 },
  ceramic: { color: 0xe8eef5, metalness: 0.05, roughness: 0.25 },
  gold: { color: 0xeab308, metalness: 0.65, roughness: 0.28 },
  emerald: { color: 0x10b981, metalness: 0.25, roughness: 0.32 },
};

export class Studio3DViewer {
  constructor(canvas) {
    this.canvas = canvas;
    this.renderer = new THREE.WebGLRenderer({
      canvas,
      antialias: true,
      preserveDrawingBuffer: true,
      alpha: false,
    });
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    this.renderer.toneMapping = THREE.ACESFilmicToneMapping;
    this.renderer.toneMappingExposure = 1.08;
    this.renderer.localClippingEnabled = true;

    this.scene = new THREE.Scene();
    this.scene.background = new THREE.Color(0x0b0f19);

    const pmrem = new THREE.PMREMGenerator(this.renderer);
    this.scene.environment = pmrem.fromScene(new RoomEnvironment(), 0.04).texture;
    pmrem.dispose();

    this.camera = new THREE.PerspectiveCamera(42, 1, 0.1, 10000);
    this.camera.position.set(120, 90, 120);

    this.controls = new OrbitControls(this.camera, canvas);
    this.controls.enableDamping = true;
    this.controls.dampingFactor = 0.07;

    const keyLight = new THREE.DirectionalLight(0xfff7ed, 1.8);
    keyLight.position.set(100, 160, 110);
    this.scene.add(keyLight);

    const fillLight = new THREE.DirectionalLight(0x7dd3fc, 0.75);
    fillLight.position.set(-120, 60, -80);
    this.scene.add(fillLight);

    this.scene.add(new THREE.HemisphereLight(0xdbeafe, 0x0f172a, 0.6));

    this.gridHelper = new THREE.GridHelper(200, 20, 0x334155, 0x1e293b);
    this.scene.add(this.gridHelper);

    this.rootGroup = new THREE.Group();
    this.scene.add(this.rootGroup);
    this.bboxHelper = null;

    this.dracoLoader = new DRACOLoader();
    this.dracoLoader.setDecoderPath("/vendor/three/examples/jsm/libs/draco/gltf/");
    this.gltfLoader = new GLTFLoader();
    this.gltfLoader.setDRACOLoader(this.dracoLoader);

    this.clipPlane = new THREE.Plane(new THREE.Vector3(0, -1, 0), 1e6);
    this.clipAxis = "off";
    this.clipRatio = 0.5;
    this.modelRadius = 50;
    this.modelCenter = new THREE.Vector3();
    this.originalMaterials = new Map();
    this.materialMode = "original";
    this.wireframe = false;
    this.xray = false;
    this.turntable = false;
    this.showGrid = true;
    this.running = false;
    this._rafId = 0;

    this._onResize = () => this.resize();
    window.addEventListener("resize", this._onResize);
  }

  start() {
    if (this.running) return;
    this.running = true;
    this.resize();
    const tick = () => {
      if (!this.running) return;
      this._rafId = requestAnimationFrame(tick);
      if (this.turntable && this.rootGroup.children.length > 0) {
        this.rootGroup.rotation.y += 0.008;
      }
      this.controls.update();
      this.renderer.render(this.scene, this.camera);
    };
    tick();
  }

  stop() {
    this.running = false;
    if (this._rafId) cancelAnimationFrame(this._rafId);
  }

  resize() {
    const rect = this.canvas.parentElement?.getBoundingClientRect();
    if (!rect || rect.width < 10 || rect.height < 10) return;
    this.camera.aspect = rect.width / rect.height;
    this.camera.updateProjectionMatrix();
    this.renderer.setSize(rect.width, rect.height, false);
  }

  clearModel() {
    this.rootGroup.rotation.set(0, 0, 0);
    while (this.rootGroup.children.length > 0) {
      const obj = this.rootGroup.children.pop();
      obj.traverse?.((node) => {
        node.geometry?.dispose?.();
      });
    }
    if (this.bboxHelper) {
      this.scene.remove(this.bboxHelper);
      this.bboxHelper.geometry?.dispose?.();
      this.bboxHelper = null;
    }
    this.originalMaterials.clear();
  }

  async loadModel(model) {
    this.clearModel();
    this.resize();
    if (!model.can_render_3d) {
      return { loaded: false, reason: "Aperçu 3D non disponible pour ce format CAO/script (métadonnées et miniature disponibles)." };
    }

    if (model.is_point_cloud) {
      const resp = await fetch(`/api/models/${model.id}/pointcloud.json`);
      if (!resp.ok) throw new Error("Impossible de charger le nuage de points");
      const data = await resp.json();
      const geom = new THREE.BufferGeometry();
      const pos = new Float32Array(data.positions);
      geom.setAttribute("position", new THREE.BufferAttribute(pos, 3));
      const matOpts = { size: 2.2, sizeAttenuation: true };
      if (data.colors && data.colors.length === pos.length) {
        const col = new Float32Array(data.colors.length);
        for (let i = 0; i < data.colors.length; i++) col[i] = data.colors[i] / 255.0;
        geom.setAttribute("color", new THREE.BufferAttribute(col, 3));
        matOpts.vertexColors = true;
      } else {
        matOpts.color = 0x38bdf8;
      }
      const pts = new THREE.Points(geom, new THREE.PointsMaterial(matOpts));
      this._attachLoadedObject(pts);
      return { loaded: true };
    }

    const gltf = await this.gltfLoader.loadAsync(`/api/models/${model.id}/preview.glb`);
    this._attachLoadedObject(gltf.scene);
    return { loaded: true };
  }

  _attachLoadedObject(obj) {
    const box = new THREE.Box3().setFromObject(obj);
    const size = box.getSize(new THREE.Vector3());
    const center = box.getCenter(new THREE.Vector3());
    const maxDim = Math.max(size.x, size.y, size.z, 1e-3);

    // Normalize model to comfortable ~100-unit studio scale sitting on Y=0 grid
    const scale = 100.0 / maxDim;
    obj.scale.setScalar(scale);
    obj.position.set(-center.x * scale, -box.min.y * scale, -center.z * scale);

    obj.traverse((node) => {
      if (node.isMesh && node.material) {
        const cloned = Array.isArray(node.material) ? node.material.map((m) => m.clone()) : node.material.clone();
        this.originalMaterials.set(node.uuid, cloned);
        node.material = Array.isArray(cloned) ? cloned.map((m) => m.clone()) : cloned.clone();
      }
    });

    this.rootGroup.add(obj);

    const normBox = new THREE.Box3().setFromObject(this.rootGroup);
    this.bboxHelper = new THREE.Box3Helper(normBox, 0x38bdf8);
    this.bboxHelper.visible = this.showGrid;
    this.scene.add(this.bboxHelper);

    const sphere = normBox.getBoundingSphere(new THREE.Sphere());
    this.modelRadius = Math.max(sphere.radius, 10);
    this.modelCenter.copy(sphere.center);

    this.applyAppearance();
    this.setCameraPreset("iso");
    this.renderer.render(this.scene, this.camera);
  }

  setCameraPreset(preset) {
    const r = this.modelRadius * 2.15;
    const c = this.modelCenter;
    this.controls.target.copy(c);
    if (preset === "front") {
      this.camera.position.set(c.x, c.y, c.z + r);
    } else if (preset === "top") {
      this.camera.position.set(c.x, c.y + r, c.z + 0.01);
    } else if (preset === "right") {
      this.camera.position.set(c.x + r, c.y, c.z);
    } else {
      this.camera.position.set(c.x + r * 0.72, c.y + r * 0.56, c.z + r * 0.72);
    }
    this.camera.near = Math.max(0.05, r / 500);
    this.camera.far = r * 25;
    this.camera.updateProjectionMatrix();
    this.controls.update();
    this.renderer.render(this.scene, this.camera);
  }

  setMaterialMode(mode) {
    this.materialMode = mode;
    this.applyAppearance();
  }

  setWireframe(enabled) {
    this.wireframe = enabled;
    this.applyAppearance();
  }

  setXRay(enabled) {
    this.xray = enabled;
    this.applyAppearance();
  }

  setGridVisible(visible) {
    this.showGrid = visible;
    this.gridHelper.visible = visible;
    if (this.bboxHelper) this.bboxHelper.visible = visible;
    this.renderer.render(this.scene, this.camera);
  }

  setTurntable(enabled) {
    this.turntable = enabled;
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

  applyAppearance() {
    const planes = this.clipAxis === "off" ? [] : [this.clipPlane];
    const preset = MATERIAL_PRESETS[this.materialMode];

    this.rootGroup.traverse((node) => {
      if (!node.isMesh) return;
      let mat;
      if (preset) {
        mat = new THREE.MeshStandardMaterial({
          color: preset.color,
          metalness: preset.metalness,
          roughness: preset.roughness,
          side: THREE.DoubleSide,
        });
      } else {
        const orig = this.originalMaterials.get(node.uuid);
        mat = Array.isArray(orig) ? orig.map((m) => m.clone()) : orig ? orig.clone() : node.material;
      }

      const list = Array.isArray(mat) ? mat : [mat];
      for (const m of list) {
        m.wireframe = this.wireframe;
        m.transparent = this.xray;
        m.opacity = this.xray ? 0.36 : 1.0;
        m.depthWrite = !this.xray;
        m.clippingPlanes = planes;
        m.clipShadows = true;
        m.side = THREE.DoubleSide;
        m.needsUpdate = true;
      }
      node.material = mat;
    });
    this.renderer.render(this.scene, this.camera);
  }

  captureThumbnailDataURL() {
    this.renderer.render(this.scene, this.camera);
    return this.canvas.toDataURL("image/png");
  }
}
