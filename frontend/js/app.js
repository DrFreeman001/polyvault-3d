/** PolyVault 3D Main Application Controller (State, EN/FR i18n, URL/Storage Sync & Modals) */

import { api } from "./api.js";
import {
  escapeHtml,
  formatBytes,
  formatDims,
  formatNumber,
  renderDashboard,
  renderDuplicatesView,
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

const state = {
  view: "dashboard",
  q: "",
  theme: "",
  project: "",
  drive: "",
  ext: "",
  collection_id: "",
  plate_mm: "",
  sort: "recent",
  layout: "grid",
  cardSize: 240,
  uiTheme: "dark",
  lang: "fr",
  selectedIds: new Set(),
  thumbBust: new Map(),
  builtinThemes: [],
  collections: [],
  drives: [],
  activeModel: null,
  scanTimer: null,
  browsePath: "",
};

let viewer = null;

function showToast(msg) {
  const box = document.getElementById("toast-container");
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
    if (p.has("ext")) state.ext = p.get("ext");
    if (p.has("col")) state.collection_id = p.get("col");
    if (p.has("plate")) state.plate_mm = p.get("plate");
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
  if (state.ext) p.set("ext", state.ext);
  if (state.collection_id) p.set("col", state.collection_id);
  if (state.plate_mm) p.set("plate", state.plate_mm);
  if (state.sort && state.sort !== "recent") p.set("sort", state.sort);
  if (state.uiTheme !== "dark") p.set("ui", state.uiTheme);
  p.set("lang", state.lang);
  window.history.replaceState(null, "", `#${p.toString()}`);
}

function applyVisualPreferences() {
  setLang(state.lang);
  applyDomTranslations(state.lang);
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
}

function renderActiveFiltersBar() {
  const bar = document.getElementById("active-filters-bar");
  const pills = [];
  if (state.theme) pills.push(["theme", `${t("filter_pill_theme")}: ${translateTheme(state.theme)}`]);
  if (state.project) pills.push(["project", `${t("filter_pill_project")}: ${translateProject(state.project)}`]);
  if (state.drive) pills.push(["drive", `${t("filter_pill_drive")}: ${state.drive}`]);
  if (state.ext) pills.push(["ext", `${t("filter_pill_format")}: ${state.ext.toUpperCase()}`]);
  if (state.plate_mm) pills.push(["plate_mm", `${t("filter_pill_plate")} ≤ ${state.plate_mm} mm`]);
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
      .join("") + `<button class="link-btn" id="btn-reset-all-filters">${escapeHtml(t("btn_reset_filters"))}</button>`;
}

function renderSidebarFacets(facets) {
  document.getElementById("count-all").textContent = String(facets.total_models || 0);
  document.getElementById("count-projects").textContent = String(facets.projects_count || 0);
  document.getElementById("count-favorites").textContent = String(facets.favorites_count || 0);
  document.getElementById("count-duplicates").textContent = String(facets.duplicates_count || 0);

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

async function refreshCurrentView() {
  syncPersistedState();
  applyVisualPreferences();
  renderActiveFiltersBar();

  document.querySelectorAll(".sidebar .nav-item[data-view]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === state.view && !state.theme && !state.collection_id && !state.drive);
  });

  const gallery = document.getElementById("main-gallery");
  try {
    if (state.view === "dashboard") {
      const [dash, drvRes] = await Promise.all([api.getDashboard(), api.getDrives()]);
      state.drives = drvRes.drives || [];
      if (state.builtinThemes.length === 0) populateThemeSelects(dash.builtin_themes);
      const facetsRes = await api.queryModels({ limit: 1 });
      renderSidebarFacets(facetsRes.facets);
      gallery.innerHTML = renderDashboard(dash, state.drives, state.selectedIds, state.thumbBust);
    } else if (state.view === "projects") {
      const [projRes, facetsRes] = await Promise.all([api.getProjects(), api.queryModels({ limit: 1 })]);
      renderSidebarFacets(facetsRes.facets);
      gallery.innerHTML = renderProjectsView(projRes.projects || [], state.thumbBust);
    } else if (state.view === "duplicates") {
      const [dupRes, facetsRes] = await Promise.all([api.getDuplicates(), api.queryModels({ limit: 1 })]);
      renderSidebarFacets(facetsRes.facets);
      gallery.innerHTML = renderDuplicatesView(dupRes);
    } else {
      const params = {
        q: state.q,
        theme: state.theme,
        project: state.project,
        drive: state.drive,
        ext: state.ext,
        collection_id: state.collection_id,
        plate_mm: state.plate_mm,
        sort: state.sort,
        favorites_only: state.view === "favorites",
        limit: 200,
      };
      const res = await api.queryModels(params);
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

      const countWord = res.total > 1 ? t("model_count_plural") : t("model_count_singular");
      const itemsHtml =
        res.items.length === 0
          ? `<div class="panel-card"><p class="muted">${escapeHtml(t("empty_filtered"))}</p></div>`
          : state.layout === "list"
            ? `<div class="models-list">${res.items.map((m) => renderModelListRow(m, state.selectedIds, state.thumbBust)).join("")}</div>`
            : `<div class="models-grid">${res.items.map((m) => renderModelCard(m, state.selectedIds, state.thumbBust)).join("")}</div>`;

      gallery.innerHTML = `
        <div class="section-header">
          <div>
            <h1>${escapeHtml(title)} <span class="muted">(${res.total} ${escapeHtml(countWord)})</span></h1>
          </div>
          <div style="display:flex;gap:8px;">
            <button id="btn-select-visible" class="btn-secondary">${escapeHtml(t("btn_select_visible"))}</button>
          </div>
        </div>
        ${itemsHtml}
      `;
    }
    if (state.activeModel && !document.getElementById("viewer-modal").hidden) {
      renderViewerInspector(state.activeModel);
    }
  } catch (err) {
    gallery.innerHTML = `<div class="panel-card"><p style="color:var(--danger)">${escapeHtml(err.message)}</p></div>`;
  }
}

/* ---------- 3D Studio Viewer Modal ---------- */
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

    document.getElementById("viewer-material").value = "original";
    document.getElementById("section-axis").value = "off";
    const sSlider = document.getElementById("section-slider");
    sSlider.value = "50";
    sSlider.disabled = true;
    viewer.setMaterialMode("original");
    viewer.setWireframe(false);
    viewer.setXRay(false);
    viewer.setTurntable(false);
    viewer.setSectionCut("off", 50);
    document.getElementById("btn-3d-wireframe").classList.remove("active");
    document.getElementById("btn-3d-xray").classList.remove("active");
    document.getElementById("btn-3d-turntable").classList.remove("active");

    const res = await viewer.loadModel(m);
    loading.hidden = true;
    if (!res.loaded) {
      fallback.textContent = t("viewer_unavailable");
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
    if (k === "parse_error" || k === "export_error") continue;
    const valStr = typeof v === "object" ? JSON.stringify(v) : String(v);
    extras.push(`<div><strong>${escapeHtml(k)}:</strong> ${escapeHtml(valStr.slice(0, 140))}</div>`);
  }
  document.getElementById("inspector-extra").innerHTML = extras.join("");
}

