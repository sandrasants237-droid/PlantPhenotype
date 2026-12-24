"""Lossless analysis-space views; resizing is exclusively a display operation."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import tempfile

from PIL import Image, ImageDraw
from plantphenotype_image.image_io import load_image, crop_image


@dataclass
class Preview:
    image: Image.Image
    mode: str
    analysis_size: tuple
    guides: list
    source_content_sha256: str
    coordinate_system: str


def build_preview(checked, mode="overlay"):
    if mode not in ("original", "mask", "overlay", "full"):
        raise ValueError("未知预览模式。")
    original = next(name for name in checked.members if name in ("private/original.png", "private/original.jpg"))
    with tempfile.TemporaryDirectory(prefix="pp-workbench-view-") as directory:
        path = Path(directory) / Path(original).name
        path.write_bytes(checked.members[original])
        imported = load_image(path)
    crop = checked.metadata["source_frame"]["crop"]
    box = [crop["left"], crop["top"], crop["left"] + crop["width"], crop["top"] + crop["height"]]
    analysis, _ = crop_image(imported, box)
    size = analysis.size
    guides = []
    if mode == "full":
        image = imported.rgb.copy()
        guides.append({"kind": "crop", "points": [[box[0], box[1]], [box[2], box[3]]], "color": "#F1B33C"})
    else:
        rows = checked.request["mask"]["rows"]
        mask = Image.frombytes("L", size, bytes(255 if bit == "1" else 0 for row in rows for bit in row))
        if mode == "mask":
            image = mask.convert("RGB")
        elif mode == "overlay":
            tinted = Image.blend(analysis, Image.new("RGB", size, (30, 200, 125)), 0.42)
            image = Image.composite(tinted, analysis, mask)
        else:
            image = analysis
        cal = checked.request["calibration"]
        if cal is not None and cal["method"] == "manual_line":
            guides.append({"kind": "scale", "points": [cal["start_xy"], cal["end_xy"]], "color": "#F1B33C"})
        landmarks = checked.request["landmarks"]
        if landmarks is not None:
            guides.append({"kind": "axis", "points": [landmarks["base_xy"], landmarks["tip_xy"]], "color": "#E76DDB"})
        # A rejected image is not displayed with an apparently accepted width.
        chord = checked.recomputed_core["geometry"]["width_chord"]
        if chord and checked.verification["effective_status"] != "NOT_COMPUTABLE":
            guides.append({"kind": "width", "points": [chord["chord_start_xy"], chord["chord_end_xy"]], "color": "#32B8FF"})
    return Preview(image, mode, size, guides, checked.content_sha256,
                   "oriented_pixel_edges_xy" if mode == "full" else "analysis_pixel_edges_xy")


def render_preview(preview, maximum_size=(1200, 900), guides=True):
    if len(maximum_size) != 2 or any(type(v) is not int or v <= 0 for v in maximum_size):
        raise ValueError("预览尺寸须为正整数。")
    source = preview.image
    scale = min(maximum_size[0] / source.width, maximum_size[1] / source.height)
    width, height = max(1, round(source.width * scale)), max(1, round(source.height * scale))
    image = source.resize((width, height), Image.Resampling.NEAREST if preview.mode == "mask" else Image.Resampling.BILINEAR)
    if guides:
        draw = ImageDraw.Draw(image)
        sx, sy = width / source.width, height / source.height
        for guide in preview.guides:
            points = [(x * sx, y * sy) for x, y in guide["points"]]
            if guide["kind"] == "crop":
                draw.rectangle(points, outline=guide["color"], width=2)
            else:
                draw.line(points, fill=guide["color"], width=2)
                for x, y in points:
                    draw.ellipse((x-3, y-3, x+3, y+3), outline=guide["color"], width=2)
    return image
