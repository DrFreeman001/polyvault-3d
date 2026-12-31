/** PolyVault 3D Main Application Controller (State, EN/FR i18n, URL/Storage Sync, Studio 3D, Compare & Command Palette) */

import { api, isAbortError } from "./api.js";
import {
  escapeHtml,
  formatBytes,
  formatDims,
  formatNumber,
  renderDashboard,
  renderDuplicatesView,
  renderFolderExplorerBar,
  renderModelCard,
  renderModelListRow,
  renderProjectsView,
} from "./components.js";
import {
  applyDomTranslations,
  setLang,
  t,
  translateProject,
  translateTag,
  translateTheme,
} from "./i18n.js";
import { Studio3DViewer } from "./viewer3d.js";

const PAGE_SIZE = 120;
const MV_QUADRANTS = ["0% 0%", "100% 0%", "0% 100%", "100% 100%"];
const SPRITE_POSITIONS = ["0% 0%", "33.333% 0%", "66.666% 0%", "100% 0%"];

const FALLBACK_INTEGRATIONS = [
  { id: "bambu_studio", name: "Bambu Studio", category: "slicer", installed: false },
  { id: "orca_slicer", name: "OrcaSlicer", category: "slicer", installed: false },
  { id: "prusa_slicer", name: "PrusaSlicer", category: "slicer", installed: false },
  { id: "freecad", name: "FreeCAD", category: "cad", installed: false },
  { id: "blender", name: "Blender", category: "cad", installed: false },
  { id: "openscad", name: "OpenSCAD", category: "cad", installed: false },
];

const state = {
  view: "dashboard",
  q: "",
  theme: "",
  project: "",
  drive: "",
  folder_prefix: "",
  showFolders: false,
  groupStacks: false,
  ext: "",
  collection_id: "",
  plate_mm: "",
  min_max_dim_mm: "",
  recent_days: "",
  offline_only: false,
  watertight_only: false,
  sort: "recent",
  layout: "grid",
  cardSize: 240,
  uiTheme: "dark",
  lang: "fr",
  selectedIds: new Set(),
  lastSelectedId: null,
  draggedModelIds: [],
  offset: 0,
  loadedItems: [],
  totalModels: 0,
  loadingMore: false,
  thumbBust: new Map(),
  builtinThemes: [],
  printers: null,
  integrations: [],
  smartViews: [],
  activeSmartViewId: "",
  dupStrategy: "nas_first",
  dupTab: "exact",
  lastDuplicatesData: null,
  collections: [],
  drives: [],
  activeModel: null,
  scanTimer: null,
  scanPaused: false,
  thumbQueuePending: 0,
  lastScanStreamCount: 0,
  lastScanStreamRefreshAt: 0,
  browsePath: "",
  cmdItems: [],
  cmdActiveIndex: 0,
};

let viewer = null;
let compareViewerA = null;
let compareViewerB = null;
let compareModels = [null, null];
let compareGhostActive = false;
let galleryObserver = null;
let galleryLoadGen = 0;
let galleryAbortController = null;
let viewerLoadGeneration = 0;
let viewerAbortController = null;
let inspectorLoadGen = 0;
let bomAbortController = null;
let compareLoadGen = 0;
let compareAbortController = null;
let parametricLoadGen = 0;
let parametricOpGen = 0;
let paramAbortController = null;
let paramOpAbortController = null;
let paramSaveInFlight = false;
let paramEditorModelId = null;
let paramEditorOriginal = "";
let paramEditorEditable = true;
let paramEditorSourceSha256 = null;
const pendingThumbPriorityIds = new Set();
let thumbPriorityTimer = null;

const STUDIO_PREFS_KEY = "polyvault_studio_prefs";
const modalTriggerMap = new Map();

function loadStudioPrefs() {
  try {
    const raw = JSON.parse(localStorage.getItem(STUDIO_PREFS_KEY) || "{}");
    return {
      materialMode: typeof raw.materialMode === "string" ? raw.materialMode : "original",
      disclosures: raw.disclosures && typeof raw.disclosures === "object" ? raw.disclosures : {},
    };
  } catch {
    return { materialMode: "original", disclosures: {} };
  }
}

function saveStudioPrefs(patch) {
  try {
    const cur = loadStudioPrefs();
    const next = {
      ...cur,
      ...patch,
      disclosures: { ...(cur.disclosures || {}), ...(patch.disclosures || {}) },
    };
    localStorage.setItem(STUDIO_PREFS_KEY, JSON.stringify(next));
  } catch {
    // ignore storage errors
  }
}

function getDetailsStorageKey(detailsEl, index) {
  return (
    detailsEl.dataset.inspectorKey ||
    detailsEl.id ||
    detailsEl.dataset.section ||
    detailsEl.dataset.disclosureKey ||
    `insp_details_${index}`
  );
}

function applyInspectorDisclosures() {
  const inspector = document.getElementById("viewer-inspector");
  if (!inspector) return;
  const { disclosures } = loadStudioPrefs();
  inspector.querySelectorAll("details").forEach((el, idx) => {
    const key = getDetailsStorageKey(el, idx);
    if (Object.prototype.hasOwnProperty.call(disclosures, key)) {
      el.open = Boolean(disclosures[key]);
    }
  });
}

function getFocusableElements(container) {
  if (!container) return [];
  const sel = 'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])';
  return Array.from(container.querySelectorAll(sel)).filter((el) => {
    if (el.hidden || el.closest("[hidden]")) return false;
    let cur = el.parentElement;
    while (cur && cur !== container) {
      if (cur.tagName === "DETAILS" && !cur.open) {
        if (!(el.tagName === "SUMMARY" && el.parentElement === cur)) {
          return false;
        }
      }
      cur = cur.parentElement;
    }
    const style = window.getComputedStyle(el);
    return style.display !== "none" && style.visibility !== "hidden";
  });
}

function openModalA11y(modalId) {
  const modal = document.getElementById(modalId);
  if (!modal) return;
  if (document.activeElement && document.activeElement !== document.body && !modal.contains(document.activeElement)) {
    modalTriggerMap.set(modalId, document.activeElement);
  }
  modal.hidden = false;
  requestAnimationFrame(() => {
    if (modal.hidden) return;
    if (!modal.contains(document.activeElement)) {
      const focusables = getFocusableElements(modal);
      if (focusables.length > 0) {
        focusables[0].focus({ preventScroll: true });
      }
    }
  });
}

function closeModalA11y(modalId) {
  const modal = document.getElementById(modalId);
  if (modal) modal.hidden = true;
  const trigger = modalTriggerMap.get(modalId);
  modalTriggerMap.delete(modalId);
  if (trigger && trigger.isConnected && typeof trigger.focus === "function") {
    try {
      trigger.focus({ preventScroll: true });
    } catch {
      // ignore focus errors
    }
  }
}

function getTopmostVisibleModal() {
  const modals = Array.from(document.querySelectorAll(".modal-overlay:not([hidden])"));
  return modals.length > 0 ? modals[modals.length - 1] : null;
}

function truncatePathMiddle(pathStr, maxLen = 34) {
  const s = String(pathStr || "");
  if (s.length <= maxLen) return s;
  const parts = s.split(/[\\/]/).filter(Boolean);
  if (parts.length >= 2) {
    const tail = parts.slice(-2).join("/");
    if (tail.length + 2 <= maxLen) return `…/${tail}`;
  }
  const head = Math.max(8, Math.floor((maxLen - 1) * 0.4));
  const tailLen = Math.max(10, maxLen - head - 1);
  return `${s.slice(0, head)}…${s.slice(-tailLen)}`;
}

const BUILTIN_SMART_VIEW_EN = {
  builtin_recent: "Recent Models",
  builtin_large: "Large Models (>150mm)",
  builtin_watertight: "Watertight / Print-Ready",
  builtin_offline: "Offline / Detached Drives",
  builtin_favorites: "Favorites",
  builtin_duplicates: "Duplicates",
  "modèles récents": "Recent Models",
  "récents": "Recent Models",
  "récents (7j)": "Recent (7d)",
  "récents (30j)": "Recent (30d)",
  "ajouts récents": "Recent Additions",
  "grands modèles": "Large Models",
  "grandes pièces": "Large Parts",
  "prêts à imprimer": "Print-Ready",
  "étanches": "Watertight",
  "maillages étanches": "Watertight Meshes",
  "hors ligne": "Offline Models",
  "disques hors ligne": "Offline Drives",
  "favoris": "Favorites",
  "doublons": "Duplicates",
  "pièces mécaniques": "Mechanical Parts",
  "cao & paramétrique": "CAD & Parametric",
  "haute densité (polygones)": "High-Poly (Polygons)",
  "catalogue cao natif": "Native CAD Catalog",
};

function renderLoadingSkeleton(layout = "grid") {
  if (layout === "list") {
    return `<div class="skeleton-list" aria-busy="true">${Array.from({ length: 6 })
      .map(() => `<div class="skeleton-row"><div class="skeleton-block" style="height:44px;width:100%;border-radius:8px;background:var(--bg-elevated);opacity:0.65;"></div></div>`)
      .join("")}</div>`;
  }
  return `<div class="models-grid skeleton-grid" aria-busy="true">${Array.from({ length: 8 })
    .map(
      () => `<div class="skeleton-card" style="border-radius:12px;background:var(--bg-card);border:1px solid var(--border-subtle);overflow:hidden;">
        <div style="aspect-ratio:4/3;background:var(--bg-elevated);opacity:0.65;"></div>
        <div style="padding:12px;display:grid;gap:8px;">
          <div style="height:14px;width:72%;border-radius:4px;background:var(--bg-elevated);opacity:0.7;"></div>
          <div style="height:11px;width:48%;border-radius:4px;background:var(--bg-elevated);opacity:0.5;"></div>
        </div>
      </div>`
    )
    .join("")}</div>`;
}

function schedulePrioritizeThumbnails(items) {
  if (!Array.isArray(items) || items.length === 0) return;
  let added = false;
  for (const m of items) {
    if (!m || m.id === undefined || m.id === null) continue;
    const needsThumb = Boolean(m.thumb_pending) || (!m.thumb_path && state.thumbQueuePending > 0);
    if (needsThumb) {
      pendingThumbPriorityIds.add(Number(m.id));
      added = true;
    }
  }
  if (!added) return;
  if (thumbPriorityTimer) clearTimeout(thumbPriorityTimer);
  thumbPriorityTimer = setTimeout(() => {
    thumbPriorityTimer = null;
    if (pendingThumbPriorityIds.size === 0) return;
    const batch = Array.from(pendingThumbPriorityIds).slice(0, 60);
    pendingThumbPriorityIds.clear();
    api.prioritizeThumbnails(batch).catch(() => {});
  }, 250);
}

function showToast(msg, opts = {}) {
  const box = document.getElementById("toast-container");
  if (!box) return;
  const el = document.createElement("div");
  el.className = opts.error ? "toast toast-error" : "toast";
  const textSpan = document.createElement("span");
  textSpan.textContent = msg;
  const closeBtn = document.createElement("button");
  closeBtn.type = "button";
  closeBtn.className = "toast-close-btn";
  closeBtn.setAttribute("aria-label", t("aria_dismiss_toast"));
  closeBtn.textContent = "×";
  closeBtn.addEventListener("click", () => el.remove());
  el.append(textSpan, closeBtn);
  box.appendChild(el);
  setTimeout(() => el.remove(), opts.error ? 5500 : 3400);
}

function loadPersistedState() {
  const browserLang = (navigator.language || "fr").toLowerCase().startsWith("en") ? "en" : "fr";
  state.lang = browserLang;

  try {
    const saved = JSON.parse(localStorage.getItem("polyvault_ui") || "{}");
    if (saved.uiTheme) state.uiTheme = saved.uiTheme;
    if (saved.layout) state.layout = saved.layout;
    if (saved.cardSize) state.cardSize = Number(saved.cardSize);
    if (saved.lang === "en" || saved.lang === "fr") state.lang = saved.lang;
  } catch {
    // ignore storage errors
  }

  const hash = window.location.hash.replace(/^#/, "");
  if (hash) {
    const p = new URLSearchParams(hash);
    if (p.get("view")) state.view = p.get("view");
    if (p.has("q")) state.q = p.get("q");
    if (p.has("theme")) state.theme = p.get("theme");
    if (p.has("project")) state.project = p.get("project");
    if (p.has("drive")) state.drive = p.get("drive");
    if (p.has("folder")) state.folder_prefix = p.get("folder");
    if (p.has("ext")) state.ext = p.get("ext");
    if (p.has("col")) state.collection_id = p.get("col");
    if (p.has("plate")) state.plate_mm = p.get("plate");
    if (p.has("min_dim")) state.min_max_dim_mm = p.get("min_dim");
    if (p.has("recent_days")) state.recent_days = p.get("recent_days");
    if (p.get("offline") === "1") state.offline_only = true;
    if (p.get("watertight") === "1") state.watertight_only = true;
    if (p.has("sort")) state.sort = p.get("sort");
    if (p.has("ui")) state.uiTheme = p.get("ui");
    if (p.get("lang") === "en" || p.get("lang") === "fr") state.lang = p.get("lang");
  }
  setLang(state.lang);
  applyVisualPreferences();
}

function syncPersistedState() {
  try {
    localStorage.setItem(
      "polyvault_ui",
      JSON.stringify({
        uiTheme: state.uiTheme,
        layout: state.layout,
        cardSize: state.cardSize,
        lang: state.lang,
      })
    );
  } catch {
    // ignore
  }
  const p = new URLSearchParams();
  p.set("view", state.view);
  if (state.q) p.set("q", state.q);
  if (state.theme) p.set("theme", state.theme);
  if (state.project) p.set("project", state.project);
  if (state.drive) p.set("drive", state.drive);
  if (state.folder_prefix) p.set("folder", state.folder_prefix);
  if (state.ext) p.set("ext", state.ext);
  if (state.collection_id) p.set("col", state.collection_id);
  if (state.plate_mm) p.set("plate", state.plate_mm);
  if (state.min_max_dim_mm) p.set("min_dim", String(state.min_max_dim_mm));
  if (state.recent_days) p.set("recent_days", String(state.recent_days));
  if (state.offline_only) p.set("offline", "1");
  if (state.watertight_only) p.set("watertight", "1");
  if (state.sort && state.sort !== "recent") p.set("sort", state.sort);
  if (state.uiTheme !== "dark") p.set("ui", state.uiTheme);
  p.set("lang", state.lang);
  window.history.replaceState(null, "", `#${p.toString()}`);
}

function getAllPrinterSpecs() {
  if (!state.printers) return [];
  return [...(state.printers.owner || []), ...(state.printers.market || [])];
}

function populatePrinterSelect() {
  if (!state.printers) return;
  const sel = document.getElementById("filter-plate");
  if (sel) {
    const cur = state.plate_mm;
    const ownerOpts = (state.printers.owner || [])
      .map((p) => `<option value="${escapeHtml(p.plate_value)}">${escapeHtml(p.name)}</option>`)
      .join("");
    const marketOpts = (state.printers.market || [])
      .map((p) => `<option value="${escapeHtml(p.plate_value)}">${escapeHtml(p.name)}</option>`)
      .join("");
    sel.innerHTML =
      `<option value="">${escapeHtml(t("filter_plate_any"))}</option>` +
      `<optgroup label="${escapeHtml(t("printers_owner_group"))}">${ownerOpts}</optgroup>` +
      `<optgroup label="${escapeHtml(t("printers_market_group"))}">${marketOpts}</optgroup>`;
    sel.value = cur;
  }

  const bedSel = document.getElementById("viewer-printer-bed");
  if (bedSel) {
    const prev = bedSel.value;
    const ownerBed = (state.printers.owner || [])
      .map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`)
      .join("");
    const marketBed = (state.printers.market || [])
      .map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`)
      .join("");
    bedSel.innerHTML =
      `<option value="">${escapeHtml(t("viewer_bed_off"))}</option>` +
      `<optgroup label="${escapeHtml(t("printers_owner_group"))}">${ownerBed}</optgroup>` +
      `<optgroup label="${escapeHtml(t("printers_market_group"))}">${marketBed}</optgroup>`;
    bedSel.value = prev;
  }
}

function populateIntegrationsSelect() {
  const sel = document.getElementById("viewer-slicer-select");
  if (!sel) return;
  const list = state.integrations.length > 0 ? state.integrations : FALLBACK_INTEGRATIONS;
  const prev = sel.value;
  const sorted = [...list].sort((a, b) => Number(Boolean(b.installed)) - Number(Boolean(a.installed)));
  sel.innerHTML = sorted
    .map((app) => {
      const mark = app.installed ? "✓ " : "";
      return `<option value="${escapeHtml(app.id)}">${escapeHtml(mark + app.name)}</option>`;
    })
    .join("");
  if (prev && sorted.some((a) => a.id === prev)) {
    sel.value = prev;
  }
}

function applyVisualPreferences() {
  setLang(state.lang);
  applyDomTranslations(state.lang);
  populatePrinterSelect();
  populateIntegrationsSelect();
  document.documentElement.setAttribute("data-theme", state.uiTheme);
  document.documentElement.style.setProperty("--card-min", `${state.cardSize}px`);
  const slider = document.getElementById("card-size-slider");
  if (slider) slider.value = String(state.cardSize);
  const searchEl = document.getElementById("search-input");
  if (searchEl && searchEl.value !== state.q) searchEl.value = state.q;
  const clearBtn = document.getElementById("btn-clear-search");
  if (clearBtn) clearBtn.hidden = !state.q;
  const plateSel = document.getElementById("filter-plate");
  if (plateSel) plateSel.value = state.plate_mm;
  const sortSel = document.getElementById("sort-select");
  if (sortSel) sortSel.value = state.sort;
  if (state.builtinThemes.length > 0) {
    populateThemeSelects(state.builtinThemes);
  }
  viewer?.setTheme?.(state.uiTheme);
  compareViewerA?.setTheme?.(state.uiTheme);
  compareViewerB?.setTheme?.(state.uiTheme);
}

const mobileSidebarMql = window.matchMedia?.("(max-width: 820px)") || null;

function syncMobileSidebarInert() {
  const sidebar = document.querySelector(".sidebar");
  if (!sidebar) return;
  const isMobile = Boolean(mobileSidebarMql ? mobileSidebarMql.matches : window.innerWidth <= 820);
  const isOpen = sidebar.classList.contains("open");
  sidebar.inert = isMobile && !isOpen;
  if (!isMobile && isOpen) {
    sidebar.classList.remove("open");
    const bd = document.getElementById("sidebar-backdrop");
    if (bd) bd.hidden = true;
  }
}

function openMobileSidebar() {
  const sidebar = document.querySelector(".sidebar");
  if (!sidebar) return;
  sidebar.inert = false;
  sidebar.classList.add("open");
  const bd = document.getElementById("sidebar-backdrop");
  if (bd) bd.hidden = false;
  const closeBtn = document.getElementById("btn-close-sidebar");
  const focusTarget = closeBtn || getFocusableElements(sidebar)[0];
  if (focusTarget && typeof focusTarget.focus === "function") {
    focusTarget.focus({ preventScroll: true });
  }
}

function closeMobileSidebar(restoreFocus = false) {
  const sidebar = document.querySelector(".sidebar");
  const wasOpen = Boolean(sidebar?.classList.contains("open"));
  const hadFocusInside = Boolean(sidebar && document.activeElement && sidebar.contains(document.activeElement));
  sidebar?.classList.remove("open");
  const bd = document.getElementById("sidebar-backdrop");
  if (bd) bd.hidden = true;
  syncMobileSidebarInert();
  if ((restoreFocus || hadFocusInside) && wasOpen) {
    const openBtn = document.getElementById("btn-open-sidebar");
    if (openBtn && typeof openBtn.focus === "function") {
      openBtn.focus({ preventScroll: true });
    }
  }
}

function updateBatchBar() {
  const bar = document.getElementById("batch-bar");
  const count = state.selectedIds.size;
  bar.hidden = count === 0;
  document.getElementById("batch-count").textContent = String(count);
  const cmpBtn = document.getElementById("btn-batch-compare");
  if (cmpBtn) {
    cmpBtn.disabled = count !== 2;
  }
}

function getActiveFilterObject() {
  const f = {};
  if (state.q) f.q = state.q;
  if (state.theme) f.theme = state.theme;
  if (state.project) f.project = state.project;
  if (state.drive) f.drive = state.drive;
  if (state.folder_prefix) f.folder_prefix = state.folder_prefix;
  if (state.ext) f.ext = state.ext;
  if (state.collection_id) f.collection_id = state.collection_id;
  if (state.plate_mm) f.plate_mm = state.plate_mm;
  if (state.min_max_dim_mm) f.min_max_dim_mm = Number(state.min_max_dim_mm);
  if (state.recent_days) f.recent_days = Number(state.recent_days);
  if (state.offline_only) f.offline_only = true;
  if (state.watertight_only) f.watertight_only = true;
  if (state.view === "favorites") f.favorites_only = true;
  if (state.sort && state.sort !== "recent") f.sort = state.sort;
  return f;
}

function clearAllModelFilters() {
  state.q = "";
  state.theme = "";
  state.project = "";
  state.drive = "";
  state.folder_prefix = "";
  state.ext = "";
  state.collection_id = "";
  state.plate_mm = "";
  state.min_max_dim_mm = "";
  state.recent_days = "";
  state.offline_only = false;
  state.watertight_only = false;
  state.activeSmartViewId = "";
}

function renderActiveFiltersBar() {
  const bar = document.getElementById("active-filters-bar");
  const pills = [];
  if (state.theme) pills.push(["theme", `${t("filter_pill_theme")}: ${translateTheme(state.theme)}`, ""]);
  if (state.project) pills.push(["project", `${t("filter_pill_project")}: ${translateProject(state.project)}`, ""]);
  if (state.drive) pills.push(["drive", `${t("filter_pill_drive")}: ${state.drive}`, ""]);
  if (state.folder_prefix) {
    pills.push([
      "folder_prefix",
      `${t("filter_pill_folder")}: ${truncatePathMiddle(state.folder_prefix, 34)}`,
      state.folder_prefix,
    ]);
  }
  if (state.ext) pills.push(["ext", `${t("filter_pill_format")}: ${state.ext.toUpperCase()}`, ""]);
  if (state.plate_mm) pills.push(["plate_mm", `${t("filter_pill_plate")} ≤ ${state.plate_mm} mm`, ""]);
  if (state.min_max_dim_mm) pills.push(["min_max_dim_mm", `${t("filter_pill_min_dim")} ${state.min_max_dim_mm} mm`, ""]);
  if (state.recent_days) pills.push(["recent_days", `${t("filter_pill_recent")}: ${state.recent_days}d`, ""]);
  if (state.offline_only) pills.push(["offline_only", t("filter_pill_offline"), ""]);
  if (state.watertight_only) pills.push(["watertight_only", t("filter_pill_watertight"), ""]);
  if (state.collection_id) {
    const c = state.collections.find((x) => String(x.id) === String(state.collection_id));
    pills.push(["collection_id", `${t("filter_pill_collection")}: ${c ? c.name : state.collection_id}`, ""]);
  }
  if (state.q) pills.push(["q", `${t("filter_pill_search")}: "${state.q}"`, ""]);

  if (pills.length === 0) {
    bar.hidden = true;
    bar.innerHTML = "";
    return;
  }
  const removePrefix = state.lang === "en" ? "Remove filter" : "Retirer le filtre";
  bar.hidden = false;
  bar.innerHTML =
    `<span class="filters-count-badge" aria-hidden="true">${pills.length}</span>` +
    pills
      .map(([k, label, fullTitle]) => {
        const titleAttr = fullTitle ? ` title="${escapeHtml(fullTitle)}"` : "";
        const ariaLabel = `${removePrefix}: ${label}`;
        return `<span class="filter-pill"${titleAttr}><span class="filter-pill-label">${escapeHtml(label)}</span> <button type="button" data-clear-filter="${k}" aria-label="${escapeHtml(ariaLabel)}">✕</button></span>`;
      })
      .join("") +
    `<button type="button" class="btn-secondary btn-pin-view" id="btn-pin-smart-view">${escapeHtml(t("btn_pin_smart_view"))}</button>` +
    `<button type="button" class="link-btn" id="btn-reset-all-filters">${escapeHtml(t("btn_reset_filters"))}</button>`;
}

function getSmartViewLabel(sv) {
  if (!sv) return "";
  if (state.lang === "en") {
    if (sv.name_en || sv.label_en) return sv.name_en || sv.label_en;
    const idKey = String(sv.id || "").toLowerCase();
    if (BUILTIN_SMART_VIEW_EN[idKey]) return BUILTIN_SMART_VIEW_EN[idKey];
    const nameKey = String(sv.name || "").trim().toLowerCase();
    if (BUILTIN_SMART_VIEW_EN[nameKey]) return BUILTIN_SMART_VIEW_EN[nameKey];
    return sv.name || "";
  }
  return sv.name_fr || sv.label_fr || sv.name || "";
}

