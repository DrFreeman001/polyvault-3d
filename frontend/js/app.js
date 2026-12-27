/** PolyVault 3D Main Application Controller (State, EN/FR i18n, URL/Storage Sync, Studio 3D, Compare & Command Palette) */

import { api } from "./api.js";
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
let queryGeneration = 0;
const pendingThumbPriorityIds = new Set();
let thumbPriorityTimer = null;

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

function showToast(msg) {
  const box = document.getElementById("toast-container");
  if (!box) return;
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 3400);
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
}

function closeMobileSidebar() {
  document.querySelector(".sidebar")?.classList.remove("open");
  const bd = document.getElementById("sidebar-backdrop");
  if (bd) bd.hidden = true;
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
  if (state.theme) pills.push(["theme", `${t("filter_pill_theme")}: ${translateTheme(state.theme)}`]);
  if (state.project) pills.push(["project", `${t("filter_pill_project")}: ${translateProject(state.project)}`]);
  if (state.drive) pills.push(["drive", `${t("filter_pill_drive")}: ${state.drive}`]);
  if (state.folder_prefix) pills.push(["folder_prefix", `${t("filter_pill_folder")}: ${state.folder_prefix}`]);
  if (state.ext) pills.push(["ext", `${t("filter_pill_format")}: ${state.ext.toUpperCase()}`]);
  if (state.plate_mm) pills.push(["plate_mm", `${t("filter_pill_plate")} ≤ ${state.plate_mm} mm`]);
  if (state.min_max_dim_mm) pills.push(["min_max_dim_mm", `${t("filter_pill_min_dim")} ${state.min_max_dim_mm} mm`]);
  if (state.recent_days) pills.push(["recent_days", `${t("filter_pill_recent")}: ${state.recent_days}d`]);
  if (state.offline_only) pills.push(["offline_only", t("filter_pill_offline")]);
  if (state.watertight_only) pills.push(["watertight_only", t("filter_pill_watertight")]);
  if (state.collection_id) {
    const c = state.collections.find((x) => String(x.id) === String(state.collection_id));
    pills.push(["collection_id", `${t("filter_pill_collection")}: ${c ? c.name : state.collection_id}`]);
  }
  if (state.q) pills.push(["q", `${t("filter_pill_search")}: "${state.q}"`]);

  if (pills.length === 0) {
    bar.hidden = true;
    bar.innerHTML = "";
    return;
  }
  bar.hidden = false;
  bar.innerHTML =
    pills
      .map(
        ([k, label]) =>
          `<span class="filter-pill">${escapeHtml(label)} <button data-clear-filter="${k}" aria-label="${escapeHtml(label)}">✕</button></span>`
      )
      .join("") +
    `<button class="btn-secondary btn-pin-view" id="btn-pin-smart-view">${escapeHtml(t("btn_pin_smart_view"))}</button>` +
    `<button class="link-btn" id="btn-reset-all-filters">${escapeHtml(t("btn_reset_filters"))}</button>`;
}

