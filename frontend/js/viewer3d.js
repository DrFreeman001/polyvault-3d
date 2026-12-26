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
    this.modelCenter = new THREE.Vector3();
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

    this._onPointerDown = (e) => {
      if (e.button !== undefined && e.button !== 0) return;
      this._pointerDownPos = { x: e.clientX, y: e.clientY };
    };
    this._onPointerUp = (e) => this._handleCanvasClick(e);
    this.canvas.addEventListener("pointerdown", this._onPointerDown);
    this.canvas.addEventListener("pointerup", this._onPointerUp);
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
        this.ghostGroup.rotation.y = this.rootGroup.rotation.y;
      }
      this.controls.update();
      this.renderer.render(this.scene, this.camera);
    };
    tick();
  }

  stop() {
    this.running = false;
    if (this._rafId) {
      cancelAnimationFrame(this._rafId);
      this._rafId = 0;
    }
  }

  dispose() {
    this.stop();
    this.syncCameraTo(null, false);
    this.setLayFlatMode(false);
    this.setMeasureMode(false);
    window.removeEventListener("resize", this._onResize);
    this.canvas.removeEventListener("pointerdown", this._onPointerDown);
    this.canvas.removeEventListener("pointerup", this._onPointerUp);
    this.clearModel();
    this.gridHelper?.geometry?.dispose?.();
    if (this.gridHelper?.material) {
      const mats = Array.isArray(this.gridHelper.material)
        ? this.gridHelper.material
        : [this.gridHelper.material];
      mats.forEach((m) => m.dispose?.());
    }
    this.scene.environment?.dispose?.();
    this.dracoLoader?.dispose?.();
    this.controls?.dispose?.();
    this.renderer?.dispose?.();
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
    this.loadedObject = null;
    this.meshParts = [];
    this._soloIndex = null;
    this.explodePercent = 0;
    this.originalMaterials.clear();
    this.clearMeasurements();
    this.setPrinterBed(null);
    this.clearGhostOverlay();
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
    this.unitScale = scale;
    this.loadedObject = obj;
    obj.scale.setScalar(scale);
    obj.position.set(-center.x * scale, -box.min.y * scale, -center.z * scale);

    const discoveredMeshes = [];
    obj.traverse((node) => {
      if (node.isMesh) {
        if (node.material) {
          const cloned = Array.isArray(node.material) ? node.material.map((m) => m.clone()) : node.material.clone();
          this.originalMaterials.set(node.uuid, cloned);
          node.material = Array.isArray(cloned) ? cloned.map((m) => m.clone()) : cloned.clone();
        }
        discoveredMeshes.push(node);
      }
    });

    this.rootGroup.add(obj);
    this.rootGroup.updateMatrixWorld(true);

    const normBox = new THREE.Box3().setFromObject(this.rootGroup);
    const asmCenterWorld = normBox.getCenter(new THREE.Vector3());

    this.meshParts = discoveredMeshes.map((mesh, index) => {
      const parent = mesh.parent || obj;
      const partBox = new THREE.Box3().setFromObject(mesh);
      const partCenterWorld = partBox.getCenter(new THREE.Vector3());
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
      this.renderer.render(this.scene, this.camera);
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
    this.renderer.render(this.scene, this.camera);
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
    this.renderer.render(this.scene, this.camera);
  }

  setPrinterBed(printerSpec) {
    this.currentPrinterSpec = printerSpec || null;
    if (this.bedGroup) {
      this.scene.remove(this.bedGroup);
      this.bedGroup.traverse((node) => {
        node.geometry?.dispose?.();
        if (node.material) {
          const mats = Array.isArray(node.material) ? node.material : [node.material];
          mats.forEach((m) => m.dispose?.());
        }
      });
      this.bedGroup = null;
    }

    if (!printerSpec) {
      this.renderer.render(this.scene, this.camera);
      return null;
    }

    const scale = this.unitScale || 1.0;
    const w = Number(printerSpec.dim_x) * scale;
    const d = Number(printerSpec.dim_y) * scale;
    const h = Number(printerSpec.dim_z) * scale;

    this.rootGroup.updateMatrixWorld(true);
    const box = new THREE.Box3().setFromObject(this.rootGroup);
    let partW = 0;
    let partD = 0;
    let partH = 0;
    if (!box.isEmpty()) {
      const size = box.getSize(new THREE.Vector3());
      partW = Math.round((size.x / scale) * 100) / 100;
      partD = Math.round((size.z / scale) * 100) / 100;
      partH = Math.round((size.y / scale) * 100) / 100;
    }

    const fits =
      partW <= Number(printerSpec.dim_x) + 0.25 &&
      partD <= Number(printerSpec.dim_y) + 0.25 &&
      partH <= Number(printerSpec.dim_z) + 0.25;
    const color = fits ? 0x10b981 : 0xef4444;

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

    this.renderer.render(this.scene, this.camera);
    return { fits, partW, partD, partH };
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
      child.geometry?.dispose?.();
      if (child.material) {
        const mats = Array.isArray(child.material) ? child.material : [child.material];
        mats.forEach((m) => m.dispose?.());
      }
    }
    this.renderer.render(this.scene, this.camera);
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
        this.rootGroup.updateMatrixWorld(true);
      }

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
      const rotatedCenter = rotatedBox.getCenter(new THREE.Vector3());
      this.loadedObject.position.x -= rotatedCenter.x;
      this.loadedObject.position.y -= rotatedBox.min.y;
      this.loadedObject.position.z -= rotatedCenter.z;
      this.rootGroup.updateMatrixWorld(true);

      const normBox = new THREE.Box3().setFromObject(this.rootGroup);
      if (this.bboxHelper) {
        this.bboxHelper.box.copy(normBox);
      }
      const sphere = normBox.getBoundingSphere(new THREE.Sphere());
      this.modelRadius = Math.max(sphere.radius, 10);
      this.modelCenter.copy(sphere.center);
      this._updateClipPlane();

      const fitInfo = this.setPrinterBed(this.currentPrinterSpec);
      const doneCb = this._onLayFlatDone;
      this.setLayFlatMode(false, null);
      this.renderer.render(this.scene, this.camera);
      doneCb?.(fitInfo);
      return;
    }

    if (this.measureMode) {
      if (this._measurePoints.length >= 2) {
        this.clearMeasurements();
      }

      const pt = hit.point.clone();
      this._measurePoints.push(pt);

      const markerRadius = Math.max(this.modelRadius * 0.018, 0.45);
      const sphereGeom = new THREE.SphereGeometry(markerRadius, 16, 16);
      const sphereMat = new THREE.MeshBasicMaterial({
        color: 0x38bdf8,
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
          color: 0x38bdf8,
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

        this.renderer.render(this.scene, this.camera);
        this._onMeasure?.({ distance_mm, dx_mm, dy_mm, dz_mm });
      } else {
        this.renderer.render(this.scene, this.camera);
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
      if (peer._syncingCam) return;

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
        peer.renderer.render(peer.scene, peer.camera);
      } finally {
        peer._syncingCam = false;
      }
    };
    this.controls.addEventListener("change", this._onControlsChange);
  }

  clearGhostOverlay() {
    this.ghostGroup.rotation.set(0, 0, 0);
    while (this.ghostGroup.children.length > 0) {
      const obj = this.ghostGroup.children.pop();
      obj.traverse?.((node) => {
        node.geometry?.dispose?.();
        if (node.material) {
          const mats = Array.isArray(node.material) ? node.material : [node.material];
          mats.forEach((m) => m.dispose?.());
        }
      });
    }
    this.renderer.render(this.scene, this.camera);
  }

  async loadGhostOverlay(model) {
    this.clearGhostOverlay();
    if (!model || model.can_render_3d === false) {
      return { loaded: false, reason: "Ghost overlay unavailable for this format." };
    }

    const gltf = await this.gltfLoader.loadAsync(`/api/models/${model.id}/preview.glb`);
    const ghostObj = gltf.scene;

    const box = new THREE.Box3().setFromObject(ghostObj);
    const size = box.getSize(new THREE.Vector3());
    const center = box.getCenter(new THREE.Vector3());
    const fallbackScale = 100.0 / Math.max(size.x, size.y, size.z, 1e-3);
    const scale = this.loadedObject ? this.unitScale : fallbackScale;

    ghostObj.scale.setScalar(scale);
    ghostObj.position.set(-center.x * scale, -box.min.y * scale, -center.z * scale);

    const planes = this.clipAxis === "off" ? [] : [this.clipPlane];
    const ghostMeshes = [];
    ghostObj.traverse((node) => {
      if (!node.isMesh) return;
      node.material = new THREE.MeshStandardMaterial({
        color: 0x22d3ee,
        emissive: 0x0891b2,
        emissiveIntensity: 0.3,
        metalness: 0.1,
        roughness: 0.35,
        opacity: 0.36,
        transparent: true,
        depthWrite: false,
        side: THREE.DoubleSide,
        clippingPlanes: planes,
      });
      node.renderOrder = 2;
      ghostMeshes.push(node);
    });

    for (const mesh of ghostMeshes) {
      if (mesh.geometry) {
        const edgeGeom = new THREE.EdgesGeometry(mesh.geometry, 28);
        const edgeMat = new THREE.LineBasicMaterial({
          color: 0x22d3ee,
          opacity: 0.52,
          transparent: true,
          depthWrite: false,
        });
        const edgeLines = new THREE.LineSegments(edgeGeom, edgeMat);
        edgeLines.renderOrder = 3;
        mesh.add(edgeLines);
      }
    }

    this.ghostGroup.rotation.y = this.rootGroup.rotation.y;
    this.ghostGroup.add(ghostObj);
    this.renderer.render(this.scene, this.camera);
    return { loaded: true };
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

    this.ghostGroup.traverse((node) => {
      if (node.isMesh && node.material) {
        node.material.clippingPlanes = planes;
        node.material.needsUpdate = true;
      }
    });

    this.renderer.render(this.scene, this.camera);
  }

  captureThumbnailDataURL() {
    this.renderer.render(this.scene, this.camera);
    return this.canvas.toDataURL("image/png");
  }
}