function renderSidebarFacets(facets = {}) {
  document.getElementById("count-all").textContent = String(facets.total_models ?? state.totalModels ?? 0);
  document.getElementById("count-projects").textContent = String(facets.projects_count || 0);
  document.getElementById("count-favorites").textContent = String(facets.favorites_count || 0);
  document.getElementById("count-duplicates").textContent = String(facets.duplicates_count || 0);

  if (Array.isArray(facets.smart_views)) {
    state.smartViews = facets.smart_views;
  }
  const svBox = document.getElementById("sidebar-smart-views");
  if (svBox) {
    svBox.innerHTML =
      state.smartViews
        .map((sv) => {
          const isBuiltin = Boolean(sv.is_builtin || sv.builtin || String(sv.id).startsWith("builtin_"));
          const isActive = String(state.activeSmartViewId) === String(sv.id);
          const icon = sv.icon || "📌";
          const countHtml =
            sv.count !== undefined && sv.count !== null ? `<span class="nav-count">${sv.count}</span>` : "";
          const delHtml = !isBuiltin
            ? `<button type="button" class="smart-view-del" data-del-smart-view="${escapeHtml(sv.id)}" title="${escapeHtml(t("rule_delete"))}" aria-label="${escapeHtml(t("rule_delete") + ": " + getSmartViewLabel(sv))}">✕</button>`
            : "";
          return `
            <div class="nav-item-row" style="display:flex;align-items:center;gap:4px;">
              <button type="button" class="nav-item ${isActive ? "active" : ""}" data-smart-view-id="${escapeHtml(sv.id)}" style="flex:1;min-width:0;">
                <span class="nav-icon">${escapeHtml(icon)}</span>
                <span>${escapeHtml(getSmartViewLabel(sv))}</span>
                ${countHtml}
              </button>
              ${delHtml}
            </div>`;
        })
        .join("") ||
      `<div class="muted" style="padding:4px 10px;font-size:12px;">${escapeHtml(t("nav_no_smart_views"))}</div>`;
  }

  state.collections = facets.collections || [];

  const colBox = document.getElementById("sidebar-collections");
  colBox.innerHTML =
    state.collections
      .map(
        (c) => `
      <button class="nav-item ${String(state.collection_id) === String(c.id) ? "active" : ""}" data-filter-col="${c.id}">
        <span class="theme-dot" style="background:${escapeHtml(c.color)}"></span>
        <span>${escapeHtml(c.name)}</span>
        <span class="nav-count">${c.count}</span>
      </button>`
      )
      .join("") || `<div class="muted" style="padding:4px 10px;font-size:12px;">${escapeHtml(t("nav_no_col"))}</div>`;

  const themeBox = document.getElementById("sidebar-themes");
  themeBox.innerHTML = (facets.themes || [])
    .map(
      (th) => `
      <button class="nav-item ${state.theme === th.theme ? "active" : ""}" data-filter-theme="${escapeHtml(th.theme)}">
        <span class="theme-dot" style="background:${escapeHtml(th.color)}"></span>
        <span>${escapeHtml(translateTheme(th.theme))}</span>
        <span class="nav-count">${th.count}</span>
      </button>`
    )
    .join("");

  const drvBox = document.getElementById("sidebar-drives");
  drvBox.innerHTML = (facets.drives || [])
    .map(
      (d) => `
      <button class="nav-item ${state.drive === d.drive ? "active" : ""}" data-filter-drive="${escapeHtml(d.drive)}">
        <span class="nav-icon">💾</span>
        <span>${escapeHtml(t("drive_prefix"))} ${escapeHtml(d.drive)}</span>
        <span class="nav-count">${d.count}</span>
      </button>`
    )
    .join("");

  const fmtBox = document.getElementById("sidebar-formats");
  fmtBox.innerHTML = (facets.formats || [])
    .map(
      (f) => `
      <button class="format-chip-btn ${state.ext === f.ext ? "active" : ""}" data-filter-ext="${escapeHtml(f.ext)}">
        <span class="theme-dot" style="background:${escapeHtml(f.badge_color)}"></span>
        <span>${escapeHtml(f.label)}</span>
        <span>${f.count}</span>
      </button>`
    )
    .join("");

  const fmtSel = document.getElementById("filter-format");
  const curFmt = state.ext;
  fmtSel.innerHTML =
    `<option value="">${escapeHtml(t("filter_all_formats"))}</option>` +
    (facets.formats || [])
      .map((f) => `<option value="${escapeHtml(f.ext)}">${escapeHtml(f.label)} (${f.count})</option>`)
      .join("");
  fmtSel.value = curFmt;

  const bColSel = document.getElementById("batch-collection-select");
  bColSel.innerHTML =
    `<option value="">${escapeHtml(t("batch_choose_col"))}</option>` +
    state.collections.map((c) => `<option value="${c.id}">${escapeHtml(c.name)}</option>`).join("");
}

function populateThemeSelects(builtinThemes) {
  state.builtinThemes = builtinThemes || [];
  const opts = state.builtinThemes
    .map((th) => `<option value="${escapeHtml(th.label)}">${escapeHtml(translateTheme(th.label))}</option>`)
    .join("");
  for (const id of ["insp-theme", "batch-theme-select", "rule-theme"]) {
    const el = document.getElementById(id);
    if (el) {
      const prev = el.value;
      el.innerHTML = opts;
      if (prev) el.value = prev;
    }
  }
}

function buildModelQueryParams() {
  return {
    q: state.q,
    theme: state.theme,
    project: state.project,
    drive: state.drive,
    folder_prefix: state.folder_prefix,
    ext: state.ext,
    collection_id: state.collection_id,
    plate_mm: state.plate_mm,
    min_max_dim_mm: state.min_max_dim_mm,
    recent_days: state.recent_days,
    offline_only: state.offline_only,
    watertight_only: state.watertight_only,
    sort: state.sort,
    favorites_only: state.view === "favorites",
  };
}

function disconnectGalleryObserver() {
  if (galleryObserver) {
    galleryObserver.disconnect();
    galleryObserver = null;
  }
}

function attachGalleryInfiniteScroll(gen) {
  disconnectGalleryObserver();
  const sentinel = document.getElementById("gallery-scroll-sentinel");
  if (!sentinel || state.offset >= state.totalModels) {
    if (sentinel) sentinel.hidden = true;
    return;
  }
  sentinel.hidden = false;
  const rootEl = document.getElementById("main-gallery");
  galleryObserver = new IntersectionObserver(
    (entries) => {
      if (entries.some((en) => en.isIntersecting)) {
        loadMoreModels(gen);
      }
    },
    { root: rootEl, rootMargin: "320px 0px" }
  );
  galleryObserver.observe(sentinel);
}

async function loadMoreModels(gen) {
  if (state.loadingMore || state.offset >= state.totalModels || gen !== galleryLoadGen) return;
  state.loadingMore = true;
  const sentinel = document.getElementById("gallery-scroll-sentinel");
  if (sentinel) sentinel.textContent = t("scroll_loading_more");

  try {
    const res = await api.queryModels(
      {
        ...buildModelQueryParams(),
        limit: PAGE_SIZE,
        offset: state.offset,
      },
      { signal: galleryAbortController?.signal }
    );
    if (gen !== galleryLoadGen) return;
    const newItems = res.items || [];
    if (newItems.length === 0) {
      state.offset = state.totalModels;
      if (sentinel) sentinel.hidden = true;
      disconnectGalleryObserver();
      return;
    }
    state.loadedItems.push(...newItems);
    state.offset += newItems.length;
    state.totalModels = Number(res.total ?? state.totalModels);

    if (state.layout !== "list" && state.groupStacks && state.view === "models") {
      const grid = sentinel?.parentElement;
      if (grid && sentinel) {
        const galleryEl = document.getElementById("main-gallery");
        const prevScroll = galleryEl ? galleryEl.scrollTop : 0;
        const moreHtml = renderStackedGalleryItems(state.loadedItems);
        grid.innerHTML = `${moreHtml}`;
        grid.appendChild(sentinel);
        sentinel.textContent = "";
        if (state.offset >= state.totalModels) {
          sentinel.hidden = true;
          disconnectGalleryObserver();
        }
        if (galleryEl) galleryEl.scrollTop = prevScroll;
      }
    } else {
      const moreHtml =
        state.layout === "list"
          ? newItems.map((m) => renderModelListRow(m, state.selectedIds, state.thumbBust)).join("")
          : newItems.map((m) => renderModelCard(m, state.selectedIds, state.thumbBust)).join("");

      if (sentinel) {
        sentinel.insertAdjacentHTML("beforebegin", moreHtml);
        sentinel.textContent = "";
        if (state.offset >= state.totalModels) {
          sentinel.hidden = true;
          disconnectGalleryObserver();
        }
      }
    }
    schedulePrioritizeThumbnails(newItems);
  } catch (err) {
    if (!isAbortError(err)) {
      // ignore transient scroll error
    }
  } finally {
    if (gen === galleryLoadGen) state.loadingMore = false;
  }
}

async function refreshCurrentView(options = {}) {
  const gen = ++galleryLoadGen;
  galleryAbortController?.abort();
  galleryAbortController = new AbortController();
  const reqOpts = { signal: galleryAbortController.signal };

  disconnectGalleryObserver();
  syncPersistedState();
  applyVisualPreferences();
  renderActiveFiltersBar();

  document.querySelectorAll(".sidebar .nav-item[data-view]").forEach((btn) => {
    const isActive =
      btn.dataset.view === state.view &&
      !state.theme &&
      !state.collection_id &&
      !state.drive &&
      !state.activeSmartViewId;
    btn.classList.toggle("active", isActive);
    if (isActive) btn.setAttribute("aria-current", "page");
    else btn.removeAttribute("aria-current");
  });

  const gallery = document.getElementById("main-gallery");
  const savedScrollTop = options.preserveScroll && gallery ? gallery.scrollTop : null;
  if (gallery && gallery.childElementCount === 0) {
    gallery.innerHTML = renderLoadingSkeleton(state.layout);
  }

  try {
    if (state.view === "dashboard") {
      const [dash, drvRes, facetsRes] = await Promise.all([
        api.getDashboard(reqOpts),
        api.getDrives(reqOpts),
        api.queryModels({ limit: 1 }, reqOpts),
      ]);
      if (gen !== galleryLoadGen) return;
      state.drives = drvRes.drives || [];
      if (state.builtinThemes.length === 0) populateThemeSelects(dash.builtin_themes);
      renderSidebarFacets(facetsRes.facets);
      gallery.innerHTML = renderDashboard(dash, state.drives, state.selectedIds, state.thumbBust);
      schedulePrioritizeThumbnails(dash.recent_models || []);
    } else if (state.view === "projects") {
      const [projRes, facetsRes] = await Promise.all([
        api.getProjects(reqOpts),
        api.queryModels({ limit: 1 }, reqOpts),
      ]);
      if (gen !== galleryLoadGen) return;
      renderSidebarFacets(facetsRes.facets);
      gallery.innerHTML = renderProjectsView(projRes.projects || [], state.thumbBust);
    } else if (state.view === "duplicates") {
      const [dupRes, facetsRes] = await Promise.all([
        api.getDuplicates(state.dupStrategy, reqOpts),
        api.queryModels({ limit: 1 }, reqOpts),
      ]);
      if (gen !== galleryLoadGen) return;
      state.lastDuplicatesData = dupRes;
      renderSidebarFacets(facetsRes.facets);
      gallery.innerHTML = renderDuplicatesView(dupRes, state.dupTab);
      enhanceDuplicatesViewV25(gallery, dupRes, gen);
    } else {
      state.offset = 0;
      state.loadedItems = [];
      state.loadingMore = false;

      const shouldShowFolders =
        state.view === "models" && Boolean(state.showFolders || state.drive || state.folder_prefix);

      const [res, folderData] = await Promise.all([
        api.queryModels(
          {
            ...buildModelQueryParams(),
            limit: PAGE_SIZE,
            offset: 0,
          },
          reqOpts
        ),
        shouldShowFolders
          ? api.getFolders(state.drive, state.folder_prefix, reqOpts).catch(() => ({ folders: [], breadcrumbs: [] }))
          : Promise.resolve(null),
      ]);
      if (gen !== galleryLoadGen) return;

      state.loadedItems = res.items || [];
      state.totalModels = Number(res.total || 0);
      state.offset = state.loadedItems.length;

      renderSidebarFacets(res.facets);
      if (state.builtinThemes.length === 0) {
        const dash = await api.getDashboard(reqOpts);
        if (gen !== galleryLoadGen) return;
        populateThemeSelects(dash.builtin_themes);
      }

      const title =
        state.view === "favorites"
          ? t("title_favorites")
          : state.project
            ? `${t("title_project_prefix")}: ${translateProject(state.project)}`
            : state.theme
              ? translateTheme(state.theme)
              : state.collection_id
                ? `${t("title_collection_prefix")}: ${(state.collections.find((c) => String(c.id) === String(state.collection_id)) || {}).name || ""}`
                : t("title_library");

      const countWord = state.totalModels > 1 ? t("model_count_plural") : t("model_count_singular");
      const folderBarHtml = shouldShowFolders
        ? renderFolderExplorerBar(state.drive, state.folder_prefix, folderData)
        : "";

      const sentinelHtml = `<div id="gallery-scroll-sentinel" class="scroll-sentinel" ${state.offset >= state.totalModels ? "hidden" : ""}></div>`;
      const itemsHtml =
        state.loadedItems.length === 0
          ? `<div class="panel-card"><p class="muted">${escapeHtml(t("empty_filtered"))}</p></div>${sentinelHtml}`
          : state.layout === "list"
            ? `<div class="models-list">${state.loadedItems.map((m) => renderModelListRow(m, state.selectedIds, state.thumbBust)).join("")}${sentinelHtml}</div>`
            : state.groupStacks && state.view === "models"
              ? `<div class="models-grid">${renderStackedGalleryItems(state.loadedItems)}${sentinelHtml}</div>`
              : `<div class="models-grid">${state.loadedItems.map((m) => renderModelCard(m, state.selectedIds, state.thumbBust)).join("")}${sentinelHtml}</div>`;

      const folderToggleBtn =
        state.view === "models"
          ? `<button id="btn-toggle-folders" class="btn-secondary ${shouldShowFolders ? "active" : ""}">${escapeHtml(t("btn_toggle_folders"))}</button>
             <button id="btn-group-stacks" class="btn-secondary ${state.groupStacks ? "active" : ""}" aria-pressed="${state.groupStacks ? "true" : "false"}">${escapeHtml(t("v25_group_stacks_btn"))}</button>`
          : "";

      gallery.innerHTML = `
        <div class="section-header">
          <div>
            <h1>${escapeHtml(title)} <span class="muted">(${state.totalModels} ${escapeHtml(countWord)})</span></h1>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            ${folderToggleBtn}
            <button id="btn-select-visible" class="btn-secondary">${escapeHtml(t("btn_select_visible"))}</button>
          </div>
        </div>
        ${folderBarHtml}
        ${itemsHtml}
      `;

      attachGalleryInfiniteScroll(gen);
      schedulePrioritizeThumbnails(state.loadedItems);
    }
    if (savedScrollTop !== null && gallery) {
      gallery.scrollTop = savedScrollTop;
    }
    if (!options.preserveViewer && state.activeModel && !document.getElementById("viewer-modal").hidden) {
      renderViewerInspector(state.activeModel);
    }
  } catch (err) {
    if (isAbortError(err) || gen !== galleryLoadGen) return;
    const retryLabel = t("btn_retry");
    gallery.innerHTML = `
      <div class="panel-card" role="alert">
        <p style="color:var(--danger);margin-bottom:10px;">${escapeHtml(err.message)}</p>
        <button type="button" id="btn-retry-view" class="btn-secondary">${escapeHtml(retryLabel)}</button>
      </div>`;
  }
}

/* ---------- 3D Studio Viewer Modal ---------- */
function updateBedFitPill(fitInfo) {
  const pill = document.getElementById("viewer-bed-fit-pill");
  if (!pill) return;
  if (!fitInfo) {
    pill.hidden = true;
    pill.textContent = "";
    return;
  }
  const dims = `${Math.round(fitInfo.partW)}×${Math.round(fitInfo.partD)}×${Math.round(fitInfo.partH)}`;
  pill.hidden = false;
  pill.className = `fit-pill ${fitInfo.fits ? "ok" : "no"}`;
  if (fitInfo.fits) {
    pill.textContent = t("viewer_bed_fits", { dims });
  } else {
    const overs = [];
    if (fitInfo.overflowX > 0) overs.push(`+${fitInfo.overflowX}mm X`);
    if (fitInfo.overflowY > 0) overs.push(`+${fitInfo.overflowY}mm Y`);
    if (fitInfo.overflowZ > 0) overs.push(`+${fitInfo.overflowZ}mm Z`);
    const overStr = overs.length ? ` (${overs.join(", ")})` : "";
    pill.textContent = `${t("viewer_bed_overflow", { dims })}${overStr}`;
  }
}

function applySelectedViewerBed() {
  if (!viewer) return;
  const sel = document.getElementById("viewer-printer-bed");
  const val = sel ? sel.value : "";
  if (!val) {
    viewer.setPrinterBed(null);
    updateBedFitPill(null);
    return;
  }
  const spec = getAllPrinterSpecs().find((p) => p.id === val || p.plate_value === val);
  if (!spec) {
    viewer.setPrinterBed(null);
    updateBedFitPill(null);
    return;
  }
  const fit = viewer.setPrinterBed({
    ...spec,
    dim_x: spec.x_mm ?? spec.dim_x,
    dim_y: spec.y_mm ?? spec.dim_y,
    dim_z: spec.z_mm ?? spec.dim_z,
  });
  updateBedFitPill(fit);
}

function renderInspectorParts() {
  const sec = document.getElementById("inspector-parts-section");
  const listEl = document.getElementById("inspector-parts-list");
  if (!sec || !listEl || !viewer) return;
  const parts = viewer.getPartsList();
  if (!parts || parts.length <= 1) {
    sec.hidden = true;
    listEl.innerHTML = "";
    return;
  }
  sec.hidden = false;
  listEl.innerHTML = parts
    .map((p) => {
      const isSolo = viewer._soloIndex === p.index;
      return `
        <div class="part-row ${p.visible ? "" : "is-hidden"}">
          <button type="button" class="part-vis-btn ${p.visible ? "is-vis" : "is-muted"}" data-part-vis="${p.index}" aria-pressed="${p.visible ? "false" : "true"}" aria-label="Toggle ${escapeHtml(p.name)}">👁</button>
          <span class="part-name" title="${escapeHtml(p.name)}">${escapeHtml(p.name)}</span>
          <span class="muted" style="margin:0;font-size:11px;">${formatNumber(p.faces)}</span>
          <button type="button" class="mini-btn part-solo-btn ${isSolo ? "active" : ""}" data-part-solo="${p.index}">${escapeHtml(t("insp_part_solo"))}</button>
        </div>`;
    })
    .join("");
}

function normalizeParametricEntries(m) {
  const raw = m?.extra_meta?.parameters;
  if (!raw) return [];
  if (Array.isArray(raw)) {
    return raw
      .filter((p) => p && p.name)
      .map((p) => ({
        name: String(p.name),
        value: p.value,
        type:
          p.type ||
          (typeof p.value === "boolean"
            ? "boolean"
            : typeof p.value === "number"
              ? "number"
              : "string"),
      }));
  }
  if (typeof raw === "object") {
    return Object.entries(raw).map(([name, val]) => {
      if (typeof val === "boolean" || val === "true" || val === "false") {
        return { name, value: val === true || val === "true", type: "boolean" };
      }
      const num = Number(val);
      if (val !== "" && !Number.isNaN(num)) {
        return { name, value: num, type: "number" };
      }
      return { name, value: String(val ?? "").replace(/^"|"$/g, ""), type: "string" };
    });
  }
  return [];
}

function srgbChannelToLinear(c255) {
  const c = Math.max(0, Math.min(255, c255)) / 255;
  return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
}

