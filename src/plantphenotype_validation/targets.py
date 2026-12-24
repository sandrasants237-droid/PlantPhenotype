"""Reproducible millimetre-based A4 vector targets, with independent check bars."""

from __future__ import annotations

import html
import json
import math
import shutil
from importlib.metadata import version
from pathlib import Path

from .contracts import VERSION, digest

MM_TO_PT = 72 / 25.4
PAGE_MM = (210.0, 297.0)
CHECK_BARS = {
    "horizontal": {"start_mm": [30.0, 45.0], "end_mm": [130.0, 45.0], "nominal_length_mm": 100.0},
    "vertical": {"start_mm": [180.0, 55.0], "end_mm": [180.0, 155.0], "nominal_length_mm": 100.0},
}


def nominal_targets() -> dict:
    """Nominal geometry, not measured dimensions of printed paper."""
    shapes = [
        {"design_id": "P0_RECT_60x30", "shape": "rectangle", "page": 1,
         "rectangle_mm": [55.0, 105.0, 60.0, 30.0], "base_mm": [55.0, 120.0], "tip_mm": [115.0, 120.0],
         "metrics": {"projected_area_cm2": 18.0, "leaflet_length_mm": 60.0, "leaflet_width_mm": 30.0, "aspect_ratio": 2.0},
         "area_formula": "60 * 30 / 100", "axis_note": "Horizontal through the midpoints of the two short edges."},
        {"design_id": "P0_CIRCLE_D40", "shape": "circle", "page": 2,
         "centre_mm": [100.0, 125.0], "radius_mm": 20.0, "base_mm": [80.0, 125.0], "tip_mm": [120.0, 125.0],
         "metrics": {"projected_area_cm2": 4 * math.pi, "leaflet_length_mm": 40.0, "leaflet_width_mm": 40.0, "aspect_ratio": 1.0},
         "area_formula": "pi * 20**2 / 100", "axis_note": "Horizontal diameter; the shape has no anatomical base or tip."},
        {"design_id": "P0_TRIANGLE_B60_H60", "shape": "triangle", "page": 3,
         "vertices_mm": [[70.0, 160.0], [130.0, 160.0], [100.0, 100.0]], "base_mm": [100.0, 160.0], "tip_mm": [100.0, 100.0],
         "metrics": {"projected_area_cm2": 18.0, "leaflet_length_mm": 60.0, "leaflet_width_mm": 60.0, "aspect_ratio": 1.0},
         "area_formula": "60 * 60 / 2 / 100", "axis_note": "Base midpoint to apex; maximum continuous width is the base-side limit."},
    ]
    return {
        "target_design_version": VERSION,
        "coordinate_frame": "page_top_left_mm_x_right_y_down",
        "page_size_mm": list(PAGE_MM), "page_count": 3,
        "check_bars": CHECK_BARS,
        "check_bar_endpoint_convention": "centres of terminal transverse ticks, not outer ink edges",
        "shapes": shapes,
        "nominal_values_are_physical_truth": False,
        "physical_verification_performed": False,
        "circle_pdf_representation": "32 cubic Bezier arcs; SVG uses the circle primitive. Neither replaces printed-shape measurement.",
        "notes": [
            "Print at actual size on A4; disable fit, shrink and borderless expansion. PDF requests PrintScaling=None but the printer may ignore it.",
            "Measure both 100 mm bars and every target's actual dimensions using an independent physical reference before acquisition.",
            "Use an independent coplanar ruler for camera calibration. A scale printed with the target can share the same printer error.",
            "Crop/ROI must contain only the filled shape, excluding all text and check bars; do not resample measurement pixels.",
            "Use the prescribed geometric axis for mathematical testing. These geometric endpoints are not tomato-leaf anatomical landmarks.",
        ],
    }


