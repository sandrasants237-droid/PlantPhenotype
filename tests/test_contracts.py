"""Independent interchange and record-consistency tests, using no CV library.

The fixed result below is a contract fixture with hand-derived rectangle
dimensions. It is not an archived instrument reading or a measurement run.
"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from plantphenotype.contracts import (
    ContractError, MAX_JSON_BYTES, canonical_json_bytes, load_request,
    loads_request, mask_sha256, parse_request, request_sha256, validate_result,
)


def request_fixture():
    return {
        "schema_version": "0.1.0", "project_id": "contract-test-project",
        "plant_id": "synthetic-plant-001", "sample_id": "synthetic-target-001",
        "image_id": "synthetic-image-001", "mask_id": "mask-001", "run_id": "run-001",
        "parent_run_id": None, "data_origin": "synthetic", "sample_kind": "geometry_target",
        "mask": {"encoding": "binary_rows", "coordinate_system": "pixel_edges_xy",
                 "rows": ["00000000"] + ["00111100"] * 8 + ["00000000"]},
        "calibration": {"calibration_id": "scale-001", "method": "uniform_scale",
                        "unit": "mm", "mm_per_pixel": 0.5, "coordinate_system": "pixel_edges_xy",
                        "geometry_status": "uniform_planar"},
        "landmarks": {"base_xy": [4, 9], "tip_xy": [4, 1], "confirmed": True},
        "context": {"planar_confirmed": True, "petiole_excluded": None, "obstruction_present": False,
                    "clipped": False, "severe_curl": False, "mask_reviewed": True,
                    "holes_reviewed": True, "review_status": "manual_confirmed"},
    }


def result_fixture():
    source = parse_request(request_fixture())
    values = {"projected_area_cm2": (0.08, "cm2"), "leaflet_length_mm": (4.0, "mm"),
              "leaflet_width_mm": (2.0, "mm"), "aspect_ratio": (2.0, "1")}
    return {
        "schema_version": "0.1.0", "software_version": "0.1.1", "algorithm_version": "pixel-cell-chord-1",
        "measurement_contract_version": "0.1.0", "computed_at_utc": "2026-12-14T00:00:00Z",
        **{key: source[key] for key in ("project_id", "plant_id", "sample_id", "image_id", "mask_id", "run_id", "parent_run_id", "data_origin", "sample_kind")},
        "status": "COMPUTABLE", "evidence_grade": "C", "formal_statistics_eligible": False,
        "review_status": "manual_confirmed", "metrics": {
            key: {"value": value, "unit": unit, "status": "computed_candidate", "reason_codes": []}
            for key, (value, unit) in values.items()
        },
        "issues": [{"code": "UNVALIDATED_METROLOGY", "severity": "info", "message": "Contract fixture only.", "metrics": list(values)}],
        "geometry": {"foreground_pixels": 32, "component_count": 1, "hole_count": 0,
                     "touches_border": False, "length_px": 8.0, "width_px": 4.0,
                     "width_chord": {"width_px": 4.0, "chord_start_xy": [2.0, 5.0], "chord_end_xy": [6.0, 5.0],
                                     "axis_position_px": 5.0, "support_kind": "attained", "diagnostics": {"fixture": True}}},
        "derived_scale_mm_per_pixel": 0.5, "input": source,
        "provenance": {"input_sha256": request_sha256(source), "mask_sha256": mask_sha256(source["mask"]["rows"]),
                       "input_is_normalized": True, "calibration_id": "scale-001"},
    }


class RequestContractTests(unittest.TestCase):
    def assert_code(self, code, callback, *args):
        with self.assertRaises(ContractError) as caught:
            callback(*args)
        self.assertEqual(caught.exception.code, code)
        self.assertTrue(caught.exception.path.startswith("$"))
        self.assertEqual(set(caught.exception.as_dict()), {"code", "message", "path"})

    def test_valid_copy_normalizes_without_mutation(self):
        source = request_fixture()
        before = deepcopy(source)
        parsed = parse_request(source)
        self.assertEqual(source, before)
        self.assertIsNot(parsed, source)
        self.assertIsNot(parsed["context"], source["context"])
        self.assertIs(type(parsed["landmarks"]["base_xy"][0]), float)
        parsed["mask"]["rows"][0] = "11111111"
        self.assertEqual(source["mask"]["rows"][0], "00000000")

    def test_normalization_is_idempotent_and_hash_order_independent(self):
        parsed = parse_request(request_fixture())
        self.assertEqual(parse_request(parsed), parsed)
        reordered = dict(reversed(list(parsed.items())))
        self.assertEqual(request_sha256(parsed), request_sha256(reordered))
        source = request_fixture()
        source["landmarks"]["base_xy"] = [4.0, 9.0]
        self.assertEqual(request_sha256(source), request_sha256(parsed))

    def test_nulls_and_all_background_remain_domain_inputs(self):
        source = request_fixture()
        source["calibration"] = None
        source["landmarks"] = None
        source["mask"]["rows"] = ["000", "000"]
        self.assertIsNone(parse_request(source)["calibration"])

    def test_unknown_fields_are_not_silently_discarded(self):
        for location in (None, "mask", "calibration", "landmarks", "context"):
            with self.subTest(location=location):
                source = request_fixture()
                target = source if location is None else source[location]
                target["undocumented"] = 1
                self.assert_code("UNKNOWN_FIELD", parse_request, source)

    def test_missing_fields_and_unknown_version_rejected(self):
        source = request_fixture()
        del source["image_id"]
        self.assert_code("MISSING_FIELD", parse_request, source)
        source = request_fixture()
        source["schema_version"] = "9.0.0"
        self.assert_code("UNSUPPORTED_SCHEMA", parse_request, source)

    def test_wrong_units_and_coordinate_frames_rejected(self):
        for unit in ("cm", "px", "MM", None, 1):
            with self.subTest(unit=unit):
                source = request_fixture()
                source["calibration"]["unit"] = unit
                self.assert_code("UNIT_MISMATCH", parse_request, source)
        source = request_fixture()
        source["mask"]["coordinate_system"] = "pixel_centers_xy"
        self.assert_code("COORDINATE_SYSTEM", parse_request, source)

    def test_strict_numbers_no_boolean_or_string_coercion(self):
        for value in (True, False, "0.5", None):
            with self.subTest(value=value):
                source = request_fixture()
                source["calibration"]["mm_per_pixel"] = value
                self.assert_code("INVALID_NUMBER", parse_request, source)

    def test_nonfinite_and_overflow_numbers_rejected(self):
        for value in (float("nan"), float("inf"), -float("inf"), 10 ** 400):
            with self.subTest(value_type=type(value).__name__):
                source = request_fixture()
                source["calibration"]["mm_per_pixel"] = value
                self.assert_code("NONFINITE_NUMBER", parse_request, source)

    def test_positive_scale_is_required(self):
        for value in (0, -0.0, -1):
            with self.subTest(value=value):
                source = request_fixture()
                source["calibration"]["mm_per_pixel"] = value
                self.assert_code("NONPOSITIVE_NUMBER", parse_request, source)

    def test_manual_line_uses_independent_three_four_five_triangle(self):
        source = request_fixture()
        source["calibration"] = {"calibration_id": "line-001", "method": "manual_line", "unit": "mm",
                                 "coordinate_system": "pixel_edges_xy", "geometry_status": "uniform_planar",
                                 "start_xy": [1, 1], "end_xy": [4, 5], "reference_length": 10}
        parsed = parse_request(source)
        self.assertEqual(parsed["calibration"]["mm_per_pixel"], 2.0)
        self.assertNotIn("mm_per_pixel", source["calibration"])
        self.assertEqual(parse_request(parsed), parsed)
        source["calibration"]["mm_per_pixel"] = 3
        self.assert_code("CALIBRATION_CONFLICT", parse_request, source)

    def test_degenerate_and_numerically_unrepresentable_calibration(self):
        source = request_fixture()
        source["calibration"] = {"calibration_id": "line-001", "method": "manual_line", "unit": "mm",
                                 "coordinate_system": "pixel_edges_xy", "geometry_status": "uniform_planar",
                                 "start_xy": [0, 0], "end_xy": [0, 0], "reference_length": 10}
        self.assert_code("DEGENERATE_CALIBRATION", parse_request, source)
        source["calibration"].update(end_xy=[1e9, 1e9], reference_length=5e-324)
        self.assert_code("NONPOSITIVE_NUMBER", parse_request, source)
        source["calibration"].update(end_xy=[1e-300, 0], reference_length=1e308)
        self.assert_code("NONFINITE_NUMBER", parse_request, source)

    def test_ids_and_parent_are_validated_without_renaming(self):
        source = request_fixture()
        source["plant_id"] = "合成植株一"
        self.assertEqual(parse_request(source)["plant_id"], "合成植株一")
        for value in (" leading", "trailing ", "tab\tinside", "x\x7fy"):
            source["plant_id"] = value
            self.assert_code("INVALID_ID", parse_request, source)
        source = request_fixture()
        source["parent_run_id"] = source["run_id"]
        self.assert_code("SELF_PARENT_RUN", parse_request, source)

    def test_invalid_shapes_and_nonbinary_masks_rejected(self):
        for rows in ([], [""], ["0", "00"], ["012"], [[0, 1]], [" 1"]):
            with self.subTest(rows=rows):
                source = request_fixture()
                source["mask"]["rows"] = rows
                self.assert_code("INVALID_MASK", parse_request, source)

    def test_mask_resource_limits_are_explicit(self):
        for rows in (["0"] * 4097, ["0" * 4097], ["0" * 1025] * 1024):
            source = request_fixture()
            source["mask"]["rows"] = rows
            self.assert_code("RESOURCE_LIMIT", parse_request, source)

    def test_boolean_and_nullable_flag_types(self):
        source = request_fixture()
        source["context"]["planar_confirmed"] = None
        self.assertIsNone(parse_request(source)["context"]["planar_confirmed"])
        source["context"]["mask_reviewed"] = 1
        self.assert_code("TYPE_MISMATCH", parse_request, source)

    def test_point_format_and_finite_coordinates(self):
        for point in ([1], [1, 2, 3], "1,2"):
            source = request_fixture()
            source["landmarks"]["base_xy"] = point
            self.assert_code("INVALID_POINT", parse_request, source)
        source = request_fixture()
        source["landmarks"]["base_xy"] = [True, 1]
        self.assert_code("INVALID_NUMBER", parse_request, source)
        source["landmarks"]["base_xy"] = [float("nan"), 1]
        self.assert_code("NONFINITE_NUMBER", parse_request, source)
        source["landmarks"]["base_xy"] = [1e9 + 1, 1]
        self.assert_code("COORDINATE_RANGE", parse_request, source)

    def test_load_path_text_and_bytes_use_identical_parser(self):
        raw = json.dumps(request_fixture(), ensure_ascii=False).encode("utf-8")
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "request.json"
            path.write_bytes(raw)
            self.assertEqual(load_request(path), loads_request(raw))
            self.assertEqual(loads_request(raw), loads_request(raw.decode("utf-8")))

    def test_duplicate_keys_and_nonstandard_numbers_rejected(self):
        self.assert_code("DUPLICATE_JSON_KEY", loads_request, '{"a":1,"a":2}')
        self.assert_code("DUPLICATE_JSON_KEY", loads_request, '{"a":{"b":1,"b":2}}')
        for raw in ('{"a":NaN}', '{"a":Infinity}', '{"a":-Infinity}'):
            self.assert_code("NONFINITE_NUMBER", loads_request, raw)
        source = json.dumps(request_fixture()).replace('"mm_per_pixel": 0.5', '"mm_per_pixel": 1e999')
        self.assert_code("NONFINITE_NUMBER", loads_request, source)

    def test_json_encoding_depth_and_size_rejected(self):
        self.assert_code("INVALID_ENCODING", loads_request, b"\xff")
        self.assert_code("INVALID_JSON", loads_request, b"{broken")
        self.assert_code("RESOURCE_LIMIT", loads_request, "[" * 2000 + "]" * 2000)
        self.assert_code("INVALID_UNICODE", loads_request, "\ud800")
        with patch("plantphenotype.contracts.MAX_JSON_BYTES", 8):
            self.assert_code("RESOURCE_LIMIT", loads_request, b" " * 9)
            self.assert_code("RESOURCE_LIMIT", loads_request, "中中中")
        self.assertEqual(MAX_JSON_BYTES, 16 * 1024 * 1024)

    def test_json_brackets_and_escapes_in_strings_do_not_count_as_depth(self):
        source = request_fixture()
        source["project_id"] = '[' * 80 + '\\"'
        self.assertEqual(loads_request(json.dumps(source))["project_id"], source["project_id"])

    def test_mask_hash_has_exact_bytes(self):
        self.assertEqual(mask_sha256(["01", "10"]), hashlib.sha256(b"01\n10\n").hexdigest())
        self.assertNotEqual(mask_sha256(["01", "10"]), hashlib.sha256(b"01\n10").hexdigest())

    def test_canonical_json_rejects_non_json_values(self):
        for value in (float("inf"), {1: "non-string key"}, {"a": (1, 2)}, {"a": "\ud800"}):
            self.assert_code("INVALID_JSON_VALUE", canonical_json_bytes, value)


class ResultContractTests(unittest.TestCase):
    def assert_rejected(self, source, code=None):
        with self.assertRaises(ContractError) as caught:
            validate_result(source)
        if code is not None:
            self.assertEqual(caught.exception.code, code)

    def test_hand_derived_rectangle_contract_fixture(self):
        self.assertIsNone(validate_result(result_fixture()))

    def test_status_and_evidence_are_separate(self):
        for field, value in (("evidence_grade", "A"), ("formal_statistics_eligible", True), ("formal_statistics_eligible", 0)):
            source = result_fixture()
            source[field] = value
            self.assert_rejected(source, "EVIDENCE_PROMOTION")

    def test_wrong_identity_and_hash_rejected(self):
        source = result_fixture()
        source["image_id"] = "different-image"
        self.assert_rejected(source, "PROVENANCE_MISMATCH")
        for field in ("input_sha256", "mask_sha256"):
            source = result_fixture()
            source["provenance"][field] = "0" * 64
            self.assert_rejected(source, "HASH_MISMATCH")

    def test_wrong_units_nonfinite_zero_and_boolean_outputs_rejected(self):
        source = result_fixture()
        source["metrics"]["leaflet_length_mm"]["unit"] = "cm"
        self.assert_rejected(source, "UNIT_MISMATCH")
        for value in (True, 0.0, float("inf"), float("nan")):
            source = result_fixture()
            source["metrics"]["leaflet_width_mm"]["value"] = value
            self.assert_rejected(source)

    def test_missing_values_need_reason_and_cannot_be_computable(self):
        source = result_fixture()
        source["metrics"]["leaflet_width_mm"].update(value=None, status="missing")
        self.assert_rejected(source, "MISSING_VALUE_REASON")
        source["metrics"]["leaflet_width_mm"]["reason_codes"] = ["INVALID_WIDTH"]
        self.assert_rejected(source, "STATUS_MISMATCH")

    def test_declared_refusal_cannot_contain_candidate_values(self):
        source = result_fixture()
        source["status"] = "NOT_COMPUTABLE"
        self.assert_rejected(source, "STATUS_MISMATCH")

    def test_pending_review_requires_reason(self):
        source = result_fixture()
        source["status"] = "NEEDS_REVIEW"
        self.assert_rejected(source, "STATUS_MISMATCH")
        source["issues"].append({"code": "REVIEW_PENDING", "severity": "review", "message": "Fixture review.", "metrics": []})
        self.assertIsNone(validate_result(source))

    def test_computable_cannot_have_unresolved_review(self):
        source = result_fixture()
        source["issues"].append({"code": "REVIEW_PENDING", "severity": "review", "message": "Fixture review.", "metrics": []})
        self.assert_rejected(source, "STATUS_MISMATCH")

    def test_wrong_foreground_or_chord_length_rejected(self):
        source = result_fixture()
        source["geometry"]["foreground_pixels"] += 1
        self.assert_rejected(source, "GEOMETRY_MISMATCH")
        source = result_fixture()
        source["geometry"]["width_chord"]["chord_end_xy"][0] = 7
        self.assert_rejected(source, "GEOMETRY_MISMATCH")

    def test_area_scale_and_ratio_relation_checked(self):
        for key in ("projected_area_cm2", "leaflet_length_mm", "leaflet_width_mm", "aspect_ratio"):
            source = result_fixture()
            source["metrics"][key]["value"] *= 2
            self.assert_rejected(source, "METRIC_RELATION_MISMATCH")

    def test_missing_derived_scale_rejected_even_for_refusal(self):
        source = result_fixture()
        source["status"] = "NOT_COMPUTABLE"
        source["derived_scale_mm_per_pixel"] = None
        for item in source["metrics"].values():
            item.update(value=None, status="missing", reason_codes=["NONPLANAR_SAMPLE"])
        source["issues"].append({"code": "NONPLANAR_SAMPLE", "severity": "error", "message": "Contract refusal fixture.", "metrics": list(source["metrics"])})
        self.assert_rejected(source, "CALIBRATION_CONFLICT")

    def test_timestamp_requires_a_real_utc_instant(self):
        for value in ("2026-02-30T00:00:00Z", "2026-12-14T00:00:00", "2026-12-14T08:00:00+08:00"):
            source = result_fixture()
            source["computed_at_utc"] = value
            self.assert_rejected(source, "INVALID_TIMESTAMP")

    def test_record_preserves_full_normalized_input(self):
        source = result_fixture()
        source["input"]["landmarks"]["base_xy"] = [4, 9]
        self.assert_rejected(source, "INPUT_NOT_NORMALIZED")

    def test_unknown_result_fields_rejected(self):
        source = result_fixture()
        source["accuracy_pct"] = 99.9
        self.assert_rejected(source, "UNKNOWN_FIELD")


if __name__ == "__main__":
    unittest.main()
