"""Strict leaf-validation inputs. All identity/physical claims are declarations."""
from __future__ import annotations

from plantphenotype_validation.contracts import (
    ValidationError, exact_keys, text, number, utc, sha, load_json, loads,
    digest, read_bytes, resolve_asset, METRICS, COMPONENTS, CELL_FIELDS,
)

VERSION = "0.8.0"
MAX_ENTRIES = 3000
RULES = ("max_abs_bias", "max_mae", "max_mare_percent", "max_within_leaf_sd", "max_noncomputable_rate")
OBSERVATION_FIELDS = {
    "capture_id", "plant_id", "sample_id", "sample_kind", "data_origin", "partition",
    *CELL_FIELDS, "repeat_index", "acquired_at_utc", "error_component", "mask_origin",
    "analysis", "reference", "failure_evidence", "exclusion_reason",
}


def attachment(value, label="attachment"):
    exact_keys(value, {"path", "sha256"}, label)
    text(value["path"], label + ".path")
    sha(value["sha256"], label + ".sha256")
    return value


def analysis_descriptor(value):
    exact_keys(value, {"kind", "path", "sha256"}, "analysis")
    if value["kind"] not in ("image_run", "portable"):
        raise ValidationError("analysis kind must be image_run or portable")
    text(value["path"], "analysis.path")
    sha(value["sha256"], "analysis.sha256")
    return value


def protocol_template():
    return {
        "research_schema_version": VERSION,
        "protocol_id": "P2_TOMATO_LEAFLET_DRAFT",
        "status": "draft", "approved_by": None, "frozen_at_utc": None,
        "intended_use": "Single flat tomato leaflet, petiolule excluded; no scientific accuracy approved.",
        "measurement_contract_version": "0.1.0", "algorithm_version": "pixel-cell-chord-1",
        "minimum_independent_plants": None, "minimum_valid_repeats_per_leaf_cell": None,
        "planned_samples": [], "planned_cells": [],
        "criteria": {c: {m: {r: None for r in RULES} for m in METRICS} for c in COMPONENTS},
        "uncertainty": {"method": "percentile_bootstrap_of_equal_plant_summaries", "resamples": 2000,
                        "confidence_level": 0.95, "seed": 20261214},
        "agreement": {"estimand": "plant_mean_error", "normal_homoscedastic_errors_reviewed": False,
                      "review_attachment": None},
    }