def _labels(shape: dict) -> list[tuple[float, float, float, str]]:
    m = shape["metrics"]
    return [
        (20, 19, 4.5, "PlantPhenotype | P0 geometric target"),
        (20, 27, 3.3, f"{shape['design_id']}  |  A4 210 x 297 mm  |  page {shape['page']}/3"),
        (30, 39, 3.0, "100 mm horizontal - verify with an independent ruler"),
        (134, 164, 2.7, "Vertical bar: 100 mm"),
        (20, 184, 3.2, "NOMINAL DESIGN VALUES - NOT PHYSICAL MEASUREMENTS"),
        (20, 193, 3.0, f"Area: {m['projected_area_cm2']:.9g} cm2 | Length: {m['leaflet_length_mm']:g} mm"),
        (20, 200, 3.0, f"Width: {m['leaflet_width_mm']:g} mm | Length / width: {m['aspect_ratio']:g}"),
        (20, 207, 3.0, f"Axis (page mm): {shape['base_mm']} -> {shape['tip_mm']}"),
        (20, 221, 3.0, "Print at ACTUAL SIZE (100%). Disable fit/shrink and borderless scaling."),
        (20, 228, 3.0, "Check both bars AND shape dimensions. Do not trust the printed scale alone."),
        (20, 235, 3.0, "Use a separate coplanar ruler for camera calibration; retain the original photo."),
        (20, 242, 3.0, "Exclude labels and check bars from the foreground ROI; never fill holes silently."),
        (20, 256, 3.0, "Printed sheet ID: ____________________  Date: ____________________"),
        (20, 264, 3.0, "Measured horizontal / vertical bars (mm): __________ / __________"),
        (20, 272, 3.0, "Reference instrument / operator: __________________________________"),
        (20, 285, 2.7, "Physical accuracy and P0 acceptance remain unverified. See the Chinese SOP."),
    ]


