"""Small store double: two photos of L1, one of L2, one of L3."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from plantphenotype.contracts import METRIC_UNITS
from plantphenotype_project.analytics import AnalyticsError, statistics
from plantphenotype_project.exchange import _csv_cell, _sample_csv
from plantphenotype_project.store import ProjectStore, ProjectError
from plantphenotype_validation.analysis import planned_capture_coverage, summarize_stratum, STRATUM_FIELDS


class ProjectIdentityTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "example.sqlite3"
        self.db = ProjectStore.create(self.path, "Example", "demo")
        self.addCleanup(self.db.close)
        self.fixture = Path(__file__).resolve().parents[1] / "examples/images/rectangle.png"

    def add(self, sample="L1"):
        return self.db.add_image(self.fixture, "P1", sample, data_origin="synthetic",
                                 sample_kind="geometry_target")

    def test_reimport_preserves_identity_across_reopen(self):
        key = self.add()["image_id"]
        self.assertEqual(self.add()["image_id"], key)
        self.db.close()
        with ProjectStore.open(self.path) as reopened:
            self.assertEqual(len(reopened.list_images()), 1)
            self.assertEqual(reopened.get_image_bytes(key), self.fixture.read_bytes())
            self.assertEqual(statistics(reopened)["totals"]["images_included"], 0)

    def test_same_original_cannot_become_another_leaf(self):
        self.add()
        with self.assertRaises(ProjectError) as caught:
            self.add("L2")
        self.assertEqual(caught.exception.code, "IMAGE_IDENTITY_CONFLICT")
        self.assertEqual(len(self.db.list_samples()), 1)

    def test_interrupted_import_leaves_no_partial_sample(self):
        def fault(step):
            if step == "after_image_blob":
                raise RuntimeError("simulated interruption")
        with patch.object(self.db, "_checkpoint", side_effect=fault):
            with self.assertRaisesRegex(RuntimeError, "simulated interruption"):
                self.add()
        self.assertEqual(self.db.list_samples(), [])
        self.assertEqual(self.db.list_images(), [])
        self.assertEqual(self.add()["technical_index"], 1)

    def test_csv_counts_images_separately(self):
        self.add()
        self.add()
        project = dict(project_id="demo", samples=self.db.list_samples(), images=self.db.list_images())
        lines = _sample_csv(project).decode().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[1].endswith(",1"))
        self.assertEqual(_csv_cell("=1+1"), "'=1+1")
        self.assertEqual(_csv_cell(None), "")
        self.assertEqual(_csv_cell(0), 0)


class SyntheticStudy:
    def __init__(self):
        self.images = []
        self.reports = {}
        for plant, leaf, area in [("P1", "L1", 4), ("P1", "L1", 8),
                                  ("P1", "L2", 18), ("P2", "L3", 20)]:
            key = str(len(self.images))
            image = dict(image_id=key, plant_id=plant, sample_id=leaf,
                         sample_kind="geometry_target", data_origin="synthetic")
            self.images.append(image)
            values = dict(projected_area_cm2=area, leaflet_length_mm=50,
                          leaflet_width_mm=40, aspect_ratio=1.25)
            metrics = {name: dict(value=values[name], unit=unit,
                                  status="computed_candidate", reason_codes=[])
                       for name, unit in METRIC_UNITS.items()}
            self.reports[key] = dict(image, run_id="run-"+key, status="COMPUTABLE",
                                     metrics=metrics, evidence_grade="C",
                                     formal_statistics_eligible=False)

    def list_images(self):
        return self.images

    def latest_run(self, image_id):
        return self.reports[image_id]

    def summary(self):
        return {"project_id": "illustration"}


class ReplicationTests(unittest.TestCase):
    def test_leaf_then_plant_weighting(self):
        study = SyntheticStudy()
        by_plant = statistics(study, unit="plant", exploratory=True)["strata"][0]
        self.assertEqual(by_plant["n"], 2)
        # L1=(4+8)/2=6, P1=(6+18)/2=12, P2=20. The photo mean would be 12.5.
        self.assertEqual(by_plant["metrics"]["projected_area_cm2"]["mean"], 16)
        by_leaf = statistics(study, unit="sample", exploratory=True)["strata"][0]
        self.assertEqual(by_leaf["n"], 3)
        self.assertAlmostEqual(by_leaf["metrics"]["projected_area_cm2"]["mean"], 44/3)

    def test_no_synthetic_data_in_formal_summary(self):
        result = statistics(SyntheticStudy())
        self.assertEqual(result["totals"]["images_included"], 0)
        self.assertEqual(len(result["excluded"]), 4)

    def test_identity_mismatch_blocks_analysis(self):
        study = SyntheticStudy()
        study.reports["0"]["plant_id"] = "P2"
        with self.assertRaises(AnalyticsError):
            statistics(study, exploratory=True)

    def test_unplanned_retake_does_not_replace_missing_photo(self):
        plan = [dict(physical_target_id="T1", target_design_id="rectangle", planned_repeats_per_cell=2)]
        rows = [dict(physical_target_id="T1", repeat_index=i, capture_id=str(i),
                     measurement_status="COMPUTABLE") for i in (1, 3)]
        summary = planned_capture_coverage(rows, plan)
        self.assertEqual(summary["planned_failure_rate"], 0.5)
        self.assertEqual(summary["n_unplanned_submissions"], 1)

    def test_absolute_error_balances_targets_not_photos(self):
        row = dict.fromkeys(STRATUM_FIELDS, "illustration")
        row.update(data_origin="synthetic", metric="leaflet_length_mm", unit="mm",
                   measurement_status="COMPUTABLE", reference_value=60)
        rows = [dict(row, physical_target_id=target, measured_value=value)
                for target, value in [("T1", 59), ("T1", 61), ("T2", 63)]]
        result = summarize_stratum(rows)
        self.assertEqual(result["mae_equal_target_weight"], 2)
        self.assertEqual(result["bias_equal_target_weight"], 1.5)
        self.assertAlmostEqual(result["repeatability_pooled_sd"], 2**0.5)
