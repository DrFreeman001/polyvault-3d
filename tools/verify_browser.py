"""Dual-device (Desktop 1440x900 + Mobile 390x844) EN/FR Playwright Chrome E2E & visual audit."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image, ImageDraw, ImageFont
from playwright.sync_api import Page, sync_playwright

from backend.server import create_server
from tools.generate_showcase_library import generate_showcase_library

TEST_PORT = 18765
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_AUDIT_PATH = PROJECT_ROOT / "artifacts" / "polyvault_visual_audit.png"
README_PREVIEW_PATH = PROJECT_ROOT / "docs" / "assets" / "polyvault-preview.png"


def _assert_no_horizontal_overflow(page: Page, label: str) -> None:
    sw, iw = page.evaluate("() => [document.documentElement.scrollWidth, window.innerWidth]")
    assert sw <= iw + 1, f"Horizontal overflow on {label}: scrollWidth={sw} > innerWidth={iw}"


def _assert_webgl_canvas_rendered(page: Page, label: str) -> float:
    page.wait_for_function(
        "() => document.getElementById('viewer-loading').hidden === true",
        timeout=15000,
    )
    page.wait_for_timeout(450)
    std_val = page.evaluate(
        """() => {
            const c = document.getElementById('studio-canvas');
            const ctx2d = document.createElement('canvas').getContext('2d');
            ctx2d.canvas.width = 160;
            ctx2d.canvas.height = 120;
            ctx2d.drawImage(c, 0, 0, 160, 120);
            const data = ctx2d.getImageData(0, 0, 160, 120).data;
            let sum = 0, sumSq = 0, n = data.length / 4;
            for (let i = 0; i < data.length; i += 4) {
                const lum = 0.299 * data[i] + 0.587 * data[i+1] + 0.114 * data[i+2];
                sum += lum;
                sumSq += lum * lum;
            }
            const mean = sum / n;
            return Math.sqrt(Math.max(0, sumSq / n - mean * mean));
        }"""
    )
    assert float(std_val) > 5.0, f"WebGL canvas looks blank on {label} (luma std={std_val:.2f})"
    return float(std_val)


def _build_contact_sheet(shot_specs: list[tuple[str, Path]], out_path: Path, cols: int = 2) -> None:
    rows = (len(shot_specs) + cols - 1) // cols
    cell_w, cell_h, hdr_h = 720, 450, 34
    pad = 14
    sheet_w = cols * cell_w + (cols + 1) * pad
    sheet_h = rows * (cell_h + hdr_h) + (rows + 1) * pad

    sheet = Image.new("RGB", (sheet_w, sheet_h), (10, 13, 22))
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.truetype("segoeui.ttf", 18)
    except Exception:
        font = ImageFont.load_default()

    for idx, (title, img_path) in enumerate(shot_specs):
        r, c = divmod(idx, cols)
        x0 = pad + c * (cell_w + pad)
        y0 = pad + r * (cell_h + hdr_h + pad)
        draw.rectangle((x0, y0, x0 + cell_w, y0 + hdr_h + cell_h), fill=(20, 26, 40), outline=(56, 189, 248))
        draw.text((x0 + 12, y0 + 7), title, fill=(241, 245, 249), font=font)

        im = Image.open(img_path).convert("RGB")
        im.thumbnail((cell_w - 8, cell_h - 8), Image.Resampling.LANCZOS)
        ox = x0 + (cell_w - im.width) // 2
        oy = y0 + hdr_h + (cell_h - im.height) // 2
        sheet.paste(im, (ox, oy))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="PNG", optimize=True)


def run_browser_verification() -> None:
    audit_out = Path(os.environ.get("POLYVAULT_AUDIT_OUT", str(DEFAULT_AUDIT_PATH)))
    frontend_dir = PROJECT_ROOT / "frontend"
    tmp_dir = Path(tempfile.mkdtemp(prefix="polyvault_verify_"))
    shots_dir = tmp_dir / "shots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    showcase_dir = tmp_dir / "demo_models"
    data_dir = tmp_dir / "data"

    created = generate_showcase_library(showcase_dir)
    assert len(created) >= 17

    server = create_server("127.0.0.1", TEST_PORT, data_dir=data_dir, frontend_dir=frontend_dir)
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    base_url = f"http://127.0.0.1:{TEST_PORT}"

    errors: list[str] = []
    shots: list[tuple[str, Path]] = []

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                channel="chrome",
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-gpu-sandbox",
                    "--enable-webgl",
                    "--ignore-gpu-blocklist",
                    "--use-gl=angle",
                    "--use-angle=swiftshader",
                    "--enable-unsafe-swiftshader",
                ],
            )

            # ==================== 1. DESKTOP (1440x900) ====================
            ctx_d = browser.new_context(viewport={"width": 1440, "height": 900}, locale="fr-FR")
            page = ctx_d.new_page()
            page.on("pageerror", lambda exc: errors.append(f"[Desktop pageerror] {exc}"))
            page.on(
                "console",
                lambda msg: errors.append(f"[Desktop console.error] {msg.text}") if msg.type == "error" else None,
            )
            page.on(
                "response",
                lambda resp: errors.append(f"[Desktop HTTP {resp.status}] {resp.url}") if resp.status >= 400 else None,
            )

            page.goto(f"{base_url}/#view=dashboard&lang=fr", wait_until="networkidle")
            _assert_no_horizontal_overflow(page, "Desktop initial")
            assert page.locator("#batch-bar").is_hidden(), "Batch bar should be hidden when 0 models selected"
            assert page.locator("#btn-banner-scan-cancel").count() == 1, "Live scan banner must include Cancel button"
            assert page.locator("#btn-banner-scan-details").count() == 1, "Live scan banner must include Details button"

            # Open Scan Modal and scan showcase folder
            page.locator("#btn-open-scan").click()
            scan_modal = page.locator('[data-zone="scan-modal"]')
            scan_modal.wait_for(state="visible")
            scan_modal.locator(".drive-card").first.wait_for(state="visible", timeout=10000)
            scan_modal.locator("#scan-custom-path").fill(str(showcase_dir))
            shot_scan = shots_dir / "01_desktop_scan_modal.png"
            page.screenshot(path=str(shot_scan))
            shots.append(("1. Scan Multi-Disques (FR)", shot_scan))

            scan_modal.locator("#btn-scan-selected").click()
            page.wait_for_function(
                "() => document.getElementById('scan-status-label').textContent.includes('Scan terminé')",
                timeout=45000,
            )
            scan_modal.locator("#btn-scan-close").click()
            page.wait_for_function(
                "() => Number(document.getElementById('count-all').textContent || '0') >= 17",
                timeout=15000,
            )
            assert int(page.locator("#count-all").text_content() or "0") >= 17
            _assert_no_horizontal_overflow(page, "Desktop Dashboard FR")

            # Switch to ENGLISH (EN) and verify full translation + reload persistence!
            page.locator("#btn-toggle-lang").click()
            page.wait_for_function(
                "() => (document.querySelector('[data-zone=\"sidebar\"]')?.textContent || '').includes('Mechanical & CAD Engineering')",
                timeout=10000,
            )
            assert page.evaluate("() => document.documentElement.lang") == "en"
            assert "Overview" in (page.locator('[data-zone="sidebar"]').text_content() or "")
            assert "Mechanical & CAD Engineering" in (page.locator('[data-zone="sidebar"]').text_content() or "")
            page.reload(wait_until="networkidle")
            assert page.evaluate("() => document.documentElement.lang") == "en"
            shot_dash_en = shots_dir / "02_desktop_dashboard_en.png"
            page.screenshot(path=str(shot_dash_en))
            shots.append(("2. Desktop — English Overview & Drives (EN)", shot_dash_en))

            # Projects view (EN)
            page.locator('[data-zone="sidebar"] [data-view="projects"]').click()
            page.wait_for_selector(".project-card", timeout=10000)
            _assert_no_horizontal_overflow(page, "Desktop Projects EN")
            shot_proj_en = shots_dir / "03_desktop_projects_en.png"
            page.screenshot(path=str(shot_proj_en))
            shots.append(("3. Desktop — Auto-Detected Projects (2x2 Mosaics, EN)", shot_proj_en))

            # Duplicates view (EN) — verify smart keep recommendation & strategy selector
            page.locator('[data-zone="sidebar"] [data-view="duplicates"]').click()
            page.wait_for_selector(".dup-group-card", timeout=10000)
            assert page.locator(".keep-badge").count() >= 1
            assert page.locator("#dup-strategy-select").is_visible()

            # Verify AI Vision settings modal opens & saves cleanly
            page.locator("#btn-open-ai").click()
            page.locator('[data-zone="ai-modal"]').wait_for(state="visible")
            page.wait_for_function(
                "() => document.querySelectorAll('#ai-provider-select option').length >= 6",
                timeout=10000,
            )
            page.locator("#btn-ai-save").click()
            page.wait_for_timeout(200)

            # Verify Owner Printer Fleet in build-plate dropdown
            plate_html = page.locator("#filter-plate").inner_html()
            assert "RatRig V-Core 4.1" in plate_html and "Voron 2.4 R2" in plate_html and "Bambu Lab X1C" in plate_html

            # Gallery view (EN)
            page.locator('[data-zone="sidebar"] [data-view="models"]').click()
            page.wait_for_selector(".model-card", timeout=10000)
            shot_gal_en = shots_dir / "04_desktop_gallery_en.png"
            page.screenshot(path=str(shot_gal_en))
            shots.append(("4. Desktop — Visual 3D Library (18 models, 15 formats, EN)", shot_gal_en))

            # Filter by Theme + Search + Light UI Theme Persistence across reload
            page.locator('[data-zone="sidebar"] [data-filter-theme="Mécanique & Ingénierie CAO"]').click()
            page.wait_for_timeout(250)
            page.locator("#search-input").fill("engrenage")
            page.wait_for_timeout(350)
            page.locator("#btn-toggle-ui-theme").click()
            assert page.evaluate("() => document.documentElement.getAttribute('data-theme')") == "light"

            page.reload(wait_until="networkidle")
            page.wait_for_selector(".model-card", timeout=10000)
            assert page.evaluate("() => document.documentElement.getAttribute('data-theme')") == "light"
            assert page.evaluate("() => document.documentElement.lang") == "en"
            assert page.locator("#search-input").input_value() == "engrenage"
            assert page.locator(".model-card").count() >= 1

            # Verify Command Palette (Ctrl+P / #btn-open-cmd) & Smart Views
            assert page.locator("#sidebar-smart-views .nav-item").count() >= 3
            page.locator("#btn-open-cmd").click()
            page.locator('[data-zone="cmd-palette-modal"]').wait_for(state="visible")
            page.keyboard.press("Escape")
            page.wait_for_timeout(150)

            # Restore Dark Obsidian Studio & open Studio 3D Viewer on OpenCASCADE STEP gear (EN)
            page.locator("#btn-toggle-ui-theme").click()
            page.locator(".model-card").first.click()
            viewer_modal = page.locator('[data-zone="viewer-modal"]')
            viewer_modal.wait_for(state="visible")
            assert "Geometric Metrics" in (viewer_modal.text_content() or "")
            assert viewer_modal.locator(".fit-pill.ok").count() >= 4
            assert viewer_modal.locator("#viewer-printer-bed").is_visible()
            assert viewer_modal.locator("#btn-3d-measure").is_visible()
            assert viewer_modal.locator("#explode-slider").is_visible()
            # Test 1:1 Printer Bed Cage toggle (Bambu X1C) & Exploded View slider
            viewer_modal.locator("#viewer-printer-bed").select_option("bambu_x1c")
            page.wait_for_timeout(150)
            viewer_modal.locator("#explode-slider").fill("30")
            viewer_modal.locator("#explode-slider").dispatch_event("input")
            page.wait_for_timeout(150)
            viewer_modal.locator("#explode-slider").fill("0")
            viewer_modal.locator("#explode-slider").dispatch_event("input")
            viewer_modal.locator("#viewer-printer-bed").select_option("")
            viewer_modal.locator("#btn-insp-ai").click()
            viewer_modal.locator("#inspector-ai-summary").wait_for(state="visible", timeout=10000)
            std_step = _assert_webgl_canvas_rendered(page, "Desktop STEP gear EN")
            viewer_modal.locator("#btn-3d-wireframe").click()
            viewer_modal.locator("#section-axis").select_option("y")
            viewer_modal.locator("#section-slider").fill("10")
            viewer_modal.locator("#section-slider").dispatch_event("input")
            page.wait_for_timeout(180)
            viewer_modal.locator("#btn-3d-wireframe").click()
            viewer_modal.locator("#section-axis").select_option("off")
            page.wait_for_timeout(180)
            shot_step_en = shots_dir / "05_desktop_studio_step_en.png"
            page.screenshot(path=str(shot_step_en))
            shots.append((f"5. 3D Studio — OpenCASCADE STEP (EN, luma std={std_step:.1f})", shot_step_en))
            viewer_modal.locator("#btn-viewer-close").click()

            # Switch back to French (FR) & test Draco .drc + VOX + XYZ
            page.locator("#btn-toggle-lang").click()
            page.wait_for_timeout(250)
            assert page.evaluate("() => document.documentElement.lang") == "fr"
            page.locator("#btn-reset-all-filters").click()
            page.wait_for_timeout(350)

            page.locator('.model-card:has-text("gardien_cristal_sculpt.drc")').click()
            viewer_modal.wait_for(state="visible")
            std_drc = _assert_webgl_canvas_rendered(page, "Desktop Draco .drc FR")
            viewer_modal.locator("#btn-viewer-fav").click()
            viewer_modal.locator("#insp-new-tag").fill("DracoVerifie")
            viewer_modal.locator("#btn-insp-add-tag").click()
            page.wait_for_timeout(250)
            viewer_modal.locator("#btn-viewer-capture").click()
            page.wait_for_timeout(350)
            shot_drc = shots_dir / "06_desktop_studio_draco_fr.png"
            page.screenshot(path=str(shot_drc))
            shots.append((f"6. Studio 3D — Google Draco .drc (FR, luma std={std_drc:.1f})", shot_drc))
            viewer_modal.locator("#btn-viewer-close").click()

            page.locator('.model-card:has-text("vaisseau_spatial_arcade.vox")').click()
            viewer_modal.wait_for(state="visible")
            _assert_webgl_canvas_rendered(page, "Desktop MagicaVoxel .vox")
            viewer_modal.locator("#btn-viewer-close").click()

            page.locator('.model-card:has-text("amphore_antique_scan.xyz")').click()
            viewer_modal.wait_for(state="visible")
            _assert_webgl_canvas_rendered(page, "Desktop XYZ point cloud")
            viewer_modal.locator("#btn-viewer-close").click()

            # Batch Selection + New Collection + Filter Verification
            page.locator("#btn-new-collection").click()
            page.locator("#col-name-input").fill("Priority Prints")
            page.locator("#btn-col-save").click()
            page.wait_for_timeout(300)

            chks = page.locator(".card-select-chk")
            chks.nth(0).check()
            chks.nth(1).check()
            page.locator('[data-zone="batch-bar"]').wait_for(state="visible")

            # Verify Side-by-Side 3D Comparison Modal (U4) when 2 models selected
            page.locator("#btn-batch-compare").click()
            cmp_modal = page.locator('[data-zone="compare-modal"]')
            cmp_modal.wait_for(state="visible")
            page.wait_for_timeout(450)
            assert cmp_modal.locator("#compare-canvas-a").is_visible()
            assert cmp_modal.locator("#compare-canvas-b").is_visible()
            cmp_modal.locator("#btn-compare-close").click()
            page.wait_for_timeout(200)

            page.locator("#batch-collection-select").select_option(label="Priority Prints")
            page.locator("#btn-batch-add-col").click()
            page.wait_for_timeout(350)
            page.locator('[data-zone="sidebar"] button:has-text("Priority Prints")').click()
            page.wait_for_timeout(350)
            assert page.locator(".model-card").count() == 2
            ctx_d.close()

            # ==================== 2. MOBILE (390x844 touch, EN) ====================
            ctx_m = browser.new_context(
                viewport={"width": 390, "height": 844},
                is_mobile=True,
                has_touch=True,
                locale="en-US",
            )
            mpage = ctx_m.new_page()
            mpage.on("pageerror", lambda exc: errors.append(f"[Mobile pageerror] {exc}"))
            mpage.on(
                "console",
                lambda msg: errors.append(f"[Mobile console.error] {msg.text}") if msg.type == "error" else None,
            )
            mpage.on(
                "response",
                lambda resp: errors.append(f"[Mobile HTTP {resp.status}] {resp.url}") if resp.status >= 400 else None,
            )

            mpage.goto(f"{base_url}/#view=models&lang=en", wait_until="networkidle")
            mpage.wait_for_selector(".model-card", timeout=10000)
            assert mpage.locator("#batch-bar").is_hidden()
            _assert_no_horizontal_overflow(mpage, "Mobile Gallery EN")
            shot_mob_gal = shots_dir / "07_mobile_gallery_en.png"
            mpage.screenshot(path=str(shot_mob_gal))
            shots.append(("7. Mobile (390x844) — Touch 3D Gallery (EN)", shot_mob_gal))

            mpage.locator("#btn-open-sidebar").click()
            mpage.wait_for_timeout(200)
            mpage.locator("#btn-close-sidebar").click()
            mpage.wait_for_timeout(200)

            mpage.locator('.model-card:has-text("vaisseau_spatial_arcade.vox")').click()
            mpage.locator('[data-zone="viewer-modal"]').wait_for(state="visible")
            std_mob = _assert_webgl_canvas_rendered(mpage, "Mobile VOX 3D EN")
            _assert_no_horizontal_overflow(mpage, "Mobile 3D Studio EN")
            shot_mob_3d = shots_dir / "08_mobile_studio_3d_en.png"
            mpage.screenshot(path=str(shot_mob_3d))
            shots.append((f"8. Mobile (390x844) — 3D Studio VOX (EN, luma std={std_mob:.1f})", shot_mob_3d))
            ctx_m.close()

            browser.close()

        _build_contact_sheet(shots, audit_out, cols=2)
        # Also build crisp 2x2 GitHub README hero showcase in docs/assets/polyvault-preview.png
        _build_contact_sheet(
            [
                ("Overview & Multi-Drive Dashboard (EN)", shot_dash_en),
                ("Auto-Detected Projects (2x2 Mosaics)", shot_proj_en),
                ("Interactive WebGL2 Studio — OpenCASCADE STEP", shot_step_en),
                ("Interactive WebGL2 Studio — Google Draco (.drc)", shot_drc),
            ],
            README_PREVIEW_PATH,
            cols=2,
        )
        assert not errors, "Browser errors detected:\n" + "\n".join(errors)
        print(f"BROWSER_VERIFY_OK: EN/FR Desktop + Mobile passed (0 JS/HTTP errors, preview -> {README_PREVIEW_PATH})")
    finally:
        server.shutdown()
        server.server_close()
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    run_browser_verification()
