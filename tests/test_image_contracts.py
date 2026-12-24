from copy import deepcopy
import json
from pathlib import Path
import unittest

from plantphenotype_image.contracts import parse_config, loads_config, MAX_CONFIG_BYTES

ROOT = Path(__file__).resolve().parents[1]


def fixture():
    return json.loads((ROOT / "examples/images/configs/rectangle.json").read_text(encoding="utf-8"))


class ImageContractTests(unittest.TestCase):
    def test_raw_text_bytes_and_dictionary_agree_without_mutating(self):
        data = fixture()
        original = deepcopy(data)
        parsed = parse_config(data)
        self.assertEqual(loads_config(json.dumps(data)), parsed)
        self.assertEqual(loads_config(json.dumps(data).encode()), parsed)
        parsed["calibration"]["start_xy"][0] = 999
        self.assertEqual(data, original)

    def test_required_and_unknown_fields_do_not_get_defaults(self):
        for key in fixture():
            data = fixture()
            del data[key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                parse_config(data)
        data = fixture()
        data["cloud_token"] = "not_accepted"
        with self.assertRaises(ValueError):
            parse_config(data)

    def test_duplicate_json_and_nonfinite_numbers_rejected(self):
        raw = json.dumps(fixture())
        with self.assertRaises(ValueError):
            loads_config(raw[:-1] + ',"run_id":"collision"}')
        for value in (float("nan"), float("inf"), -float("inf"), 10 ** 400):
            data = fixture()
            data["calibration"]["reference_length_mm"] = value
            with self.subTest(value=str(value)[:20]), self.assertRaises(ValueError):
                parse_config(data)

    def test_utf8_surrogate_and_size_limits(self):
        for raw in (b"\xff", b" " * (MAX_CONFIG_BYTES + 1), '{"x":"\\ud800"}'):
            with self.assertRaises(ValueError):
                loads_config(raw)

    def test_coordinates_and_lengths_reject_bool_and_invalid_shapes(self):
        for field, value in (("start_xy", [True, 3]), ("end_xy", [1]), ("reference_length_mm", 0),
                             ("reference_length_mm", -5), ("start_xy", [1e12, 0])):
            data = fixture()
            data["calibration"][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                parse_config(data)

    def test_crop_is_explicit_integer_nonempty_rectangle(self):
        for value in ([0, 0, 0, 1], [0.0, 0, 10, 10], [-1, 0, 10, 10], [0, 0, 10, 20000], True):
            data = fixture()
            data["crop_box"] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_config(data)

    def test_ids_parent_and_calibration_ids_share_core_rules(self):
        for field, value in (("run_id", " x"), ("parent_run_id", "run-rectangle"), ("image_id", "a\nb")):
            data = fixture()
            data[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                parse_config(data)
        data = fixture()
        data["calibration"]["calibration_id"] = "\ninvalid"
        with self.assertRaises(ValueError):
            parse_config(data)

    def test_review_and_geometry_are_not_truthy_coercions(self):
        for key, value in (("quality_reviewed", 1), ("mask_reviewed", "true"), ("planar_confirmed", 1)):
            data = fixture()
            data["context"][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                parse_config(data)
        data = fixture()
        data["geometry"]["view"] = "corrected_by_single_ruler"
        with self.assertRaises(ValueError):
            parse_config(data)

    def test_segmentation_range_and_roi_parameters(self):
        for seg in ({"method": "rgb_range", "lower": [100, 0, 0], "upper": [0, 255, 255]},
                    {"method": "otsu", "foreground": "largest"},
                    {"method": "otsu", "foreground": "dark", "roi": [1, 1, 0, 0]}):
            data = fixture()
            data["segmentation"] = seg
            with self.subTest(seg=seg), self.assertRaises(ValueError):
                parse_config(data)

    def test_edit_budget_and_boolean_paint_refused(self):
        for edits in ([{"op": "paint_rect", "box": [1, 1, 4, 4], "value": True}],
                      [{"op": "keep_component", "seed": [1, 1]}] * 129,
                      [{"op": "paint_pixels", "points": [], "value": 1}]):
            data = fixture()
            data["mask_edits"] = edits
            with self.assertRaises(ValueError):
                parse_config(data)

