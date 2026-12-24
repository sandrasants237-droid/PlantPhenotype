"""Diagnostics only. All example files contain synthetic pixel data."""
import json
from pathlib import Path
import unittest

from plantphenotype_image.contracts import parse_config
from plantphenotype_image.image_io import load_image, map_point
from plantphenotype_image.quality import assess_quality
from plantphenotype_workbench.preview import Preview, render_preview

IMAGES = Path(__file__).resolve().parents[1] / "examples/images"


class ImageQualityTests(unittest.TestCase):
    def test_examples_parse_as_synthetic(self):
        for path in (IMAGES/"configs").glob("*.json"):
            with self.subTest(name=path.name):
                self.assertEqual(parse_config(json.loads(path.read_text("utf8")))["data_origin"], "synthetic")

    def test_orientation_round_trip_and_private_metadata(self):
        for file in ("orientation6.jpg", "orientation6.png"):
            source = load_image(IMAGES/file)
            meta = source.metadata
            self.assertEqual(meta["orientation"], 6)
            self.assertNotIn("SYNTHETIC-PRIVATE", json.dumps(meta))
            self.assertFalse(source.rgb.getexif())
            pos = map_point([5, 12], meta["raw_pixel_edges_to_oriented"])
            self.assertEqual(map_point(pos, meta["oriented_pixel_edges_to_raw"]), [5, 12])

    def test_low_contrast_triggers_review(self):
        source = load_image(IMAGES/"flat.png")
        config = json.loads((IMAGES/"configs/flat.json").read_text("utf8"))
        w, h = source.rgb.size
        rows = ["1"*(w//2) + "0"*(w-w//2)]*h
        report = assess_quality(source.rgb, rows, config, source.metadata)
        self.assertIn("LOW_IMAGE_CONTRAST", {i["code"] for i in report["issues"]})

    def test_preview_keeps_source_pixels_unchanged(self):
        source = load_image(IMAGES/"rectangle.png")
        raw = source.rgb.tobytes()
        view = Preview(source.rgb, "original", source.rgb.size, [],
                       source.metadata["original_sha256"], "oriented_pixel_edges_xy")
        thumb = render_preview(view, (40, 40))
        self.assertEqual(max(thumb.size), 40)
        self.assertEqual(source.rgb.tobytes(), raw)