function closeViewer() {
  document.getElementById("viewer-modal").hidden = true;
  if (viewer) viewer.stop();
  state.activeModel = null;
}

/* ---------- Multi-Drive Scan Modal ---------- */
async function openScanModal() {
  document.getElementById("scan-modal").hidden = false;
  const drvRes = await api.getDrives();
  state.drives = drvRes.drives || [];
  document.getElementById("scan-drives-grid").innerHTML = state.drives
    .map(
      (d) => `
      <label class="drive-card" style="cursor:pointer;">
        <div class="drive-card-top">
          <span><input type="checkbox" class="scan-drive-chk" value="${escapeHtml(d.root)}" ${d.accessible ? "checked" : ""} /> 💾 ${escapeHtml(d.drive)}</span>
          <span class="tag-chip">${escapeHtml(d.fstype)}</span>
        </div>
        <div style="font-size:11.5px;color:var(--text-secondary);">
          ${d.accessible ? escapeHtml(t("drive_free_of", { free: formatBytes(d.free_bytes), total: formatBytes(d.total_bytes) })) : escapeHtml(t("drive_limited"))}
        </div>
      </label>`
    )
    .join("");

  await loadFolderBrowser("");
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

async function triggerScan(payload) {
  document.getElementById("scan-progress-box").hidden = false;
  document.getElementById("scan-status-label").textContent = t("scan_running");
  await api.startScan(payload);
  pollScanStatus();
}

function pollScanStatus() {
  if (state.scanTimer) clearInterval(state.scanTimer);
  state.scanTimer = setInterval(async () => {
    try {
      const st = await api.getScanStatus();
      document.getElementById("scan-telemetry").textContent = t("scan_telemetry", {
        dirs: st.scanned_dirs,
        files: st.scanned_files,
        fps: st.files_per_sec,
        matched: st.matched_3d,
        new_n: st.indexed_new,
        skipped: st.skipped_unchanged,
      });
      const pct = st.status === "completed" ? 100 : Math.min(92, Math.max(18, (st.indexed_new + st.skipped_unchanged) * 5));
      document.getElementById("scan-progress-fill").style.width = `${pct}%`;
      document.getElementById("scan-recent-list").innerHTML = (st.recent_discoveries || [])
        .map((r) => `<span class="tag-chip">${escapeHtml(r.filename)} → ${escapeHtml(translateTheme(r.theme))}</span>`)
        .join("");

      if (st.status === "completed" || st.status === "cancelled") {
        clearInterval(state.scanTimer);
        state.scanTimer = null;
        document.getElementById("scan-status-label").textContent =
          st.status === "completed" ? t("scan_done", { n: st.matched_3d }) : t("scan_cancelled");
        showToast(t("toast_scan_done", { n: st.matched_3d }));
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

  document.querySelector('[data-zone="sidebar"]').addEventListener("click", (e) => {
    const viewBtn = e.target.closest("[data-view]");
    if (viewBtn) {
      state.view = viewBtn.dataset.view;
      state.theme = "";
      state.project = "";
      state.drive = "";
      state.collection_id = "";
      closeMobileSidebar();
      refreshCurrentView();
      return;
    }
    const themeBtn = e.target.closest("[data-filter-theme]");
    if (themeBtn) {
      state.view = "models";
      state.theme = state.theme === themeBtn.dataset.filterTheme ? "" : themeBtn.dataset.filterTheme;
      state.project = "";
      closeMobileSidebar();
      refreshCurrentView();
      return;
    }
    const colBtn = e.target.closest("[data-filter-col]");
    if (colBtn) {
      state.view = "models";
      state.collection_id = state.collection_id === colBtn.dataset.filterCol ? "" : colBtn.dataset.filterCol;
      closeMobileSidebar();
      refreshCurrentView();
      return;
    }
    const drvBtn = e.target.closest("[data-filter-drive]");
    if (drvBtn) {
      state.view = "models";
      state.drive = state.drive === drvBtn.dataset.filterDrive ? "" : drvBtn.dataset.filterDrive;
      closeMobileSidebar();
      refreshCurrentView();
      return;
    }
    const extBtn = e.target.closest("[data-filter-ext]");
    if (extBtn) {
      state.view = "models";
      state.ext = state.ext === extBtn.dataset.filterExt ? "" : extBtn.dataset.filterExt;
      closeMobileSidebar();
      refreshCurrentView();
    }
  });

  let searchTimer = null;
  document.getElementById("search-input").addEventListener("input", (e) => {
    state.q = e.target.value.trim();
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
    if (state.view === "dashboard" && state.ext) state.view = "models";
    refreshCurrentView();
  });
  document.getElementById("filter-plate").addEventListener("change", (e) => {
    state.plate_mm = e.target.value;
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
  document.getElementById("btn-open-scan").addEventListener("click", openScanModal);

  document.getElementById("active-filters-bar").addEventListener("click", (e) => {
    const clearBtn = e.target.closest("[data-clear-filter]");
    if (clearBtn) {
      state[clearBtn.dataset.clearFilter] = "";
      refreshCurrentView();
      return;
    }
    if (e.target.id === "btn-reset-all-filters") {
      state.q = "";
      state.theme = "";
      state.project = "";
      state.drive = "";
      state.ext = "";
      state.collection_id = "";
      state.plate_mm = "";
      refreshCurrentView();
    }
  });

  document.getElementById("main-gallery").addEventListener("click", async (e) => {
    if (e.target.id === "btn-dash-scan") {
      openScanModal();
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
      if (chk.checked) state.selectedIds.add(id);
      else state.selectedIds.delete(id);
      chk.closest(".model-card, .list-row")?.classList.toggle("selected", chk.checked);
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
    updateBatchBar();
    refreshCurrentView();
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
  document.getElementById("btn-batch-organize").addEventListener("click", openOrganizeModal);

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
    });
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
    });
  });
  document.getElementById("btn-scan-cancel").addEventListener("click", () => api.cancelScan());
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
  document.getElementById("btn-org-preview").addEventListener("click", async () => {
    const target = document.getElementById("org-target-path").value.trim();
    if (!target) return;
    const res = await api.organizeExport({ model_ids: [...state.selectedIds], target_root: target, dry_run: true });
    document.getElementById("org-preview-list").innerHTML =
      `<div class="muted" style="margin-bottom:6px;">${res.total_files} · ${formatBytes(res.total_bytes)}</div>` +
      res.items
        .map((it) => `<div class="rule-row"><span class="mono-path">${escapeHtml(it.dest_path)}</span></div>`)
        .join("");
    document.getElementById("btn-org-execute").disabled = res.total_files === 0;
  });
  document.getElementById("btn-org-execute").addEventListener("click", async () => {
    const target = document.getElementById("org-target-path").value.trim();
    if (!target) return;
    const res = await api.organizeExport({ model_ids: [...state.selectedIds], target_root: target, dry_run: false });
    showToast(t("toast_copied", { n: res.copied_count, dest: res.target_root }));
    document.getElementById("organize-modal").hidden = true;
  });

  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      document.getElementById("search-input").focus();
    } else if (e.key === "Escape") {
      closeViewer();
      document.getElementById("scan-modal").hidden = true;
      document.getElementById("rules-modal").hidden = true;
      document.getElementById("organize-modal").hidden = true;
      document.getElementById("collection-modal").hidden = true;
      closeMobileSidebar();
    } else if (state.activeModel && document.activeElement.tagName !== "INPUT" && document.activeElement.tagName !== "TEXTAREA") {
      if (e.key.toLowerCase() === "f") viewer?.setCameraPreset("fit");
      if (e.key.toLowerCase() === "w") document.getElementById("btn-3d-wireframe").click();
      if (e.key.toLowerCase() === "g") document.getElementById("btn-3d-grid").click();
    }
  });
}

loadPersistedState();
bindEvents();
refreshCurrentView();
