import importlib.util
import math
from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET
from plantphenotype_validation.targets import CHECK_BARS, MM_TO_PT, generate_targets, nominal_targets, svg_bytes


class ValidationTargetTests(unittest.TestCase):
    def test_svg_physical_size_and_independent_bars(self):
        shapes = nominal_targets()["shapes"]
        for shape in shapes:
            root = ET.fromstring(svg_bytes(shape))
            self.assertEqual(root.attrib["width"], "210mm")
            self.assertEqual(root.attrib["height"], "297mm")
            self.assertEqual(root.attrib["viewBox"], "0 0 210 297")
        h, v = CHECK_BARS["horizontal"], CHECK_BARS["vertical"]
        self.assertEqual(math.dist(h["start_mm"], h["end_mm"]), 100)
        self.assertEqual(math.dist(v["start_mm"], v["end_mm"]), 100)
        self.assertEqual(h["start_mm"][1], h["end_mm"][1])
        self.assertEqual(v["start_mm"][0], v["end_mm"][0])

    def test_nominal_truth_is_independent_analytic_geometry(self):
        shapes = nominal_targets()["shapes"]
        self.assertEqual(shapes[0]["metrics"], {"projected_area_cm2": 18, "leaflet_length_mm": 60, "leaflet_width_mm": 30, "aspect_ratio": 2})
        self.assertAlmostEqual(shapes[1]["metrics"]["projected_area_cm2"], 12.566370614359172, places=14)
        self.assertEqual(shapes[2]["metrics"]["projected_area_cm2"], 18)
        for shape in shapes:
            self.assertEqual(math.dist(shape["base_mm"], shape["tip_mm"]), shape["metrics"]["leaflet_length_mm"])
        self.assertFalse(nominal_targets()["physical_verification_performed"])

    def test_svg_only_generation_is_reproducible_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = Path(d) / "a", Path(d) / "b"
            first, second = generate_targets(a, pdf=False), generate_targets(b, pdf=False)
            self.assertEqual(first, second)
            self.assertEqual(len(first["files"]), 4)
            with self.assertRaises(FileExistsError):
                generate_targets(a, pdf=False)

    @unittest.skipUnless(importlib.util.find_spec("reportlab") and importlib.util.find_spec("pypdf"), "ReportLab/pypdf needed only for PDF verification")
    def test_pdf_has_three_A4_pages_and_print_scaling_disabled(self):
        from pypdf import PdfReader
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "targets"
            generate_targets(out)
            reader = PdfReader(out / "P0_Geometric_Targets_A4.pdf")
            self.assertEqual(len(reader.pages), 3)
            for page in reader.pages:
                self.assertAlmostEqual(float(page.mediabox.width) / MM_TO_PT, 210, places=4)
                self.assertAlmostEqual(float(page.mediabox.height) / MM_TO_PT, 297, places=4)
                self.assertIn("NOT PHYSICAL MEASUREMENTS", page.extract_text())
            self.assertEqual(reader.trailer["/Root"]["/ViewerPreferences"]["/PrintScaling"], "/None")
