"""Generate Obsidian & Cyan multi-resolution brand icon (docs/assets/polyvault.ico)."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw


def generate_polyvault_icon(out_path: Path) -> Path:
    """Render a crisp 256x256 PolyVault 3D hexagon-cube brand icon and export multi-size .ico."""
    size = 256
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Rounded Obsidian Studio background tile (#0b0e16) with subtle cyan border
    draw.rounded_rectangle(
        [(10, 10), (size - 10, size - 10)],
        radius=48,
        fill=(11, 14, 22, 255),
        outline=(30, 41, 59, 255),
        width=6,
    )

    # Outer isometric hexagon
    hex_pts = [
        (128, 34),
        (210, 81),
        (210, 175),
        (128, 222),
        (46, 175),
        (46, 81),
    ]
    draw.polygon(hex_pts, fill=(18, 34, 54, 235), outline=(56, 189, 248, 255))
    # Thicker cyan outer stroke
    for i in range(len(hex_pts)):
        draw.line([hex_pts[i], hex_pts[(i + 1) % len(hex_pts)]], fill=(56, 189, 248, 255), width=11)

    # Right face shaded indigo/violet accent
    right_face = [(128, 128), (210, 81), (210, 175), (128, 222)]
    draw.polygon(right_face, fill=(99, 102, 241, 90))

    # Top face subtle cyan highlight
    top_face = [(128, 34), (210, 81), (128, 128), (46, 81)]
    draw.polygon(top_face, fill=(56, 189, 248, 70))

    # Internal isometric cube edges
    draw.line([(46, 81), (128, 128), (210, 81)], fill=(56, 189, 248, 255), width=10)
    draw.line([(128, 128), (128, 222)], fill=(99, 102, 241, 255), width=11)

    # Center studio node glow
    draw.ellipse([(116, 116), (140, 140)], fill=(56, 189, 248, 255))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(
        out_path,
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    return out_path


if __name__ == "__main__":
    repo = Path(__file__).resolve().parent.parent
    ico = generate_polyvault_icon(repo / "docs" / "assets" / "polyvault.ico")
    print(f"Generated icon: {ico} ({ico.stat().st_size} bytes)")
