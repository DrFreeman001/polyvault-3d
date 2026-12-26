"""3D printer build-plate catalog (owner fleet + major market printers) & fit checks."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class PrinterPreset:
    id: str
    name: str
    short_name: str
    group: str  # "owner" | "market"
    x_mm: float
    y_mm: float
    z_mm: float
    tech: str = "FDM"
    dual_nozzle_x_mm: float = 0.0
    keepout_note_en: str = ""
    keepout_note_fr: str = ""

    @property
    def plate_value(self) -> str:
        return f"{int(self.x_mm)}x{int(self.y_mm)}x{int(self.z_mm)}"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["plate_value"] = self.plate_value
        return d


OWNER_PRINTERS: list[PrinterPreset] = [
    PrinterPreset(
        "bambu_x1c",
        "★ Bambu Lab X1C (256×256×256)",
        "X1C",
        "owner",
        256,
        256,
        256,
        keepout_note_en="Front-left filament cutter zone (18x28 mm)",
        keepout_note_fr="Zone coupe-filament avant-gauche (18x28 mm)",
    ),
    PrinterPreset(
        "bambu_h2d_x2d",
        "★ Bambu Lab H2D / X2D (350×320×325)",
        "H2D/X2D",
        "owner",
        350,
        320,
        325,
        dual_nozzle_x_mm=300.0,
        keepout_note_en="350 mm single-nozzle / 300 mm dual-nozzle (PLA+TPU)",
        keepout_note_fr="350 mm mono-buse / 300 mm double buse (PLA+TPU)",
    ),
    PrinterPreset("voron_24_r2_350", "★ Voron 2.4 R2 350 (350×350×350)", "Voron 350", "owner", 350, 350, 350),
    PrinterPreset("ratrig_vcore41_500", "★ RatRig V-Core 4.1 500 (500×500×500)", "RatRig 500", "owner", 500, 500, 500),
]

MARKET_PRINTERS: list[PrinterPreset] = [
    PrinterPreset("voron_02", "Voron 0.2 (120×120×120)", "Voron 0.2", "market", 120, 120, 120),
    PrinterPreset("bambu_a1_mini", "Bambu Lab A1 Mini (180×180×180)", "A1 Mini", "market", 180, 180, 180),
    PrinterPreset("msla_saturn4", "Elegoo Saturn 4 Ultra MSLA (219×123×220)", "Saturn 4", "market", 219, 123, 220, "MSLA"),
    PrinterPreset("ender3_k1c", "Creality Ender-3 V3 / K1C (220×220×250)", "Ender-3/K1C", "market", 220, 220, 250),
    PrinterPreset("prusa_mk4s", "Prusa MK4S (250×210×220)", "MK4S", "market", 250, 210, 220),
    PrinterPreset("prusa_core_one", "Prusa CORE One (250×220×270)", "CORE One", "market", 250, 220, 270),
    PrinterPreset("bambu_p1s_a1", "Bambu Lab P1S / P1P / A1 (256×256×256)", "P1S/A1", "market", 256, 256, 256),
    PrinterPreset("voron_300", "Voron Trident / 2.4 300 (300×300×300)", "Voron 300", "market", 300, 300, 300),
    PrinterPreset("creality_k1_max", "Creality K1 Max (300×300×300)", "K1 Max", "market", 300, 300, 300),
    PrinterPreset("qidi_plus4", "Qidi Plus4 (305×305×280)", "Plus4", "market", 305, 305, 280),
    PrinterPreset("creality_k2_plus", "Creality K2 Plus (350×350×350)", "K2 Plus", "market", 350, 350, 350),
    PrinterPreset("prusa_xl", "Prusa XL (360×360×360)", "Prusa XL", "market", 360, 360, 360),
    PrinterPreset("ratrig_vcore41_400", "RatRig V-Core 4.1 400 (400×400×400)", "RatRig 400", "market", 400, 400, 400),
    PrinterPreset("elegoo_neptune4_max", "Elegoo Neptune 4 Max (420×420×480)", "Neptune 4 Max", "market", 420, 420, 480),
    PrinterPreset("elegoo_orangestorm_giga", "Elegoo OrangeStorm Giga (800×800×1000)", "Giga 800", "market", 800, 800, 1000),
]

ALL_PRINTERS: list[PrinterPreset] = OWNER_PRINTERS + MARKET_PRINTERS


_DIAGONAL_ANGLES_CS: tuple[tuple[float, float], ...] = tuple(
    (math.cos(math.radians(deg)), math.sin(math.radians(deg))) for deg in range(5, 86)
)


def fits_build_plate(dim_x: float, dim_y: float, dim_z: float, plate_x: float, plate_y: float, plate_z: float) -> bool:
    """Rotation-aware build-plate fit check (sorted bounding box <= sorted build volume)."""
    dims = sorted([float(dim_x or 0), float(dim_y or 0), float(dim_z or 0)])
    if dims[2] <= 0:
        return False
    plate = sorted([float(plate_x), float(plate_y), float(plate_z)])
    return dims[0] <= plate[0] and dims[1] <= plate[1] and dims[2] <= plate[2]


def fits_build_plate_diagonal_xy(dim_x: float, dim_y: float, plate_x: float, plate_y: float) -> bool:
    """Check whether a 2D footprint (dim_x, dim_y) fits on (plate_x, plate_y) when rotated 5..85 deg."""
    lx = float(dim_x or 0.0)
    ly = float(dim_y or 0.0)
    px = float(plate_x or 0.0)
    py = float(plate_y or 0.0)
    if lx < 0.0 or ly < 0.0 or max(lx, ly) <= 0.0 or px <= 0.0 or py <= 0.0:
        return False
    eps = 1e-6
    for c, s in _DIAGONAL_ANGLES_CS:
        if (lx * c + ly * s) <= px + eps and (lx * s + ly * c) <= py + eps:
            return True
    return False


def fits_build_plate_any(
    dim_x: float,
    dim_y: float,
    dim_z: float,
    plate_x: float,
    plate_y: float,
    plate_z: float,
) -> tuple[bool, str]:
    """Check orthogonal and 5..85-degree diagonal fit across all 3 axis-as-height orientations."""
    dx = float(dim_x or 0.0)
    dy = float(dim_y or 0.0)
    dz = float(dim_z or 0.0)
    px = float(plate_x or 0.0)
    py = float(plate_y or 0.0)
    pz = float(plate_z or 0.0)
    if min(dx, dy, dz) < 0.0 or max(dx, dy, dz) <= 0.0 or px <= 0.0 or py <= 0.0 or pz <= 0.0:
        return (False, "none")

    orientations = (
        (dz, dx, dy),
        (dy, dx, dz),
        (dx, dy, dz),
    )

    for h, a, b in orientations:
        if h <= pz and ((a <= px and b <= py) or (b <= px and a <= py)):
            return (True, "orthogonal")

    for h, a, b in orientations:
        if h <= pz and fits_build_plate_diagonal_xy(a, b, px, py):
            return (True, "diagonal_45")

    return (False, "none")


def check_printer_compatibility(
    dim_x: float,
    dim_y: float,
    dim_z: float,
    presets: list[PrinterPreset] | None = None,
) -> list[dict]:
    chosen = presets if presets is not None else OWNER_PRINTERS
    results: list[dict] = []
    for p in chosen:
        fits_ortho = fits_build_plate(dim_x, dim_y, dim_z, p.x_mm, p.y_mm, p.z_mm)
        fits_any, fit_mode = fits_build_plate_any(dim_x, dim_y, dim_z, p.x_mm, p.y_mm, p.z_mm)
        if p.dual_nozzle_x_mm > 0.0:
            fits_dual, _ = fits_build_plate_any(dim_x, dim_y, dim_z, p.dual_nozzle_x_mm, p.y_mm, p.z_mm)
        else:
            fits_dual = fits_any
        results.append(
            {
                "id": p.id,
                "name": p.name,
                "short_name": p.short_name,
                "plate_value": p.plate_value,
                "fits": fits_ortho,
                "fits_orthogonal": fits_ortho,
                "fits_diagonal": fit_mode == "diagonal_45",
                "fits_any": fits_any,
                "fit_mode": fit_mode,
                "fits_dual_material": fits_dual,
                "keepout_note_en": p.keepout_note_en,
                "keepout_note_fr": p.keepout_note_fr,
            }
        )
    return results


def list_printer_presets() -> dict:
    return {
        "owner": [p.to_dict() for p in OWNER_PRINTERS],
        "market": [p.to_dict() for p in MARKET_PRINTERS],
    }