def svg_bytes(shape: dict) -> bytes:
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<svg xmlns="http://www.w3.org/2000/svg" width="210mm" height="297mm" viewBox="0 0 210 297">',
             f'<title>{html.escape(shape["design_id"])} - nominal A4 target</title>',
             '<desc>Actual physical size must be independently measured after printing.</desc>',
             '<rect x="0" y="0" width="210" height="297" fill="white"/>']
    for bar in CHECK_BARS.values():
        x1, y1 = bar["start_mm"]
        x2, y2 = bar["end_mm"]
        lines.append(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="black" stroke-width="0.2"/>')
        for x, y in (bar["start_mm"], bar["end_mm"]):
            dx, dy = (0, 2) if y1 == y2 else (2, 0)
            lines.append(f'<line x1="{x-dx}" y1="{y-dy}" x2="{x+dx}" y2="{y+dy}" stroke="black" stroke-width="0.2"/>')
    if shape["shape"] == "rectangle":
        x, y, w, h = shape["rectangle_mm"]
        lines.append(f'<rect id="target" x="{x}" y="{y}" width="{w}" height="{h}" fill="black"/>')
    elif shape["shape"] == "circle":
        x, y = shape["centre_mm"]
        lines.append(f'<circle id="target" cx="{x}" cy="{y}" r="{shape["radius_mm"]}" fill="black"/>')
    else:
        points = " ".join(f"{x},{y}" for x, y in shape["vertices_mm"])
        lines.append(f'<polygon id="target" points="{points}" fill="black"/>')
    for x, y, size, label in _labels(shape):
        lines.append(f'<text x="{x}" y="{y}" font-family="Helvetica,Arial,sans-serif" font-size="{size}" fill="black">{html.escape(label)}</text>')
    lines.append('</svg>')
    return ("\n".join(lines) + "\n").encode("utf-8")


def _circle_path(canvas, cx: float, cy: float, radius: float):
    """Use 32 short cubic arcs instead of the four-arc circle approximation."""
    path = canvas.beginPath()
    start = (cx + radius, cy)
    path.moveTo(start[0] * MM_TO_PT, (PAGE_MM[1] - start[1]) * MM_TO_PT)
    for index in range(32):
        a, b = 2 * math.pi * index / 32, 2 * math.pi * (index + 1) / 32
        factor = 4 / 3 * math.tan((b - a) / 4)
        x0, y0 = cx + radius * math.cos(a), cy + radius * math.sin(a)
        x3, y3 = cx + radius * math.cos(b), cy + radius * math.sin(b)
        x1, y1 = x0 - factor * radius * math.sin(a), y0 + factor * radius * math.cos(a)
        x2, y2 = x3 + factor * radius * math.sin(b), y3 - factor * radius * math.cos(b)
        path.curveTo(x1 * MM_TO_PT, (PAGE_MM[1] - y1) * MM_TO_PT,
                     x2 * MM_TO_PT, (PAGE_MM[1] - y2) * MM_TO_PT,
                     x3 * MM_TO_PT, (PAGE_MM[1] - y3) * MM_TO_PT)
    path.close()
    canvas.drawPath(path, stroke=0, fill=1)


def generate_targets(output: Path, *, pdf: bool = True) -> dict:
    """Create new files only. PDF is optional; SVG generation is standard-library only."""
    output = Path(output)
    if output.exists() or output.is_symlink():
        raise FileExistsError(f"target output already exists: {output}")
    reportlab_version = None
    if pdf:
        reportlab_version = version("reportlab")
        if reportlab_version != "4.4.9":
            raise RuntimeError("reproducible PDF generation requires reportlab==4.4.9; SVG-only mode has no extra dependency")
        from reportlab.pdfgen import canvas as pdfcanvas
    output.mkdir(parents=True)
    definition = nominal_targets()
    try:
        for shape in definition["shapes"]:
            (output / f"{shape['design_id']}_A4.svg").write_bytes(svg_bytes(shape))
        (output / "nominal_targets.json").write_text(json.dumps(definition, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        if pdf:
            canvas = pdfcanvas.Canvas(str(output / "P0_Geometric_Targets_A4.pdf"),
                                      pagesize=tuple(x * MM_TO_PT for x in PAGE_MM),
                                      pageCompression=0, invariant=1)
            canvas.setTitle("PlantPhenotype P0 nominal geometric targets")
            canvas.setAuthor("PlantPhenotype project")
            canvas.setSubject("Print at actual size; verify all physical dimensions independently")
            canvas.setViewerPreference("PrintScaling", "None")
            for shape in definition["shapes"]:
                canvas.setFillColorRGB(0, 0, 0)
                canvas.setStrokeColorRGB(0, 0, 0)
                canvas.setLineWidth(0.2 * MM_TO_PT)
                def line(x1, y1, x2, y2):
                    canvas.line(x1 * MM_TO_PT, (PAGE_MM[1] - y1) * MM_TO_PT,
                                x2 * MM_TO_PT, (PAGE_MM[1] - y2) * MM_TO_PT)
                for bar in CHECK_BARS.values():
                    x1, y1 = bar["start_mm"]
                    x2, y2 = bar["end_mm"]
                    line(x1, y1, x2, y2)
                    for x, y in (bar["start_mm"], bar["end_mm"]):
                        dx, dy = (0, 2) if y1 == y2 else (2, 0)
                        line(x - dx, y - dy, x + dx, y + dy)
                if shape["shape"] == "rectangle":
                    x, y, w, h = shape["rectangle_mm"]
                    canvas.rect(x * MM_TO_PT, (PAGE_MM[1] - y - h) * MM_TO_PT,
                                w * MM_TO_PT, h * MM_TO_PT, stroke=0, fill=1)
                elif shape["shape"] == "circle":
                    _circle_path(canvas, *shape["centre_mm"], shape["radius_mm"])
                else:
                    path = canvas.beginPath()
                    for index, (x, y) in enumerate(shape["vertices_mm"]):
                        operation = path.moveTo if index == 0 else path.lineTo
                        operation(x * MM_TO_PT, (PAGE_MM[1] - y) * MM_TO_PT)
                    path.close()
                    canvas.drawPath(path, stroke=0, fill=1)
                for x, y, size, label in _labels(shape):
                    canvas.setFont("Helvetica", size * MM_TO_PT)
                    canvas.drawString(x * MM_TO_PT, (PAGE_MM[1] - y) * MM_TO_PT, label)
                canvas.showPage()
            canvas.save()
        manifest = {
            "target_design_version": VERSION, "reportlab_version": reportlab_version,
            "page_size_mm": list(PAGE_MM), "physical_validation_performed": False,
            "files": [{"path": p.name, "sha256": digest(p.read_bytes()), "size_bytes": p.stat().st_size}
                      for p in sorted(output.iterdir()) if p.is_file()],
        }
        (output / "target_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    except BaseException:
        shutil.rmtree(output)
        raise
    return manifest