function getSmartViewLabel(sv) {
  if (state.lang === "en") {
    return sv.name_en || sv.label_en || sv.name || "";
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
            ? `<span class="smart-view-del" role="button" tabindex="0" data-del-smart-view="${escapeHtml(sv.id)}" title="${escapeHtml(t("rule_delete"))}">✕</span>`
            : "";
          return `
            <button class="nav-item ${isActive ? "active" : ""}" data-smart-view-id="${escapeHtml(sv.id)}">
              <span class="nav-icon">${escapeHtml(icon)}</span>
              <span>${escapeHtml(getSmartViewLabel(sv))}</span>
              ${countHtml}
              ${delHtml}
            </button>`;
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
  if (state.loadingMore || state.offset >= state.totalModels || gen !== queryGeneration) return;
  state.loadingMore = true;
  const sentinel = document.getElementById("gallery-scroll-sentinel");
  if (sentinel) sentinel.textContent = t("scroll_loading_more");

  try {
    const res = await api.queryModels({
      ...buildModelQueryParams(),
      limit: PAGE_SIZE,
      offset: state.offset,
    });
    if (gen !== queryGeneration) return;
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
    schedulePrioritizeThumbnails(newItems);
  } catch {
    // ignore transient scroll error
  } finally {
    if (gen === queryGeneration) state.loadingMore = false;
  }
}

async function refreshCurrentView() {
  const gen = ++queryGeneration;
  disconnectGalleryObserver();
  syncPersistedState();
  applyVisualPreferences();
  renderActiveFiltersBar();

  document.querySelectorAll(".sidebar .nav-item[data-view]").forEach((btn) => {
    btn.classList.toggle(
      "active",
      btn.dataset.view === state.view &&
        !state.theme &&
        !state.collection_id &&
        !state.drive &&
        !state.activeSmartViewId
    );
  });

  const gallery = document.getElementById("main-gallery");
  try {
    if (state.view === "dashboard") {
      const [dash, drvRes, facetsRes] = await Promise.all([
        api.getDashboard(),
        api.getDrives(),
        api.queryModels({ limit: 1 }),
      ]);
      if (gen !== queryGeneration) return;
      state.drives = drvRes.drives || [];
      if (state.builtinThemes.length === 0) populateThemeSelects(dash.builtin_themes);
      renderSidebarFacets(facetsRes.facets);
      gallery.innerHTML = renderDashboard(dash, state.drives, state.selectedIds, state.thumbBust);
      schedulePrioritizeThumbnails(dash.recent_models || []);
    } else if (state.view === "projects") {
      const [projRes, facetsRes] = await Promise.all([api.getProjects(), api.queryModels({ limit: 1 })]);
      if (gen !== queryGeneration) return;
      renderSidebarFacets(facetsRes.facets);
      gallery.innerHTML = renderProjectsView(projRes.projects || [], state.thumbBust);
    } else if (state.view === "duplicates") {
      const [dupRes, facetsRes] = await Promise.all([
        api.getDuplicates(state.dupStrategy),
        api.queryModels({ limit: 1 }),
      ]);
      if (gen !== queryGeneration) return;
      state.lastDuplicatesData = dupRes;
      renderSidebarFacets(facetsRes.facets);
      gallery.innerHTML = renderDuplicatesView(dupRes, state.dupTab);
      enhanceDuplicatesViewV25(gallery, dupRes);
    } else {
      state.offset = 0;
      state.loadedItems = [];
      state.loadingMore = false;

      const shouldShowFolders =
        state.view === "models" && Boolean(state.showFolders || state.drive || state.folder_prefix);

      const [res, folderData] = await Promise.all([
        api.queryModels({
          ...buildModelQueryParams(),
          limit: PAGE_SIZE,
          offset: 0,
        }),
        shouldShowFolders
          ? api.getFolders(state.drive, state.folder_prefix).catch(() => ({ folders: [], breadcrumbs: [] }))
          : Promise.resolve(null),
      ]);
      if (gen !== queryGeneration) return;

      state.loadedItems = res.items || [];
      state.totalModels = Number(res.total || 0);
      state.offset = state.loadedItems.length;

      renderSidebarFacets(res.facets);
      if (state.builtinThemes.length === 0) {
        const dash = await api.getDashboard();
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
    if (state.activeModel && !document.getElementById("viewer-modal").hidden) {
      renderViewerInspector(state.activeModel);
    }
  } catch (err) {
    gallery.innerHTML = `<div class="panel-card"><p style="color:var(--danger)">${escapeHtml(err.message)}</p></div>`;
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
  pill.textContent = fitInfo.fits ? t("viewer_bed_fits", { dims }) : t("viewer_bed_overflow", { dims });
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
        <div class="part-row">
          <button class="part-vis-btn ${p.visible ? "is-vis" : "is-muted"}" data-part-vis="${p.index}" aria-label="Toggle ${escapeHtml(p.name)}">👁</button>
          <span class="part-name" title="${escapeHtml(p.name)}">${escapeHtml(p.name)}</span>
          <span class="muted" style="margin:0;font-size:11px;">${formatNumber(p.faces)}</span>
          <button class="mini-btn part-solo-btn ${isSolo ? "active" : ""}" data-part-solo="${p.index}">${escapeHtml(t("insp_part_solo"))}</button>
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

function contrastColorForHex(hexStr) {
  const clean = String(hexStr || "").replace("#", "");
  if (clean.length < 6) return "#ffffff";
  const r = parseInt(clean.slice(0, 2), 16) || 0;
  const g = parseInt(clean.slice(2, 4), 16) || 0;
  const b = parseInt(clean.slice(4, 6), 16) || 0;
  const lum = 0.299 * r + 0.587 * g + 0.114 * b;
  return lum > 155 ? "#0b0e16" : "#f8fafc";
}

async function openViewer(modelId) {
  const modal = document.getElementById("viewer-modal");
  modal.hidden = false;

  if (!viewer) {
    viewer = new Studio3DViewer(document.getElementById("studio-canvas"));
  }
  viewer.start();

  const loading = document.getElementById("viewer-loading");
  const fallback = document.getElementById("viewer-fallback");
  loading.hidden = false;
  fallback.hidden = true;

  try {
    const m = await api.getModel(modelId);
    state.activeModel = m;
    renderViewerInspector(m);
    setupDicomInspector(m);

    document.getElementById("viewer-material").value = "original";
    document.getElementById("section-axis").value = "off";
    const sSlider = document.getElementById("section-slider");
    sSlider.value = "50";
    sSlider.disabled = true;
    const expSlider = document.getElementById("explode-slider");
    if (expSlider) expSlider.value = "0";
    const convSel = document.getElementById("viewer-convert-select");
    if (convSel) convSel.value = "";

    viewer.setMaterialMode("original");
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
    loading.hidden = true;
    renderInspectorParts();
    applySelectedViewerBed();

    if (!res.loaded) {
      fallback.textContent = m.ext === ".pycad" ? t("pycad_unbuilt_hint") : t("viewer_unavailable");
      fallback.hidden = false;
    }
  } catch (err) {
    loading.hidden = true;
    fallback.textContent = err.message;
    fallback.hidden = false;
  }
}

function renderViewerInspector(m) {
  const badge = document.getElementById("viewer-badge");
  badge.textContent = m.format_label;
  badge.style.background = m.badge_color;
  document.getElementById("viewer-filename").textContent = m.filename;
  document.getElementById("viewer-subtitle").textContent = `${translateProject(m.project_name)} · ${m.drive} · ${formatBytes(m.size_bytes)}`;

  const favBtn = document.getElementById("btn-viewer-fav");
  favBtn.textContent = m.favorite ? "★" : "☆";
  favBtn.style.color = m.favorite ? "#facc15" : "";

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
          const rawCol = typeof f === "string" ? f : f.color || f.hex || "#38bdf8";
          const hex = rawCol.startsWith("#") ? rawCol.slice(0, 7) : `#${rawCol.slice(0, 6)}`;
          const fg = contrastColorForHex(hex);
          const lbl =
            typeof f === "string"
              ? hex
              : [f.type || f.material || "PLA", f.weight_g ? `${f.weight_g}g` : ""].filter(Boolean).join(" · ") || hex;
          return `<span class="filament-pill" style="background:${escapeHtml(hex)};color:${fg};">${escapeHtml(lbl)}</span>`;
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
  document.getElementById("viewer-modal").hidden = true;
  if (viewer) {
    viewer.setLayFlatMode(false);
    viewer.setMeasureMode(false);
    viewer.stop();
  }
  state.activeModel = null;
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
  const modal = document.getElementById("compare-modal");
  modal.hidden = false;

  const syncChk = document.getElementById("chk-compare-sync");
  if (syncChk) syncChk.checked = true;
  const ghostBtn = document.getElementById("btn-compare-ghost");
  if (ghostBtn) {
    ghostBtn.classList.remove("active");
    ghostBtn.setAttribute("aria-pressed", "false");
  }
  compareGhostActive = false;

  compareViewerA = new Studio3DViewer(document.getElementById("compare-canvas-a"));
  compareViewerB = new Studio3DViewer(document.getElementById("compare-canvas-b"));
  compareViewerA.start();
  compareViewerB.start();

  try {
    const [mA, mB] = await Promise.all([api.getModel(idA), api.getModel(idB)]);
    compareModels = [mA, mB];

    document.getElementById("compare-title-a").textContent = mA.filename;
    document.getElementById("compare-sub-a").textContent = `${mA.format_label} · ${mA.drive} · ${formatBytes(mA.size_bytes)}`;
    document.getElementById("compare-title-b").textContent = mB.filename;
    document.getElementById("compare-sub-b").textContent = `${mB.format_label} · ${mB.drive} · ${formatBytes(mB.size_bytes)}`;
    renderCompareDiffStrip(mA, mB);

    await Promise.all([compareViewerA.loadModel(mA), compareViewerB.loadModel(mB)]);
    if (compareViewerA && compareViewerB) {
      compareViewerA.syncCameraTo(compareViewerB, true);
      compareViewerB.syncCameraTo(compareViewerA, true);
    }
  } catch (err) {
    showToast(err.message);
  }
}

function closeCompareModal() {
  const modal = document.getElementById("compare-modal");
  if (modal) modal.hidden = true;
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
  modal.hidden = false;
  const inp = document.getElementById("cmd-palette-input");
  inp.value = "";
  state.cmdActiveIndex = 0;
  renderCommandPaletteList();
  inp.focus();
}

function closeCommandPalette() {
  const modal = document.getElementById("cmd-palette-modal");
  if (modal) modal.hidden = true;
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
  sel._providers = cfg.providers || [];
  refreshOllamaStatusBadge();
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
  const dicomMode = document.getElementById("scan-dicom-filter-mode")?.value || "all";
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
  await api.startScan({ dicom_filter_mode: dicomMode, ...payload });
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
        refreshCurrentView().catch(() => {});
      }

      if (st.status === "completed" || st.status === "cancelled") {
        clearInterval(state.scanTimer);
        state.scanTimer = null;
        state.scanPaused = false;
        setCancelButtonsState(false);
        setPauseButtonState(false, true);
        if (liveBanner) liveBanner.hidden = true;
        document.getElementById("scan-status-label").textContent =
          st.status === "completed" ? t("scan_done", { n: st.matched_3d }) : t("scan_cancelled");
        showToast(
          st.status === "completed"
            ? t("toast_scan_done", { n: st.matched_3d })
            : t("toast_scan_cancelled")
        );
        await refreshCurrentView();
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
  document.getElementById("btn-open-sidebar").addEventListener("click", () => {
    document.querySelector(".sidebar").classList.add("open");
    document.getElementById("sidebar-backdrop").hidden = false;
  });
  document.getElementById("btn-close-sidebar").addEventListener("click", closeMobileSidebar);
  document.getElementById("sidebar-backdrop").addEventListener("click", closeMobileSidebar);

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
      const res = await api.setContextMenu(isInstalled ? "uninstall" : "install", getLang());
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
    });
    document.getElementById("ai-modal").hidden = true;
    showToast(t("toast_ai_saved"));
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

  mainGallery.addEventListener("click", async (e) => {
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
      await api.patchModel(id, { favorite: isFav });
      showToast(isFav ? t("toast_fav_added") : t("toast_fav_removed"));
      refreshCurrentView();
      return;
    }
    const revealBtn = e.target.closest("[data-reveal-id]");
    if (revealBtn) {
      e.stopPropagation();
      await api.revealModel(Number(revealBtn.dataset.revealId));
      showToast(t("toast_explorer_opened"));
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
    compareGhostActive = !compareGhostActive;
    btn.classList.toggle("active", compareGhostActive);
    btn.setAttribute("aria-pressed", String(compareGhostActive));
    if (compareGhostActive) {
      await compareViewerA.loadGhostOverlay(compareModels[1]);
    } else {
      compareViewerA.clearGhostOverlay();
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
    viewer?.setMaterialMode(e.target.value);
  });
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
      const res = await api.rebuildParametric(state.activeModel.id, params, confirmExecute);
      const updated = res.model || res;
      state.activeModel = updated;
      state.thumbBust.set(updated.id, Date.now());
      renderViewerInspector(updated);
      await fetch(`/api/models/${updated.id}/preview.glb`, { cache: "reload" }).catch(() => {});
      if (viewer) {
        const loadRes = await viewer.loadModel(updated);
        document.getElementById("viewer-fallback").hidden = Boolean(loadRes.loaded);
        renderInspectorParts();
        applySelectedViewerBed();
      }
      showToast(t("toast_param_rebuilt"));
      refreshCurrentView();
    } catch (err) {
      showToast(err.message);
    } finally {
      loading.hidden = true;
      btn.disabled = false;
      btn.textContent = t("insp_rebuild_param");
    }
  });
  // Live Parametric Code Editor (v2.3)
  let paramEditorOriginal = "";
  let paramEditorEditable = true;

  async function runParametricCodeAction(saveToDisk) {
    if (!state.activeModel) return;
    const editor = document.getElementById("parametric-code-editor");
    const errBox = document.getElementById("parametric-error-box");
    const dirtyEl = document.getElementById("param-editor-dirty");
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
    const params = {};
    document.querySelectorAll("#inspector-parametric-inputs .param-input").forEach((inp) => {
      const name = inp.dataset.paramName;
      const pType = inp.dataset.paramType;
      if (pType === "boolean") params[name] = inp.checked;
      else if (pType === "number") params[name] = Number(inp.value);
      else params[name] = inp.value;
    });
    const loading = document.getElementById("viewer-loading");
    if (loading) loading.hidden = false;
    if (errBox) {
      errBox.hidden = true;
      errBox.textContent = "";
    }
    try {
      const res = await api.rebuildParametric(state.activeModel.id, params, confirmExecute, {
        source_code: editor.value,
        save_to_disk: Boolean(saveToDisk),
      });
      const updated = res.model || res;
      state.activeModel = updated;
      if (saveToDisk) {
        paramEditorOriginal = editor.value;
        if (dirtyEl) dirtyEl.hidden = true;
        state.thumbBust.set(updated.id, Date.now());
      }
      renderViewerInspector(updated);
      await fetch(`/api/models/${updated.id}/preview.glb`, { cache: "reload" }).catch(() => {});
      if (viewer) {
        const loadRes = await viewer.loadModel(updated);
        document.getElementById("viewer-fallback").hidden = Boolean(loadRes.loaded);
        renderInspectorParts();
        applySelectedViewerBed();
      }
      showToast(saveToDisk ? t("toast_param_saved") : t("toast_param_preview_ok"));
      if (saveToDisk) refreshCurrentView();
    } catch (err) {
      if (errBox) {
        errBox.hidden = false;
        errBox.textContent = err.message;
      }
      showToast(err.message);
    } finally {
      if (loading) loading.hidden = true;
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
    try {
      const data = await api.getParametricSource(state.activeModel.id);
      paramEditorOriginal = data.source_code || "";
      paramEditorEditable = Boolean(data.editable);
      editor.value = paramEditorOriginal;
      editor.readOnly = !paramEditorEditable;
      if (langBadge) langBadge.textContent = data.ext === ".pycad" ? "OpenCASCADE Python (.pycad)" : "OpenSCAD (.scad)";
      if (saveBtn) saveBtn.disabled = !paramEditorEditable;
      if (dirtyEl) dirtyEl.hidden = true;
      wrap.dataset.modelId = String(state.activeModel.id);
      wrap.hidden = false;
    } catch (err) {
      showToast(err.message);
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
    const updated = await api.patchModel(state.activeModel.id, { favorite: !state.activeModel.favorite });
    state.activeModel = updated;
    renderViewerInspector(updated);
    refreshCurrentView();
  });
  document.getElementById("btn-viewer-capture").addEventListener("click", async () => {
    if (!state.activeModel || !viewer) return;
    const dataUrl = viewer.captureThumbnailDataURL();
    await api.uploadThumbnail(state.activeModel.id, dataUrl);
    state.thumbBust.set(state.activeModel.id, Date.now());
    showToast(t("toast_thumb_updated"));
    refreshCurrentView();
  });
  document.getElementById("btn-viewer-reveal").addEventListener("click", async () => {
    if (!state.activeModel) return;
    await api.revealModel(state.activeModel.id);
    showToast(t("toast_explorer_opened"));
  });
  document.getElementById("btn-insp-ai").addEventListener("click", async () => {
    if (!state.activeModel) return;
    const res = await api.aiClassifyModel(state.activeModel.id, true);
    state.activeModel = res.model;
    renderViewerInspector(res.model);
    const shapeTxt = state.lang === "en" ? res.ai.shape_en : res.ai.shape_fr;
    showToast(t("ai_result_toast", { shape: shapeTxt }));
    refreshCurrentView();
  });
  document.getElementById("btn-insp-save").addEventListener("click", async () => {
    if (!state.activeModel) return;
    const updated = await api.patchModel(state.activeModel.id, {
      theme: document.getElementById("insp-theme").value,
      project_name: document.getElementById("insp-project").value,
      notes: document.getElementById("insp-notes").value,
    });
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
    const updated = await api.patchModel(state.activeModel.id, { add_tags: [tag] });
    inp.value = "";
    state.activeModel = updated;
    renderViewerInspector(updated);
  });
  document.getElementById("inspector-tags").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-remove-tag]");
    if (!btn || !state.activeModel) return;
    const updated = await api.patchModel(state.activeModel.id, { remove_tags: [btn.dataset.removeTag] });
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

  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      document.getElementById("search-input").focus();
    } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "p") {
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
      closeViewer();
      document.getElementById("scan-modal").hidden = true;
      document.getElementById("rules-modal").hidden = true;
      document.getElementById("organize-modal").hidden = true;
      document.getElementById("collection-modal").hidden = true;
      document.getElementById("smart-view-modal").hidden = true;
      document.getElementById("ai-modal").hidden = true;
      document.getElementById("draco-modal").hidden = true;
      const prtModal = document.getElementById("printers-modal");
      if (prtModal) prtModal.hidden = true;
      closeMobileSidebar();
    } else if (state.activeModel && document.activeElement.tagName !== "INPUT" && document.activeElement.tagName !== "TEXTAREA") {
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
    try {
      const res = await api.getPrintAudit(state.activeModel.id);
      renderAuditBox(res.audit);
    } catch (err) {
      showToast(err.message);
    }
  });

  document.getElementById("btn-insp-mesh-repair")?.addEventListener("click", async () => {
    if (!state.activeModel) return;
    const origId = state.activeModel.id;
    try {
      const res = await api.repairModelMesh(origId, ".stl");
      const cmpHtml = res.new_model_id
        ? `<div style="margin-top:6px;"><button id="btn-audit-compare-repaired" class="btn-secondary">${escapeHtml(t("draco_compare_btn"))}</button></div>`
        : "";
      renderAuditBox(res.after, cmpHtml);
      showToast(
        t("doctor_repaired_ok", {
          name: res.new_model?.filename || "repaired.stl",
          before: res.before?.score ?? "?",
          after: res.after?.score ?? "?",
        }),
      );
      document.getElementById("btn-audit-compare-repaired")?.addEventListener("click", () => {
        closeViewer();
        openCompareModal(origId, res.new_model_id);
      });
      refreshCurrentView();
    } catch (err) {
      showToast(err.message);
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

let dicomRefreshTimers = {};
function setupDicomInspector(m) {
  const sec = document.getElementById("inspector-dicom-section");
  const docSec = document.getElementById("inspector-print-doctor-section");
  if (!sec) return;
  const isDicom = m && [".dcm", ".dicom", ".pano", ".rvg"].includes((m.ext || "").toLowerCase());
  sec.hidden = !isDicom;
  if (docSec) docSec.hidden = isDicom;
  if (!isDicom) return;

  const presetSel = document.getElementById("dicom-preset-select");
  const wlInput = document.getElementById("dicom-wl-input");
  const wwInput = document.getElementById("dicom-ww-input");
  const isoInput = document.getElementById("dicom-iso-hu");

  const planes = [
    { key: "axial", img: document.getElementById("dicom-img-axial"), slider: document.getElementById("dicom-slider-axial"), lbl: document.getElementById("dicom-lbl-axial") },
    { key: "coronal", img: document.getElementById("dicom-img-coronal"), slider: document.getElementById("dicom-slider-coronal"), lbl: document.getElementById("dicom-lbl-coronal") },
    { key: "sagittal", img: document.getElementById("dicom-img-sagittal"), slider: document.getElementById("dicom-slider-sagittal"), lbl: document.getElementById("dicom-lbl-sagittal") },
  ];

  const roiInputs = {
    x0: document.getElementById("dicom-roi-x0"),
    x1: document.getElementById("dicom-roi-x1"),
    y0: document.getElementById("dicom-roi-y0"),
    y1: document.getElementById("dicom-roi-y1"),
    z0: document.getElementById("dicom-roi-z0"),
    z1: document.getElementById("dicom-roi-z1"),
  };

  function getActiveRoi() {
    const x0 = Math.max(0, Math.min(95, Number(roiInputs.x0?.value ?? 0))) / 100;
    const x1 = Math.max(x0 * 100 + 5, Math.min(100, Number(roiInputs.x1?.value ?? 100))) / 100;
    const y0 = Math.max(0, Math.min(95, Number(roiInputs.y0?.value ?? 0))) / 100;
    const y1 = Math.max(y0 * 100 + 5, Math.min(100, Number(roiInputs.y1?.value ?? 100))) / 100;
    const z0 = Math.max(0, Math.min(95, Number(roiInputs.z0?.value ?? 0))) / 100;
    const z1 = Math.max(z0 * 100 + 5, Math.min(100, Number(roiInputs.z1?.value ?? 100))) / 100;
    if (x0 <= 0.001 && x1 >= 0.999 && y0 <= 0.001 && y1 >= 0.999 && z0 <= 0.001 && z1 >= 0.999) {
      return null;
    }
    return { x0, x1, y0, y1, z0, z1 };
  }

  function refreshSlice(planeObj) {
    if (!planeObj.img || !planeObj.slider) return;
    const idx = Number(planeObj.slider.value || 0);
    const max = Number(planeObj.slider.max || 0) + 1;
    const wl = Number(wlInput?.value || 800);
    const ww = Number(wwInput?.value || 2500);
    if (planeObj.lbl) planeObj.lbl.textContent = `${planeObj.key.toUpperCase()} ${idx + 1}/${max}`;
    planeObj.img.src = api.getDicomSliceUrl(m.id, planeObj.key, idx, wl, ww, getActiveRoi());
  }

  function refreshRaycast() {
    const rcBox = document.getElementById("dicom-raycast-box");
    const rcImg = document.getElementById("dicom-img-raycast");
    if (!rcImg || (rcBox && rcBox.hidden)) return;
    const mode = document.getElementById("dicom-raycast-mode")?.value || "composite";
    const azimuth = Number(document.getElementById("dicom-raycast-azimuth")?.value ?? 35);
    const elevation = Number(document.getElementById("dicom-raycast-elevation")?.value ?? 20);
    const wl = Number(wlInput?.value || 300);
    const ww = Number(wwInput?.value || 1500);
    const suppressMetal = Boolean(document.getElementById("chk-dicom-mar")?.checked);
    const azLbl = document.getElementById("dicom-lbl-raycast-az");
    const elLbl = document.getElementById("dicom-lbl-raycast-el");
    if (azLbl) azLbl.textContent = `${azimuth}°`;
    if (elLbl) elLbl.textContent = `${elevation}°`;
    rcImg.src = api.getDicomRaycastUrl(m.id, {
      mode,
      azimuth,
      elevation,
      wl,
      ww,
      suppressMetal,
      roi: getActiveRoi(),
    });
  }

  function refreshAllSlices() {
    planes.forEach((p) => refreshSlice(p));
    refreshRaycast();
  }

  const rcModeSel = document.getElementById("dicom-raycast-mode");
  const rcAzSlider = document.getElementById("dicom-raycast-azimuth");
  const rcElSlider = document.getElementById("dicom-raycast-elevation");
  const marChk = document.getElementById("chk-dicom-mar");
  if (rcModeSel) rcModeSel.onchange = refreshRaycast;
  if (marChk) marChk.onchange = refreshRaycast;
  if (rcAzSlider) {
    rcAzSlider.oninput = () => {
      const azLbl = document.getElementById("dicom-lbl-raycast-az");
      if (azLbl) azLbl.textContent = `${rcAzSlider.value}°`;
      clearTimeout(dicomRefreshTimers.raycast);
      dicomRefreshTimers.raycast = setTimeout(refreshRaycast, 80);
    };
  }
  if (rcElSlider) {
    rcElSlider.oninput = () => {
      const elLbl = document.getElementById("dicom-lbl-raycast-el");
      if (elLbl) elLbl.textContent = `${rcElSlider.value}°`;
      clearTimeout(dicomRefreshTimers.raycast);
      dicomRefreshTimers.raycast = setTimeout(refreshRaycast, 80);
    };
  }

  Object.values(roiInputs).forEach((el) => {
    if (el) el.onchange = refreshAllSlices;
  });
  const roiResetBtn = document.getElementById("btn-dicom-roi-reset");
  if (roiResetBtn) {
    roiResetBtn.onclick = () => {
      if (roiInputs.x0) roiInputs.x0.value = "0";
      if (roiInputs.x1) roiInputs.x1.value = "100";
      if (roiInputs.y0) roiInputs.y0.value = "0";
      if (roiInputs.y1) roiInputs.y1.value = "100";
      if (roiInputs.z0) roiInputs.z0.value = "0";
      if (roiInputs.z1) roiInputs.z1.value = "100";
      refreshAllSlices();
    };
  }

  api
    .getDicomInfo(m.id)
    .then((info) => {
      const [nz, ny, nx] = info.shape_zyx || [1, 1, 1];
      const presets = info.presets || {};
      if (presetSel) {
        const lang = getLang();
        presetSel.innerHTML = Object.entries(presets)
          .map(([k, v]) => `<option value="${escapeHtml(k)}">${escapeHtml(lang === "en" ? v.label_en : v.label_fr)} (${v.wl}/${v.ww})</option>`)
          .join("");
        if (info.recommended_preset && presets[info.recommended_preset]) {
          presetSel.value = info.recommended_preset;
        }
        if (wlInput && info.default_wl !== undefined) wlInput.value = String(info.default_wl);
        if (wwInput && info.default_ww !== undefined) wwInput.value = String(info.default_ww);
        presetSel.onchange = () => {
          const p = presets[presetSel.value];
          if (p) {
            if (wlInput) wlInput.value = String(p.wl);
            if (wwInput) wwInput.value = String(p.ww);
            refreshAllSlices();
          }
        };
      }
      if (wlInput) wlInput.onchange = refreshAllSlices;
      if (wwInput) wwInput.onchange = refreshAllSlices;

      // Sync Anatomical Printable 3D Builder UI
      const printModeSel = document.getElementById("dicom-print-mode");
      const maxBonesIn = document.getElementById("dicom-max-bones");
      const biomechOpts = document.getElementById("dicom-biomech-opts");
      const resBox = document.getElementById("dicom-print-result-box");
      if (resBox) resBox.hidden = true;
      function syncPrintMode() {
        const isBio = printModeSel && printModeSel.value === "biomechanical_3mf";
        if (biomechOpts) biomechOpts.hidden = !isBio;
        if (maxBonesIn) maxBonesIn.value = isBio ? "24" : "1";
      }
      if (printModeSel) {
        printModeSel.onchange = syncPrintMode;
        syncPrintMode();
      }
      const ostChk = document.getElementById("chk-dicom-osteotomy");
      const ostOpts = document.getElementById("dicom-osteotomy-opts");
      const ostPosIn = document.getElementById("dicom-osteotomy-pos");
      const ostPosVal = document.getElementById("dicom-osteotomy-pos-val");
      const anonBaseChk = document.getElementById("chk-dicom-anon-base");
      const anonBaseOpts = document.getElementById("dicom-anon-base-opts");
      const anonLabelIn = document.getElementById("dicom-anon-label");
      if (ostChk && ostOpts) {
        ostChk.onchange = () => {
          ostOpts.hidden = !ostChk.checked;
        };
        ostOpts.hidden = !ostChk.checked;
      }
      if (ostPosIn && ostPosVal) {
        ostPosIn.oninput = () => {
          ostPosVal.textContent = String(ostPosIn.value);
        };
      }
      if (anonBaseChk && anonBaseOpts) {
        anonBaseChk.onchange = () => {
          anonBaseOpts.hidden = !anonBaseChk.checked;
        };
        anonBaseOpts.hidden = !anonBaseChk.checked;
      }
      if (anonLabelIn && info.patient_label && !anonLabelIn.value) {
        anonLabelIn.value = String(info.patient_label).replace(/[^A-Za-z0-9-]/g, "").toUpperCase().slice(0, 14);
      }

      const buildBtn = document.getElementById("btn-dicom-build-printable");
      if (buildBtn) {
        buildBtn.onclick = async () => {
          const mode = printModeSel?.value || "bone_only";
          const threshMode = document.getElementById("dicom-thresh-mode")?.value || "hu";
          const ostEnabled = Boolean(ostChk?.checked);
          const addAnonBase = Boolean(anonBaseChk?.checked);
          const anonLabel = String(anonLabelIn?.value || info.patient_label || "ANON")
            .replace(/[^A-Za-z0-9-]/g, "")
            .toUpperCase()
            .slice(0, 14);
          const payload = {
            mode,
            threshold_mode: threshMode,
            threshold_hu: Number(isoInput?.value || 280),
            max_bones: Number(maxBonesIn?.value || (mode === "biomechanical_3mf" ? 24 : 1)),
            fill_cavities: true,
            roi: getActiveRoi(),
            reduce_metal_artifacts: Boolean(document.getElementById("chk-dicom-mar")?.checked),
            include_discs: Boolean(document.getElementById("chk-dicom-discs")?.checked),
            include_tendons: Boolean(document.getElementById("chk-dicom-tendons")?.checked),
            mechanical_anchors: Boolean(document.getElementById("chk-dicom-anchors")?.checked),
            max_joint_gap_mm: Number(document.getElementById("dicom-disc-gap")?.value || 8.0),
            tendon_radius_mm: Number(document.getElementById("dicom-tendon-rad")?.value || 1.8),
            anchor_clearance_mm: Number(document.getElementById("dicom-anchor-clr")?.value ?? 0.15),
            osteotomy_cut: ostEnabled
              ? {
                  enabled: true,
                  axis: document.getElementById("dicom-osteotomy-axis")?.value || "z",
                  position_pct: Number(ostPosIn?.value || 50),
                  keep: document.getElementById("dicom-osteotomy-side")?.value || "below",
                  connectors: document.getElementById("dicom-osteotomy-connectors")?.value || "none",
                }
              : null,
            osteotomy_connectors: ostEnabled
              ? document.getElementById("dicom-osteotomy-connectors")?.value || "none"
              : "none",
            add_anon_base: addAnonBase,
            anon_label: addAnonBase ? anonLabel : undefined,
          };
          buildBtn.disabled = true;
          if (resBox) {
            resBox.hidden = false;
            resBox.textContent = t("dicom_build_running");
          }
          try {
            const res = await api.buildDicomPrintable(m.id, payload);
            showToast(t("toast_dicom_build_ok", { name: res.filename }));
            if (resBox) {
              resBox.hidden = false;
              resBox.innerHTML =
                `<div><strong>${escapeHtml(res.filename)}</strong></div>` +
                `<div class="muted" style="font-size:11.5px;margin-top:4px;">${escapeHtml(
                  t("dicom_build_summary", {
                    bones: res.bone_count,
                    discs: res.disc_count,
                    tendons: res.tendon_count,
                    anchors: res.anchor_count,
                  }),
                )}</div>` +
                (res.new_model_id
                  ? `<div style="margin-top:6px;display:flex;flex-direction:column;gap:4px;">` +
                    `<button id="btn-dicom-open-gen" class="btn-secondary full-width">${escapeHtml(t("dicom_open_generated"))}</button>` +
                    (res.dual_material
                      ? `<button id="btn-dicom-open-xray" class="btn-secondary full-width">${escapeHtml(t("dicom_open_xray"))}</button>`
                      : "") +
                    `</div>`
                  : "");
              document.getElementById("btn-dicom-open-gen")?.addEventListener("click", () => {
                openViewer(res.new_model_id);
              });
              document.getElementById("btn-dicom-open-xray")?.addEventListener("click", async () => {
                await openViewer(res.new_model_id);
                if (viewer) {
                  viewer.setXray(true);
                  const xBtn = document.getElementById("btn-xray");
                  if (xBtn) {
                    xBtn.classList.add("active");
                    xBtn.setAttribute("aria-pressed", "true");
                  }
                }
              });
            }
            refreshCurrentView();
          } catch (err) {
            showToast(err.message);
            if (resBox) resBox.textContent = err.message;
          } finally {
            buildBtn.disabled = false;
          }
        };
      }

      const dims = { axial: nz, coronal: ny, sagittal: nx };
      const is2d = nz <= 1;
      const rcBox = document.getElementById("dicom-raycast-box");
      if (rcBox) rcBox.hidden = is2d;
      planes.forEach((p) => {
        const card = p.img?.closest(".dicom-slice-card");
        if (card) card.hidden = is2d && p.key !== "axial";
        const count = Math.max(1, Number(dims[p.key] || 1));
        if (p.slider) {
          p.slider.hidden = is2d;
          p.slider.min = "0";
          p.slider.max = String(count - 1);
          p.slider.value = String(Math.floor(count / 2));
          p.slider.oninput = () => {
            clearTimeout(dicomRefreshTimers[p.key]);
            dicomRefreshTimers[p.key] = setTimeout(() => refreshSlice(p), 50);
          };
        }
        if (p.img) {
          p.img.onwheel = (ev) => {
            if (is2d) return;
            ev.preventDefault();
            if (!p.slider) return;
            const step = ev.deltaY > 0 ? 1 : -1;
            const next = Math.max(0, Math.min(count - 1, Number(p.slider.value) + step));
            p.slider.value = String(next);
            refreshSlice(p);
          };
        }
      });

      const anonBtn = document.getElementById("btn-dicom-export-anon");
      if (anonBtn) {
        anonBtn.onclick = async () => {
          anonBtn.disabled = true;
          try {
            const res = await api.exportAnonymizedDicom(m.id);
            showToast(t("toast_dicom_anon_ok", { n: res.exported_files, dir: res.output_dir }));
          } catch (err) {
            showToast(err.message);
          } finally {
            anonBtn.disabled = false;
          }
        };
      }

      const dvBtn = document.getElementById("btn-dicom-dentavault-handoff");
      const dvStatus = document.getElementById("dicom-dentavault-status");
      if (dvStatus) dvStatus.hidden = true;
      if (dvBtn) {
        dvBtn.onclick = async () => {
          dvBtn.disabled = true;
          try {
            const res = await api.dentavaultHandoff(m.id);
            const msg = t("dicom_dentavault_ok", { id: res.anon_id || "ANON", dir: res.handoff_dir || "" });
            showToast(msg);
            if (dvStatus) {
              dvStatus.hidden = false;
              dvStatus.textContent = msg;
            }
          } catch (err) {
            showToast(err.message);
            if (dvStatus) {
              dvStatus.hidden = false;
              dvStatus.textContent = err.message;
            }
          } finally {
            dvBtn.disabled = false;
          }
        };
      }

      const volBtn = document.getElementById("btn-dicom-load-vol3d");
      const volCanvas = document.getElementById("dicom-vol3d-canvas");
      const volStatus = document.getElementById("dicom-vol3d-status");
      if (volCanvas) volCanvas.style.display = "none";
      if (volStatus) volStatus.textContent = "";
      if (volBtn && volCanvas) {
        volBtn.onclick = async () => {
          volBtn.disabled = true;
          try {
            const url = api.getDicomVolume3dUrl(m.id, {
              wl: Number(wlInput?.value || 300),
              ww: Number(wwInput?.value || 1500),
              suppressMetal: Boolean(document.getElementById("chk-dicom-mar")?.checked),
              roi: getActiveRoi(),
              maxDim: 96,
            });
            const resp = await fetch(url);
            if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
            const buf = await resp.arrayBuffer();
            const dv = new DataView(buf);
            const magic = String.fromCharCode(dv.getUint8(0), dv.getUint8(1), dv.getUint8(2), dv.getUint8(3));
            if (magic !== "PV3V") throw new Error("Invalid PV3V brick header");
            const nzBrick = dv.getUint32(4, true);
            const nyBrick = dv.getUint32(8, true);
            const nxBrick = dv.getUint32(12, true);
            const voxels = new Uint8Array(buf, 28);
            volCanvas.style.display = "block";
            if (volStatus) {
              volStatus.textContent = t("dicom_vol3d_loaded", { nx: nxBrick, ny: nyBrick, nz: nzBrick });
            }
            const ctx = volCanvas.getContext("2d");
            let yaw = 0.6;
            let pitch = 0.35;
            const renderBrick = () => {
              if (!ctx) return;
              const w = volCanvas.width;
              const h = volCanvas.height;
              const img = ctx.createImageData(w, h);
              const cy = Math.cos(yaw), sy = Math.sin(yaw);
              const cp = Math.cos(pitch), sp = Math.sin(pitch);
              const steps = 48;
              for (let py = 0; py < h; py++) {
                const v = (py / h) * 2 - 1;
                for (let px = 0; px < w; px++) {
                  const u = (px / w) * 2 - 1;
                  let maxVal = 0;
                  for (let s = 0; s < steps; s++) {
                    const depth = (s / (steps - 1)) * 2 - 1;
                    const rx = u * cy - depth * sy;
                    const rz0 = u * sy + depth * cy;
                    const ry = v * cp - rz0 * sp;
                    const rz = v * sp + rz0 * cp;
                    const ix = Math.floor((rx * 0.5 + 0.5) * nxBrick);
                    const iy = Math.floor((ry * 0.5 + 0.5) * nyBrick);
                    const iz = Math.floor((rz * 0.5 + 0.5) * nzBrick);
                    if (ix >= 0 && ix < nxBrick && iy >= 0 && iy < nyBrick && iz >= 0 && iz < nzBrick) {
                      const val = voxels[(iz * nyBrick + iy) * nxBrick + ix];
                      if (val > maxVal) maxVal = val;
                    }
                  }
                  const off = (py * w + px) * 4;
                  img.data[off] = Math.min(255, Math.floor(maxVal * 0.92));
                  img.data[off + 1] = Math.min(255, Math.floor(maxVal * 0.97));
                  img.data[off + 2] = maxVal;
                  img.data[off + 3] = 255;
                }
              }
              ctx.putImageData(img, 0, 0);
            };
            renderBrick();
            let dragging = false;
            let lastX = 0;
            let lastY = 0;
            volCanvas.onpointerdown = (ev) => {
              dragging = true;
              lastX = ev.clientX;
              lastY = ev.clientY;
              volCanvas.setPointerCapture(ev.pointerId);
            };
            volCanvas.onpointermove = (ev) => {
              if (!dragging) return;
              yaw += (ev.clientX - lastX) * 0.015;
              pitch = Math.max(-1.2, Math.min(1.2, pitch + (ev.clientY - lastY) * 0.015));
              lastX = ev.clientX;
              lastY = ev.clientY;
              renderBrick();
            };
            volCanvas.onpointerup = () => {
              dragging = false;
            };
          } catch (err) {
            showToast(err.message);
            if (volStatus) volStatus.textContent = err.message;
          } finally {
            volBtn.disabled = false;
          }
        };
      }

      if (isoInput && m.extra_meta?.dicom?.threshold_hu !== undefined) {
        isoInput.value = String(m.extra_meta.dicom.threshold_hu);
      }
      const rebuildBtn = document.getElementById("btn-dicom-rebuild-3d");
      if (rebuildBtn) {
        rebuildBtn.onclick = async () => {
          const hu = Number(isoInput?.value || 350);
          try {
            const res = await api.rebuildDicomIsosurface(m.id, hu, {
              roi: getActiveRoi(),
              reduce_metal_artifacts: Boolean(document.getElementById("chk-dicom-mar")?.checked),
            });
            showToast(t("toast_dicom_iso_ok", { faces: res.face_count, hu }));
            if (viewer) {
              await viewer.loadModel(m);
            }
          } catch (err) {
            showToast(err.message);
          }
        };
      }

      refreshAllSlices();
    })
    .catch((err) => showToast(err.message));
}

function handleCliHashRoutes() {
  const raw = window.location.hash.replace(/^#/, "");
  if (!raw) return;
  const params = new URLSearchParams(raw);
  const modelId = Number(params.get("model") || 0);
  const selId = Number(params.get("select") || 0);
  if (selId > 0) {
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

function enhanceDuplicatesViewV25(gallery, dupRes) {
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
    .getQuarantinedModels()
    .then((qRes) => {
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
  const material = document.getElementById("insp-bom-material")?.value || "PLA";
  const infillPct = Number(document.getElementById("insp-bom-infill")?.value || 15);
  try {
    const res = await api.getModelCostEstimate(modelId, { material, infill_pct: infillPct });
    const est = res.estimate || {};
    const mins = Number(est.estimated_print_minutes || 0);
    const timeStr = mins >= 60 ? `${Math.floor(mins / 60)}h ${mins % 60}m` : `${mins} min`;
    const rows = [
      [t("v25_bom_mass"), `${Number(est.grams || 0).toFixed(1)} g (${escapeHtml(est.material || material)})`],
      [t("v25_bom_cost"), `${Number(est.estimated_cost_eur || 0).toFixed(2)} €`],
      [t("v25_bom_length"), `${Number(est.meters_175mm || 0).toFixed(2)} m`],
      [t("v25_bom_time"), timeStr],
    ];
    box.innerHTML = rows
      .map(([k, v]) => `<div class="metric-box"><div class="k">${escapeHtml(k)}</div><div class="v">${v}</div></div>`)
      .join("");
  } catch {
    box.innerHTML = "";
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
    const btn = document.getElementById("btn-insp-visual-pack");
    const statusBox = document.getElementById("inspector-visual-pack-status");
    btn.disabled = true;
    if (statusBox) {
      statusBox.hidden = false;
      statusBox.textContent = t("v25_visual_pack_busy");
    }
    try {
      const res = await api.exportVisualPack(state.activeModel.id, { frames: 24, size: 640 });
      const msg = t("v25_visual_pack_done", { zip: res.zip_path || res.output_dir || "OK" });
      if (statusBox) {
        statusBox.hidden = false;
        statusBox.textContent = `✓ ${msg}`;
      }
      showToast(msg);
    } catch (err) {
      if (statusBox) {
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
        badge.textContent = t("v25_update_up_to_date", { ver: res.current_version || "2.5.2" });
      } else {
        badge.className = "v25-update-badge";
        badge.textContent = t("v25_update_offline", { ver: res.current_version || "2.5.2" });
      }
    } catch {
      badge.hidden = false;
      badge.className = "v25-update-badge";
      badge.textContent = t("v25_update_offline", { ver: "2.5.2" });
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