function contrastColorForHex(hexStr) {
  let clean = String(hexStr || "").trim().replace(/^#/, "");
  if (clean.length === 3) {
    clean = clean
      .split("")
      .map((ch) => ch + ch)
      .join("");
  }
  if (!/^[0-9a-fA-F]{6}$/.test(clean)) return "var(--on-accent, rgb(255 255 255))";
  const r = parseInt(clean.slice(0, 2), 16);
  const g = parseInt(clean.slice(2, 4), 16);
  const b = parseInt(clean.slice(4, 6), 16);
  const relLum =
    0.2126 * srgbChannelToLinear(r) +
    0.7152 * srgbChannelToLinear(g) +
    0.0722 * srgbChannelToLinear(b);
  // WCAG 2.1 contrast ratio against black (L = 0) vs white (L = 1) so all 51 formats >= 4.5:1
  const contrastBlack = (relLum + 0.05) / 0.05;
  const contrastWhite = 1.05 / (relLum + 0.05);
  return contrastBlack >= contrastWhite
    ? "var(--badge-ink-dark, rgb(0 0 0))"
    : "var(--on-accent, rgb(255 255 255))";
}

function resetParametricEditorState() {
  parametricLoadGen += 1;
  parametricOpGen += 1;
  paramAbortController?.abort();
  paramOpAbortController?.abort();
  paramAbortController = null;
  paramOpAbortController = null;
  paramSaveInFlight = false;
  paramEditorModelId = null;
  paramEditorOriginal = "";
  paramEditorEditable = false;
  paramEditorSourceSha256 = null;
  const wrap = document.getElementById("parametric-editor-wrap");
  const editor = document.getElementById("parametric-code-editor");
  const errBox = document.getElementById("parametric-error-box");
  const dirtyEl = document.getElementById("param-editor-dirty");
  const saveBtn = document.getElementById("btn-param-save-code");
  if (wrap) {
    wrap.hidden = true;
    delete wrap.dataset.modelId;
  }
  if (editor) editor.value = "";
  if (errBox) {
    errBox.hidden = true;
    errBox.textContent = "";
  }
  if (dirtyEl) dirtyEl.hidden = true;
  if (saveBtn) saveBtn.disabled = false;
}

function clearStaleInspectorPanels() {
  const auditBox = document.getElementById("inspector-print-audit-box");
  if (auditBox) {
    auditBox.hidden = true;
    auditBox.innerHTML = "";
  }
  const aiBox = document.getElementById("inspector-ai-summary");
  if (aiBox) {
    aiBox.hidden = true;
    aiBox.textContent = "";
  }
  const vpStatus = document.getElementById("inspector-visual-pack-status");
  if (vpStatus) {
    vpStatus.hidden = true;
    vpStatus.textContent = "";
    delete vpStatus.dataset.modelId;
  }
  const bomBox = document.getElementById("inspector-bom-result");
  if (bomBox) bomBox.innerHTML = "";
  const partsSec = document.getElementById("inspector-parts-section");
  const partsList = document.getElementById("inspector-parts-list");
  if (partsSec) partsSec.hidden = true;
  if (partsList) partsList.innerHTML = "";
}

async function openViewer(modelId) {
  const gen = ++viewerLoadGeneration;
  inspectorLoadGen += 1;
  viewerAbortController?.abort();
  bomAbortController?.abort();
  viewerAbortController = new AbortController();
  const reqOpts = { signal: viewerAbortController.signal };

  resetParametricEditorState();
  clearStaleInspectorPanels();
  state.activeModel = null;

  const modal = document.getElementById("viewer-modal");
  openModalA11y("viewer-modal");
  applyInspectorDisclosures();

  if (!viewer) {
    viewer = new Studio3DViewer(document.getElementById("studio-canvas"), { theme: state.uiTheme });
  } else {
    viewer.setTheme(state.uiTheme);
  }
  viewer.clearModel();
  viewer.start();

  const loading = document.getElementById("viewer-loading");
  const fallback = document.getElementById("viewer-fallback");
  loading.hidden = false;
  fallback.hidden = true;

  try {
    const m = await api.getModel(modelId, reqOpts);
    if (gen !== viewerLoadGeneration || modal.hidden) return;
    state.activeModel = m;
    renderViewerInspector(m);

    const studioPrefs = loadStudioPrefs();
    const matSel = document.getElementById("viewer-material");
    const desiredMat =
      matSel && Array.from(matSel.options).some((o) => o.value === studioPrefs.materialMode)
        ? studioPrefs.materialMode
        : "original";
    if (matSel) matSel.value = desiredMat;

    document.getElementById("section-axis").value = "off";
    const sSlider = document.getElementById("section-slider");
    sSlider.value = "50";
    sSlider.disabled = true;
    const expSlider = document.getElementById("explode-slider");
    if (expSlider) expSlider.value = "0";
    const convSel = document.getElementById("viewer-convert-select");
    if (convSel) convSel.value = "";

    viewer.setMaterialMode(desiredMat);
    viewer.setWireframe(false);
    viewer.setXRay(false);
    viewer.setTurntable(false);
    viewer.setSectionCut("off", 50);
    viewer.setLayFlatMode(false);
    viewer.setMeasureMode(false);
    for (const id of ["btn-3d-wireframe", "btn-3d-xray", "btn-3d-turntable", "btn-3d-layflat", "btn-3d-measure"]) {
      const btn = document.getElementById(id);
      if (btn) {
        btn.classList.remove("active");
        btn.setAttribute("aria-pressed", "false");
      }
    }
    const measPill = document.getElementById("viewer-measure-pill");
    if (measPill) measPill.hidden = true;

    const res = await viewer.loadModel(m);
    if (gen !== viewerLoadGeneration || modal.hidden || res?.cancelled) return;

    loading.hidden = true;
    if (!res.loaded) {
      renderInspectorParts();
      viewer.setPrinterBed(null);
      updateBedFitPill(null);
      fallback.textContent = m.ext === ".pycad" ? t("pycad_unbuilt_hint") : t("viewer_unavailable");
      fallback.hidden = false;
      return;
    }

    renderInspectorParts();
    applySelectedViewerBed();
  } catch (err) {
    if (isAbortError(err) || gen !== viewerLoadGeneration || modal.hidden) return;
    loading.hidden = true;
    viewer?.setPrinterBed(null);
    updateBedFitPill(null);
    fallback.textContent = err.message;
    fallback.hidden = false;
  }
}

function renderViewerInspector(m) {
  const badge = document.getElementById("viewer-badge");
  badge.textContent = m.format_label;
  badge.style.background = m.badge_color;
  badge.style.color = contrastColorForHex(m.badge_color);
  document.getElementById("viewer-filename").textContent = m.filename;
  document.getElementById("viewer-subtitle").textContent = `${translateProject(m.project_name)} · ${m.drive} · ${formatBytes(m.size_bytes)}`;

  const favBtn = document.getElementById("btn-viewer-fav");
  favBtn.textContent = m.favorite ? "★" : "☆";
  favBtn.style.color = m.favorite ? "var(--warn)" : "";
  favBtn.setAttribute("aria-pressed", String(Boolean(m.favorite)));

  document.getElementById("viewer-dim-pill").textContent = formatDims(m);

  const plaGrams = m.volume_cm3 > 0 ? `${(m.volume_cm3 * 1.24).toFixed(1)} g PLA` : "—";
  const metrics = [
    [t("metric_dims"), formatDims(m)],
    [t("metric_polys"), m.is_point_cloud ? `${formatNumber(m.vertex_count)} pts` : formatNumber(m.face_count)],
    [t("metric_volume"), m.volume_cm3 > 0 ? `${m.volume_cm3.toFixed(2)} cm³` : "—"],
    [t("metric_mass"), plaGrams],
    [t("metric_bodies"), String(m.body_count || 1)],
    [t("metric_watertight"), m.face_count > 0 ? (m.is_watertight ? t("watertight_yes") : t("watertight_no")) : "—"],
  ];
  document.getElementById("inspector-metrics").innerHTML = metrics
    .map(([k, v]) => `<div class="metric-box"><div class="k">${escapeHtml(k)}</div><div class="v">${escapeHtml(v)}</div></div>`)
    .join("");

  const pBox = document.getElementById("inspector-printers");
  if (pBox) {
    const pills = [];
    for (const pc of m.printer_compat || []) {
      const note = state.lang === "en" ? pc.keepout_note_en || "" : pc.keepout_note_fr || "";
      const titleAttr = note ? ` title="${escapeHtml(note)}"` : "";
      if (pc.fits) {
        pills.push(`<span class="fit-pill ok"${titleAttr}>✓ ${escapeHtml(pc.short_name)}</span>`);
      } else if (pc.fit_mode === "diagonal_45" || pc.fits_diagonal) {
        pills.push(
          `<span class="fit-pill diag"${titleAttr}>↻ ${escapeHtml(pc.short_name)} · ${escapeHtml(t("v25_printer_diag_45"))}</span>`
        );
      } else {
        pills.push(`<span class="fit-pill no"${titleAttr}>✕ ${escapeHtml(pc.short_name)}</span>`);
      }
      if (pc.dual_nozzle_x_mm > 0 || pc.id === "bambu_h2d_x2d") {
        const dualOk = pc.fits_dual_material !== undefined ? Boolean(pc.fits_dual_material) : Boolean(pc.fits);
        pills.push(
          `<span class="fit-pill ${dualOk ? "dual" : "no"}"${titleAttr}>${dualOk ? "✓" : "✕"} ${escapeHtml(pc.short_name)} · ${escapeHtml(t("v25_printer_dual_nozzle"))}</span>`
        );
      }
    }
    pBox.innerHTML = pills.join("");
  }

  const vpStatus = document.getElementById("inspector-visual-pack-status");
  if (vpStatus && vpStatus.dataset.modelId !== String(m.id)) {
    vpStatus.hidden = true;
    vpStatus.textContent = "";
    vpStatus.dataset.modelId = String(m.id);
  }
  refreshInspectorBom(m.id);

  // Parametric CAD Section
  const paramSec = document.getElementById("inspector-parametric-section");
  const paramBox = document.getElementById("inspector-parametric-inputs");
  const paramEdWrap = document.getElementById("parametric-editor-wrap");
  const paramErrBox = document.getElementById("parametric-error-box");
  const paramDirty = document.getElementById("param-editor-dirty");
  const paramsList = normalizeParametricEntries(m);
  if (paramEdWrap && paramEdWrap.dataset.modelId !== String(m.id)) {
    paramEdWrap.hidden = true;
    paramEdWrap.dataset.modelId = String(m.id);
    if (paramErrBox) {
      paramErrBox.hidden = true;
      paramErrBox.textContent = "";
    }
    if (paramDirty) paramDirty.hidden = true;
  }
  if (paramSec && paramBox) {
    if (paramsList.length > 0 || m.ext === ".pycad" || m.ext === ".scad") {
      paramSec.hidden = false;
      paramBox.innerHTML = paramsList
        .map((p) => {
          if (p.type === "boolean") {
            return `
              <div class="param-field-row">
                <label>${escapeHtml(p.name)}</label>
                <input type="checkbox" class="param-input" data-param-name="${escapeHtml(p.name)}" data-param-type="boolean" ${p.value ? "checked" : ""} />
              </div>`;
          }
          if (p.type === "number") {
            return `
              <div class="param-field-row">
                <label>${escapeHtml(p.name)}</label>
                <input type="number" step="any" class="input-ctrl param-input" data-param-name="${escapeHtml(p.name)}" data-param-type="number" value="${escapeHtml(p.value)}" />
              </div>`;
          }
          return `
            <div class="param-field-row">
              <label>${escapeHtml(p.name)}</label>
              <input type="text" class="input-ctrl param-input" data-param-name="${escapeHtml(p.name)}" data-param-type="string" value="${escapeHtml(p.value)}" />
            </div>`;
        })
        .join("");
    } else {
      paramSec.hidden = true;
      paramBox.innerHTML = "";
    }
  }

  // 3MF / AMS Filaments Section
  const s3Sec = document.getElementById("inspector-3mf-section");
  const s3Box = document.getElementById("inspector-3mf-content");
  const s3 = m.extra_meta?.slicer_3mf;
  if (s3Sec && s3Box) {
    if (s3 && typeof s3 === "object") {
      s3Sec.hidden = false;
      const plates = s3.plate_count ?? s3.plates_count ?? (Array.isArray(s3.plates) ? s3.plates.length : null);
      const pTime = s3.print_time ?? s3.estimated_time ?? s3.time_str ?? null;
      const pWeight = s3.total_weight_g ?? s3.filament_weight_g ?? s3.weight_g ?? null;
      const metaRows = [];
      if (plates !== null && plates !== undefined) {
        metaRows.push(`<div><strong>${escapeHtml(t("insp_3mf_plates"))}:</strong> ${escapeHtml(plates)}</div>`);
      }
      if (pTime) {
        metaRows.push(`<div><strong>${escapeHtml(t("insp_3mf_time"))}:</strong> ${escapeHtml(pTime)}</div>`);
      }
      if (pWeight) {
        metaRows.push(`<div><strong>${escapeHtml(t("insp_3mf_weight"))}:</strong> ${escapeHtml(pWeight)} g</div>`);
      }
      const filaments = s3.filaments || s3.ams_filaments || [];
      const pillsHtml = filaments
        .map((f) => {
          const rawCol = typeof f === "string" ? f : f.color || f.hex || "";
          const cleaned = String(rawCol).trim().replace(/^#/, "");
          const hasHex = /^[0-9a-fA-F]{6}/.test(cleaned);
          const hex = hasHex ? `#${cleaned.slice(0, 6)}` : "";
          const bgStyle = hex ? `background:${escapeHtml(hex)};color:${contrastColorForHex(hex)};` : "background:var(--accent-glow);color:var(--text-primary);";
          const lbl =
            typeof f === "string"
              ? hex || rawCol
              : [f.type || f.material || "PLA", f.weight_g ? `${f.weight_g}g` : ""].filter(Boolean).join(" · ") || hex || "PLA";
          return `<span class="filament-pill" style="${bgStyle}">${escapeHtml(lbl)}</span>`;
        })
        .join("");
      s3Box.innerHTML =
        metaRows.join("") + (pillsHtml ? `<div class="filament-pills-wrap">${pillsHtml}</div>` : "");
    } else {
      s3Sec.hidden = true;
      s3Box.innerHTML = "";
    }
  }

  renderInspectorParts();

  const aiBox = document.getElementById("inspector-ai-summary");
  if (aiBox) {
    const shapeTxt = state.lang === "en" ? m.extra_meta?.ai_shape_en : m.extra_meta?.ai_shape_fr;
    if (shapeTxt) {
      aiBox.hidden = false;
      aiBox.textContent = `✨ ${shapeTxt} (${m.extra_meta?.ai_provider || "IA"})`;
    } else {
      aiBox.hidden = true;
    }
  }

  const themeSel = document.getElementById("insp-theme");
  if (!Array.from(themeSel.options).some((o) => o.value === m.theme)) {
    const opt = document.createElement("option");
    opt.value = m.theme;
    opt.textContent = translateTheme(m.theme);
    themeSel.appendChild(opt);
  }
  themeSel.value = m.theme;
  document.getElementById("insp-project").value = m.project_name || "";
  document.getElementById("insp-notes").value = m.notes || "";

  document.getElementById("inspector-tags").innerHTML = (m.tags || [])
    .map(
      (tg) => `
      <span class="tag-chip">
        #${escapeHtml(translateTag(tg.name))}
        <button data-remove-tag="${escapeHtml(tg.name)}" aria-label="${escapeHtml(tg.name)}">✕</button>
      </span>`
    )
    .join("");

  const extras = [`<div><strong>${escapeHtml(t("insp_path"))}:</strong> <span class="mono-path">${escapeHtml(m.path)}</span></div>`];
  for (const [k, v] of Object.entries(m.extra_meta || {})) {
    if (k === "parse_error" || k === "export_error" || k === "parameters" || k === "slicer_3mf") continue;
    const valStr = typeof v === "object" ? JSON.stringify(v) : String(v);
    extras.push(`<div><strong>${escapeHtml(k)}:</strong> ${escapeHtml(valStr.slice(0, 140))}</div>`);
  }
  document.getElementById("inspector-extra").innerHTML = extras.join("");
}

function closeViewer() {
  viewerLoadGeneration += 1;
  inspectorLoadGen += 1;
  viewerAbortController?.abort();
  bomAbortController?.abort();
  viewerAbortController = null;
  bomAbortController = null;
  resetParametricEditorState();
  clearStaleInspectorPanels();

  if (viewer) {
    viewer.setLayFlatMode(false);
    viewer.setMeasureMode(false);
    viewer.clearModel();
    viewer.stop();
  }
  state.activeModel = null;
  closeModalA11y("viewer-modal");
}

/* ---------- Side-by-Side 3D Comparison Modal ---------- */
function renderCompareDiffStrip(mA, mB) {
  const strip = document.getElementById("compare-diff-strip");
  if (!strip || !mA || !mB) return;

  const dx = ((mB.dim_x || 0) - (mA.dim_x || 0)).toFixed(1);
  const dy = ((mB.dim_y || 0) - (mA.dim_y || 0)).toFixed(1);
  const dz = ((mB.dim_z || 0) - (mA.dim_z || 0)).toFixed(1);
  const sign = (v) => (Number(v) > 0 ? `+${v}` : String(v));

  const volA = Number(mA.volume_cm3 || 0);
  const volB = Number(mB.volume_cm3 || 0);
  const dVol = (volB - volA).toFixed(2);
  const dPla = ((volB - volA) * 1.24).toFixed(1);

  const fA = Number(mA.face_count || mA.vertex_count || 0);
  const fB = Number(mB.face_count || mB.vertex_count || 0);
  const dFaces = fB - fA;

  const tierA = t(`tier_${mA.storage_tier || "local"}`);
  const tierB = t(`tier_${mB.storage_tier || "local"}`);

  strip.innerHTML = `
    <div class="diff-metric-card">
      <div class="k">${escapeHtml(t("compare_diff_dims"))}</div>
      <div class="v">A: ${escapeHtml(formatDims(mA))} · B: ${escapeHtml(formatDims(mB))}</div>
      <div class="sub">ΔX ${sign(dx)} · ΔY ${sign(dy)} · ΔZ ${sign(dz)} mm</div>
    </div>
    <div class="diff-metric-card">
      <div class="k">${escapeHtml(t("compare_diff_vol"))}</div>
      <div class="v">A: ${volA.toFixed(2)} cm³ · B: ${volB.toFixed(2)} cm³</div>
      <div class="sub">Δ ${sign(dVol)} cm³ (${sign(dPla)} g PLA)</div>
    </div>
    <div class="diff-metric-card">
      <div class="k">${escapeHtml(t("compare_diff_faces"))}</div>
      <div class="v">A: ${formatNumber(fA)} · B: ${formatNumber(fB)}</div>
      <div class="sub">Δ ${dFaces > 0 ? "+" : ""}${formatNumber(dFaces)}</div>
    </div>
    <div class="diff-metric-card">
      <div class="k">${escapeHtml(t("compare_diff_storage"))}</div>
      <div class="v">A: [${escapeHtml(tierA)}] ${formatBytes(mA.size_bytes)} · B: [${escapeHtml(tierB)}] ${formatBytes(mB.size_bytes)}</div>
      <div class="sub">A: ${escapeHtml(mA.mtime_iso || "—")} · B: ${escapeHtml(mB.mtime_iso || "—")}</div>
    </div>
  `;
}

async function openCompareModal(idA, idB) {
  closeCompareModal();
  const gen = ++compareLoadGen;
  compareAbortController = new AbortController();
  const reqOpts = { signal: compareAbortController.signal };

  const modal = document.getElementById("compare-modal");
  openModalA11y("compare-modal");

  const syncChk = document.getElementById("chk-compare-sync");
  if (syncChk) syncChk.checked = true;
  const ghostBtn = document.getElementById("btn-compare-ghost");
  if (ghostBtn) {
    ghostBtn.classList.remove("active");
    ghostBtn.setAttribute("aria-pressed", "false");
  }
  compareGhostActive = false;

  compareViewerA = new Studio3DViewer(document.getElementById("compare-canvas-a"), { theme: state.uiTheme });
  compareViewerB = new Studio3DViewer(document.getElementById("compare-canvas-b"), { theme: state.uiTheme });
  compareViewerA.start();
  compareViewerB.start();

  try {
    const [mA, mB] = await Promise.all([api.getModel(idA, reqOpts), api.getModel(idB, reqOpts)]);
    if (gen !== compareLoadGen || modal.hidden) return;
    compareModels = [mA, mB];

    document.getElementById("compare-title-a").textContent = mA.filename;
    document.getElementById("compare-sub-a").textContent = `${mA.format_label} · ${mA.drive} · ${formatBytes(mA.size_bytes)}`;
    document.getElementById("compare-title-b").textContent = mB.filename;
    document.getElementById("compare-sub-b").textContent = `${mB.format_label} · ${mB.drive} · ${formatBytes(mB.size_bytes)}`;
    renderCompareDiffStrip(mA, mB);

    const [resA, resB] = await Promise.all([compareViewerA.loadModel(mA), compareViewerB.loadModel(mB)]);
    if (gen !== compareLoadGen || modal.hidden || resA?.cancelled || resB?.cancelled) return;
    if (compareViewerA && compareViewerB) {
      compareViewerA.syncCameraTo(compareViewerB, true);
      compareViewerB.syncCameraTo(compareViewerA, true);
    }
  } catch (err) {
    if (!isAbortError(err) && gen === compareLoadGen) {
      showToast(err.message);
    }
  }
}

function closeCompareModal() {
  compareLoadGen += 1;
  compareAbortController?.abort();
  compareAbortController = null;
  closeModalA11y("compare-modal");
  if (compareViewerA) {
    compareViewerA.dispose();
    compareViewerA = null;
  }
  if (compareViewerB) {
    compareViewerB.dispose();
    compareViewerB = null;
  }
  compareModels = [null, null];
  compareGhostActive = false;
}

/* ---------- Command Palette (Ctrl+P) ---------- */
function buildCommandPaletteItems() {
  const items = [];
  const add = (label, categoryKey, run) => items.push({ label, category: t(categoryKey), run });

  add(`◈ ${t("nav_dashboard")}`, "cmd_cat_view", () => {
    clearAllModelFilters();
    state.view = "dashboard";
    refreshCurrentView();
  });
  add(`⬡ ${t("nav_models")}`, "cmd_cat_view", () => {
    clearAllModelFilters();
    state.view = "models";
    refreshCurrentView();
  });
  add(`◫ ${t("nav_projects")}`, "cmd_cat_view", () => {
    clearAllModelFilters();
    state.view = "projects";
    refreshCurrentView();
  });
  add(`★ ${t("nav_favorites")}`, "cmd_cat_view", () => {
    clearAllModelFilters();
    state.view = "favorites";
    refreshCurrentView();
  });
  add(`⧉ ${t("nav_duplicates")}`, "cmd_cat_view", () => {
    clearAllModelFilters();
    state.view = "duplicates";
    refreshCurrentView();
  });
  add(t("btn_toggle_folders"), "cmd_cat_view", () => {
    state.view = "models";
    state.showFolders = !state.showFolders;
    refreshCurrentView();
  });

  for (const sv of state.smartViews) {
    add(`${sv.icon || "📌"} ${getSmartViewLabel(sv)}`, "cmd_cat_smart", () => applySmartView(sv));
  }

  for (const p of getAllPrinterSpecs()) {
    add(`🖨️ ${p.name}`, "cmd_cat_plate", () => {
      state.view = "models";
      state.plate_mm = p.plate_value;
      refreshCurrentView();
    });
  }

  add(t("btn_scan_drives"), "cmd_cat_action", () => openScanModal());
  add(t("draco_modal_title"), "cmd_cat_action", () => openDracoModal());
  add(`🔄 ${t("cmd_reconcile_nas")}`, "cmd_cat_action", async () => {
    const res = await api.reconcileLibrary();
    showToast(
      t("toast_reconciled", {
        missing: res.marked_missing ?? res.missing ?? 0,
        restored: res.restored ?? res.relocated ?? 0,
      })
    );
    refreshCurrentView();
  });
  add(t("btn_open_ai"), "cmd_cat_action", () => openAiModal());
  add(`⚙️ ${t("rules_title")}`, "cmd_cat_action", () => openRulesModal());
  add(`+ ${t("col_title")}`, "cmd_cat_action", () => {
    document.getElementById("col-name-input").value = "";
    document.getElementById("collection-modal").hidden = false;
  });

  add(`🌐 ${t("cmd_toggle_lang")}`, "cmd_cat_pref", () => {
    state.lang = state.lang === "fr" ? "en" : "fr";
    refreshCurrentView();
  });
  add(`◐ ${t("cmd_toggle_theme")}`, "cmd_cat_pref", () => {
    state.uiTheme = state.uiTheme === "dark" ? "light" : "dark";
    applyVisualPreferences();
    syncPersistedState();
  });
  add(`▤ ${t("cmd_toggle_layout")}`, "cmd_cat_pref", () => {
    state.layout = state.layout === "grid" ? "list" : "grid";
    refreshCurrentView();
  });

  return items;
}

function renderCommandPaletteList() {
  const q = (document.getElementById("cmd-palette-input")?.value || "").trim().toLowerCase();
  const all = buildCommandPaletteItems();
  state.cmdItems = q
    ? all.filter((it) => it.label.toLowerCase().includes(q) || it.category.toLowerCase().includes(q))
    : all;
  if (state.cmdActiveIndex >= state.cmdItems.length) state.cmdActiveIndex = 0;

  const box = document.getElementById("cmd-palette-list");
  if (!box) return;
  if (state.cmdItems.length === 0) {
    box.innerHTML = `<div class="muted" style="padding:12px;">${escapeHtml(t("cmd_palette_empty"))}</div>`;
    return;
  }
  box.innerHTML = state.cmdItems
    .map(
      (it, idx) => `
      <button class="cmd-item ${idx === state.cmdActiveIndex ? "active" : ""}" data-cmd-idx="${idx}" role="option" aria-selected="${idx === state.cmdActiveIndex}">
        <span>${escapeHtml(it.label)}</span>
        <span class="cmd-item-cat">${escapeHtml(it.category)}</span>
      </button>`
    )
    .join("");
  box.querySelector(".cmd-item.active")?.scrollIntoView({ block: "nearest" });
}

function openCommandPalette() {
  const modal = document.getElementById("cmd-palette-modal");
  if (!modal) return;
  openModalA11y("cmd-palette-modal");
  const inp = document.getElementById("cmd-palette-input");
  inp.value = "";
  state.cmdActiveIndex = 0;
  renderCommandPaletteList();
  inp.focus();
}

function closeCommandPalette() {
  closeModalA11y("cmd-palette-modal");
}

function applySmartView(sv) {
  let f = sv.filters || {};
  if (typeof f === "string") {
    try {
      f = JSON.parse(f);
    } catch {
      f = {};
    }
  }
  clearAllModelFilters();
  state.activeSmartViewId = String(sv.id);
  if (f.q) state.q = String(f.q);
  if (f.theme) state.theme = String(f.theme);
  if (f.project) state.project = String(f.project);
  if (f.drive) state.drive = String(f.drive);
  if (f.folder_prefix) state.folder_prefix = String(f.folder_prefix);
  if (f.ext) state.ext = String(f.ext);
  if (f.collection_id) state.collection_id = String(f.collection_id);
  if (f.plate_mm) state.plate_mm = String(f.plate_mm);
  if (f.max_dim_mm && Array.isArray(f.max_dim_mm)) state.plate_mm = f.max_dim_mm.join("x");
  if (f.min_max_dim_mm) state.min_max_dim_mm = String(f.min_max_dim_mm);
  if (f.recent_days) state.recent_days = String(f.recent_days);
  if (f.offline_only) state.offline_only = true;
  if (f.watertight_only) state.watertight_only = true;
  if (f.sort) state.sort = String(f.sort);

  if (f.favorites_only) {
    state.view = "favorites";
  } else if (f.duplicates_only) {
    state.view = "duplicates";
  } else {
    state.view = "models";
  }
  refreshCurrentView();
}

/* ---------- Multi-Drive Scan & Watcher Modal ---------- */
async function loadWatchedFoldersUI() {
  const listEl = document.getElementById("watcher-folders-list");
  if (!listEl) return;
  try {
    const res = await api.getWatcher();
    const folders = res.folders || res.watched_folders || (Array.isArray(res) ? res : []);
    if (!folders.length) {
      listEl.innerHTML = `<span class="muted" style="font-size:12px;">${escapeHtml(t("watcher_empty"))}</span>`;
      return;
    }
    listEl.innerHTML = folders
      .map(
        (w) => `
        <span class="tag-chip">
          👁 <span class="mono-path">${escapeHtml(w.path || w)}</span>
          ${w.id !== undefined ? `<button data-del-watcher="${w.id}" aria-label="Remove watcher">✕</button>` : ""}
        </span>`
      )
      .join("");
  } catch {
    listEl.innerHTML = `<span class="muted" style="font-size:12px;">${escapeHtml(t("watcher_empty"))}</span>`;
  }
}

async function openScanModal() {
  document.getElementById("scan-modal").hidden = false;
  const drvRes = await api.getDrives();
  state.drives = drvRes.drives || [];
  document.getElementById("scan-drives-grid").innerHTML = state.drives
    .map((d) => {
      const tr = d.tier || "local";
      const icon = tr === "nas" ? "🛡️" : tr === "cloud" ? "☁️" : tr === "removable" ? "🔌" : "💻";
      return `
      <div class="drive-card">
        <div class="drive-card-top">
          <label style="cursor:pointer;display:flex;align-items:center;gap:5px;">
            <input type="checkbox" class="scan-drive-chk" value="${escapeHtml(d.root)}" ${d.accessible ? "checked" : ""} />
            <span>${icon} ${escapeHtml(d.drive)}</span>
          </label>
          <select class="select-ctrl drive-tier-sel" data-tier-prefix="${escapeHtml(d.root)}" style="padding:2px 5px;font-size:11px;" aria-label="Storage tier ${escapeHtml(d.drive)}">
            <option value="local" ${tr === "local" ? "selected" : ""}>${escapeHtml(t("tier_local"))}</option>
            <option value="nas" ${tr === "nas" ? "selected" : ""}>${escapeHtml(t("tier_nas"))}</option>
            <option value="cloud" ${tr === "cloud" ? "selected" : ""}>${escapeHtml(t("tier_cloud"))}</option>
            <option value="removable" ${tr === "removable" ? "selected" : ""}>${escapeHtml(t("tier_removable"))}</option>
          </select>
        </div>
        <div style="font-size:11.5px;color:var(--text-secondary);">
          ${d.accessible ? escapeHtml(t("drive_free_of", { free: formatBytes(d.free_bytes), total: formatBytes(d.total_bytes) })) : escapeHtml(t("drive_limited"))}
          ${d.remote_share ? ` · <span class="mono-path">${escapeHtml(d.remote_share)}</span>` : ""}
        </div>
      </div>`;
    })
    .join("");

  await Promise.all([loadFolderBrowser(""), loadWatchedFoldersUI()]);

  try {
    const st = await api.getScanStatus();
    const isPaused = st.status === "paused" || Boolean(st.paused);
    if (st.status === "scanning" || st.status === "cancelling" || isPaused) {
      state.scanPaused = isPaused;
      document.getElementById("scan-progress-box").hidden = false;
      document.getElementById("scan-status-label").textContent =
        st.status === "cancelling"
          ? t("scan_cancelling")
          : isPaused
            ? t("scan_paused")
            : t("scan_running");
      setCancelButtonsState(st.status === "cancelling");
      setPauseButtonState(isPaused, st.status === "cancelling");
      updateScanPhaseStepper(st);
      if (!state.scanTimer) pollScanStatus();
    }
  } catch {
    // ignore
  }
}

async function refreshGpuSettingsPanel() {
  try {
    const inv = await api.getGpuStatus();
    const sumEl = document.getElementById("gpu-inventory-summary");
    const rSel = document.getElementById("gpu-renderer-select");
    const aSel = document.getElementById("gpu-adapter-select");
    const aiSel = document.getElementById("gpu-ai-device-select");
    const pillEl = document.getElementById("ai-studio-gpu-pill");
    const actR = inv.active_renderer || {};
    const actAi = inv.active_ai || {};
    const agyTag = inv.ai_studio?.agy_cli_available ? " · agy CLI ✓" : "";
    const summaryText = `3D: ${actR.adapter_name || "CPU"} (${actR.api || "CPU"}) · IA: ${actAi.label || "CPU"}${inv.ffdnet?.available ? " · FFDNet ✓" : ""}${agyTag}`;
    if (sumEl) sumEl.textContent = summaryText;
    if (pillEl) pillEl.textContent = `⚡ ${actR.adapter_name || "CPU"} (${actR.api || "CPU"}) · ${actAi.mode === "directml" ? "DirectML" : (actAi.mode || "CPU").toUpperCase()}${agyTag}`;
    if (rSel && inv.config?.renderer_backend) rSel.value = inv.config.renderer_backend;
    if (aiSel && inv.config?.ai_device) aiSel.value = inv.config.ai_device;
    if (aSel) {
      const hw = inv.hardware_gpus || [];
      const cur = inv.config?.preferred_adapter || "auto";
      aSel.innerHTML =
        `<option value="auto">${escapeHtml(t("gpu_opt_auto"))}</option>` +
        hw.map((g) => `<option value="${escapeHtml(g.name)}">${escapeHtml(g.name)} (${escapeHtml(g.adapter_type)})</option>`).join("");
      aSel.value = cur;
      if (aSel.value !== cur) aSel.value = "auto";
    }
  } catch {
    // non-fatal
  }
}

async function openAiModal() {
  document.getElementById("ai-modal").hidden = false;
  const cfg = await api.getAiConfig();
  const sel = document.getElementById("ai-provider-select");
  sel.innerHTML = (cfg.providers || [])
    .map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(state.lang === "en" ? p.label_en : p.label_fr)}</option>`)
    .join("");
  sel.value = cfg.provider || "free_geometry";
  document.getElementById("ai-model-input").value = cfg.model || "";
  document.getElementById("ai-apikey-input").value = cfg.api_key_masked || "";
  document.getElementById("ai-baseurl-input").value = cfg.base_url || "";
  const imgModelInp = document.getElementById("ai-image-model-input");
  if (imgModelInp) imgModelInp.value = cfg.image_model || "gemini-2.5-flash-image";
  const localAgentInp = document.getElementById("ai-local-agent-url");
  if (localAgentInp) localAgentInp.value = cfg.local_agent_url || "http://127.0.0.1:7860";
  sel._providers = cfg.providers || [];
  refreshOllamaStatusBadge();
  refreshGpuSettingsPanel();
}

async function loadFolderBrowser(path) {
  state.browsePath = path;
  const res = await api.browseDir(path);
  const input = document.getElementById("scan-custom-path");
  if (path) input.value = path;
  const list = document.getElementById("folder-browser-list");
  list.innerHTML =
    (res.directories || [])
      .map(
        (d) => `
      <button class="folder-item" data-browse-dir="${escapeHtml(d.path)}">
        <span>📁 ${escapeHtml(d.name)}</span>
        <span class="muted">${escapeHtml(t("scan_open_dir"))}</span>
      </button>`
      )
      .join("") || `<div class="muted" style="padding:10px;">${escapeHtml(t("scan_no_subdir"))}</div>`;
}

function formatEta(etaSec) {
  if (etaSec === null || etaSec === undefined) return "";
  const num = Number(etaSec);
  if (!Number.isFinite(num) || num < 0) return "";
  const totalSec = Math.max(0, Math.round(num));
  if (totalSec < 60) return `~${totalSec}s`;
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;
  if (mins < 60) return `~${mins}m ${secs}s`;
  const hrs = Math.floor(mins / 60);
  const remMins = mins % 60;
  return `~${hrs}h ${remMins}m`;
}

function updateScanPhaseStepper(st) {
  const stepper = document.getElementById("scan-phase-stepper");
  if (!stepper) return;
  const isPaused = st.status === "paused" || Boolean(st.paused);
  let phaseIdx = 0;
  if (st.status === "completed") {
    phaseIdx = 4;
  } else if (Number(st.phase_index) > 0) {
    phaseIdx = Number(st.phase_index);
  } else if (st.phase === "walking") {
    phaseIdx = 1;
  } else if (st.phase === "indexing") {
    phaseIdx = 2;
  } else if (st.phase === "deduplicating") {
    phaseIdx = 3;
  } else if (st.status === "scanning" || isPaused) {
    phaseIdx = 1;
  }

  stepper.querySelectorAll(".phase-step[data-phase]").forEach((el) => {
    const idx = Number(el.dataset.phase);
    el.classList.toggle("done", phaseIdx > idx);
    el.classList.toggle("active", phaseIdx === idx && !isPaused);
    el.classList.toggle("paused", phaseIdx === idx && isPaused);
  });
}

function setPauseButtonState(paused, disabled = false) {
  const btn = document.getElementById("btn-scan-pause");
  if (!btn) return;
  btn.disabled = Boolean(disabled);
  btn.textContent = paused ? t("scan_resume") : t("scan_pause");
}

function setCancelButtonsState(cancelling) {
  for (const id of ["btn-scan-cancel", "btn-banner-scan-cancel"]) {
    const btn = document.getElementById(id);
    if (!btn) continue;
    btn.disabled = Boolean(cancelling);
    btn.textContent = cancelling ? t("scan_cancel_busy") : t("scan_cancel");
  }
}

async function handleTogglePauseScan() {
  const btn = document.getElementById("btn-scan-pause");
  if (btn) btn.disabled = true;
  try {
    if (state.scanPaused) {
      await api.resumeScan();
      state.scanPaused = false;
      document.getElementById("scan-status-label").textContent = t("scan_running");
    } else {
      await api.pauseScan();
      state.scanPaused = true;
      document.getElementById("scan-status-label").textContent = t("scan_paused");
    }
    setPauseButtonState(state.scanPaused, false);
  } catch {
    setPauseButtonState(state.scanPaused, false);
  }
  if (!state.scanTimer) pollScanStatus();
}

async function handleCancelScan() {
  setCancelButtonsState(true);
  setPauseButtonState(state.scanPaused, true);
  document.getElementById("scan-status-label").textContent = t("scan_cancelling");
  try {
    await api.cancelScan();
  } catch {
    // ignore transient cancel errors; poll loop will reconcile
  }
  if (!state.scanTimer) pollScanStatus();
}

async function triggerScan(payload) {
  state.scanPaused = false;
  state.lastScanStreamCount = 0;
  state.lastScanStreamRefreshAt = Date.now();
  document.getElementById("scan-progress-box").hidden = false;
  document.getElementById("scan-status-label").textContent = t("scan_running");
  setCancelButtonsState(false);
  setPauseButtonState(false, false);
  const initialPhase = payload?.dedup_only
    ? { status: "scanning", phase: "deduplicating", phase_index: 3 }
    : { status: "scanning", phase: "walking", phase_index: 1 };
  updateScanPhaseStepper(initialPhase);
  await api.startScan(payload);
  pollScanStatus();
}

function pollScanStatus() {
  if (state.scanTimer) clearInterval(state.scanTimer);
  const liveBanner = document.getElementById("live-scan-banner");
  const liveBannerText = document.getElementById("live-scan-banner-text");
  state.scanTimer = setInterval(async () => {
    try {
      const st = await api.getScanStatus();
      const isPaused = st.status === "paused" || Boolean(st.paused);
      const isActive = st.status === "scanning" || st.status === "cancelling" || isPaused;
      state.scanPaused = isPaused;
      state.thumbQueuePending = Number(st.thumb_queue_pending || 0);

      const activeText = st.current_drive
        ? t("scan_active_drive", {
            idx: st.current_drive_index || 1,
            total: st.total_roots || 1,
            drive: st.current_drive,
            tier: t(`tier_${st.current_drive_tier || "local"}`),
          })
        : "";
      const clockText = st.started_at_iso
        ? t("scan_clock_info", { started: st.started_at_iso, elapsed: st.elapsed_sec || 0 })
        : "";
      const activeRow = document.getElementById("scan-active-drive-row");
      if (activeRow) activeRow.textContent = [activeText, clockText].filter(Boolean).join(" · ");

      updateScanPhaseStepper(st);

      const processed = Number(st.processed_3d || 0);
      const totalToProcess = Number(st.total_to_process || 0);
      const dedupProcessed = Number(st.dedup_processed || 0);
      const dedupTotal = Number(st.dedup_total || 0);
      const isDedupPhase = st.phase === "deduplicating" && dedupTotal > 0;
      const etaStr = formatEta(st.eta_sec);
      const mps = Number(st.models_per_sec || 0);
      const mpsSuffix =
        (st.phase === "indexing" || isDedupPhase) && mps > 0 ? ` · ${mps.toFixed(1)} mod/s` : "";
      const etaEl = document.getElementById("scan-eta-counter");
      if (etaEl) {
        if (isDedupPhase) {
          etaEl.hidden = false;
          etaEl.textContent =
            t("v252_dup_phase3_progress", { processed: dedupProcessed, total: dedupTotal }) +
            mpsSuffix +
            (etaStr ? ` · ETA ${etaStr}` : "");
        } else if (totalToProcess > 0) {
          etaEl.hidden = false;
          etaEl.textContent =
            (etaStr
              ? t("scan_processed_eta", { processed, total: totalToProcess, eta: etaStr })
              : t("scan_processed_only", { processed, total: totalToProcess })) + mpsSuffix;
        } else {
          etaEl.hidden = true;
          etaEl.textContent = "";
        }
      }

      const thumbBadgeEl = document.getElementById("scan-thumb-queue-badge");
      if (thumbBadgeEl) {
        if (state.thumbQueuePending > 0) {
          thumbBadgeEl.hidden = false;
          thumbBadgeEl.textContent = t("scan_thumbs_pending", { n: state.thumbQueuePending });
        } else {
          thumbBadgeEl.hidden = true;
          thumbBadgeEl.textContent = "";
        }
      }

      if (isActive) {
        document.getElementById("scan-status-label").textContent =
          st.status === "cancelling"
            ? t("scan_cancelling")
            : isPaused
              ? t("scan_paused")
              : t("scan_running");
        setCancelButtonsState(st.status === "cancelling");
        setPauseButtonState(isPaused, st.status === "cancelling");
      }

      if (liveBanner) {
        if (isActive) {
          liveBanner.hidden = false;
          const prefix = st.status === "cancelling" ? "⏹" : isPaused ? "⏸" : "🔄";
          const statusPart =
            st.status === "cancelling"
              ? t("scan_cancelling")
              : isPaused
                ? t("scan_paused")
                : activeText;
          const bannerMsg = isDedupPhase
            ? `${prefix} ${t("v252_dup_phase3_progress", { processed: dedupProcessed, total: dedupTotal })}${mpsSuffix}${etaStr ? ` · ETA ${etaStr}` : ""}`
            : `${prefix} ${statusPart} · ${clockText} · ${st.matched_3d} 3D${etaStr ? ` · ETA ${etaStr}` : ""}`;
          if (liveBannerText) liveBannerText.textContent = bannerMsg;
          else liveBanner.textContent = bannerMsg;
        } else {
          liveBanner.hidden = true;
        }
      }

      const perDriveBox = document.getElementById("scan-per-drive-list");
      if (perDriveBox) {
        perDriveBox.innerHTML = (st.per_drive || [])
          .map((d) => {
            const icon =
              d.status === "completed"
                ? "✓"
                : d.status === "scanning"
                  ? "🔄"
                  : d.status === "cancelled"
                    ? "✕"
                    : "⏳";
            return `<span class="tag-chip">${icon} ${escapeHtml(d.drive_label)} (${d.matched_3d} 3D · ${d.elapsed_sec}s)</span>`;
          })
          .join("");
      }

      document.getElementById("scan-telemetry").textContent = t("scan_telemetry", {
        dirs: st.scanned_dirs,
        files: st.scanned_files,
        fps: st.files_per_sec,
        matched: st.matched_3d,
        new_n: st.indexed_new,
        skipped: st.skipped_unchanged,
      });
      const pct =
        st.status === "completed"
          ? 100
          : isDedupPhase
            ? Math.min(99, Math.max(2, Math.round((dedupProcessed / dedupTotal) * 100)))
            : totalToProcess > 0
              ? Math.min(98, Math.max(5, Math.round((processed / totalToProcess) * 100)))
              : Math.min(92, Math.max(18, (st.indexed_new + st.skipped_unchanged) * 5));
      document.getElementById("scan-progress-fill").style.width = `${pct}%`;
      document.getElementById("scan-recent-list").innerHTML = (st.recent_discoveries || [])
        .map((r) => `<span class="tag-chip">${escapeHtml(r.filename)} → ${escapeHtml(translateTheme(r.theme))}</span>`)
        .join("");

      const streamedCount = Number(st.indexed_new || 0) + Number(st.updated || 0);
      const nowMs = Date.now();
      if (
        isActive &&
        !isPaused &&
        streamedCount > state.lastScanStreamCount &&
        nowMs - state.lastScanStreamRefreshAt >= 5000
      ) {
        state.lastScanStreamCount = streamedCount;
        state.lastScanStreamRefreshAt = nowMs;
        refreshCurrentView({ preserveViewer: true, preserveScroll: true }).catch(() => {});
      }

      if (st.status === "completed" || st.status === "cancelled" || st.status === "failed") {
        clearInterval(state.scanTimer);
        state.scanTimer = null;
        state.scanPaused = false;
        setCancelButtonsState(false);
        setPauseButtonState(false, true);
        if (liveBanner) liveBanner.hidden = true;
        if (st.status === "failed") {
          const errDetail = st.error || st.last_error || "";
          const failMsg = errDetail
            ? t("scan_failed_detail", { err: errDetail })
            : t("scan_failed");
          document.getElementById("scan-status-label").textContent = failMsg;
          showToast(failMsg, { error: true });
        } else {
          document.getElementById("scan-status-label").textContent =
            st.status === "completed" ? t("scan_done", { n: st.matched_3d }) : t("scan_cancelled");
          showToast(
            st.status === "completed"
              ? t("toast_scan_done", { n: st.matched_3d })
              : t("toast_scan_cancelled")
          );
        }
        await refreshCurrentView({ preserveViewer: true, preserveScroll: true });
      }
    } catch {
      clearInterval(state.scanTimer);
      state.scanTimer = null;
    }
  }, 350);
}

/* ---------- Rules & Organizer Modals ---------- */
async function openRulesModal() {
  document.getElementById("rules-modal").hidden = false;
  const res = await api.getRules();
  const list = document.getElementById("rules-list");
  list.innerHTML =
    (res.rules || [])
      .map(
        (r) => `
      <div class="rule-row">
        <span><strong>${escapeHtml(r.pattern_type)}</strong>: <code>${escapeHtml(r.pattern)}</code> → ${escapeHtml(translateTheme(r.target_theme))}</span>
        <button class="btn-danger-sm" data-del-rule="${r.id}">${escapeHtml(t("rule_delete"))}</button>
      </div>`
      )
      .join("") || `<p class="muted">${escapeHtml(t("rule_empty"))}</p>`;
}

function openOrganizeModal() {
  document.getElementById("organize-modal").hidden = false;
  document.getElementById("org-preview-list").innerHTML = `<p class="muted">${escapeHtml(t("org_hint", { n: state.selectedIds.size }))}</p>`;
  document.getElementById("btn-org-execute").disabled = true;
}

/* ---------- Event Wiring ---------- */
function bindEvents() {
  document.getElementById("btn-open-sidebar").addEventListener("click", openMobileSidebar);
  document.getElementById("btn-close-sidebar").addEventListener("click", () => closeMobileSidebar(true));
  document.getElementById("sidebar-backdrop").addEventListener("click", () => closeMobileSidebar(true));
  mobileSidebarMql?.addEventListener?.("change", syncMobileSidebarInert);
  syncMobileSidebarInert();

  const sidebarEl = document.querySelector('[data-zone="sidebar"]');
  sidebarEl.addEventListener("click", async (e) => {
    const delSv = e.target.closest("[data-del-smart-view]");
    if (delSv) {
      e.stopPropagation();
      const svId = delSv.dataset.delSmartView;
      await api.deleteSmartView(svId);
      state.smartViews = state.smartViews.filter((s) => String(s.id) !== String(svId));
      if (String(state.activeSmartViewId) === String(svId)) state.activeSmartViewId = "";
      showToast(t("toast_smart_view_deleted"));
      refreshCurrentView();
      return;
    }
    const svBtn = e.target.closest("[data-smart-view-id]");
    if (svBtn) {
      const sv = state.smartViews.find((s) => String(s.id) === String(svBtn.dataset.smartViewId));
      if (sv) {
        closeMobileSidebar();
        applySmartView(sv);
      }
      return;
    }
    const viewBtn = e.target.closest("[data-view]");
    if (viewBtn) {
      state.view = viewBtn.dataset.view;
      state.theme = "";
      state.project = "";
      state.drive = "";
      state.folder_prefix = "";
      state.collection_id = "";
      state.activeSmartViewId = "";
      closeMobileSidebar();
      refreshCurrentView();
      return;
    }
    const themeBtn = e.target.closest("[data-filter-theme]");
    if (themeBtn) {
      state.view = "models";
      state.activeSmartViewId = "";
      state.theme = state.theme === themeBtn.dataset.filterTheme ? "" : themeBtn.dataset.filterTheme;
      state.project = "";
      closeMobileSidebar();
      refreshCurrentView();
      return;
    }
    const colBtn = e.target.closest("[data-filter-col]");
    if (colBtn) {
      state.view = "models";
      state.activeSmartViewId = "";
      state.collection_id = state.collection_id === colBtn.dataset.filterCol ? "" : colBtn.dataset.filterCol;
      closeMobileSidebar();
      refreshCurrentView();
      return;
    }
    const drvBtn = e.target.closest("[data-filter-drive]");
    if (drvBtn) {
      state.view = "models";
      state.activeSmartViewId = "";
      const nextDrv = state.drive === drvBtn.dataset.filterDrive ? "" : drvBtn.dataset.filterDrive;
      state.drive = nextDrv;
      state.folder_prefix = "";
      closeMobileSidebar();
      refreshCurrentView();
      return;
    }
    const extBtn = e.target.closest("[data-filter-ext]");
    if (extBtn) {
      state.view = "models";
      state.activeSmartViewId = "";
      state.ext = state.ext === extBtn.dataset.filterExt ? "" : extBtn.dataset.filterExt;
      closeMobileSidebar();
      refreshCurrentView();
    }
  });

  // HTML5 Drag-and-Drop onto Sidebar Collections & Themes
  sidebarEl.addEventListener("dragover", (e) => {
    const dropTarget = e.target.closest("[data-filter-col], [data-filter-theme]");
    if (!dropTarget) return;
    e.preventDefault();
    if (e.dataTransfer) e.dataTransfer.dropEffect = "copy";
    sidebarEl.querySelectorAll(".drag-over").forEach((el) => {
      if (el !== dropTarget) el.classList.remove("drag-over");
    });
    dropTarget.classList.add("drag-over");
  });
  sidebarEl.addEventListener("dragleave", (e) => {
    const dropTarget = e.target.closest("[data-filter-col], [data-filter-theme]");
    if (dropTarget && (!e.relatedTarget || !dropTarget.contains(e.relatedTarget))) {
      dropTarget.classList.remove("drag-over");
    }
  });
  sidebarEl.addEventListener("drop", async (e) => {
    const dropTarget = e.target.closest("[data-filter-col], [data-filter-theme]");
    sidebarEl.querySelectorAll(".drag-over").forEach((el) => el.classList.remove("drag-over"));
    if (!dropTarget) return;
    e.preventDefault();

    let ids = [];
    try {
      const rawJson = e.dataTransfer?.getData("application/x-polyvault-models");
      if (rawJson) ids = JSON.parse(rawJson);
      else {
        const rawTxt = e.dataTransfer?.getData("text/plain");
        if (rawTxt) ids = rawTxt.split(",").map(Number).filter(Boolean);
      }
    } catch {
      ids = [];
    }
    if (!ids.length && state.draggedModelIds.length) {
      ids = [...state.draggedModelIds];
    }
    state.draggedModelIds = [];
    if (!ids.length) return;

    if (dropTarget.dataset.filterCol) {
      await api.addToCollection(Number(dropTarget.dataset.filterCol), ids);
      showToast(t("toast_col_added"));
      refreshCurrentView();
    } else if (dropTarget.dataset.filterTheme) {
      await api.batchModels(ids, "set_theme", { theme: dropTarget.dataset.filterTheme });
      showToast(t("toast_theme_applied", { n: ids.length }));
      refreshCurrentView();
    }
  });

  let searchTimer = null;
  document.getElementById("search-input").addEventListener("input", (e) => {
    state.q = e.target.value.trim();
    state.activeSmartViewId = "";
    document.getElementById("btn-clear-search").hidden = !state.q;
    if (state.view === "dashboard" && state.q) state.view = "models";
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => refreshCurrentView(), 180);
  });
  document.getElementById("btn-clear-search").addEventListener("click", () => {
    state.q = "";
    document.getElementById("search-input").value = "";
    document.getElementById("btn-clear-search").hidden = true;
    refreshCurrentView();
  });
  document.getElementById("filter-format").addEventListener("change", (e) => {
    state.ext = e.target.value;
    state.activeSmartViewId = "";
    if (state.view === "dashboard" && state.ext) state.view = "models";
    refreshCurrentView();
  });
  document.getElementById("filter-plate").addEventListener("change", (e) => {
    state.plate_mm = e.target.value;
    state.activeSmartViewId = "";
    if (state.view === "dashboard" && state.plate_mm) state.view = "models";
    refreshCurrentView();
  });
  document.getElementById("sort-select").addEventListener("change", (e) => {
    state.sort = e.target.value;
    refreshCurrentView();
  });
  document.getElementById("card-size-slider").addEventListener("input", (e) => {
    state.cardSize = Number(e.target.value);
    document.documentElement.style.setProperty("--card-min", `${state.cardSize}px`);
    syncPersistedState();
  });
  document.getElementById("btn-toggle-layout").addEventListener("click", () => {
    state.layout = state.layout === "grid" ? "list" : "grid";
    refreshCurrentView();
  });
  document.getElementById("btn-toggle-ui-theme").addEventListener("click", () => {
    state.uiTheme = state.uiTheme === "dark" ? "light" : "dark";
    applyVisualPreferences();
    syncPersistedState();
  });
  document.getElementById("btn-toggle-lang").addEventListener("click", () => {
    state.lang = state.lang === "fr" ? "en" : "fr";
    refreshCurrentView();
  });
  document.getElementById("btn-open-cmd").addEventListener("click", openCommandPalette);
  document.getElementById("btn-open-ai").addEventListener("click", openAiModal);
  document.getElementById("btn-open-scan").addEventListener("click", openScanModal);

  // Command Palette events
  document.getElementById("btn-cmd-close").addEventListener("click", closeCommandPalette);
  document.getElementById("cmd-palette-modal").addEventListener("click", (e) => {
    if (e.target.id === "cmd-palette-modal") closeCommandPalette();
  });
  document.getElementById("cmd-palette-input").addEventListener("input", () => {
    state.cmdActiveIndex = 0;
    renderCommandPaletteList();
  });
  document.getElementById("cmd-palette-input").addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      if (state.cmdItems.length > 0) {
        state.cmdActiveIndex = (state.cmdActiveIndex + 1) % state.cmdItems.length;
        renderCommandPaletteList();
      }
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      if (state.cmdItems.length > 0) {
        state.cmdActiveIndex = (state.cmdActiveIndex - 1 + state.cmdItems.length) % state.cmdItems.length;
        renderCommandPaletteList();
      }
    } else if (e.key === "Enter") {
      e.preventDefault();
      const chosen = state.cmdItems[state.cmdActiveIndex];
      if (chosen) {
        closeCommandPalette();
        chosen.run();
      }
    }
  });
  document.getElementById("cmd-palette-list").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-cmd-idx]");
    if (!btn) return;
    const chosen = state.cmdItems[Number(btn.dataset.cmdIdx)];
    if (chosen) {
      closeCommandPalette();
      chosen.run();
    }
  });

  // Smart View Pin Modal events
  document.getElementById("btn-smart-view-close").addEventListener("click", () => {
    document.getElementById("smart-view-modal").hidden = true;
  });
  document.getElementById("btn-smart-view-save").addEventListener("click", async () => {
    const name = document.getElementById("smart-view-name-input").value.trim();
    if (!name) return;
    const color = document.getElementById("smart-view-color-input").value;
    const filters = getActiveFilterObject();
    const created = await api.createSmartView({ name, icon: "📌", color, filters });
    const svObj = created.smart_view || created;
    if (svObj && svObj.id !== undefined) {
      state.smartViews.push(svObj);
      state.activeSmartViewId = String(svObj.id);
    } else {
      const svRes = await api.getSmartViews().catch(() => ({}));
      if (Array.isArray(svRes.smart_views)) state.smartViews = svRes.smart_views;
    }
    document.getElementById("smart-view-modal").hidden = true;
    showToast(t("toast_smart_view_created", { name }));
    refreshCurrentView();
  });

  // Draco Studio Modal & Windows Context Menu events
  document.getElementById("btn-open-draco")?.addEventListener("click", () => openDracoModal());
  document.getElementById("btn-batch-draco")?.addEventListener("click", () => openDracoModal("selection"));
  document.getElementById("btn-draco-close")?.addEventListener("click", () => {
    document.getElementById("draco-modal").hidden = true;
  });
  document.getElementById("draco-scope")?.addEventListener("change", () => {
    syncDracoFormVisibility();
    refreshDracoEstimate(false);
  });
  document.getElementById("draco-drive-select")?.addEventListener("change", () => refreshDracoEstimate(false));
  document.getElementById("draco-profile")?.addEventListener("change", () => {
    syncDracoFormVisibility();
    refreshDracoEstimate(false);
  });
  document.getElementById("draco-param-input")?.addEventListener("change", () => refreshDracoEstimate(false));
  document.getElementById("draco-originals")?.addEventListener("change", syncDracoFormVisibility);
  document.getElementById("btn-draco-sample")?.addEventListener("click", () => refreshDracoEstimate(true));
  document.getElementById("btn-draco-start")?.addEventListener("click", startDracoBatchFromModal);
  document.getElementById("btn-draco-cancel")?.addEventListener("click", async () => {
    await api.dracoCancel().catch(() => {});
  });
  document.getElementById("draco-results-list")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-draco-compare]");
    if (!btn) return;
    const [a, b] = String(btn.dataset.dracoCompare || "").split(",").map(Number);
    if (a && b) {
      document.getElementById("draco-modal").hidden = true;
      openCompareModal(a, b);
    }
  });
  document.getElementById("btn-ctx-menu-toggle")?.addEventListener("click", async () => {
    const btn = document.getElementById("btn-ctx-menu-toggle");
    const isInstalled = btn.dataset.installed === "1";
    try {
      const res = await api.setContextMenu(isInstalled ? "uninstall" : "install", state.lang);
      renderContextMenuStatus(res);
      showToast(t(res.installed ? "toast_ctx_menu_installed" : "toast_ctx_menu_uninstalled"));
    } catch (err) {
      showToast(err.message);
    }
  });

  // AI Modal events
  document.getElementById("btn-ai-close").addEventListener("click", () => {
    document.getElementById("ai-modal").hidden = true;
  });
  document.getElementById("ai-provider-select").addEventListener("change", (e) => {
    const provs = e.target._providers || [];
    const found = provs.find((p) => p.id === e.target.value);
    if (found) {
      document.getElementById("ai-model-input").value = found.default_model || "";
      document.getElementById("ai-baseurl-input").value = found.base_url || "";
    }
  });
  document.getElementById("btn-ai-save").addEventListener("click", async () => {
    await api.saveAiConfig({
      provider: document.getElementById("ai-provider-select").value,
      model: document.getElementById("ai-model-input").value,
      api_key: document.getElementById("ai-apikey-input").value,
      base_url: document.getElementById("ai-baseurl-input").value,
      image_model: document.getElementById("ai-image-model-input")?.value || "gemini-2.5-flash-image",
      local_agent_url: document.getElementById("ai-local-agent-url")?.value || "http://127.0.0.1:7860",
    });
    document.getElementById("ai-modal").hidden = true;
    showToast(t("toast_ai_saved"));
  });

  document.getElementById("btn-gpu-save")?.addEventListener("click", async () => {
    const btn = document.getElementById("btn-gpu-save");
    btn.disabled = true;
    try {
      await api.saveGpuConfig({
        renderer_backend: document.getElementById("gpu-renderer-select")?.value || "auto",
        preferred_adapter: document.getElementById("gpu-adapter-select")?.value || "auto",
        ai_device: document.getElementById("gpu-ai-device-select")?.value || "auto",
      });
      await refreshGpuSettingsPanel();
      showToast(t("toast_gpu_saved"));
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
    }
  });

  // Drive storage tier selector inside Scan Modal
  document.getElementById("scan-drives-grid").addEventListener("change", async (e) => {
    const sel = e.target.closest(".drive-tier-sel");
    if (!sel) return;
    await api.setStorageTier({ prefix: sel.dataset.tierPrefix, tier: sel.value });
    showToast(t("toast_tier_saved"));
  });

  // Watched Folders & NAS Reconcile inside Scan Modal
  document.getElementById("btn-watcher-add").addEventListener("click", async () => {
    const inp = document.getElementById("watcher-folder-input");
    const path = inp.value.trim() || document.getElementById("scan-custom-path").value.trim();
    if (!path) {
      showToast(t("toast_select_drive"));
      return;
    }
    await api.addWatchedFolder(path);
    inp.value = "";
    showToast(t("toast_watcher_added"));
    await loadWatchedFoldersUI();
  });
  document.getElementById("watcher-folders-list").addEventListener("click", async (e) => {
    const delBtn = e.target.closest("[data-del-watcher]");
    if (!delBtn) return;
    await api.deleteWatchedFolder(delBtn.dataset.delWatcher);
    showToast(t("toast_watcher_removed"));
    await loadWatchedFoldersUI();
  });
  document.getElementById("btn-reconcile-nas").addEventListener("click", async () => {
    const res = await api.reconcileLibrary();
    showToast(
      t("toast_reconciled", {
        missing: res.marked_missing ?? res.missing ?? 0,
        restored: res.restored ?? res.relocated ?? 0,
      })
    );
    await refreshCurrentView();
  });

  // Main gallery events (clicks, Shift+Click range selection, hover multiview scrub, dragstart)
  const mainGallery = document.getElementById("main-gallery");

  mainGallery.addEventListener("change", (e) => {
    if (e.target.id === "dup-strategy-select") {
      state.dupStrategy = e.target.value;
      refreshCurrentView();
    }
  });

  mainGallery.addEventListener("dragstart", (e) => {
    const card = e.target.closest("[data-model-id]");
    if (!card) return;
    const id = Number(card.dataset.modelId);
    const ids = state.selectedIds.has(id) ? [...state.selectedIds] : [id];
    state.draggedModelIds = ids;
    card.classList.add("is-dragging");
    if (e.dataTransfer) {
      e.dataTransfer.effectAllowed = "copyMove";
      e.dataTransfer.setData("application/x-polyvault-models", JSON.stringify(ids));
      e.dataTransfer.setData("text/plain", ids.join(","));
    }
  });
  mainGallery.addEventListener("dragend", (e) => {
    e.target.closest("[data-model-id]")?.classList.remove("is-dragging");
  });

  mainGallery.addEventListener("mousemove", (e) => {
    const wrap = e.target.closest(".card-thumb-wrap");
    if (!wrap || wrap.dataset.canMv === "0") return;
    if (e.target.closest(".card-top-overlay")) return;
    const mv = wrap.querySelector(".card-hover-mv");
    if (!mv) return;
    const id = mv.dataset.mvId;
    if (!mv.dataset.mvLoaded) {
      mv.dataset.mvLoaded = "loading";
      const spriteUrl = `/api/models/${id}/hover-sprite.webp`;
      const probe = new Image();
      probe.onload = () => {
        mv.dataset.mvLoaded = "sprite";
        mv.classList.add("is-sprite-strip");
        mv.style.backgroundImage = `url('${spriteUrl}')`;
      };
      probe.onerror = () => {
        mv.dataset.mvLoaded = "mv";
        mv.classList.remove("is-sprite-strip");
        mv.style.backgroundImage = `url('/api/models/${id}/multiview.png')`;
      };
      probe.src = spriteUrl;
    }
    const rect = wrap.getBoundingClientRect();
    const relX = Math.max(0, Math.min(0.999, (e.clientX - rect.left) / Math.max(1, rect.width)));
    const q = Math.floor(relX * 4);
    mv.style.backgroundPosition = mv.dataset.mvLoaded === "sprite" ? SPRITE_POSITIONS[q] : MV_QUADRANTS[q];
    wrap.classList.add("is-scrubbing");
    const dots = wrap.querySelectorAll(".card-mv-indicator span");
    dots.forEach((d, idx) => d.classList.toggle("active", idx === q));
  });

  mainGallery.addEventListener("mouseout", (e) => {
    const wrap = e.target.closest(".card-thumb-wrap");
    if (wrap && (!e.relatedTarget || !wrap.contains(e.relatedTarget))) {
      wrap.classList.remove("is-scrubbing");
    }
  });

  document.getElementById("active-filters-bar").addEventListener("click", (e) => {
    const clearBtn = e.target.closest("[data-clear-filter]");
    if (clearBtn) {
      const k = clearBtn.dataset.clearFilter;
      state[k] = typeof state[k] === "boolean" ? false : "";
      state.activeSmartViewId = "";
      refreshCurrentView();
      return;
    }
    if (e.target.id === "btn-pin-smart-view") {
      const parts = [
        state.ext ? state.ext.toUpperCase() : "",
        state.theme ? translateTheme(state.theme) : "",
        state.drive || "",
        state.q || "",
      ].filter(Boolean);
      const inp = document.getElementById("smart-view-name-input");
      inp.value = parts.join(" · ") || t("title_library");
      document.getElementById("smart-view-modal").hidden = false;
      inp.focus();
      return;
    }
    if (e.target.id === "btn-reset-all-filters") {
      clearAllModelFilters();
      refreshCurrentView();
    }
  });

  mainGallery.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" && e.key !== " ") return;
    const interactive = e.target.closest("button, input, select, textarea, a");
    if (interactive) return;
    const stackCard = e.target.closest("[data-stack-folder]");
    if (stackCard) {
      e.preventDefault();
      stackCard.click();
      return;
    }
    const projCard = e.target.closest("[data-open-project]");
    if (projCard) {
      e.preventDefault();
      projCard.click();
      return;
    }
    const card = e.target.closest(".model-card[data-model-id], .list-row[data-model-id]");
    if (card) {
      e.preventDefault();
      openViewer(Number(card.dataset.modelId));
    }
  });

  mainGallery.addEventListener("click", async (e) => {
    if (e.target.id === "btn-retry-view") {
      refreshCurrentView();
      return;
    }
    if (e.target.id === "btn-dash-scan") {
      openScanModal();
      return;
    }
    if (e.target.id === "btn-toggle-folders") {
      state.showFolders = !state.showFolders;
      if (!state.showFolders) state.folder_prefix = "";
      refreshCurrentView();
      return;
    }
    if (e.target.id === "btn-group-stacks") {
      state.groupStacks = !state.groupStacks;
      refreshCurrentView();
      return;
    }
    const stackCard = e.target.closest("[data-stack-folder]");
    if (stackCard) {
      state.groupStacks = false;
      state.view = "models";
      state.drive = stackCard.dataset.stackDrive || "";
      state.folder_prefix = stackCard.dataset.stackFolder || "";
      state.showFolders = true;
      refreshCurrentView();
      return;
    }
    if (e.target.id === "btn-dup-run-phase3") {
      openScanModal();
      triggerScan({ dedup_only: true, paths: [] }).catch((err) => showToast(err.message));
      return;
    }
    if (e.target.id === "btn-dup-auto-quarantine") {
      const btn = e.target;
      btn.disabled = true;
      try {
        const res = await api.autoQuarantineDuplicates(state.dupStrategy);
        const count = Number(res.quarantined ?? (res.model_ids || []).length ?? 0);
        showToast(t("v25_dup_auto_q_toast", { n: count }));
        await refreshCurrentView();
      } catch (err) {
        showToast(err.message);
      } finally {
        btn.disabled = false;
      }
      return;
    }
    if (e.target.id === "btn-dup-restore-all") {
      const ids = Array.from(mainGallery.querySelectorAll("[data-restore-id]"))
        .map((el) => Number(el.dataset.restoreId))
        .filter((n) => n > 0);
      if (!ids.length) return;
      try {
        const res = await api.restoreQuarantinedModels(ids);
        showToast(t("v25_dup_restored_toast", { n: Number(res.restored || 0) }));
        await refreshCurrentView();
      } catch (err) {
        showToast(err.message);
      }
      return;
    }
    const restoreBtn = e.target.closest("[data-restore-id]");
    if (restoreBtn) {
      const rid = Number(restoreBtn.dataset.restoreId);
      if (rid > 0) {
        try {
          const res = await api.restoreQuarantinedModels([rid]);
          showToast(t("v25_dup_restored_toast", { n: Number(res.restored || 0) }));
          await refreshCurrentView();
        } catch (err) {
          showToast(err.message);
        }
      }
      return;
    }
    const folderBtn = e.target.closest("[data-folder-prefix]");
    if (folderBtn) {
      state.view = "models";
      state.drive = folderBtn.dataset.folderDrive || "";
      state.folder_prefix = folderBtn.dataset.folderPrefix || "";
      state.showFolders = true;
      refreshCurrentView();
      return;
    }
    const dupTabBtn = e.target.closest("[data-dup-tab]");
    if (dupTabBtn) {
      state.dupTab = dupTabBtn.dataset.dupTab;
      if (state.lastDuplicatesData) {
        mainGallery.innerHTML = renderDuplicatesView(state.lastDuplicatesData, state.dupTab);
        enhanceDuplicatesViewV25(mainGallery, state.lastDuplicatesData);
      } else {
        refreshCurrentView();
      }
      return;
    }
    const compareBtn = e.target.closest("[data-compare-ids]");
    if (compareBtn) {
      e.stopPropagation();
      const [id1, id2] = compareBtn.dataset.compareIds.split(",").map(Number);
      if (id1 && id2) openCompareModal(id1, id2);
      return;
    }
    const switchBtn = e.target.closest("[data-switch-view]");
    if (switchBtn) {
      state.view = switchBtn.dataset.switchView;
      refreshCurrentView();
      return;
    }
    if (e.target.id === "btn-select-visible") {
      document.querySelectorAll(".card-select-chk").forEach((chk) => {
        chk.checked = true;
        state.selectedIds.add(Number(chk.dataset.selectId));
        chk.closest(".model-card, .list-row")?.classList.add("selected");
      });
      updateBatchBar();
      return;
    }
    const chk = e.target.closest(".card-select-chk");
    if (chk) {
      e.stopPropagation();
      const id = Number(chk.dataset.selectId);
      const targetChecked = chk.checked;
      if (e.shiftKey && state.lastSelectedId !== null) {
        const allChks = Array.from(mainGallery.querySelectorAll(".card-select-chk"));
        const idxA = allChks.findIndex((c) => Number(c.dataset.selectId) === state.lastSelectedId);
        const idxB = allChks.findIndex((c) => Number(c.dataset.selectId) === id);
        if (idxA !== -1 && idxB !== -1) {
          const lo = Math.min(idxA, idxB);
          const hi = Math.max(idxA, idxB);
          for (let i = lo; i <= hi; i++) {
            const c = allChks[i];
            const cid = Number(c.dataset.selectId);
            c.checked = targetChecked;
            if (targetChecked) state.selectedIds.add(cid);
            else state.selectedIds.delete(cid);
            c.closest(".model-card, .list-row")?.classList.toggle("selected", targetChecked);
          }
        }
      } else {
        if (targetChecked) state.selectedIds.add(id);
        else state.selectedIds.delete(id);
        chk.closest(".model-card, .list-row")?.classList.toggle("selected", targetChecked);
      }
      state.lastSelectedId = id;
      updateBatchBar();
      return;
    }
    const favBtn = e.target.closest("[data-fav-id]");
    if (favBtn) {
      e.stopPropagation();
      const id = Number(favBtn.dataset.favId);
      const isFav = !favBtn.classList.contains("is-fav");
      favBtn.classList.toggle("is-fav", isFav);
      favBtn.setAttribute("aria-pressed", String(isFav));
      favBtn.textContent = isFav ? "★" : "☆";
      try {
        await api.patchModel(id, { favorite: isFav });
        showToast(isFav ? t("toast_fav_added") : t("toast_fav_removed"));
        await refreshCurrentView();
        const restoredBtn = mainGallery.querySelector(`[data-fav-id="${id}"]`);
        if (restoredBtn && typeof restoredBtn.focus === "function") {
          restoredBtn.focus({ preventScroll: true });
        }
      } catch (err) {
        favBtn.classList.toggle("is-fav", !isFav);
        favBtn.setAttribute("aria-pressed", String(!isFav));
        favBtn.textContent = !isFav ? "★" : "☆";
        showToast(err.message);
      }
      return;
    }
    const revealBtn = e.target.closest("[data-reveal-id]");
    if (revealBtn) {
      e.stopPropagation();
      try {
        await api.revealModel(Number(revealBtn.dataset.revealId));
        showToast(t("toast_explorer_opened"));
      } catch (err) {
        showToast(err.message);
      }
      return;
    }
    const quarBtn = e.target.closest("[data-quarantine-id]");
    if (quarBtn) {
      e.stopPropagation();
      const res = await api.quarantineDuplicates([Number(quarBtn.dataset.quarantineId)]);
      showToast(t("toast_quarantined", { n: res.quarantined }));
      refreshCurrentView();
      return;
    }
    const projCard = e.target.closest("[data-open-project]");
    if (projCard) {
      state.view = "models";
      state.project = projCard.dataset.openProject;
      refreshCurrentView();
      return;
    }
    const jTheme = e.target.closest("[data-jump-theme]");
    if (jTheme) {
      state.view = "models";
      state.theme = jTheme.dataset.jumpTheme;
      refreshCurrentView();
      return;
    }
    const jDrive = e.target.closest("[data-jump-drive]");
    if (jDrive) {
      state.view = "models";
      state.drive = jDrive.dataset.jumpDrive;
      state.folder_prefix = "";
      refreshCurrentView();
      return;
    }
    const jFmt = e.target.closest("[data-jump-format]");
    if (jFmt) {
      state.view = "models";
      state.ext = jFmt.dataset.jumpFormat;
      refreshCurrentView();
      return;
    }
    const card = e.target.closest("[data-model-id]");
    if (card) {
      openViewer(Number(card.dataset.modelId));
    }
  });

  document.getElementById("btn-batch-clear").addEventListener("click", () => {
    state.selectedIds.clear();
    state.lastSelectedId = null;
    updateBatchBar();
    refreshCurrentView();
  });
  document.getElementById("btn-batch-compare").addEventListener("click", () => {
    if (state.selectedIds.size !== 2) return;
    const [idA, idB] = [...state.selectedIds];
    openCompareModal(idA, idB);
  });
  document.getElementById("btn-batch-apply-theme").addEventListener("click", async () => {
    const theme = document.getElementById("batch-theme-select").value;
    if (!theme) return;
    await api.batchModels([...state.selectedIds], "set_theme", { theme });
    showToast(t("toast_theme_applied", { n: state.selectedIds.size }));
    state.selectedIds.clear();
    updateBatchBar();
    refreshCurrentView();
  });
  document.getElementById("btn-batch-add-col").addEventListener("click", async () => {
    const cid = document.getElementById("batch-collection-select").value;
    if (!cid) return;
    await api.batchModels([...state.selectedIds], "add_to_collection", { collection_id: Number(cid) });
    showToast(t("toast_col_added"));
    state.selectedIds.clear();
    updateBatchBar();
    refreshCurrentView();
  });
  document.getElementById("btn-batch-ai").addEventListener("click", async () => {
    if (state.selectedIds.size === 0) return;
    const res = await api.batchAiClassify([...state.selectedIds], true);
    showToast(t("toast_reclassified", { n: res.processed }));
    state.selectedIds.clear();
    updateBatchBar();
    refreshCurrentView();
  });
  document.getElementById("btn-batch-organize").addEventListener("click", openOrganizeModal);

  // Compare Modal events
  document.getElementById("btn-compare-close").addEventListener("click", closeCompareModal);
  document.getElementById("compare-modal").addEventListener("click", (e) => {
    if (e.target.id === "compare-modal") closeCompareModal();
  });
  document.getElementById("chk-compare-sync").addEventListener("change", (e) => {
    const on = e.target.checked;
    compareViewerA?.syncCameraTo(compareViewerB, on);
    compareViewerB?.syncCameraTo(compareViewerA, on);
  });
  document.getElementById("btn-compare-ghost").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    if (!compareViewerA || !compareModels[1]) return;
    const gen = compareLoadGen;
    const targetViewer = compareViewerA;
    const ghostModel = compareModels[1];
    compareGhostActive = !compareGhostActive;
    btn.classList.toggle("active", compareGhostActive);
    btn.setAttribute("aria-pressed", String(compareGhostActive));
    if (compareGhostActive) {
      try {
        const res = await targetViewer.loadGhostOverlay(ghostModel);
        if (gen !== compareLoadGen || !compareGhostActive || res?.cancelled) return;
      } catch (err) {
        if (gen === compareLoadGen && !isAbortError(err)) {
          showToast(err.message);
        }
      }
    } else {
      targetViewer.clearGhostOverlay();
    }
  });

  // 3D Studio Modal events
  document.getElementById("btn-viewer-close").addEventListener("click", closeViewer);
  document.getElementById("viewer-modal").addEventListener("click", (e) => {
    if (e.target.id === "viewer-modal") closeViewer();
  });
  document.querySelectorAll(".hud-btn[data-cam]").forEach((btn) => {
    btn.addEventListener("click", () => viewer?.setCameraPreset(btn.dataset.cam));
  });
  document.getElementById("btn-3d-wireframe").addEventListener("click", (e) => {
    const on = !e.currentTarget.classList.contains("active");
    e.currentTarget.classList.toggle("active", on);
    e.currentTarget.setAttribute("aria-pressed", String(on));
    viewer?.setWireframe(on);
  });
  document.getElementById("btn-3d-xray").addEventListener("click", (e) => {
    const on = !e.currentTarget.classList.contains("active");
    e.currentTarget.classList.toggle("active", on);
    e.currentTarget.setAttribute("aria-pressed", String(on));
    viewer?.setXRay(on);
  });
  document.getElementById("btn-3d-grid").addEventListener("click", (e) => {
    const on = !e.currentTarget.classList.contains("active");
    e.currentTarget.classList.toggle("active", on);
    e.currentTarget.setAttribute("aria-pressed", String(on));
    viewer?.setGridVisible(on);
  });
  document.getElementById("btn-3d-turntable").addEventListener("click", (e) => {
    const on = !e.currentTarget.classList.contains("active");
    e.currentTarget.classList.toggle("active", on);
    e.currentTarget.setAttribute("aria-pressed", String(on));
    viewer?.setTurntable(on);
  });
  document.getElementById("btn-3d-layflat").addEventListener("click", (e) => {
    const btn = e.currentTarget;
    const on = !btn.classList.contains("active");
    btn.classList.toggle("active", on);
    btn.setAttribute("aria-pressed", String(on));
    if (on) {
      const mBtn = document.getElementById("btn-3d-measure");
      mBtn.classList.remove("active");
      mBtn.setAttribute("aria-pressed", "false");
      document.getElementById("viewer-measure-pill").hidden = true;
      showToast(t("viewer_layflat_hint"));
    }
    viewer?.setLayFlatMode(on, (fitInfo) => {
      btn.classList.remove("active");
      btn.setAttribute("aria-pressed", "false");
      if (fitInfo) updateBedFitPill(fitInfo);
      showToast(t("toast_layflat_applied"));
    });
  });
  document.getElementById("btn-3d-measure").addEventListener("click", (e) => {
    const btn = e.currentTarget;
    const on = !btn.classList.contains("active");
    btn.classList.toggle("active", on);
    btn.setAttribute("aria-pressed", String(on));
    const pill = document.getElementById("viewer-measure-pill");
    if (on) {
      const lfBtn = document.getElementById("btn-3d-layflat");
      lfBtn.classList.remove("active");
      lfBtn.setAttribute("aria-pressed", "false");
      pill.hidden = false;
      pill.textContent = t("viewer_measure_hint");
      viewer?.setMeasureMode(true, ({ distance_mm, dx_mm, dy_mm, dz_mm }) => {
        pill.hidden = false;
        pill.textContent = `📏 ${distance_mm.toFixed(1)} mm (ΔX ${dx_mm.toFixed(1)} · ΔY ${dy_mm.toFixed(1)} · ΔZ ${dz_mm.toFixed(1)})`;
      });
    } else {
      pill.hidden = true;
      viewer?.setMeasureMode(false, null);
      viewer?.clearMeasurements();
    }
  });
  document.getElementById("viewer-printer-bed").addEventListener("change", () => {
    applySelectedViewerBed();
  });
  document.getElementById("explode-slider").addEventListener("input", (e) => {
    viewer?.setExplodeFactor(Number(e.target.value));
  });
  document.getElementById("viewer-material").addEventListener("change", (e) => {
    const mode = e.target.value;
    saveStudioPrefs({ materialMode: mode });
    viewer?.setMaterialMode(mode);
  });
  document.getElementById("viewer-lighting")?.addEventListener("change", (e) => {
    viewer?.setLightingRig(e.target.value);
  });

  // AI Studio Render & Vulkan PBR Thumbnail regeneration inside Studio 3D Inspector
  let lastAiStudioResult = null;
  const aiCompareSlider = document.getElementById("ai-compare-slider");
  if (aiCompareSlider) {
    aiCompareSlider.addEventListener("input", () => {
      const pct = Math.max(0, Math.min(100, Number(aiCompareSlider.value || 50)));
      const clipEl = document.getElementById("ai-compare-after-clip");
      const divEl = document.getElementById("ai-compare-divider");
      if (clipEl) clipEl.style.clipPath = `inset(0 ${100 - pct}% 0 0)`;
      if (divEl) divEl.style.left = `${pct}%`;
    });
  }
  document.getElementById("btn-gpu-rerender-thumb")?.addEventListener("click", async () => {
    if (!state.activeModel || !state.activeModel.id) return;
    const btn = document.getElementById("btn-gpu-rerender-thumb");
    btn.disabled = true;
    try {
      const res = await api.renderGpuThumbnail(state.activeModel.id);
      showToast(t("toast_gpu_thumb_ok"));
      if (res.thumb_url) {
        const cardImg = document.querySelector(`.model-card[data-id="${state.activeModel.id}"] img`);
        if (cardImg) cardImg.src = res.thumb_url;
      }
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
    }
  });
  document.getElementById("btn-ai-studio-run")?.addEventListener("click", async () => {
    if (!state.activeModel || !state.activeModel.id || !viewer) return;
    const btn = document.getElementById("btn-ai-studio-run");
    const mode = document.getElementById("ai-studio-mode")?.value || "gemini";
    const preset = document.getElementById("ai-studio-preset")?.value || "packshot_pla";
    const customPrompt = document.getElementById("ai-studio-prompt")?.value || "";
    const beforeData = viewer.captureStudioPngDataUrl(true);
    btn.disabled = true;
    const origLabel = btn.textContent;
    btn.textContent = t("ai_studio_running");
    try {
      const res = await api.aiStudioRender(state.activeModel.id, {
        image_data: beforeData,
        mode,
        preset,
        custom_prompt: customPrompt,
      });
      lastAiStudioResult = res.image_data;
      const wrap = document.getElementById("ai-studio-result-wrap");
      const imgBefore = document.getElementById("ai-compare-before");
      const imgAfter = document.getElementById("ai-compare-after");
      const metaEl = document.getElementById("ai-studio-meta");
      if (imgBefore) imgBefore.src = beforeData;
      if (imgAfter) imgAfter.src = res.image_data;
      if (aiCompareSlider) {
        aiCompareSlider.value = "55";
        aiCompareSlider.dispatchEvent(new Event("input"));
      }
      if (metaEl) {
        metaEl.textContent = `${res.model_used || res.engine} · ${res.device_used || ""} · ${res.elapsed_ms || 0} ms`;
      }
      if (wrap) wrap.hidden = false;
      showToast(t("toast_ai_studio_ok"));
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
      btn.textContent = origLabel;
    }
  });
  document.getElementById("btn-ai-studio-save-thumb")?.addEventListener("click", async () => {
    if (!state.activeModel || !state.activeModel.id || !lastAiStudioResult) return;
    const btn = document.getElementById("btn-ai-studio-save-thumb");
    btn.disabled = true;
    try {
      await api.uploadThumbnail(state.activeModel.id, lastAiStudioResult);
      const cardImg = document.querySelector(`.model-card[data-id="${state.activeModel.id}"] img`);
      if (cardImg) cardImg.src = `/api/models/${state.activeModel.id}/thumbnail?t=${Date.now()}`;
      showToast(t("toast_thumb_saved"));
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
    }
  });
  document.getElementById("btn-ai-studio-download")?.addEventListener("click", () => {
    if (!lastAiStudioResult) return;
    const a = document.createElement("a");
    a.href = lastAiStudioResult;
    a.download = `${(state.activeModel?.name || "polyvault_render").replace(/[^a-zA-Z0-9._-]+/g, "_")}_ai_studio.png`;
    a.click();
  });
  refreshGpuSettingsPanel();
  document.getElementById("viewer-inspector")?.addEventListener(
    "toggle",
    (e) => {
      const target = e.target;
      if (!target || target.tagName !== "DETAILS") return;
      const all = Array.from(document.querySelectorAll("#viewer-inspector details"));
      const idx = all.indexOf(target);
      if (idx < 0) return;
      const key = getDetailsStorageKey(target, idx);
      saveStudioPrefs({ disclosures: { [key]: Boolean(target.open) } });
    },
    true
  );
  document.getElementById("section-axis").addEventListener("change", (e) => {
    const axis = e.target.value;
    const slider = document.getElementById("section-slider");
    slider.disabled = axis === "off";
    viewer?.setSectionCut(axis, slider.value);
  });
  document.getElementById("section-slider").addEventListener("input", (e) => {
    const axis = document.getElementById("section-axis").value;
    viewer?.setSectionCut(axis, e.target.value);
  });
  document.getElementById("viewer-convert-select").addEventListener("change", async (e) => {
    const target = e.target.value;
    e.target.value = "";
    if (!target || !state.activeModel) return;
    const url = api.getConvertUrl(state.activeModel.id, target);
    const stem = state.activeModel.filename.replace(/\.[^.]+$/, "");
    const outName = `${stem}.${target}`;
    try {
      const resp = await fetch(url);
      if (!resp.ok) {
        const errObj = await resp.json().catch(() => ({}));
        throw new Error(errObj.error || `HTTP ${resp.status}`);
      }
      const blob = await resp.blob();
      const objUrl = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = objUrl;
      a.download = outName;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(objUrl), 2000);
      showToast(t("toast_convert_started", { fmt: target.toUpperCase(), name: outName }));
    } catch (err) {
      showToast(err.message);
    }
  });
  document.getElementById("btn-viewer-open-slicer").addEventListener("click", async () => {
    if (!state.activeModel) return;
    const sel = document.getElementById("viewer-slicer-select");
    const appId = sel.value;
    if (!appId) return;
    try {
      await api.openInExternalApp(appId, [state.activeModel.id]);
      const appName = sel.options[sel.selectedIndex]?.textContent?.replace(/^✓\s*/, "") || appId;
      showToast(t("toast_opened_external", { app: appName }));
    } catch (err) {
      showToast(err.message);
    }
  });
  document.getElementById("inspector-parts-list").addEventListener("click", (e) => {
    if (!viewer) return;
    const visBtn = e.target.closest("[data-part-vis]");
    if (visBtn) {
      const idx = Number(visBtn.dataset.partVis);
      const cur = viewer.getPartsList().find((p) => p.index === idx);
      if (cur) {
        viewer.setPartVisible(idx, !cur.visible);
        renderInspectorParts();
      }
      return;
    }
    const soloBtn = e.target.closest("[data-part-solo]");
    if (soloBtn) {
      viewer.soloPart(Number(soloBtn.dataset.partSolo));
      renderInspectorParts();
    }
  });
  document.getElementById("btn-insp-rebuild-param").addEventListener("click", async (e) => {
    if (!state.activeModel) return;
    const targetModelId = state.activeModel.id;
    const vGen = viewerLoadGeneration;
    let confirmExecute = false;
    if (state.activeModel.ext === ".pycad") {
      if (state.activeModel.is_archive_entry) {
        showToast(t("pycad_zip_blocked"));
        return;
      }
      if (!window.confirm(t("confirm_run_pycad", { name: state.activeModel.filename }))) {
        return;
      }
      confirmExecute = true;
    }
    const opGen = ++parametricOpGen;
    paramOpAbortController?.abort();
    paramOpAbortController = new AbortController();
    const btn = e.currentTarget;
    const params = {};
    document.querySelectorAll("#inspector-parametric-inputs .param-input").forEach((inp) => {
      const name = inp.dataset.paramName;
      const pType = inp.dataset.paramType;
      if (pType === "boolean") params[name] = inp.checked;
      else if (pType === "number") params[name] = Number(inp.value);
      else params[name] = inp.value;
    });

    btn.disabled = true;
    btn.textContent = t("insp_rebuilding_param");
    const loading = document.getElementById("viewer-loading");
    loading.hidden = false;
    try {
      const res = await api.rebuildParametric(targetModelId, params, confirmExecute, {}, { signal: paramOpAbortController.signal });
      if (opGen !== parametricOpGen || vGen !== viewerLoadGeneration || !state.activeModel || state.activeModel.id !== targetModelId) return;
      const updated = res.model || res;
      state.activeModel = updated;
      state.thumbBust.set(updated.id, Date.now());
      renderViewerInspector(updated);
      const previewUrl = res.preview_url || "";
      if (viewer) {
        let loadRes;
        if (previewUrl) {
          loadRes = await viewer.loadGlb(previewUrl);
        } else {
          await fetch(`/api/models/${updated.id}/preview.glb`, { cache: "reload" }).catch(() => {});
          if (opGen !== parametricOpGen || vGen !== viewerLoadGeneration || !state.activeModel || state.activeModel.id !== targetModelId) return;
          loadRes = await viewer.loadModel(updated);
        }
        if (opGen !== parametricOpGen || vGen !== viewerLoadGeneration || loadRes?.cancelled) return;
        document.getElementById("viewer-fallback").hidden = Boolean(loadRes.loaded);
        renderInspectorParts();
        if (loadRes.loaded) {
          applySelectedViewerBed();
        } else {
          viewer.setPrinterBed(null);
          updateBedFitPill(null);
        }
      }
      showToast(t("toast_param_rebuilt"));
      refreshCurrentView();
    } catch (err) {
      if (!isAbortError(err) && opGen === parametricOpGen && vGen === viewerLoadGeneration) {
        showToast(err.message);
      }
    } finally {
      if (opGen === parametricOpGen && vGen === viewerLoadGeneration) {
        loading.hidden = true;
        btn.disabled = false;
        btn.textContent = t("insp_rebuild_param");
      }
    }
  });
  // Live Parametric Code Editor (v2.3 — P0-1/P0-A race-safe & serialized save)
  async function runParametricCodeAction(saveToDisk) {
    if (!state.activeModel || paramEditorModelId === null) return;
    const targetModelId = paramEditorModelId;
    if (state.activeModel.id !== targetModelId) return;
    if (saveToDisk && paramSaveInFlight) return;
    const vGen = viewerLoadGeneration;
    const pGen = parametricLoadGen;

    const editor = document.getElementById("parametric-code-editor");
    const errBox = document.getElementById("parametric-error-box");
    const dirtyEl = document.getElementById("param-editor-dirty");
    const saveBtn = document.getElementById("btn-param-save-code");
    if (!editor) return;
    if (saveToDisk && !paramEditorEditable) {
      showToast(t("param_editor_readonly"));
      return;
    }
    let confirmExecute = false;
    if (state.activeModel.ext === ".pycad") {
      if (state.activeModel.is_archive_entry) {
        showToast(t("pycad_zip_blocked"));
        return;
      }
      if (!window.confirm(t("confirm_run_pycad", { name: state.activeModel.filename }))) {
        return;
      }
      confirmExecute = true;
    }

    const opGen = ++parametricOpGen;
    if (!saveToDisk) {
      paramOpAbortController?.abort();
    }
    const ctrl = new AbortController();
    paramOpAbortController = ctrl;
    if (saveToDisk) {
      paramSaveInFlight = true;
      if (saveBtn) saveBtn.disabled = true;
    }

    const params = {};
    document.querySelectorAll("#inspector-parametric-inputs .param-input").forEach((inp) => {
      const name = inp.dataset.paramName;
      const pType = inp.dataset.paramType;
      if (pType === "boolean") params[name] = inp.checked;
      else if (pType === "number") params[name] = Number(inp.value);
      else params[name] = inp.value;
    });
    const sourceSnapshot = editor.value;
    const loading = document.getElementById("viewer-loading");
    if (loading) loading.hidden = false;
    if (errBox) {
      errBox.hidden = true;
      errBox.textContent = "";
    }
    try {
      const extraPayload = {
        source_code: sourceSnapshot,
        save_to_disk: Boolean(saveToDisk),
      };
      if (saveToDisk && paramEditorSourceSha256) {
        extraPayload.expected_source_sha256 = paramEditorSourceSha256;
      }
      const res = await api.rebuildParametric(targetModelId, params, confirmExecute, extraPayload, { signal: ctrl.signal });
      if (
        opGen !== parametricOpGen ||
        vGen !== viewerLoadGeneration ||
        pGen !== parametricLoadGen ||
        !state.activeModel ||
        state.activeModel.id !== targetModelId ||
        paramEditorModelId !== targetModelId
      ) {
        return;
      }
      const updated = res.model || res;
      state.activeModel = updated;
      if (saveToDisk) {
        paramEditorOriginal = sourceSnapshot;
        if (res.source_sha256) {
          paramEditorSourceSha256 = res.source_sha256;
        }
        if (dirtyEl) dirtyEl.hidden = editor.value === paramEditorOriginal;
        state.thumbBust.set(updated.id, Date.now());
      }
      renderViewerInspector(updated);
      const previewUrl = res.preview_url || "";
      if (viewer) {
        let loadRes;
        if (previewUrl) {
          loadRes = await viewer.loadGlb(previewUrl);
        } else {
          await fetch(`/api/models/${updated.id}/preview.glb`, { cache: "reload" }).catch(() => {});
          if (opGen !== parametricOpGen || vGen !== viewerLoadGeneration || !state.activeModel || state.activeModel.id !== targetModelId) return;
          loadRes = await viewer.loadModel(updated);
        }
        if (opGen !== parametricOpGen || vGen !== viewerLoadGeneration || loadRes?.cancelled) return;
        document.getElementById("viewer-fallback").hidden = Boolean(loadRes.loaded);
        renderInspectorParts();
        if (loadRes.loaded) {
          applySelectedViewerBed();
        } else {
          viewer.setPrinterBed(null);
          updateBedFitPill(null);
        }
      }
      showToast(saveToDisk ? t("toast_param_saved") : t("toast_param_preview_ok"));
      if (saveToDisk) refreshCurrentView();
    } catch (err) {
      if (isAbortError(err) || opGen !== parametricOpGen || vGen !== viewerLoadGeneration || pGen !== parametricLoadGen) return;
      const isConflict = err?.status === 409 || Boolean(err?.data?.conflict);
      const msg = isConflict ? t("param_editor_conflict") : err.message;
      if (errBox) {
        errBox.hidden = false;
        errBox.textContent = msg;
      }
      showToast(msg);
    } finally {
      if (saveToDisk) {
        paramSaveInFlight = false;
        if (saveBtn && pGen === parametricLoadGen && vGen === viewerLoadGeneration) {
          saveBtn.disabled = !paramEditorEditable;
        }
      }
      if (loading && opGen === parametricOpGen && vGen === viewerLoadGeneration) {
        loading.hidden = true;
      }
    }
  }

  document.getElementById("btn-toggle-param-editor")?.addEventListener("click", async () => {
    if (!state.activeModel) return;
    const wrap = document.getElementById("parametric-editor-wrap");
    const editor = document.getElementById("parametric-code-editor");
    const langBadge = document.getElementById("param-editor-lang");
    const saveBtn = document.getElementById("btn-param-save-code");
    const dirtyEl = document.getElementById("param-editor-dirty");
    if (!wrap || !editor) return;
    if (!wrap.hidden) {
      wrap.hidden = true;
      return;
    }
    const targetModelId = state.activeModel.id;
    const vGen = viewerLoadGeneration;
    const pGen = ++parametricLoadGen;
    paramAbortController?.abort();
    paramAbortController = new AbortController();
    try {
      const data = await api.getParametricSource(targetModelId, { signal: paramAbortController.signal });
      if (
        pGen !== parametricLoadGen ||
        vGen !== viewerLoadGeneration ||
        !state.activeModel ||
        state.activeModel.id !== targetModelId ||
        document.getElementById("viewer-modal").hidden
      ) {
        return;
      }
      paramEditorModelId = targetModelId;
      paramEditorOriginal = data.source_code || "";
      paramEditorEditable = Boolean(data.editable);
      paramEditorSourceSha256 = data.source_sha256 || null;
      editor.value = paramEditorOriginal;
      editor.readOnly = !paramEditorEditable;
      if (langBadge) langBadge.textContent = data.ext === ".pycad" ? "OpenCASCADE Python (.pycad)" : "OpenSCAD (.scad)";
      if (saveBtn) saveBtn.disabled = !paramEditorEditable;
      if (dirtyEl) dirtyEl.hidden = true;
      wrap.dataset.modelId = String(targetModelId);
      wrap.hidden = false;
    } catch (err) {
      if (!isAbortError(err) && pGen === parametricLoadGen && vGen === viewerLoadGeneration) {
        showToast(err.message);
      }
    }
  });

  document.getElementById("parametric-code-editor")?.addEventListener("input", (ev) => {
    const dirtyEl = document.getElementById("param-editor-dirty");
    if (dirtyEl) dirtyEl.hidden = ev.target.value === paramEditorOriginal;
  });

  document.getElementById("parametric-code-editor")?.addEventListener("keydown", (ev) => {
    const el = ev.target;
    if (ev.key === "Tab") {
      ev.preventDefault();
      const s = el.selectionStart;
      const e = el.selectionEnd;
      el.value = el.value.slice(0, s) + "    " + el.value.slice(e);
      el.selectionStart = el.selectionEnd = s + 4;
      el.dispatchEvent(new Event("input"));
    } else if ((ev.ctrlKey || ev.metaKey) && ev.key === "Enter") {
      ev.preventDefault();
      runParametricCodeAction(false);
    } else if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "s") {
      ev.preventDefault();
      runParametricCodeAction(true);
    }
  });

  document.getElementById("btn-param-preview-code")?.addEventListener("click", () => runParametricCodeAction(false));
  document.getElementById("btn-param-save-code")?.addEventListener("click", () => runParametricCodeAction(true));

  document.getElementById("btn-viewer-fav").addEventListener("click", async () => {
    if (!state.activeModel) return;
    const targetId = state.activeModel.id;
    const vGen = viewerLoadGeneration;
    const updated = await api.patchModel(targetId, { favorite: !state.activeModel.favorite });
    if (vGen !== viewerLoadGeneration || !state.activeModel || state.activeModel.id !== targetId) return;
    state.activeModel = updated;
    renderViewerInspector(updated);
    refreshCurrentView();
  });
  document.getElementById("btn-viewer-capture").addEventListener("click", async () => {
    if (!state.activeModel || !viewer) return;
    const targetId = state.activeModel.id;
    const vGen = viewerLoadGeneration;
    const dataUrl = viewer.captureThumbnailDataURL();
    await api.uploadThumbnail(targetId, dataUrl);
    if (vGen !== viewerLoadGeneration) return;
    state.thumbBust.set(targetId, Date.now());
    showToast(t("toast_thumb_updated"));
    refreshCurrentView();
  });
  document.getElementById("btn-viewer-reveal").addEventListener("click", async () => {
    if (!state.activeModel) return;
    try {
      await api.revealModel(state.activeModel.id);
      showToast(t("toast_explorer_opened"));
    } catch (err) {
      showToast(err.message);
    }
  });
  document.getElementById("btn-insp-ai").addEventListener("click", async () => {
    if (!state.activeModel) return;
    const targetId = state.activeModel.id;
    const vGen = viewerLoadGeneration;
    const res = await api.aiClassifyModel(targetId, true);
    if (vGen !== viewerLoadGeneration || !state.activeModel || state.activeModel.id !== targetId) return;
    state.activeModel = res.model;
    renderViewerInspector(res.model);
    const shapeTxt = state.lang === "en" ? res.ai.shape_en : res.ai.shape_fr;
    showToast(t("ai_result_toast", { shape: shapeTxt }));
    refreshCurrentView();
  });
  document.getElementById("btn-insp-save").addEventListener("click", async () => {
    if (!state.activeModel) return;
    const targetId = state.activeModel.id;
    const vGen = viewerLoadGeneration;
    const updated = await api.patchModel(targetId, {
      theme: document.getElementById("insp-theme").value,
      project_name: document.getElementById("insp-project").value,
      notes: document.getElementById("insp-notes").value,
    });
    if (vGen !== viewerLoadGeneration || !state.activeModel || state.activeModel.id !== targetId) return;
    state.activeModel = updated;
    renderViewerInspector(updated);
    showToast(t("toast_saved"));
    refreshCurrentView();
  });
  document.getElementById("btn-insp-add-tag").addEventListener("click", async () => {
    if (!state.activeModel) return;
    const inp = document.getElementById("insp-new-tag");
    const tag = inp.value.trim();
    if (!tag) return;
    const targetId = state.activeModel.id;
    const vGen = viewerLoadGeneration;
    const updated = await api.patchModel(targetId, { add_tags: [tag] });
    if (vGen !== viewerLoadGeneration || !state.activeModel || state.activeModel.id !== targetId) return;
    inp.value = "";
    state.activeModel = updated;
    renderViewerInspector(updated);
  });
  document.getElementById("inspector-tags").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-remove-tag]");
    if (!btn || !state.activeModel) return;
    const targetId = state.activeModel.id;
    const vGen = viewerLoadGeneration;
    const updated = await api.patchModel(targetId, { remove_tags: [btn.dataset.removeTag] });
    if (vGen !== viewerLoadGeneration || !state.activeModel || state.activeModel.id !== targetId) return;
    state.activeModel = updated;
    renderViewerInspector(updated);
  });

  document.getElementById("btn-scan-close").addEventListener("click", () => {
    document.getElementById("scan-modal").hidden = true;
  });
  document.getElementById("btn-scan-all-drives").addEventListener("click", () => {
    triggerScan({
      scan_all_drives: true,
      force_reindex: document.getElementById("chk-force-reindex").checked,
      hydrate_cloud: document.getElementById("chk-hydrate-cloud").checked,
      fast_catalog: Boolean(document.getElementById("chk-fast-catalog")?.checked),
    });
  });
  document.getElementById("btn-scan-dedup-only")?.addEventListener("click", () => {
    triggerScan({ dedup_only: true, paths: [] }).catch((err) => showToast(err.message));
  });
  document.getElementById("btn-scan-selected").addEventListener("click", () => {
    const customPath = document.getElementById("scan-custom-path").value.trim();
    const checkedDrives = Array.from(document.querySelectorAll(".scan-drive-chk:checked")).map((c) => c.value);
    const paths = customPath ? [customPath] : checkedDrives;
    if (paths.length === 0) {
      showToast(t("toast_select_drive"));
      return;
    }
    triggerScan({
      paths,
      force_reindex: document.getElementById("chk-force-reindex").checked,
      hydrate_cloud: document.getElementById("chk-hydrate-cloud").checked,
      fast_catalog: Boolean(document.getElementById("chk-fast-catalog")?.checked),
    });
  });
  document.getElementById("btn-scan-pause")?.addEventListener("click", handleTogglePauseScan);
  document.getElementById("btn-scan-cancel").addEventListener("click", handleCancelScan);
  document.getElementById("btn-banner-scan-cancel")?.addEventListener("click", handleCancelScan);
  document.getElementById("btn-banner-scan-details")?.addEventListener("click", openScanModal);
  document.getElementById("btn-browse-up").addEventListener("click", () => {
    if (!state.browsePath) return;
    const cleaned = state.browsePath.replace(/[\\/]+$/, "");
    const idx = Math.max(cleaned.lastIndexOf("\\"), cleaned.lastIndexOf("/"));
    loadFolderBrowser(idx <= 2 ? "" : cleaned.slice(0, idx));
  });
  document.getElementById("folder-browser-list").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-browse-dir]");
    if (btn) loadFolderBrowser(btn.dataset.browseDir);
  });

  document.getElementById("btn-new-collection").addEventListener("click", () => {
    document.getElementById("col-name-input").value = "";
    document.getElementById("collection-modal").hidden = false;
  });
  document.getElementById("btn-col-close").addEventListener("click", () => {
    document.getElementById("collection-modal").hidden = true;
  });
  document.getElementById("btn-col-save").addEventListener("click", async () => {
    const name = document.getElementById("col-name-input").value.trim();
    if (!name) return;
    const color = document.getElementById("col-color-input").value;
    await api.createCollection({ name, color });
    document.getElementById("collection-modal").hidden = true;
    showToast(t("toast_col_created", { name }));
    refreshCurrentView();
  });

  document.getElementById("btn-open-rules").addEventListener("click", openRulesModal);
  document.getElementById("btn-rules-close").addEventListener("click", () => {
    document.getElementById("rules-modal").hidden = true;
  });
  document.getElementById("btn-rule-add").addEventListener("click", async () => {
    const pattern = document.getElementById("rule-pattern").value.trim();
    if (!pattern) return;
    await api.createRule({
      pattern_type: document.getElementById("rule-type").value,
      pattern,
      target_theme: document.getElementById("rule-theme").value,
    });
    document.getElementById("rule-pattern").value = "";
    openRulesModal();
  });
  document.getElementById("rules-list").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-del-rule]");
    if (!btn) return;
    await api.deleteRule(Number(btn.dataset.delRule));
    openRulesModal();
  });
  document.getElementById("btn-reclassify-all").addEventListener("click", async () => {
    const res = await api.reclassifyAll();
    showToast(t("toast_reclassified", { n: res.updated }));
    refreshCurrentView();
  });

  document.getElementById("btn-organize-close").addEventListener("click", () => {
    document.getElementById("organize-modal").hidden = true;
  });
  let orgPreviewToken = "";
  const orgModeSel = document.getElementById("org-mode-select");
  const orgPatternWrap = document.getElementById("org-pattern-wrap");
  const orgExecBtn = document.getElementById("btn-org-execute");
  const orgHistWrap = document.getElementById("org-history-wrap");

  async function refreshOrganizerHistory() {
    const histList = document.getElementById("org-history-list");
    if (!histList) return;
    try {
      const res = await api.organizerHistory();
      const batches = res.batches || [];
      if (!batches.length) {
        histList.innerHTML = "";
        return;
      }
      histList.innerHTML = batches
        .map((b) => {
          const undone = b.status === "undone";
          return `<div class="rule-row">
            <span><strong>${escapeHtml(b.created_at)}</strong> · ${b.moved_count} · <span class="mono-path">${escapeHtml(b.target_root)}</span></span>
            ${
              undone
                ? `<span class="muted">${escapeHtml(t("org_undone_badge"))}</span>`
                : `<button class="btn-secondary btn-org-undo" data-batch-id="${escapeHtml(b.batch_id)}">${escapeHtml(t("org_undo_btn"))}</button>`
            }
          </div>`;
        })
        .join("");
      histList.querySelectorAll(".btn-org-undo").forEach((btn) => {
        btn.addEventListener("click", async () => {
          try {
            const u = await api.organizerUndo(btn.dataset.batchId);
            showToast(t("toast_undo_ok", { n: u.restored_count }));
            refreshOrganizerHistory();
            refreshCurrentView();
          } catch (err) {
            showToast(err.message);
          }
        });
      });
    } catch {
      // ignore
    }
  }

  function syncOrganizerModeUI() {
    const isMove = orgModeSel && orgModeSel.value === "move";
    if (orgPatternWrap) orgPatternWrap.hidden = !isMove;
    if (orgHistWrap) orgHistWrap.hidden = !isMove;
    if (orgExecBtn) {
      orgExecBtn.textContent = isMove ? t("org_execute_move") : t("org_execute");
      orgExecBtn.disabled = true;
    }
    orgPreviewToken = "";
    if (isMove) refreshOrganizerHistory();
  }
  orgModeSel?.addEventListener("change", syncOrganizerModeUI);

  document.getElementById("btn-org-preview").addEventListener("click", async () => {
    const target = document.getElementById("org-target-path").value.trim();
    if (!target) return;
    const isMove = orgModeSel && orgModeSel.value === "move";
    try {
      if (isMove) {
        const pattern = document.getElementById("org-pattern-select")?.value || "{project}/{theme}/{filename}";
        const res = await api.organizerPreview({
          model_ids: [...state.selectedIds],
          target_root: target,
          pattern,
        });
        orgPreviewToken = res.preview_token || "";
        document.getElementById("org-preview-list").innerHTML =
          `<div class="muted" style="margin-bottom:6px;">${res.planned_count} / ${res.skipped_count} skipped</div>` +
          (res.moves || [])
            .map((it) => `<div class="rule-row"><span class="mono-path">${escapeHtml(it.old_path)} → ${escapeHtml(it.new_path)}</span></div>`)
            .join("");
        orgExecBtn.disabled = res.planned_count === 0;
      } else {
        const res = await api.organizeExport({ model_ids: [...state.selectedIds], target_root: target, dry_run: true });
        document.getElementById("org-preview-list").innerHTML =
          `<div class="muted" style="margin-bottom:6px;">${res.total_files} · ${formatBytes(res.total_bytes)}</div>` +
          res.items
            .map((it) => `<div class="rule-row"><span class="mono-path">${escapeHtml(it.dest_path)}</span></div>`)
            .join("");
        orgExecBtn.disabled = res.total_files === 0;
      }
    } catch (err) {
      showToast(err.message);
    }
  });
  document.getElementById("btn-org-execute").addEventListener("click", async () => {
    const target = document.getElementById("org-target-path").value.trim();
    if (!target) return;
    const isMove = orgModeSel && orgModeSel.value === "move";
    try {
      if (isMove) {
        const pattern = document.getElementById("org-pattern-select")?.value || "{project}/{theme}/{filename}";
        const res = await api.organizerExecute({
          model_ids: [...state.selectedIds],
          target_root: target,
          pattern,
          preview_token: orgPreviewToken,
        });
        showToast(t("toast_moved_phys", { n: res.moved_count }));
        orgPreviewToken = "";
        orgExecBtn.disabled = true;
        refreshOrganizerHistory();
        refreshCurrentView();
      } else {
        const res = await api.organizeExport({ model_ids: [...state.selectedIds], target_root: target, dry_run: false });
        showToast(t("toast_copied", { n: res.copied_count, dest: res.target_root }));
        document.getElementById("organize-modal").hidden = true;
      }
    } catch (err) {
      showToast(err.message);
    }
  });

  document.addEventListener("click", (e) => {
    const proxyBtn = e.target.closest("[data-proxy-click]");
    if (!proxyBtn) return;
    const menu = proxyBtn.closest("details.mobile-overflow-menu");
    if (menu) menu.open = false;
    const selector = proxyBtn.dataset.proxyClick;
    if (selector) document.querySelector(selector)?.click();
  });

  document.addEventListener("keydown", (e) => {
    const topModal = getTopmostVisibleModal();
    if (e.key === "Tab") {
      if (topModal) {
        const focusables = getFocusableElements(topModal);
        if (focusables.length > 0) {
          const first = focusables[0];
          const last = focusables[focusables.length - 1];
          if (e.shiftKey) {
            if (document.activeElement === first || !topModal.contains(document.activeElement)) {
              e.preventDefault();
              last.focus();
            }
          } else if (document.activeElement === last || !topModal.contains(document.activeElement)) {
            e.preventDefault();
            first.focus();
          }
        }
        return;
      }
    }
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      if (topModal) return;
      e.preventDefault();
      document.getElementById("search-input").focus();
    } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "p") {
      if (topModal && topModal.id !== "cmd-palette-modal") return;
      e.preventDefault();
      openCommandPalette();
    } else if (e.key === "Escape") {
      if (!document.getElementById("cmd-palette-modal").hidden) {
        closeCommandPalette();
        return;
      }
      if (!document.getElementById("compare-modal").hidden) {
        closeCompareModal();
        return;
      }
      if (!document.getElementById("viewer-modal").hidden) {
        closeViewer();
        return;
      }
      for (const id of [
        "scan-modal",
        "rules-modal",
        "organize-modal",
        "collection-modal",
        "smart-view-modal",
        "ai-modal",
        "draco-modal",
        "printers-modal",
      ]) {
        const el = document.getElementById(id);
        if (el && !el.hidden) closeModalA11y(id);
      }
      closeMobileSidebar();
    } else if (
      state.activeModel &&
      topModal?.id === "viewer-modal" &&
      document.activeElement?.tagName !== "INPUT" &&
      document.activeElement?.tagName !== "TEXTAREA" &&
      document.activeElement?.tagName !== "SELECT" &&
      !document.activeElement?.isContentEditable
    ) {
      if (e.key.toLowerCase() === "f") viewer?.setCameraPreset("fit");
      if (e.key.toLowerCase() === "w") document.getElementById("btn-3d-wireframe").click();
      if (e.key.toLowerCase() === "g") document.getElementById("btn-3d-grid").click();
    }
  });
}

let dracoPollTimer = null;

function syncDracoFormVisibility() {
  const scope = document.getElementById("draco-scope")?.value || "all";
  const driveWrap = document.getElementById("draco-drive-wrap");
  if (driveWrap) driveWrap.hidden = scope !== "drive";

  const profile = document.getElementById("draco-profile")?.value || "lossless";
  const paramWrap = document.getElementById("draco-param-wrap");
  const paramLabel = document.getElementById("draco-param-label");
  const paramInput = document.getElementById("draco-param-input");
  if (paramWrap && paramLabel && paramInput) {
    if (profile === "tolerance") {
      paramWrap.hidden = false;
      paramLabel.textContent = t("draco_tol_label");
      paramInput.step = "0.001";
      paramInput.min = "0.0001";
      paramInput.max = "10";
      if (!paramInput.value || Number(paramInput.value) > 5) paramInput.value = "0.001";
    } else if (profile === "fixed_bits") {
      paramWrap.hidden = false;
      paramLabel.textContent = t("draco_bits_label");
      paramInput.step = "1";
      paramInput.min = "8";
      paramInput.max = "29";
      if (!paramInput.value || Number(paramInput.value) < 8) paramInput.value = "16";
    } else {
      paramWrap.hidden = true;
    }
  }

  const orig = document.getElementById("draco-originals")?.value || "keep";
  const mirrorWrap = document.getElementById("draco-mirror-wrap");
  if (mirrorWrap) mirrorWrap.hidden = orig !== "mirror";
}

function buildDracoPayload(extra = {}) {
  const scope = document.getElementById("draco-scope")?.value || "all";
  const profile = document.getElementById("draco-profile")?.value || "lossless";
  const paramVal = Number(document.getElementById("draco-param-input")?.value || 0);
  const payload = {
    scope,
    model_ids: scope === "selection" ? [...state.selectedIds] : [],
    drive: scope === "drive" ? (document.getElementById("draco-drive-select")?.value || "") : "",
    profile,
    keep_topology: Boolean(document.getElementById("chk-draco-topology")?.checked),
    ...extra,
  };
  if (profile === "tolerance") payload.tolerance_mm = paramVal || 0.001;
  if (profile === "fixed_bits") payload.position_bits = Math.round(paramVal || 16);
  return payload;
}

function renderContextMenuStatus(res) {
  const btn = document.getElementById("btn-ctx-menu-toggle");
  const note = document.getElementById("ctx-menu-status");
  if (!btn || !note) return;
  if (!res || res.supported === false) {
    btn.hidden = true;
    note.textContent = "";
    return;
  }
  btn.hidden = false;
  btn.dataset.installed = res.installed ? "1" : "0";
  btn.textContent = t(res.installed ? "ctx_menu_uninstall" : "ctx_menu_install");
  note.textContent = t(res.installed ? "ctx_menu_installed_note" : "ctx_menu_not_installed_note");
}

async function refreshDracoEstimate(sample = false) {
  const box = document.getElementById("draco-estimate-box");
  if (!box) return;
  box.textContent = "…";
  try {
    const est = await api.dracoEstimate(buildDracoPayload({ sample }));
    if (!est.eligible_count) {
      box.textContent = t("draco_est_empty");
      return;
    }
    const errText = Number(est.theoretical_max_error_mm || 0).toFixed(est.theoretical_max_error_mm ? 4 : 3);
    box.innerHTML = `<span class="draco-kpi-gain">${escapeHtml(
      t("draco_est_summary", {
        count: est.eligible_count,
        cur: formatBytes(est.current_bytes),
        proj: formatBytes(est.projected_bytes),
        saved: formatBytes(est.saved_bytes),
        pct: est.saved_pct,
        err: errText,
      })
    )}</span>`;
  } catch (err) {
    box.textContent = err.message;
  }
}

function renderDracoStatus(st) {
  const box = document.getElementById("draco-progress-box");
  const label = document.getElementById("draco-status-label");
  const fill = document.getElementById("draco-progress-fill");
  const tele = document.getElementById("draco-telemetry");
  const list = document.getElementById("draco-results-list");
  if (!box || !st) return;
  box.hidden = false;
  const pct = st.total > 0 ? Math.min(100, Math.round((100 * st.processed) / st.total)) : 0;
  fill.style.width = `${pct}%`;
  label.textContent = st.running
    ? t("draco_running", { done: st.processed, total: st.total })
    : t("draco_done_title", {
        done: st.done_count,
        skipped: st.skipped_count,
        failed: st.failed_count,
        saved: formatBytes(st.saved_bytes),
        pct: st.saved_pct,
      });
  tele.textContent = st.current_file || "";
  const cancelBtn = document.getElementById("btn-draco-cancel");
  if (cancelBtn) cancelBtn.hidden = !st.running;

  const results = st.recent_results || [];
  list.innerHTML = results
    .slice()
    .reverse()
    .map((r) => {
      const cmpBtn =
        r.can_compare_3d && r.src_id && r.dst_id
          ? `<button class="mini-btn" data-draco-compare="${r.src_id},${r.dst_id}">${escapeHtml(t("draco_compare_btn"))}</button>`
          : "";
      const detail =
        r.state === "done"
          ? `${formatBytes(r.size_before)} → ${formatBytes(r.size_after)} (-${r.saved_pct}%, Δ≤${r.max_error_mm} mm)`
          : `${r.state}: ${r.reason || ""}`;
      return `<div class="draco-result-row"><span><strong>${escapeHtml(r.dst_filename || r.filename)}</strong> · <span class="muted">${escapeHtml(detail)}</span></span>${cmpBtn}</div>`;
    })
    .join("");
}

function pollDracoStatus() {
  if (dracoPollTimer) clearTimeout(dracoPollTimer);
  api
    .dracoStatus()
    .then((st) => {
      renderDracoStatus(st);
      if (st.running) {
        dracoPollTimer = setTimeout(pollDracoStatus, 500);
      } else {
        dracoPollTimer = null;
        refreshCurrentView();
      }
    })
    .catch(() => {
      dracoPollTimer = null;
    });
}

async function startDracoBatchFromModal() {
  const originals = document.getElementById("draco-originals")?.value || "keep";
  const mirrorDir = document.getElementById("draco-mirror-dir")?.value.trim() || "";
  let confirmReplace = false;
  if (originals === "replace_trash") {
    if (!window.confirm(t("draco_confirm_replace"))) return;
    confirmReplace = true;
  }
  try {
    const st = await api.dracoCompress(
      buildDracoPayload({
        originals,
        mirror_dir: mirrorDir,
        confirm_replace: confirmReplace,
      })
    );
    renderDracoStatus(st);
    pollDracoStatus();
  } catch (err) {
    showToast(err.message);
  }
}

async function openDracoModal(preferredScope = "") {
  const modal = document.getElementById("draco-modal");
  if (!modal) return;
  modal.hidden = false;

  const scopeSel = document.getElementById("draco-scope");
  if (scopeSel) {
    if (preferredScope) {
      scopeSel.value = preferredScope;
    } else {
      scopeSel.value = state.selectedIds.size > 0 ? "selection" : "all";
    }
  }

  const drvSel = document.getElementById("draco-drive-select");
  if (drvSel) {
    const drives = state.drives.length ? state.drives.map((d) => d.drive || d.root).filter(Boolean) : [];
    drvSel.innerHTML = drives.map((d) => `<option value="${escapeHtml(d)}">${escapeHtml(d)}</option>`).join("");
  }

  syncDracoFormVisibility();
  refreshDracoEstimate(false);
  refreshDracoColdCampaignChip();
  api.getContextMenuStatus().then(renderContextMenuStatus).catch(() => {});
  api.getExplorerThumbsStatus().then(renderThumbProviderStatus).catch(() => {});
  api
    .dracoStatus()
    .then((st) => {
      if (st.running || (st.recent_results && st.recent_results.length > 0)) {
        renderDracoStatus(st);
        if (st.running) pollDracoStatus();
      }
    })
    .catch(() => {});
}

function renderThumbProviderStatus(st) {
  const btn = document.getElementById("btn-thumb-provider-toggle");
  if (!btn) return;
  if (!st || !st.supported) {
    btn.hidden = true;
    return;
  }
  btn.hidden = false;
  btn.dataset.installed = st.installed ? "1" : "0";
  btn.textContent = st.installed ? t("thumb_prov_uninstall") : t("thumb_prov_install");
}

function initV22Features() {
  // 1. Lifecycle heartbeat + clean quit
  const tabId = `tab_${Math.random().toString(36).slice(2, 10)}`;
  api.lifecycleHeartbeat(tabId).catch(() => {});
  setInterval(() => {
    api.lifecycleHeartbeat(tabId).catch(() => {});
  }, 10000);
  window.addEventListener("pagehide", () => {
    api.lifecycleClientCloseKeepalive(tabId);
  });

  document.getElementById("btn-quit-app")?.addEventListener("click", async () => {
    if (!window.confirm(t("quit_confirm_prompt"))) return;
    try {
      showToast(t("toast_quit_confirm"));
      await api.lifecycleShutdown();
      setTimeout(() => window.close(), 350);
    } catch (err) {
      showToast(err.message);
    }
  });

  // 2. Explorer Thumbnail Provider toggle
  document.getElementById("btn-thumb-provider-toggle")?.addEventListener("click", async () => {
    const btn = document.getElementById("btn-thumb-provider-toggle");
    const action = btn.dataset.installed === "1" ? "uninstall" : "install";
    try {
      const st = await api.setExplorerThumbs(action);
      renderThumbProviderStatus(st);
      showToast(t(st.installed ? "toast_thumb_prov_installed" : "toast_thumb_prov_uninstalled"));
    } catch (err) {
      showToast(err.message);
    }
  });

  // 3. Printability Doctor & 1-Click Mesh Repair
  function renderAuditBox(audit, extraHtml = "") {
    const box = document.getElementById("inspector-print-audit-box");
    if (!box || !audit) return;
    const statusKey =
      audit.status === "ready"
        ? "doctor_ready"
        : audit.status === "warning"
          ? "doctor_warning"
          : "doctor_needs_repair";
    box.hidden = false;
    box.innerHTML =
      `<div><strong>${escapeHtml(t(statusKey))}</strong> · ${escapeHtml(t("doctor_score", { score: audit.score }))}</div>` +
      `<div class="muted" style="font-size:11.5px;margin-top:4px;">` +
      `${escapeHtml(t("doctor_open_edges", { n: audit.open_edges_count }))} · ` +
      `${escapeHtml(t("doctor_non_manifold", { n: audit.non_manifold_edges_count }))} · ` +
      `${escapeHtml(t("doctor_overhangs", { pct: audit.overhang_45_percent }))}` +
      `</div>` +
      extraHtml;
  }

  document.getElementById("btn-insp-print-audit")?.addEventListener("click", async () => {
    if (!state.activeModel) return;
    const targetId = state.activeModel.id;
    const vGen = viewerLoadGeneration;
    try {
      const res = await api.getPrintAudit(targetId);
      if (vGen !== viewerLoadGeneration || !state.activeModel || state.activeModel.id !== targetId) return;
      renderAuditBox(res.audit);
    } catch (err) {
      if (!isAbortError(err) && vGen === viewerLoadGeneration) showToast(err.message);
    }
  });

  document.getElementById("btn-insp-mesh-repair")?.addEventListener("click", async () => {
    if (!state.activeModel) return;
    const origId = state.activeModel.id;
    const vGen = viewerLoadGeneration;
    try {
      const res = await api.repairModelMesh(origId, ".stl");
      if (vGen === viewerLoadGeneration && state.activeModel && state.activeModel.id === origId) {
        const cmpHtml = res.new_model_id
          ? `<div style="margin-top:6px;"><button id="btn-audit-compare-repaired" class="btn-secondary">${escapeHtml(t("draco_compare_btn"))}</button></div>`
          : "";
        renderAuditBox(res.after, cmpHtml);
        document.getElementById("btn-audit-compare-repaired")?.addEventListener("click", () => {
          closeViewer();
          openCompareModal(origId, res.new_model_id);
        });
      }
      showToast(
        t("doctor_repaired_ok", {
          name: res.new_model?.filename || "repaired.stl",
          before: res.before?.score ?? "?",
          after: res.after?.score ?? "?",
        }),
      );
      refreshCurrentView();
    } catch (err) {
      if (!isAbortError(err)) showToast(err.message);
    }
  });

  // 4. Klipper / Moonraker Network Printers Modal
  let moonrakerTargetModelId = null;

  function syncPrinterProtocolUi() {
    const protoSel = document.getElementById("prt-protocol-select");
    const isBambu = protoSel && protoSel.value === "bambu_lan";
    const serialWrap = document.getElementById("prt-serial-wrap");
    const lblUrl = document.getElementById("lbl-prt-url");
    const urlIn = document.getElementById("prt-url-input");
    const lblKey = document.getElementById("lbl-prt-apikey");
    const keyIn = document.getElementById("prt-apikey-input");
    if (serialWrap) serialWrap.hidden = !isBambu;
    if (lblUrl) lblUrl.textContent = isBambu ? t("net_prt_host_bambu") : t("net_prt_url");
    if (urlIn) urlIn.placeholder = isBambu ? "192.168.1.60" : "http://voron350.local:7125";
    if (lblKey) lblKey.textContent = isBambu ? t("net_prt_access_code") : t("net_prt_key");
    if (keyIn) keyIn.placeholder = isBambu ? "12345678" : "";
  }

  document.getElementById("prt-protocol-select")?.addEventListener("change", syncPrinterProtocolUi);

  async function renderNetworkPrintersModal() {
    syncPrinterProtocolUi();
    const tplWrap = document.getElementById("net-printer-templates");
    const listWrap = document.getElementById("net-printers-list");
    if (!tplWrap || !listWrap) return;
    try {
      const data = await api.getNetworkPrinters();
      const templates = data.templates || [];
      const printers = data.printers || [];
      tplWrap.innerHTML = templates
        .map(
          (tp) =>
            `<button class="btn-secondary btn-net-tpl" data-proto="${escapeHtml(tp.protocol || "moonraker")}" data-name="${escapeHtml(tp.name)}" data-url="${escapeHtml(tp.protocol === "bambu_lan" ? tp.host || tp.base_url : tp.base_url)}" data-plate="${escapeHtml(tp.plate_mm)}">+ ${escapeHtml(tp.name)}</button>`,
        )
        .join("");
      tplWrap.querySelectorAll(".btn-net-tpl").forEach((b) => {
        b.addEventListener("click", () => {
          const protoSel = document.getElementById("prt-protocol-select");
          if (protoSel) protoSel.value = b.dataset.proto || "moonraker";
          syncPrinterProtocolUi();
          document.getElementById("prt-name-input").value = b.dataset.name || "";
          document.getElementById("prt-url-input").value = b.dataset.url || "";
        });
      });

      if (!printers.length) {
        listWrap.innerHTML = `<div class="muted">${escapeHtml(t("net_prt_empty"))}</div>`;
        return;
      }

      listWrap.innerHTML = printers
        .map(
          (p) => `<div class="rule-row" data-pid="${escapeHtml(p.id)}">
            <div>
              <strong>${escapeHtml(p.name)}</strong>
              <span class="badge-pill" style="margin-left:6px;">${escapeHtml(p.protocol === "bambu_lan" ? "Bambu LAN" : "Moonraker")}</span>
              <div class="muted mono-path" style="font-size:11.5px;">${escapeHtml(p.protocol === "bambu_lan" ? (p.host || p.base_url) + (p.serial ? " · SN " + p.serial : "") : p.base_url)}</div>
              <div class="muted prt-live-status" style="font-size:11.5px;"></div>
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap;">
              <button class="btn-secondary btn-prt-probe" data-pid="${escapeHtml(p.id)}">${escapeHtml(t("net_prt_probe"))}</button>
              ${
                moonrakerTargetModelId
                  ? `<button class="btn-primary btn-prt-send" data-pid="${escapeHtml(p.id)}">${escapeHtml(t("net_prt_send"))}</button>`
                  : ""
              }
              <button class="btn-danger-sm btn-prt-del" data-pid="${escapeHtml(p.id)}">${escapeHtml(t("net_prt_delete"))}</button>
            </div>
          </div>`,
        )
        .join("");

      listWrap.querySelectorAll(".btn-prt-probe").forEach((b) => {
        b.addEventListener("click", async () => {
          const row = b.closest(".rule-row");
          const statusEl = row?.querySelector(".prt-live-status");
          try {
            const st = await api.probeNetworkPrinter(b.dataset.pid);
            if (statusEl) {
              if (!st.online) {
                statusEl.textContent = `${t("net_prt_offline")}: ${st.error || ""}`;
              } else if (st.protocol === "bambu_lan") {
                const extLabel = st.extruder2_temp !== null && st.extruder2_temp !== undefined
                  ? `${st.extruder_temp ?? "—"} / ${st.extruder2_temp}`
                  : `${st.extruder_temp ?? "—"}`;
                const pctLabel = st.progress_pct !== null && st.progress_pct !== undefined ? `${st.progress_pct}%` : "—";
                statusEl.textContent = t("net_prt_online_bambu", {
                  state: st.print_state || st.state || "IDLE",
                  ext: extLabel,
                  bed: st.bed_temp ?? "—",
                  pct: pctLabel,
                });
              } else {
                statusEl.textContent = t("net_prt_online", {
                  state: st.state || "ready",
                  ext: st.extruder_temp ?? "—",
                  bed: st.bed_temp ?? "—",
                });
              }
            }
          } catch (err) {
            if (statusEl) statusEl.textContent = err.message;
          }
        });
      });

      listWrap.querySelectorAll(".btn-prt-send").forEach((b) => {
        b.addEventListener("click", async () => {
          if (!moonrakerTargetModelId) return;
          try {
            const up = await api.uploadToNetworkPrinter(b.dataset.pid, moonrakerTargetModelId, false);
            showToast(t("toast_prt_uploaded", { file: up.filename, printer: up.printer_name }));
          } catch (err) {
            showToast(err.message);
          }
        });
      });

      listWrap.querySelectorAll(".btn-prt-del").forEach((b) => {
        b.addEventListener("click", async () => {
          await api.deleteNetworkPrinter(b.dataset.pid);
          renderNetworkPrintersModal();
        });
      });
    } catch (err) {
      showToast(err.message);
    }
  }

  function openNetworkPrintersModal(modelId = null) {
    moonrakerTargetModelId = modelId;
    document.getElementById("printers-modal").hidden = false;
    renderNetworkPrintersModal();
  }

  document.getElementById("btn-open-printers")?.addEventListener("click", () => openNetworkPrintersModal(null));
  document.getElementById("btn-viewer-moonraker")?.addEventListener("click", () => {
    openNetworkPrintersModal(state.activeModel ? state.activeModel.id : null);
  });
  document.getElementById("btn-printers-close")?.addEventListener("click", () => {
    document.getElementById("printers-modal").hidden = true;
  });
  document.getElementById("btn-prt-save")?.addEventListener("click", async () => {
    const protocol = document.getElementById("prt-protocol-select")?.value || "moonraker";
    const name = document.getElementById("prt-name-input").value.trim();
    const baseUrl = document.getElementById("prt-url-input").value.trim();
    const apiKey = document.getElementById("prt-apikey-input").value.trim();
    const serial = document.getElementById("prt-serial-input")?.value.trim() || "";
    if (!name || !baseUrl) return;
    try {
      const payload = protocol === "bambu_lan"
        ? { protocol, name, host: baseUrl, api_key: apiKey, serial }
        : { protocol, name, base_url: baseUrl, api_key: apiKey };
      await api.saveNetworkPrinter(payload);
      document.getElementById("prt-apikey-input").value = "";
      showToast(t("toast_prt_saved"));
      renderNetworkPrintersModal();
    } catch (err) {
      showToast(err.message);
    }
  });

  // 5. Background AI Vision Batch Queue
  let aiPollTimer = null;
  function renderAiBatchStatus(st) {
    const box = document.getElementById("ai-batch-progress-box");
    const cancelBtn = document.getElementById("btn-ai-batch-cancel");
    const lbl = document.getElementById("ai-batch-status-label");
    const fill = document.getElementById("ai-batch-progress-fill");
    const tel = document.getElementById("ai-batch-telemetry");
    if (!box || !st) return;
    if (st.status === "idle" && !st.total) return;
    box.hidden = false;
    const running = st.status === "running" || st.status === "cancelling";
    if (cancelBtn) cancelBtn.hidden = !running;
    const pct = st.total > 0 ? Math.round((st.processed / st.total) * 100) : 100;
    if (fill) fill.style.width = `${pct}%`;
    if (lbl) {
      lbl.textContent = running
        ? t("ai_queue_running", { done: st.processed, total: st.total })
        : t("ai_queue_done", { updated: st.updated, errors: st.errors });
    }
    if (tel) tel.textContent = st.current_file ? `${st.provider} · ${st.current_file}` : `${st.provider} · ${st.status}`;
  }

  function pollAiBatchStatus() {
    clearTimeout(aiPollTimer);
    aiPollTimer = setTimeout(async () => {
      try {
        const st = await api.aiBatchStatus();
        renderAiBatchStatus(st);
        if (st.status === "running" || st.status === "cancelling") {
          pollAiBatchStatus();
        } else {
          refreshCurrentView();
        }
      } catch {
        // ignore
      }
    }, 600);
  }

  document.getElementById("btn-ai-batch-start")?.addEventListener("click", async () => {
    const scope = document.getElementById("ai-batch-scope")?.value || "unclassified";
    const delaySec = Number(document.getElementById("ai-batch-delay")?.value || 0.5);
    try {
      const st = await api.aiBatchStart({
        scope,
        model_ids: [...state.selectedIds],
        delay_sec: delaySec,
        apply: true,
      });
      renderAiBatchStatus(st);
      if (st.status === "running") pollAiBatchStatus();
    } catch (err) {
      showToast(err.message);
    }
  });

  document.getElementById("btn-ai-batch-cancel")?.addEventListener("click", async () => {
    try {
      const st = await api.aiBatchCancel();
      renderAiBatchStatus(st);
    } catch (err) {
      showToast(err.message);
    }
  });
}

function handleCliHashRoutes() {
  const raw = window.location.hash.replace(/^#/, "");
  if (!raw) return;
  const params = new URLSearchParams(raw);
  const modelId = Number(params.get("model") || 0);
  const selId = Number(params.get("select") || 0);
  if (selId > 0) {
    state.selectedIds.clear();
    state.selectedIds.add(selId);
    updateBatchBar();
  }
  if (modelId > 0) {
    openViewer(modelId);
  } else if (params.get("draco") === "1") {
    openDracoModal(selId > 0 ? "selection" : "all");
  }
}

/* ---------- v2.5 Studio UX Helpers ---------- */

function renderStackedGalleryItems(items) {
  const groups = new Map();
  for (const m of items || []) {
    const key = m.parent_dir || m.project_name || `__single_${m.id}`;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(m);
  }
  const cards = [];
  for (const [folder, parts] of groups.entries()) {
    if (parts.length < 2) {
      cards.push(renderModelCard(parts[0], state.selectedIds, state.thumbBust));
      continue;
    }
    const rep = parts[0];
    const bust = state.thumbBust.get(rep.id) || 0;
    const thumbUrl = `/api/models/${rep.id}/thumbnail${bust ? `?t=${bust}` : ""}`;
    const totalSize = parts.reduce((acc, p) => acc + Number(p.size_bytes || 0), 0);
    const title = rep.project_name || folder.split(/[\\/]/).filter(Boolean).pop() || rep.filename;
    cards.push(`
      <article class="model-card stack-card" data-stack-folder="${escapeHtml(folder)}" data-stack-drive="${escapeHtml(rep.drive || "")}" tabindex="0">
        <div class="card-thumb-wrap" data-can-mv="0">
          <img class="card-thumb" src="${thumbUrl}" alt="${escapeHtml(title)}" loading="lazy" />
          <span class="stack-count-badge">×${parts.length}</span>
        </div>
        <div class="card-body">
          <div class="card-title" title="${escapeHtml(title)}">📁 ${escapeHtml(title)}</div>
          <div class="card-meta">
            <span>${escapeHtml(t("v25_stack_parts_badge", { n: parts.length }))}</span>
            <span>${escapeHtml(formatBytes(totalSize))}</span>
          </div>
          <div class="card-footer">
            <span class="badge-pill">${escapeHtml(rep.drive || "")}</span>
            <span class="muted" style="font-size:11px;">${escapeHtml(translateTheme(rep.theme || ""))}</span>
          </div>
        </div>
      </article>
    `);
  }
  return cards.join("");
}

function enhanceDuplicatesViewV25(gallery, dupRes, gen = galleryLoadGen) {
  if (!gallery || !dupRes) return;
  const wastedByDrive = dupRes.wasted_by_drive || {};
  const autoIds = Array.isArray(dupRes.auto_quarantine_ids) ? dupRes.auto_quarantine_ids : [];
  const driveEntries = Object.entries(wastedByDrive).filter(([, bytes]) => Number(bytes) > 0);

  const bar = document.createElement("div");
  bar.className = "v25-dup-bar";
  const chipsHtml = driveEntries.length
    ? `<div class="v25-drive-chips">
         <span class="muted" style="font-size:12px;margin:0;">${escapeHtml(t("v25_dup_wasted_by_drive"))}</span>
         ${driveEntries
           .map(
             ([drv, bytes]) =>
               `<span class="v25-drive-chip"><strong>${escapeHtml(drv)}</strong> · ${escapeHtml(formatBytes(bytes))}</span>`
           )
           .join("")}
       </div>`
    : `<div class="v25-drive-chips"></div>`;
  const phase3BtnHtml = `<button id="btn-dup-run-phase3" class="btn-secondary">${escapeHtml(t("v252_dup_run_phase3_btn"))}</button>`;
  const autoBtnHtml = `<button id="btn-dup-auto-quarantine" class="btn-primary" ${autoIds.length ? "" : "disabled"} title="${escapeHtml(autoIds.length ? "" : t("v25_dup_auto_quarantine_none"))}">${escapeHtml(t("v25_dup_auto_quarantine_btn", { n: autoIds.length }))}</button>`;
  bar.innerHTML = `${chipsHtml}<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">${phase3BtnHtml}${autoBtnHtml}</div>`;

  const header = gallery.querySelector(".section-header");
  if (header && header.nextSibling) {
    gallery.insertBefore(bar, header.nextSibling);
  } else {
    gallery.prepend(bar);
  }

  api
    .getQuarantinedModels({ signal: galleryAbortController?.signal })
    .then((qRes) => {
      if (gen !== galleryLoadGen || state.view !== "duplicates") return;
      const items = qRes.items || [];
      if (!items.length) return;
      const details = document.createElement("details");
      details.id = "dup-quarantine-details";
      details.className = "v25-quarantine-panel";
      details.innerHTML = `
        <summary>${escapeHtml(t("v25_dup_quarantine_panel", { n: items.length }))}</summary>
        <div style="margin-top:8px;display:flex;justify-content:flex-end;">
          <button id="btn-dup-restore-all" class="btn-secondary">${escapeHtml(t("v25_dup_restore_all_btn"))}</button>
        </div>
        <div class="rules-list" style="margin-top:8px;">
          ${items
            .map(
              (it) => `
              <div class="rule-row">
                <div>
                  <strong>${escapeHtml(it.filename)}</strong>
                  <div class="muted" style="font-size:11px;margin:0;">${escapeHtml(it.drive || "")} · ${escapeHtml(formatBytes(it.size_bytes))}</div>
                </div>
                <button class="btn-secondary" data-restore-id="${Number(it.id)}">${escapeHtml(t("v25_dup_restore_btn"))}</button>
              </div>`
            )
            .join("")}
        </div>
      `;
      gallery.appendChild(details);
    })
    .catch(() => {});
}

async function refreshInspectorBom(modelId) {
  const box = document.getElementById("inspector-bom-result");
  if (!box || !modelId) return;
  const gen = ++inspectorLoadGen;
  const vGen = viewerLoadGeneration;
  bomAbortController?.abort();
  bomAbortController = new AbortController();
  const material = document.getElementById("insp-bom-material")?.value || "PLA";
  const infillPct = Number(document.getElementById("insp-bom-infill")?.value || 15);
  try {
    const res = await api.getModelCostEstimate(
      modelId,
      { material, infill_pct: infillPct },
      { signal: bomAbortController.signal }
    );
    if (
      gen !== inspectorLoadGen ||
      vGen !== viewerLoadGeneration ||
      !state.activeModel ||
      state.activeModel.id !== modelId
    ) {
      return;
    }
    const est = res.estimate || {};
    const totalMins = Math.max(0, Math.round(Number(est.estimated_print_minutes || 0)));
    const timeStr = totalMins >= 60 ? `${Math.floor(totalMins / 60)}h ${totalMins % 60}m` : `${totalMins} min`;
    const rows = [
      [t("v25_bom_mass"), `${Number(est.grams || 0).toFixed(1)} g (${escapeHtml(est.material || material)})`],
      [t("v25_bom_cost"), `${Number(est.estimated_cost_eur || 0).toFixed(2)} €`],
      [t("v25_bom_length"), `${Number(est.meters_175mm || 0).toFixed(2)} m`],
      [t("v25_bom_time"), timeStr],
    ];
    box.innerHTML = rows
      .map(([k, v]) => `<div class="metric-box"><div class="k">${escapeHtml(k)}</div><div class="v">${v}</div></div>`)
      .join("");
  } catch (err) {
    if (!isAbortError(err) && gen === inspectorLoadGen && vGen === viewerLoadGeneration) {
      box.innerHTML = "";
    }
  }
}

async function refreshOllamaStatusBadge() {
  const badge = document.getElementById("ai-ollama-badge");
  const useBtn = document.getElementById("btn-ai-use-ollama");
  if (!badge) return;
  badge.textContent = t("v25_ollama_checking");
  badge.className = "v25-ollama-badge";
  if (useBtn) useBtn.hidden = true;
  try {
    const baseUrl = document.getElementById("ai-baseurl-input")?.value?.trim() || "";
    const st = await api.getOllamaStatus(baseUrl);
    if (st.online) {
      const count = (st.vision_models?.length || st.models?.length || 0);
      badge.textContent = t("v25_ollama_online", { n: count });
      badge.className = "v25-ollama-badge online";
      if (useBtn) {
        useBtn.hidden = false;
        useBtn.dataset.recommendedModel = st.recommended_model || (st.models && st.models[0]) || "";
        useBtn.dataset.baseUrl = st.base_url || "http://127.0.0.1:11434";
      }
    } else {
      badge.textContent = t("v25_ollama_offline");
      badge.className = "v25-ollama-badge offline";
    }
  } catch {
    badge.textContent = t("v25_ollama_offline");
    badge.className = "v25-ollama-badge offline";
  }
}

async function refreshDracoColdCampaignChip() {
  const chip = document.getElementById("draco-cold-campaign-chip");
  if (!chip) return;
  try {
    const res = await api.getDracoColdCampaign({ min_size_mb: 5, min_age_days: 30, tier: "nas", profile: "lossless" });
    chip.hidden = false;
    if (Number(res.eligible_count || 0) > 0) {
      chip.textContent = t("v25_draco_cold_chip", {
        n: res.eligible_count,
        gb: Number(res.estimated_saved_gb || 0).toFixed(2),
      });
    } else {
      chip.textContent = t("v25_draco_cold_empty");
    }
  } catch {
    chip.hidden = true;
  }
}

function initV25Features() {
  document.getElementById("insp-bom-material")?.addEventListener("change", () => {
    if (state.activeModel) refreshInspectorBom(state.activeModel.id);
  });
  document.getElementById("insp-bom-infill")?.addEventListener("change", () => {
    if (state.activeModel) refreshInspectorBom(state.activeModel.id);
  });

  document.getElementById("btn-insp-visual-pack")?.addEventListener("click", async () => {
    if (!state.activeModel) return;
    const targetId = state.activeModel.id;
    const vGen = viewerLoadGeneration;
    const btn = document.getElementById("btn-insp-visual-pack");
    const statusBox = document.getElementById("inspector-visual-pack-status");
    btn.disabled = true;
    if (statusBox) {
      statusBox.hidden = false;
      statusBox.textContent = t("v25_visual_pack_busy");
    }
    try {
      const res = await api.exportVisualPack(targetId, { frames: 24, size: 640 });
      const msg = t("v25_visual_pack_done", { zip: res.zip_path || res.output_dir || "OK" });
      if (statusBox && vGen === viewerLoadGeneration && state.activeModel?.id === targetId) {
        statusBox.hidden = false;
        statusBox.textContent = `✓ ${msg}`;
      }
      showToast(msg);
    } catch (err) {
      if (statusBox && vGen === viewerLoadGeneration && state.activeModel?.id === targetId) {
        statusBox.hidden = false;
        statusBox.textContent = `✕ ${err.message}`;
      }
      showToast(err.message);
    } finally {
      btn.disabled = false;
    }
  });

  document.getElementById("btn-ai-use-ollama")?.addEventListener("click", () => {
    const btn = document.getElementById("btn-ai-use-ollama");
    const sel = document.getElementById("ai-provider-select");
    if (sel) sel.value = "ollama";
    const modelInp = document.getElementById("ai-model-input");
    if (modelInp && btn.dataset.recommendedModel) modelInp.value = btn.dataset.recommendedModel;
    const baseInp = document.getElementById("ai-baseurl-input");
    if (baseInp && btn.dataset.baseUrl) baseInp.value = btn.dataset.baseUrl;
  });

  document.getElementById("btn-ai-suggest-rules")?.addEventListener("click", async () => {
    const listBox = document.getElementById("ai-suggested-rules-list");
    if (!listBox) return;
    try {
      const res = await api.getSuggestedRules();
      const items = res.suggestions || [];
      if (!items.length) {
        listBox.innerHTML = `<div class="muted" style="font-size:12px;">${escapeHtml(t("v25_learn_rules_empty"))}</div>`;
        return;
      }
      listBox.innerHTML = items
        .slice(0, 12)
        .map(
          (s) => `
          <div class="rule-row">
            <div>
              <strong>${escapeHtml(s.pattern)}</strong> → ${escapeHtml(translateTheme(s.theme))}
              <div class="muted" style="font-size:11px;margin:0;">${Number(s.support_count || 0)}× · ${Math.round(Number(s.precision || 0) * 100)}%</div>
            </div>
            <button class="btn-secondary" data-apply-suggested-pattern="${escapeHtml(s.pattern)}" data-apply-suggested-theme="${escapeHtml(s.theme)}">${escapeHtml(t("v25_learn_rules_apply"))}</button>
          </div>`
        )
        .join("");
    } catch (err) {
      showToast(err.message);
    }
  });

  document.getElementById("ai-suggested-rules-list")?.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-apply-suggested-pattern]");
    if (!btn) return;
    const pattern = btn.dataset.applySuggestedPattern;
    const targetTheme = btn.dataset.applySuggestedTheme;
    try {
      await api.createRule({ pattern_type: "keyword", pattern, target_theme: targetTheme, priority: 85 });
      btn.disabled = true;
      showToast(t("v25_learn_rules_added", { pattern }));
    } catch (err) {
      showToast(err.message);
    }
  });

  document.getElementById("btn-sys-backup")?.addEventListener("click", async () => {
    const btn = document.getElementById("btn-sys-backup");
    const meta = document.getElementById("sys-backup-status");
    btn.disabled = true;
    try {
      const res = await api.createCatalogBackup();
      const msg = t("v25_backup_done", {
        file: res.filename || "backup.db.gz",
        size: formatBytes(res.size_bytes || 0),
      });
      if (meta) {
        meta.hidden = false;
        meta.textContent = msg;
      }
      showToast(msg);
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
    }
  });

  const refreshCacheStatsMeta = async () => {
    const meta = document.getElementById("sys-cache-status");
    if (!meta) return;
    try {
      const res = await api.getCacheStats();
      meta.hidden = false;
      meta.textContent = t("v252_sys_cache_meta", {
        cache_n: Number(res.preview_cache_files || 0),
        cache_size: formatBytes(res.preview_cache_bytes || 0),
        thumb_size: formatBytes(res.thumbnails_bytes || 0),
        db_size: formatBytes(res.db_size_bytes || 0),
      });
    } catch {
      // ignore startup cache stats failure
    }
  };

  document.getElementById("btn-sys-purge-glb")?.addEventListener("click", async () => {
    const btn = document.getElementById("btn-sys-purge-glb");
    btn.disabled = true;
    try {
      const res = await api.purgePreviewCache();
      showToast(
        t("v252_sys_purge_done", {
          n: Number(res.deleted_files || 0),
          size: formatBytes(res.freed_bytes || 0),
        })
      );
      await refreshCacheStatsMeta();
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
    }
  });

  document.getElementById("btn-sys-update-check")?.addEventListener("click", async () => {
    const badge = document.getElementById("sys-update-badge");
    if (!badge) return;
    try {
      const res = await api.checkSystemUpdate("general");
      badge.hidden = false;
      if (res.update_available && res.latest_version) {
        badge.className = "v25-update-badge has-update";
        badge.textContent = t("v25_update_available", { ver: res.latest_version });
      } else if (res.ok) {
        badge.className = "v25-update-badge";
        badge.textContent = t("v25_update_up_to_date", { ver: res.current_version || "2.6.0" });
      } else {
        badge.className = "v25-update-badge";
        badge.textContent = t("v25_update_offline", { ver: res.current_version || "2.6.0" });
      }
    } catch {
      badge.hidden = false;
      badge.className = "v25-update-badge";
      badge.textContent = t("v25_update_offline", { ver: "2.6.0" });
    }
  });

  refreshCacheStatsMeta();

  api
    .getCatalogBackups()
    .then((res) => {
      const n = (res.backups || []).length;
      const meta = document.getElementById("sys-backup-status");
      if (meta && n > 0) {
        meta.hidden = false;
        meta.textContent = t("v25_backup_count", { n });
      }
    })
    .catch(() => {});
}

