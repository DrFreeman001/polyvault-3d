/** Visual UI rendering helpers for PolyVault 3D (EN/FR i18n-aware) */

import { formatBytesLocale, getLang, t, translateProject, translateTheme } from "./i18n.js";

export function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function formatBytes(bytes) {
  return formatBytesLocale(bytes, getLang());
}

export function formatDims(m) {
  if (!m || (!m.dim_x && !m.dim_y && !m.dim_z)) return "—";
  return `${Math.round(m.dim_x)}×${Math.round(m.dim_y)}×${Math.round(m.dim_z)} mm`;
}

export function formatNumber(n) {
  const locale = getLang() === "en" ? "en-US" : "fr-FR";
  return Number(n || 0).toLocaleString(locale);
}

function svgIcon(id, cls = "ui-icon") {
  return `<svg class="${cls}" aria-hidden="true"><use href="#${id}"/></svg>`;
}

function relativeLuminance(hex) {
  const clean = String(hex || "").trim().replace(/^#/, "");
  const full =
    clean.length === 3
      ? clean
          .split("")
          .map((c) => c + c)
          .join("")
      : clean;
  if (!/^[0-9a-fA-F]{6}$/.test(full)) return null;
  const r = parseInt(full.slice(0, 2), 16) / 255;
  const g = parseInt(full.slice(2, 4), 16) / 255;
  const b = parseInt(full.slice(4, 6), 16) / 255;
  const lin = (c) => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
  return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
}

export function contrastTextForHex(hex) {
  const lum = relativeLuminance(hex);
  if (lum === null) return "var(--on-accent)";
  const contrastWhite = 1.05 / (lum + 0.05);
  const contrastBlack = (lum + 0.05) / 0.05;
  return contrastWhite >= contrastBlack ? "var(--on-accent)" : "var(--badge-ink-dark)";
}

function tierSvgIcon(tier) {
  if (tier === "nas") return svgIcon("icon-shield");
  if (tier === "cloud") return svgIcon("icon-cloud");
  if (tier === "removable") return svgIcon("icon-usb");
  return svgIcon("icon-monitor");
}

function renderFormatPlaceholder(m) {
  const ext = String(m.ext || "").toLowerCase();
  const label = String(m.format_label || ext.replace(/^\./, "") || "3D").toUpperCase();
  const isGcode = ext === ".gcode" || ext === ".gco" || ext === ".gc" || ext === ".bgcode";
  const sub = isGcode ? t("placeholder_gcode_preview") : t("placeholder_cad_preview");
  const iconId = isGcode ? "icon-layers" : "icon-cube";
  return `
    <div class="card-vector-placeholder" aria-hidden="true">
      ${svgIcon(iconId, "ui-icon ui-icon-xl")}
      <span class="card-vector-ext">${escapeHtml(label)}</span>
      <span class="card-vector-sub">${escapeHtml(sub)}</span>
    </div>`;
}

function getModelFlags(m) {
  const isZip = Boolean(
    m.is_archive_entry ||
      m.extra_meta?.is_archive_entry ||
      (typeof m.path === "string" && m.path.includes("::"))
  );
  const isOffline = Boolean(
    m.is_offline || m.extra_meta?.is_offline || m.extra_meta?.cloud_offline
  );
  return { isZip, isOffline };
}

export function renderModelCard(m, selectedSet, thumbBust) {
  const isSel = selectedSet.has(m.id);
  const favClass = m.favorite ? "is-fav" : "";
  const favIcon = m.favorite ? svgIcon("icon-star-filled") : svgIcon("icon-star");
  const favLabel = t(m.favorite ? "aria_fav_remove" : "aria_fav_add", { name: m.filename });
  const thumbUrl = `/api/models/${m.id}/thumbnail?v=${thumbBust.get(m.id) || 1}&lang=${encodeURIComponent(getLang())}`;
  const dims = formatDims(m);
  const faces = m.is_point_cloud
    ? `${formatNumber(m.vertex_count)} pts`
    : m.face_count > 0
      ? `${formatNumber(m.face_count)} tris`
      : formatBytes(m.size_bytes);

  const dispProject = translateProject(m.project_name);
  const dispTheme = translateTheme(m.theme);
  const { isZip, isOffline } = getModelFlags(m);
  const badgeBg = m.badge_color || "var(--border-control)";
  const badgeFg = contrastTextForHex(m.badge_color);
  const extClean = String(m.ext || "").toLowerCase().replace(/^\./, "");

  const flagBadges = [
    isZip
      ? `<span class="card-flag-badge badge-zip" title="${escapeHtml(t("badge_zip_tip"))}">ZIP</span>`
      : "",
    isOffline
      ? `<span class="card-flag-badge badge-offline" title="${escapeHtml(t("badge_offline_tip"))}">${escapeHtml(t("badge_offline"))}</span>`
      : "",
  ]
    .filter(Boolean)
    .join("");

  return `
    <article class="model-card ${isSel ? "selected" : ""}" data-model-id="${m.id}" data-ext="${escapeHtml(extClean)}" draggable="true">
      <div class="card-thumb-wrap" data-can-mv="${isOffline ? "0" : "1"}">
        <img class="card-thumb" src="${thumbUrl}" alt="${escapeHtml(m.filename)}" loading="lazy" draggable="false" onerror="this.hidden=true;this.parentElement.classList.add('thumb-fallback');" />
        ${renderFormatPlaceholder(m)}
        <div class="card-hover-mv" data-mv-id="${m.id}"></div>
        <div class="card-top-overlay">
          <div class="card-top-left">
            <input type="checkbox" class="card-select-chk" data-select-id="${m.id}" ${isSel ? "checked" : ""} aria-label="${escapeHtml(t("aria_select_model", { name: m.filename }))}" />
            <span class="format-badge" style="background:${escapeHtml(badgeBg)};color:${badgeFg}">${escapeHtml(m.format_label)}</span>
          </div>
          <button type="button" class="card-fav-btn ${favClass}" data-fav-id="${m.id}" aria-pressed="${m.favorite ? "true" : "false"}" title="${escapeHtml(favLabel)}" aria-label="${escapeHtml(favLabel)}">${favIcon}</button>
        </div>
        ${flagBadges ? `<div class="card-bottom-overlay">${flagBadges}</div>` : ""}
        <div class="card-mv-indicator" aria-hidden="true"><span></span><span></span><span></span><span></span></div>
      </div>
      <div class="card-body">
        <div class="card-title">
          <button type="button" class="card-title-btn" data-model-id="${m.id}" title="${escapeHtml(m.filename)}" aria-label="${escapeHtml(t("aria_open_model", { name: m.filename }))}">${escapeHtml(m.filename)}</button>
        </div>
        <div class="card-meta-row card-meta-primary">
          <span class="card-project-name" title="${escapeHtml(dispProject)}">${escapeHtml(dispProject)}</span>
          <span class="card-metric-val">${escapeHtml(faces)}</span>
        </div>
        <div class="card-meta-row card-meta-secondary">
          <span class="card-theme-pill" title="${escapeHtml(dispTheme)}">
            <span class="theme-dot" style="background:${escapeHtml(m.theme_color)}"></span>
            <span class="card-theme-label">${escapeHtml(dispTheme)}</span>
          </span>
          <span class="card-dims-val">${escapeHtml(dims)}</span>
        </div>
      </div>
    </article>
  `;
}

export function renderModelListRow(m, selectedSet, thumbBust) {
  const isSel = selectedSet.has(m.id);
  const thumbUrl = `/api/models/${m.id}/thumbnail?v=${thumbBust.get(m.id) || 1}&lang=${encodeURIComponent(getLang())}`;
  const { isZip, isOffline } = getModelFlags(m);
  const badgeBg = m.badge_color || "var(--border-control)";
  const badgeFg = contrastTextForHex(m.badge_color);
  const flagsHtml = [
    isZip ? `<span class="card-flag-badge badge-zip">ZIP</span>` : "",
    isOffline ? `<span class="card-flag-badge badge-offline">${escapeHtml(t("badge_offline"))}</span>` : "",
  ]
    .filter(Boolean)
    .join(" ");

  return `
    <div class="list-row ${isSel ? "selected" : ""}" data-model-id="${m.id}" draggable="true">
      <input type="checkbox" class="card-select-chk" data-select-id="${m.id}" ${isSel ? "checked" : ""} aria-label="${escapeHtml(t("aria_select_model", { name: m.filename }))}" />
      <img class="list-thumb" src="${thumbUrl}" alt="${escapeHtml(m.filename)}" loading="lazy" draggable="false" />
      <div class="list-main-col">
        <div class="card-title list-title-line">
          <button type="button" class="card-title-btn" data-model-id="${m.id}" title="${escapeHtml(m.filename)}" aria-label="${escapeHtml(t("aria_open_model", { name: m.filename }))}">${escapeHtml(m.filename)}</button>
          ${flagsHtml}
        </div>
        <div class="mono-path list-project-sub">${escapeHtml(translateProject(m.project_name))}</div>
      </div>
      <span class="format-badge list-fmt-badge" style="background:${escapeHtml(badgeBg)};color:${badgeFg}">${escapeHtml(m.format_label)}</span>
      <span class="card-theme-pill hide-mobile" title="${escapeHtml(translateTheme(m.theme))}"><span class="theme-dot" style="background:${escapeHtml(m.theme_color)}"></span><span class="card-theme-label">${escapeHtml(translateTheme(m.theme))}</span></span>
      <span class="hide-mobile list-meta-val">${escapeHtml(formatDims(m))}</span>
      <span class="hide-mobile list-meta-val list-size-val">${escapeHtml(formatBytes(m.size_bytes))}</span>
    </div>
  `;
}

export function renderFolderExplorerBar(drive, folderPrefix, folderData) {
  const rawCrumbs = Array.isArray(folderData?.breadcrumbs) ? folderData.breadcrumbs : null;
  const crumbs = [
    {
      label: t("folders_all_roots"),
      drive: "",
      prefix: "",
    },
  ];

  if (rawCrumbs && rawCrumbs.length > 0) {
    for (const c of rawCrumbs) {
      crumbs.push({
        label: c.label || c.name || c.drive || c.prefix || "…",
        drive: c.drive ?? drive ?? "",
        prefix: c.prefix ?? c.path ?? "",
      });
    }
  } else {
    const cleanDrive = (drive || "").replace(/[\\/]+$/, "");
    if (cleanDrive) {
      crumbs.push({ label: cleanDrive, drive: cleanDrive, prefix: "" });
    }
    if (folderPrefix) {
      const sep = folderPrefix.includes("\\") ? "\\" : "/";
      let rel = folderPrefix;
      if (cleanDrive && rel.toUpperCase().startsWith(cleanDrive.toUpperCase())) {
        rel = rel.slice(cleanDrive.length).replace(/^[\\/]+/, "");
      }
      const parts = rel.split(/[\\/]+/).filter(Boolean);
      let acc = cleanDrive ? `${cleanDrive}${sep}` : "";
      for (const seg of parts) {
        acc = acc ? `${acc.replace(/[\\/]+$/, "")}${sep}${seg}` : seg;
        crumbs.push({
          label: seg,
          drive: cleanDrive || (seg.endsWith(":") ? seg : ""),
          prefix: seg.endsWith(":") && !cleanDrive ? "" : acc,
        });
      }
    }
  }

  const rawFolders =
    folderData?.folders ||
    folderData?.subfolders ||
    folderData?.children ||
    folderData?.directories ||
    folderData?.items ||
    (Array.isArray(folderData) ? folderData : []);

  const chipsHtml = rawFolders
    .map((f) => {
      const prefix =
        typeof f === "string" ? f : f.prefix ?? f.folder_prefix ?? f.path ?? "";
      const fDrive = (typeof f === "object" && f.drive) || drive || "";
      const name =
        typeof f === "string"
          ? f.split(/[\\/]/).filter(Boolean).pop() || f
          : f.name ||
            f.label ||
            f.folder ||
            String(prefix).split(/[\\/]/).filter(Boolean).pop() ||
            prefix;
      const count = typeof f === "object" ? f.count ?? f.model_count ?? null : null;
      return `
        <button type="button" class="folder-chip" data-folder-drive="${escapeHtml(fDrive)}" data-folder-prefix="${escapeHtml(prefix)}">
          ${svgIcon("icon-folder")}<span>${escapeHtml(name)}</span>
          ${count !== null ? `<span class="nav-count">${count}</span>` : ""}
        </button>`;
    })
    .join("");

  const crumbsHtml = crumbs
    .map((c, idx) => {
      const sepHtml = idx > 0 ? `<span class="crumb-sep">▸</span>` : "";
      const isLast = idx === crumbs.length - 1;
      return `${sepHtml}<button class="crumb-btn ${isLast ? "active" : ""}" data-folder-drive="${escapeHtml(c.drive)}" data-folder-prefix="${escapeHtml(c.prefix)}">${escapeHtml(c.label)}</button>`;
    })
    .join("");

  return `
    <div id="folder-explorer-bar" class="folder-explorer-bar">
      <div class="folder-breadcrumbs">${crumbsHtml}</div>
      <div class="folder-chips-row">
        ${chipsHtml || `<span class="muted" style="font-size:12px;">${escapeHtml(t("folders_empty"))}</span>`}
      </div>
    </div>
  `;
}

export function renderDashboard(dash, drives, selectedSet, thumbBust) {
  const maxTheme = Math.max(1, ...(dash.themes || []).map((x) => x.count));
  const themeBars = (dash.themes || [])
    .map(
      (th) => `
      <div class="bar-row" data-jump-theme="${escapeHtml(th.theme)}">
        <div class="bar-row-head">
          <span><span class="theme-dot" style="display:inline-block;margin-right:6px;background:${escapeHtml(th.color)}"></span>${escapeHtml(translateTheme(th.theme))}</span>
          <strong>${th.count}</strong>
        </div>
        <div class="bar-track"><div class="bar-fill" style="width:${Math.round((th.count / maxTheme) * 100)}%;background:${escapeHtml(th.color)}"></div></div>
      </div>`
    )
    .join("");

  const driveCards = (drives || [])
    .map((d) => {
      const pct = d.total_bytes > 0 ? Math.round((d.used_bytes / d.total_bytes) * 100) : 0;
      const indexed = (dash.drives || []).find((x) => x.drive.toUpperCase() === d.drive.toUpperCase());
      const modelCount = indexed ? indexed.count : 0;
      const subText = d.accessible
        ? t("drive_free_of", { free: formatBytes(d.free_bytes), total: formatBytes(d.total_bytes) })
        : t("drive_detected", { fs: d.fstype });
      const tier = d.tier || "local";
      const tierIcon = tierSvgIcon(tier);
      return `
        <div class="drive-card" data-jump-drive="${escapeHtml(d.drive)}" style="cursor:pointer;">
          <div class="drive-card-top">
            <span class="inline-icon-text">${tierIcon} ${escapeHtml(t("drive_prefix"))} ${escapeHtml(d.drive)}</span>
            <span class="nav-count">${modelCount} 3D</span>
          </div>
          <div style="display:flex;align-items:center;justify-content:space-between;gap:4px;">
            <span class="tier-pill ${escapeHtml(tier)}">${escapeHtml(t(`tier_${tier}`))}</span>
            <span style="font-size:11px;color:var(--text-muted);">${escapeHtml(d.protocol || d.fstype)}</span>
          </div>
          <div style="font-size:11.5px;color:var(--text-secondary);">${escapeHtml(subText)}</div>
          <div class="bar-track"><div class="bar-fill" style="width:${pct}%;background:var(--accent)"></div></div>
        </div>
      `;
    })
    .join("");

  const fmtBadges = (dash.formats || [])
    .map(
      (f) => `
      <button class="format-chip-btn" data-jump-format="${escapeHtml(f.ext)}">
        <span class="theme-dot" style="background:${escapeHtml(f.badge_color)}"></span>
        <span>${escapeHtml(f.label)}</span>
        <strong>${f.count}</strong>
      </button>`
    )
    .join("");

  const recentCards = (dash.recent_models || []).map((m) => renderModelCard(m, selectedSet, thumbBust)).join("");

  const lastScanHtml = dash.last_scan
    ? `<div class="muted inline-icon-text" style="margin-top:4px;font-size:12px;">${svgIcon("icon-clock")} ${escapeHtml(
        t("dash_last_scan", { time: dash.last_scan.finished_at_iso || dash.last_scan.started_at_iso, elapsed: dash.last_scan.elapsed_sec })
      )}</div>`
    : "";

  return `
    <div class="section-header">
      <div>
        <h1>${escapeHtml(t("dash_title"))}</h1>
        <p class="muted">${escapeHtml(t("dash_sub"))}</p>
        ${lastScanHtml}
      </div>
      <button id="btn-dash-scan" class="btn-primary">${escapeHtml(t("dash_scan_cta"))}</button>
    </div>

    <div class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-label">${escapeHtml(t("kpi_models"))}</div>
        <div class="kpi-value">${formatNumber(dash.total_models)}</div>
        <div class="kpi-sub">${escapeHtml(t("kpi_models_sub", { n: (dash.formats || []).length }))}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">${escapeHtml(t("kpi_projects"))}</div>
        <div class="kpi-value">${formatNumber(dash.projects_count)}</div>
        <div class="kpi-sub">${escapeHtml(t("kpi_projects_sub"))}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">${escapeHtml(t("kpi_volume"))}</div>
        <div class="kpi-value">${formatBytes(dash.total_size_bytes)}</div>
        <div class="kpi-sub">${escapeHtml(t("kpi_volume_sub", { n: formatNumber(dash.total_faces) }))}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">${escapeHtml(t("kpi_dups"))}</div>
        <div class="kpi-value" style="color:${dash.duplicates_count > 0 ? "var(--warn)" : "var(--success)"}">${formatBytes(dash.wasted_bytes)}</div>
        <div class="kpi-sub">${escapeHtml(t("kpi_dups_sub", { n: dash.duplicates_count }))}</div>
      </div>
    </div>

    <div class="dashboard-split">
      <section class="panel-card">
        <h2>${escapeHtml(t("dash_theme_chart"))}</h2>
        ${themeBars || `<p class="muted">${escapeHtml(t("dash_empty"))}</p>`}
      </section>
      <section class="panel-card">
        <h2>${escapeHtml(t("dash_drives_formats"))}</h2>
        <div class="drives-grid" style="margin-bottom:14px;">${driveCards}</div>
        <div style="display:flex;flex-wrap:wrap;gap:6px;">${fmtBadges}</div>
      </section>
    </div>

    <div class="section-header">
      <h2 style="margin:0;font-size:17px;">${escapeHtml(t("dash_recent"))}</h2>
      <button class="btn-secondary" data-switch-view="models">${escapeHtml(t("dash_see_all"))}</button>
    </div>
    <div class="models-grid">${recentCards}</div>
  `;
}

export function renderProjectsView(projects, thumbBust) {
  const cards = projects
    .map((p) => {
      const cells = [];
      for (let i = 0; i < 4; i++) {
        const mid = p.preview_model_ids[i];
        if (mid) {
          cells.push(`<img src="/api/models/${mid}/thumbnail?v=${thumbBust.get(mid) || 1}" alt="" loading="lazy" />`);
        } else {
          cells.push(`<div class="project-mosaic-placeholder"></div>`);
        }
      }
      const fmts = p.formats.map((f) => `<span class="tag-chip">${escapeHtml(f)}</span>`).join("");
      const dispProjName = translateProject(p.project_name);
      return `
        <article class="project-card" data-open-project="${escapeHtml(p.project_name)}">
          <div class="project-mosaic">${cells.join("")}</div>
          <div class="project-card-body">
            <div class="card-title">
              <button type="button" class="card-title-btn" data-open-project="${escapeHtml(p.project_name)}" aria-label="${escapeHtml(t("aria_open_project", { name: dispProjName }))}">${escapeHtml(dispProjName)}</button>
            </div>
            <div class="card-meta-row" style="margin-top:4px;">
              <span>${escapeHtml(t("project_files_count", { n: p.model_count }))}</span>
              <span>${formatBytes(p.total_size_bytes)}</span>
            </div>
            <div class="card-theme-pill" style="margin-top:6px;" title="${escapeHtml(translateTheme(p.dominant_theme))}">
              <span class="theme-dot" style="background:${escapeHtml(p.theme_color)}"></span>
              <span class="card-theme-label">${escapeHtml(translateTheme(p.dominant_theme))}</span>
            </div>
            <div class="project-formats">${fmts}</div>
          </div>
        </article>
      `;
    })
    .join("");

  return `
    <div class="section-header">
      <div>
        <h1>${escapeHtml(t("projects_title", { n: projects.length }))}</h1>
        <p class="muted">${escapeHtml(t("projects_sub"))}</p>
      </div>
    </div>
    <div class="projects-grid">${cards || `<p class="muted">${escapeHtml(t("projects_empty"))}</p>`}</div>
  `;
}

function normalizeNearGroups(dups) {
  const raw =
    dups.near_groups ||
    dups.geometric_groups ||
    dups.near_duplicates ||
    dups.similar_groups ||
    [];
  return raw
    .map((g) => {
      const items =
        g.items ||
        g.models ||
        (g.model_a && g.model_b ? [g.model_a, g.model_b] : []);
      const simRaw = g.similarity_pct ?? (g.similarity !== undefined ? g.similarity * (g.similarity <= 1 ? 100 : 1) : null);
      const similarityPct = simRaw !== null && simRaw !== undefined ? Math.round(Number(simRaw) * 10) / 10 : null;
      return {
        ...g,
        items,
        similarityPct,
      };
    })
    .filter((g) => g.items.length >= 2);
}

export function renderDuplicatesView(dups, activeTab = "exact") {
  const strat = dups.strategy || "nas_first";
  const exactGroups = dups.groups || [];
  const nearGroups = normalizeNearGroups(dups);
  const tierIcon = (tr) => tierSvgIcon(tr);

  const strategyBar = `
    <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
      <label for="dup-strategy-select" class="muted" style="margin:0;">${escapeHtml(t("dup_strategy_label"))}</label>
      <select id="dup-strategy-select" class="select-ctrl" aria-label="Duplicate strategy">
        <option value="nas_first" ${strat === "nas_first" ? "selected" : ""}>${escapeHtml(t("dup_strat_nas_first"))}</option>
        <option value="security_first" ${strat === "security_first" ? "selected" : ""}>${escapeHtml(t("dup_strat_security_first"))}</option>
        <option value="local_first" ${strat === "local_first" ? "selected" : ""}>${escapeHtml(t("dup_strat_local_first"))}</option>
      </select>
    </div>
  `;

  const tabsBar = `
    <div class="dup-tabs-bar" role="tablist">
      <button class="dup-tab-btn ${activeTab === "exact" ? "active" : ""}" data-dup-tab="exact" role="tab">
        ${escapeHtml(t("dups_tab_exact"))} <span class="nav-count">${exactGroups.length}</span>
      </button>
      <button class="dup-tab-btn ${activeTab === "near" ? "active" : ""}" data-dup-tab="near" role="tab">
        ${escapeHtml(t("dups_tab_near"))} <span class="nav-count">${nearGroups.length}</span>
      </button>
    </div>
  `;

  if (activeTab === "near") {
    const nearHtml = nearGroups.length
      ? nearGroups
          .map((g) => {
            const firstId = g.items[0].id;
            const secondId = g.items[1].id;
            const simBadge =
              g.similarityPct !== null
                ? `<span class="tag-chip">${escapeHtml(t("dups_similarity_badge", { pct: g.similarityPct }))}</span>`
                : "";
            return `
              <div class="dup-group-card">
                <div class="section-header" style="margin-bottom:8px;">
                  <div>
                    <strong>${escapeHtml(g.items[0].filename)}</strong>
                    <span class="muted"> ↔ ${escapeHtml(g.items[1].filename)}</span>
                  </div>
                  <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                    ${simBadge}
                    <button class="btn-secondary" data-compare-ids="${firstId},${secondId}">${escapeHtml(t("btn_compare_3d"))}</button>
                  </div>
                </div>
                ${g.items
                  .map((it, idx) => {
                    const tr = it.storage_tier || "local";
                    const pairBtn =
                      idx > 0
                        ? `<button class="btn-secondary" data-compare-ids="${firstId},${it.id}">${escapeHtml(t("btn_compare_3d"))}</button>`
                        : "";
                    const badgeBg = it.badge_color || "var(--border-control)";
                    const badgeFg = contrastTextForHex(it.badge_color);
                    return `
                      <div class="dup-item-row">
                        <div style="min-width:0;flex:1;">
                          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:3px;">
                            <span class="format-badge" style="background:${escapeHtml(badgeBg)};color:${badgeFg}">${escapeHtml(it.format_label || it.ext || "3D")}</span>
                            <span class="tier-pill ${escapeHtml(tr)}">${tierIcon(tr)} ${escapeHtml(t(`tier_${tr}`))}</span>
                            <span class="muted" style="font-size:11.5px;margin:0;">${escapeHtml(formatDims(it))} · ${formatNumber(it.face_count)} tris · ${formatBytes(it.size_bytes)}</span>
                          </div>
                          <div class="mono-path">${escapeHtml(it.path)}</div>
                        </div>
                        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                          ${pairBtn}
                          <button class="btn-secondary" data-model-id="${it.id}">${escapeHtml(t("btn_view_3d"))}</button>
                          <button class="btn-secondary" data-reveal-id="${it.id}">${escapeHtml(t("btn_explorer_short"))}</button>
                        </div>
                      </div>`;
                  })
                  .join("")}
              </div>`;
          })
          .join("")
      : `<div class="panel-card"><p class="muted">${escapeHtml(t("dups_near_empty"))}</p></div>`;

    return `
      <div class="section-header">
        <div>
          <h1>${escapeHtml(t("dups_tab_near"))} (${nearGroups.length})</h1>
        </div>
        ${strategyBar}
      </div>
      ${tabsBar}
      ${nearHtml}
    `;
  }

  if (exactGroups.length === 0) {
    return `
      <div class="section-header">
        <div>
          <h1>${escapeHtml(t("dups_empty_title"))}</h1>
          <p class="muted">${escapeHtml(t("dups_empty_sub"))}</p>
        </div>
        ${strategyBar}
      </div>
      ${tabsBar}
    `;
  }

  const groupsHtml = exactGroups
    .map((g) => {
      const compareBtnHtml =
        g.items.length >= 2
          ? `<button class="btn-secondary" data-compare-ids="${g.items[0].id},${g.items[1].id}">${escapeHtml(t("btn_compare_3d"))}</button>`
          : "";
      return `
      <div class="dup-group-card">
        <div class="section-header" style="margin-bottom:8px;">
          <div>
            <strong>${escapeHtml(g.items[0].filename)}</strong>
            <span class="muted"> — ${escapeHtml(
              t("dups_copies_info", {
                count: g.count,
                size: formatBytes(g.size_bytes),
                wasted: formatBytes(g.wasted_bytes),
              })
            )}</span>
          </div>
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            ${compareBtnHtml}
            <span class="tag-chip">BLAKE2b-256 ${escapeHtml(g.hash.slice(0, 12))}</span>
          </div>
        </div>
        ${g.has_cloud_copy ? `<div class="dup-cloud-warn">${svgIcon("icon-cloud")} <span>${escapeHtml(t("dup_cloud_warn"))}</span></div>` : ""}
        ${g.items
          .map((it) => {
            const tr = it.storage_tier || "local";
            const isReadOnlyDup = Boolean(it.is_archive_entry || it.can_quarantine === false);
            const readOnlyLabel = it.is_archive_entry ? t("v252_dup_readonly_archive") : t("v252_dup_readonly_offline");
            const readOnlyTip = it.is_archive_entry ? t("v252_dup_readonly_archive_tip") : t("v252_dup_readonly_offline_tip");
            const keepHtml = it.recommended_keep
              ? `<span class="keep-badge" title="${escapeHtml(t(it.keep_reason_key || "dup_reason_structured"))}">${escapeHtml(t("dup_recommended_keep"))}</span>`
              : isReadOnlyDup
                ? `<span class="tag-chip" title="${escapeHtml(readOnlyTip)}">${escapeHtml(readOnlyLabel)}</span>`
                : `<button class="btn-danger-sm" data-quarantine-id="${it.id}">${escapeHtml(t("dup_quarantine_btn"))}</button>`;
            return `
          <div class="dup-item-row">
            <div style="min-width:0;flex:1;">
              <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:3px;">
                <span class="tier-pill ${escapeHtml(tr)}">${tierIcon(tr)} ${escapeHtml(t(`tier_${tr}`))}</span>
                <span class="muted inline-icon-text" style="font-size:11.5px;margin:0;">${svgIcon("icon-calendar")} ${escapeHtml(it.mtime_iso || "—")} · ${formatBytes(it.size_bytes)}</span>
                ${it.recommended_keep ? `<span class="muted" style="font-size:11.5px;margin:0;">— ${escapeHtml(t(it.keep_reason_key || "dup_reason_structured"))}</span>` : ""}
              </div>
              <div class="mono-path">${escapeHtml(it.path)}</div>
            </div>
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
              ${keepHtml}
              <button class="btn-secondary" data-model-id="${it.id}">${escapeHtml(t("btn_view_3d"))}</button>
              <button class="btn-secondary" data-reveal-id="${it.id}">${escapeHtml(t("btn_explorer_short"))}</button>
            </div>
          </div>`;
          })
          .join("")}
      </div>`;
    })
    .join("");

  const truncatedBanner = dups.truncated_groups
    ? `<div class="panel-card inline-icon-text" style="margin-bottom:12px;padding:10px 14px;font-size:12.5px;color:var(--text-secondary);">${svgIcon("icon-info")} <span>${escapeHtml(
        t("v252_dup_truncated_banner", {
          shown: dups.shown_groups ?? exactGroups.length,
          total: dups.total_groups ?? exactGroups.length,
        })
      )}</span></div>`
    : "";

  return `
    <div class="section-header">
      <div>
        <h1>${escapeHtml(t("dups_title", { n: dups.total_groups }))}</h1>
        <p class="muted">${escapeHtml(t("dups_wasted_label"))} <strong style="color:var(--warn)">${formatBytes(dups.total_wasted_bytes)}</strong>.</p>
      </div>
      ${strategyBar}
    </div>
    ${tabsBar}
    ${truncatedBanner}
    ${groupsHtml}
  `;
}
