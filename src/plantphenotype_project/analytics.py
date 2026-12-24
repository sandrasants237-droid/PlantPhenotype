"""Descriptive statistics at explicit sample/plant units, never photo counts.

Only the latest committed result for each image is selected. Technical image
replicates are averaged within a biological sample, then sample means are
averaged equally within a plant when plant is the requested unit. Data origins
and specimen kinds form separate strata and are never pooled by this module.
"""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from math import isfinite
from statistics import mean, stdev

from plantphenotype.contracts import canonical_json_bytes, METRIC_UNITS

SCHEMA_VERSION = "0.4.0"


class AnalyticsError(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def _config_parameters(config):
    return {k: deepcopy(v) for k, v in config.items() if k not in ("run_id", "mask_id", "parent_run_id")}


def queue_images(store, status=None):
    """Return a stable review queue, with domain failures and doubts first."""
    priority = {"NOT_COMPUTABLE": 0, "NEEDS_REVIEW": 1, "NOT_ANALYZED": 2, "COMPUTABLE": 3}
    if status is not None and status not in priority:
        raise AnalyticsError("INVALID_STATUS_FILTER", "不支持的状态筛选。")
    output = []
    for info in store.list_images():
        report = store.latest_run(info["image_id"])
        current = "NOT_ANALYZED" if report is None else report["status"]
        if current not in priority:
            raise AnalyticsError("INVALID_STORED_STATUS", "保存的运行状态不受支持。")
        if status is not None and current != status:
            continue
        draft = store.get_draft(info["image_id"])
        changed = report is not None and draft is not None and canonical_json_bytes(_config_parameters(draft)) != canonical_json_bytes(_config_parameters(report["config"]))
        output.append({**deepcopy(info), "measurement_status": current,
                       "latest_run_id": report["run_id"] if report else None,
                       "issue_codes": [issue["code"] for issue in report["issues"]] if report else [],
                       "has_unanalyzed_changes": changed,
                       "evidence_grade": report["evidence_grade"] if report else None,
                       "formal_statistics_eligible": report["formal_statistics_eligible"] if report else False})
    return sorted(output, key=lambda item: (priority[item["measurement_status"]],
                                            not item["has_unanalyzed_changes"], item["sample_id"], item["image_id"]))


def _eligible_values(report):
    values = {}
    for name, unit in METRIC_UNITS.items():
        data = report.get("metrics", {}).get(name)
        if not isinstance(data, dict) or data.get("unit") != unit:
            return None
        value = data.get("value")
        if type(value) not in (int, float) or not isfinite(value) or value <= 0:
            return None
        if data.get("status") != "computed_candidate" or data.get("reason_codes") != []:
            return None
        values[name] = value
    return values


def _summarize(values, unit):
    if not values:
        return {"unit": unit, "n": 0, "mean": None, "sample_sd": None, "min": None, "max": None}
    # The standard-library mean/stdev use exact intermediate rational sums,
    # avoiding unnecessary overflow of a finite positive sample mean.
    avg = mean(values)
    sd = stdev(values) if len(values) > 1 else None
    if not isfinite(avg) or (sd is not None and not isfinite(sd)):
        raise AnalyticsError("STATISTICAL_NUMERIC_RANGE", "描述统计超出可表示有限范围。")
    return {"unit": unit, "n": len(values), "mean": avg, "sample_sd": sd,
            "min": min(values), "max": max(values)}


def statistics(store, unit="sample", exploratory=False):
    """Summarize separately by data_origin and sample_kind.

    Default formal selection requires COMPUTABLE, an explicit true formal flag,
    validated S/A/B evidence and user-supplied data. Current S02-generated C
    records therefore produce no formal values. Exploratory selection must be
    explicitly requested and remains descriptive, without evidence promotion.
    """
    if unit not in ("sample", "plant") or type(exploratory) is not bool:
        raise AnalyticsError("INVALID_STATISTICS_MODE", "统计单位须为 sample/plant，exploratory 须为布尔值。")
    images = store.list_images()
    groups = defaultdict(list)
    included = defaultdict(list)
    excluded = []
    for info in images:
        key = (info["data_origin"], info["sample_kind"])
        groups[key].append(info)
        report = store.latest_run(info["image_id"])
        reasons = []
        if report is None:
            reasons.append("NO_ANALYSIS")
        else:
            for field in ("image_id", "plant_id", "sample_id", "data_origin", "sample_kind"):
                if report.get(field) != info[field]:
                    raise AnalyticsError("STORED_IDENTITY_MISMATCH", "统计记录与项目图像身份不一致。")
            if report["status"] != "COMPUTABLE":
                reasons.append("LATEST_RUN_" + report["status"])
            if not exploratory:
                if report.get("formal_statistics_eligible") is not True:
                    reasons.append("FORMAL_STATISTICS_INELIGIBLE")
                if report.get("evidence_grade") not in ("S", "A", "B"):
                    reasons.append("UNVALIDATED_EVIDENCE")
                if info["data_origin"] != "user_supplied":
                    reasons.append("SYNTHETIC_DATA_NOT_FORMAL")
            values = _eligible_values(report)
            if values is None:
                reasons.append("INVALID_OR_MISSING_METRIC")
        if reasons:
            excluded.append({"image_id": info["image_id"], "sample_id": info["sample_id"],
                             "plant_id": info["plant_id"], "data_origin": info["data_origin"],
                             "sample_kind": info["sample_kind"],
                             "latest_run_id": report["run_id"] if report else None,
                             "reason_codes": reasons})
        else:
            included[key].append((info, report, values))
    strata = []
    included_unit_count = 0
    for key in sorted(groups):
        source_images = groups[key]
        eligible = included[key]
        samples = defaultdict(list)
        for info, report, values in eligible:
            samples[(info["plant_id"], info["sample_id"])].append((info, report, values))
        sample_units = []
        for (plant_id, sample_id), records in sorted(samples.items()):
            sample_units.append({"unit_id": sample_id, "plant_id": plant_id, "sample_ids": [sample_id],
                                 "image_ids": [x[0]["image_id"] for x in records],
                                 "run_ids": [x[1]["run_id"] for x in records],
                                 "n_technical_images": len(records), "n_samples": 1,
                                 "groups": sorted({x[0].get("group", "") for x in records}),
                                 "metrics": {name: mean(x[2][name] for x in records) for name in METRIC_UNITS}})
        if unit == "sample":
            units = sample_units
        else:
            plants = defaultdict(list)
            for sample in sample_units:
                plants[sample["plant_id"]].append(sample)
            units = []
            for plant_id, records in sorted(plants.items()):
                units.append({"unit_id": plant_id, "plant_id": plant_id,
                              "sample_ids": [sample_id for sample in records for sample_id in sample["sample_ids"]],
                              "image_ids": [image_id for sample in records for image_id in sample["image_ids"]],
                              "run_ids": [run_id for sample in records for run_id in sample["run_ids"]],
                              "n_technical_images": sum(sample["n_technical_images"] for sample in records),
                              "n_samples": len(records), "groups": sorted({g for sample in records for g in sample["groups"]}),
                              "metrics": {name: mean(sample["metrics"][name] for sample in records) for name in METRIC_UNITS}})
        included_unit_count += len(units)
        strata.append({"data_origin": key[0], "sample_kind": key[1], "n": len(units),
                       "counts": {"images_defined": len(source_images), "images_included": len(eligible),
                                  "images_excluded": len(source_images) - len(eligible),
                                  "samples_defined": len({x["sample_id"] for x in source_images}),
                                  "samples_included": len(sample_units),
                                  "plants_defined": len({x["plant_id"] for x in source_images}),
                                  "plants_included": len({x["plant_id"] for x in sample_units})},
                       "metrics": {name: _summarize([record["metrics"][name] for record in units], metric_unit)
                                   for name, metric_unit in METRIC_UNITS.items()},
                       "units": units})
    return {"schema_version": SCHEMA_VERSION, "project_id": store.summary()["project_id"],
            "unit": unit, "mode": "exploratory" if exploratory else "formal",
            "stratification": ["data_origin", "sample_kind"],
            "selection": "latest_committed_run_per_image_COMPUTABLE_only",
            "weighting": "technical_image_mean_within_sample_then_equal_sample_mean_within_plant",
            "grouping_note": "Treatment group labels are retained in unit records; no treatment effect or independence across strata is inferred.",
            "totals": {"images_defined": len(images), "images_included": sum(len(x) for x in included.values()),
                       "images_excluded": len(excluded),
                       "samples_defined": len({(x["data_origin"], x["sample_kind"], x["sample_id"]) for x in images}),
                       "plants_defined": len({x["plant_id"] for x in images}),
                       "included_units_across_separate_strata": included_unit_count},
            "strata": strata, "excluded": excluded,
            "evidence_policy": "No grade promotion; current C measurements never enter default formal statistics.",
            "inference_performed": False}


def _differences(a, b, path=""):
    result = []
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b)):
            pointer = path + "/" + key.replace("~", "~0").replace("/", "~1")
            if key not in a or key not in b:
                result.append({"path": pointer, "present_a": key in a, "present_b": key in b,
                               "value_a": deepcopy(a.get(key)), "value_b": deepcopy(b.get(key))})
            else:
                result.extend(_differences(a[key], b[key], pointer))
    elif canonical_json_bytes(a) != canonical_json_bytes(b):
        result.append({"path": path, "present_a": True, "present_b": True,
                       "value_a": deepcopy(a), "value_b": deepcopy(b)})
    return result