loadPersistedState();
bindEvents();
initV22Features();
initV25Features();
api.getPrinters()
  .then((p) => {
    state.printers = p;
    populatePrinterSelect();
  })
  .catch(() => {});
api.getIntegrations()
  .then((res) => {
    const apps = res.apps || res.integrations || (Array.isArray(res) ? res : []);
    if (apps.length) {
      state.integrations = apps;
      populateIntegrationsSelect();
    }
  })
  .catch(() => {});
api.getSmartViews()
  .then((res) => {
    const sv = res.smart_views || (Array.isArray(res) ? res : []);
    if (sv.length && !state.smartViews.length) {
      state.smartViews = sv;
      const svBox = document.getElementById("sidebar-smart-views");
      if (svBox) renderSidebarFacets({ smart_views: sv, collections: state.collections });
    }
  })
  .catch(() => {});
api.getScanStatus()
  .then((st) => {
    const isPaused = st.status === "paused" || Boolean(st.paused);
    if (st.status === "scanning" || st.status === "cancelling" || isPaused) {
      state.scanPaused = isPaused;
      document.getElementById("scan-progress-box").hidden = false;
      pollScanStatus();
    }
  })
  .catch(() => {});
refreshCurrentView().then(handleCliHashRoutes);
window.addEventListener("hashchange", () => {
  handleCliHashRoutes();
});