def validate_protocol(value):
    p = exact_keys(value, set(protocol_template()), "research protocol")
    if p["research_schema_version"] != VERSION or p["status"] not in ("draft", "frozen"):
        raise ValidationError("unsupported research protocol version/status")
    for k in ("protocol_id", "intended_use"):
        text(p[k], k)
    if p["measurement_contract_version"] != "0.1.0" or p["algorithm_version"] != "pixel-cell-chord-1":
        raise ValidationError("frozen metric definitions/algorithm cannot be changed")
    for k in ("minimum_independent_plants", "minimum_valid_repeats_per_leaf_cell"):
        v = p[k]
        if v is not None and (type(v) is not int or not 2 <= v <= 1000):
            raise ValidationError(k + " must be integer 2..1000 or null")
    for k in ("planned_cells", "planned_samples"):
        if not isinstance(p[k], list) or len(p[k]) > 300:
            raise ValidationError(k + " must be a list of at most 300")
    cells = set()
    for c in p["planned_cells"]:
        exact_keys(c, set(CELL_FIELDS), "planned cell")
        key = tuple(text(c[k], k) for k in CELL_FIELDS)
        if key in cells:
            raise ValidationError("duplicate planned cell")
        cells.add(key)
    samples, plants = set(), set()
    repeats = 0
    for s in p["planned_samples"]:
        exact_keys(s, {"plant_id", "sample_id", "reference_sha256", "planned_repeats_per_cell"}, "planned sample")
        text(s["plant_id"], "plant_id"); text(s["sample_id"], "sample_id")
        sha(s["reference_sha256"], "reference_sha256")
        n = s["planned_repeats_per_cell"]
        if type(n) is not int or not 2 <= n <= 100:
            raise ValidationError("planned repeats must be integer 2..100")
        if s["sample_id"] in samples:
            raise ValidationError("sample_id must be globally unique; do not reassign a leaflet")
        samples.add(s["sample_id"]); plants.add(s["plant_id"]); repeats += n
    if repeats * len(cells) * len(COMPONENTS) > MAX_ENTRIES:
        raise ValidationError("frozen planned dataset exceeds bounded analysis capacity")
    exact_keys(p["criteria"], set(COMPONENTS), "criteria")
    for c in COMPONENTS:
        exact_keys(p["criteria"][c], set(METRICS), "component criteria")
        for m in METRICS:
            exact_keys(p["criteria"][c][m], set(RULES), "metric criteria")
            for k, v in p["criteria"][c][m].items():
                number(v, k, nullable=True)
                if k == "max_noncomputable_rate" and v is not None and v > 1:
                    raise ValidationError("noncomputable rate outside 0..1")
    u = exact_keys(p["uncertainty"], {"method", "resamples", "confidence_level", "seed"}, "uncertainty")
    if u["method"] != "percentile_bootstrap_of_equal_plant_summaries":
        raise ValidationError("unknown uncertainty method")
    if type(u["resamples"]) is not int or not 1000 <= u["resamples"] <= 20000:
        raise ValidationError("bootstrap resamples must be integer 1000..20000")
    if type(u["seed"]) is not int or not 0 <= u["seed"] <= 2**32 - 1:
        raise ValidationError("bootstrap seed must be uint32")
    number(u["confidence_level"], "confidence_level", positive=True)
    if not 0 < u["confidence_level"] < 1:
        raise ValidationError("confidence_level must be between zero and one")
    a = exact_keys(p["agreement"], {"estimand", "normal_homoscedastic_errors_reviewed", "review_attachment"}, "agreement")
    if a["estimand"] != "plant_mean_error" or type(a["normal_homoscedastic_errors_reviewed"]) is not bool:
        raise ValidationError("agreement supports plant-mean errors only, with explicit assumption review")
    if a["review_attachment"] is not None:
        attachment(a["review_attachment"], "agreement review")
    if a["normal_homoscedastic_errors_reviewed"] != (a["review_attachment"] is not None):
        raise ValidationError("agreement review flag and attachment must agree")
    if p["status"] == "draft":
        if p["approved_by"] is not None or p["frozen_at_utc"] is not None:
            raise ValidationError("draft cannot claim approval/freeze")
    else:
        text(p["approved_by"], "approved_by"); utc(p["frozen_at_utc"], "freeze timestamp")
        if any(p[k] is None for k in ("minimum_independent_plants", "minimum_valid_repeats_per_leaf_cell")):
            raise ValidationError("frozen protocol needs independent plant/repeat minima")
        if len(plants) < p["minimum_independent_plants"] or not cells:
            raise ValidationError("planned independent plants/cells are insufficient")
        if len({c[0] for c in cells}) < 2 or len({c[2] for c in cells}) < 2:
            raise ValidationError("frozen leaf validation requires at least two devices and two operators")
        if len({c[-1] for c in cells}) < 2 or len({c[-2] for c in cells}) < 2:
            raise ValidationError("frozen validation must cover at least two positions and declared conditions/scales")
        if any(s["planned_repeats_per_cell"] < p["minimum_valid_repeats_per_leaf_cell"] for s in p["planned_samples"]):
            raise ValidationError("planned repeats below valid repeat minimum")
        if any(v is None for c in p["criteria"].values() for m in c.values() for v in m.values()):
            raise ValidationError("frozen protocol needs authorized numeric criteria")
    return p


def reference_template():
    return {
        "research_schema_version": VERSION, "reference_kind": "independent_physical",
        "plant_id": "", "sample_id": "", "sample_kind": "tomato_leaflet", "data_origin": "physical",
        "method": "", "operator_id": "", "instrument_id": "", "measured_at_utc": None,
        "metric_definition_contract": "0.1.0", "independent_of_test_calibration": False,
        "petiolule_excluded": False, "metrics": {m: {"value": None, "unit": u, "standard_uncertainty": None} for m, u in METRICS.items()},
        "evidence_files": [], "reference_analysis": None,
    }


def observation_template():
    return {
        "capture_id": "", "plant_id": "", "sample_id": "", "sample_kind": "tomato_leaflet",
        "data_origin": "physical", "partition": "holdout", **{k: "" for k in CELL_FIELDS},
        "repeat_index": 1, "acquired_at_utc": None, "error_component": "total_error",
        "mask_origin": "pipeline_final", "analysis": None,
        "reference": {"path": "", "sha256": ""}, "failure_evidence": None, "exclusion_reason": "",
    }