def compare_runs(store, run_a, run_b):
    if not isinstance(run_a, str) or not isinstance(run_b, str):
        raise AnalyticsError("INVALID_RUN_ID", "运行 ID 必须为字符串。")
    reports = {report["run_id"]: report for report in store.list_runs()}
    if run_a not in reports or run_b not in reports:
        raise AnalyticsError("RUN_NOT_FOUND", "未找到待比较的运行版本。")
    a, b = reports[run_a], reports[run_b]
    if any(a[key] != b[key] for key in ("project_id", "plant_id", "sample_id", "image_id")):
        raise AnalyticsError("DIFFERENT_IMAGE", "参数版本比较只适用于同一原始图像。")
    metrics = {}
    for name, unit in METRIC_UNITS.items():
        x, y = a["metrics"][name], b["metrics"][name]
        av, bv = x["value"], y["value"]
        metrics[name] = {"unit": unit, "value_a": av, "value_b": bv,
                         "delta_b_minus_a": None if av is None or bv is None else bv - av,
                         "status_a": x["status"], "status_b": y["status"],
                         "reason_codes_a": deepcopy(x["reason_codes"]), "reason_codes_b": deepcopy(y["reason_codes"])}
    metadata = ("run_id", "parent_run_id", "mask_id", "created_at_utc", "software_version",
                "core_software_version", "pipeline_algorithm_version", "runtime", "status",
                "review_status", "evidence_grade", "formal_statistics_eligible", "provenance")
    return {"schema_version": SCHEMA_VERSION, "project_id": a["project_id"], "image_id": a["image_id"],
            "run_a": {key: deepcopy(a[key]) for key in metadata},
            "run_b": {key: deepcopy(b[key]) for key in metadata},
            "parameter_changes": _differences(_config_parameters(a["config"]), _config_parameters(b["config"])),
            "metrics": metrics, "issue_codes_a": [x["code"] for x in a["issues"]],
            "issue_codes_b": [x["code"] for x in b["issues"]],
            "physical_validation_inferred": False}

