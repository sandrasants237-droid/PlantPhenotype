import unittest
from plantphenotype_research.contracts import ValidationError, protocol_template, validate_protocol, loads
from plantphenotype_research.analysis import bootstrap_plant_mean, quantile, cross_device


class ResearchMathAndContractTests(unittest.TestCase):
    def test_percentile_interpolation_independent_example(self):
        self.assertEqual(quantile([0, 10, 20, 30], 0.25), 7.5)
        self.assertEqual(quantile([4], 0.5), 4)

    def test_bootstrap_resamples_plants_deterministically(self):
        settings = protocol_template()["uncertainty"]
        one = bootstrap_plant_mean([-2, 0, 3, 5], settings, 2)
        two = bootstrap_plant_mean([-2, 0, 3, 5], settings, 2)
        self.assertEqual(one, two)
        self.assertEqual(one["n_plants"], 4)
        self.assertFalse(one["coverage_validated_for_this_design"])
        self.assertLessEqual(one["lower"], 1.5); self.assertGreaterEqual(one["upper"], 1.5)

    def test_bootstrap_zero_spread_flagged_not_precision_claim(self):
        ci = bootstrap_plant_mean([2, 2], protocol_template()["uncertainty"], 2)
        self.assertEqual((ci["lower"], ci["upper"]), (2, 2))
        self.assertTrue(ci["degenerate_observed_distribution"])

    def test_bootstrap_small_sample_not_estimated(self):
        ci = bootstrap_plant_mean([1], protocol_template()["uncertainty"], 2)
        self.assertEqual(ci["status"], "NOT_ESTIMATED")

    def test_defaults_have_no_authorized_precision_limits(self):
        p = validate_protocol(protocol_template())
        self.assertIsNone(p["approved_by"])
        self.assertTrue(all(v is None for c in p["criteria"].values() for m in c.values() for v in m.values()))

    def test_draft_cannot_claim_approval(self):
        p = protocol_template(); p["approved_by"] = "invented"
        with self.assertRaises(ValidationError): validate_protocol(p)

    def test_frozen_incomplete_protocol_rejected(self):
        p = protocol_template(); p.update(status="frozen", approved_by="UNIT_TEST", frozen_at_utc="2026-12-01T00:00:00Z")
        with self.assertRaisesRegex(ValidationError, "minima"): validate_protocol(p)

    def test_nan_bool_negative_thresholds_and_counts_rejected(self):
        for v in (True, -1, float("nan"), float("inf")):
            p = protocol_template(); p["criteria"]["total_error"]["aspect_ratio"]["max_mae"] = v
            with self.subTest(v=v), self.assertRaises(ValidationError): validate_protocol(p)

    def test_metric_contract_cannot_silently_change(self):
        p = protocol_template(); p["algorithm_version"] = "bounding-box"
        with self.assertRaises(ValidationError): validate_protocol(p)

    def test_agreement_requires_review_attachment(self):
        p = protocol_template(); p["agreement"]["normal_homoscedastic_errors_reviewed"] = True
        with self.assertRaisesRegex(ValidationError, "review flag"): validate_protocol(p)

    def test_individual_photo_loa_not_enabled_by_name(self):
        p = protocol_template(); p["agreement"]["estimand"] = "single_capture"
        with self.assertRaisesRegex(ValidationError, "plant-mean"): validate_protocol(p)

    def test_duplicate_json_and_nonfinite_rejected(self):
        for raw in ('{"x":1,"x":2}', '{"x":NaN}', '{"x":1e999}'):
            with self.assertRaises(ValidationError): loads(raw)

    def test_cross_device_difference_uses_paired_leaf_then_plant_means(self):
        common = {"data_origin": "synthetic", "partition": "holdout", "operator_id": "op", "session_id": "s",
                  "condition_id": "c", "image_position": "centre", "error_component": "total_error", "metric": "leaflet_length_mm", "lens_id": "lens"}
        def leaves(vals):
            return [{"plant_id": p, "sample_id": s, "computable": 2, "measurement_mean": v} for p, s, v in vals]
        a = {**common, "device_id": "A", "per_leaf": leaves([("P1", "L1", 12), ("P1", "L2", 14), ("P2", "L3", 20)])}
        b = {**common, "device_id": "B", "per_leaf": leaves([("P1", "L1", 10), ("P1", "L2", 10), ("P2", "L3", 10), ("P3", "L4", 99)])}
        result = cross_device([a, b])[0]
        self.assertEqual(result["mean_difference_equal_plant_weight"], 6.5)
        self.assertEqual((result["n_matched_plants"], result["n_matched_leaflets"]), (2, 3))
        self.assertEqual(result["unmatched_in_b"], [["P3", "L4"]])
        self.assertIsNone(result["single_capture_limits_of_agreement"])
