"""Descriptive summaries for already checked rows; no evidence adjudication."""

from __future__ import annotations

import math
import statistics
from collections import Counter, defaultdict

from .contracts import CELL_FIELDS, ValidationError

STRATUM_FIELDS = ("data_origin", "partition", "error_component", *CELL_FIELDS, "metric", "unit")


def _finite(value: float) -> float:
    if not math.isfinite(value):
        raise ValidationError("validation arithmetic exceeds the finite numeric range")
    return value


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    try:
        return _finite(math.fsum(value / len(values) for value in values))
    except OverflowError as exc:
        raise ValidationError("validation mean overflow") from exc


def _target_summary(target_id: str, rows: list[dict]) -> dict:
    accepted = [r for r in rows if r["measurement_status"] == "COMPUTABLE"]
    errors = [_finite(r["measured_value"] - r["reference_value"]) for r in accepted]
    absolute = [abs(e) for e in errors]
    relative = [_finite(abs(e / r["reference_value"]) * 100) for e, r in zip(errors, accepted)]
    values = [r["measured_value"] for r in accepted]
    try:
        within_sd = _finite(statistics.stdev(values)) if len(values) > 1 else None
    except (OverflowError, ValueError) as exc:
        raise ValidationError("within-target standard deviation overflow") from exc
    return {
        "physical_target_id": target_id,
        "n_attempted_captures": len(rows),
        "n_computable_captures": len(accepted),
        "n_noncomputable_captures": len(rows) - len(accepted),
        "bias": _mean(errors),
        "mae": _mean(absolute),
        "mare_percent": _mean(relative),
        "maximum_absolute_error": max(absolute) if absolute else None,
        "within_target_sd": within_sd,
        "within_target_sd_df": max(0, len(values) - 1),
    }


def summarize_stratum(rows: list[dict]) -> dict:
    """One metric/device/lens/operator/session/condition/position/component cell.

    Error means give every physical object equal weight. Repeatability is
    computed within an object and this fixed acquisition cell. Pooled SD is a
    descriptive weighted variance; a maximum per-object SD is used by the gate.
    """
    if not rows:
        raise ValidationError("cannot summarize an empty stratum")
    by_target = defaultdict(list)
    for row in rows:
        by_target[row["physical_target_id"]].append(row)
    target_summaries = [_target_summary(target, group) for target, group in sorted(by_target.items())]
    accepted_targets = [x for x in target_summaries if x["n_computable_captures"]]
    repeated_targets = [x for x in target_summaries if x["within_target_sd"] is not None]
    counts = Counter(row["measurement_status"] for row in rows)
    df = sum(item["within_target_sd_df"] for item in repeated_targets)
    pooled = None
    if df:
        try:
            pooled = _finite(math.sqrt(math.fsum(
                (item["within_target_sd"] * math.sqrt(item["within_target_sd_df"] / df)) ** 2
                for item in repeated_targets)))
        except OverflowError as exc:
            raise ValidationError("repeatability variance overflow") from exc
    return {
        **{f: rows[0][f] for f in STRATUM_FIELDS},
        "independent_unit": "physical_target_not_image_or_analysis_version",
        "n_target_objects_attempted": len(target_summaries),
        "n_target_objects_computable": len(accepted_targets),
        "n_target_objects_with_valid_repeats": len(repeated_targets),
        "n_attempted_captures": len(rows),
        "n_computable_captures": counts["COMPUTABLE"],
        "n_needs_review": counts["NEEDS_REVIEW"],
        "n_rejected": counts["NOT_COMPUTABLE"],
        "n_failed": counts["FAILED"],
        "noncomputable_rate": (len(rows) - counts["COMPUTABLE"]) / len(rows),
        "submitted_noncomputable_rate": (len(rows) - counts["COMPUTABLE"]) / len(rows),
        "rejection_rate": counts["NOT_COMPUTABLE"] / len(rows),
        "review_rate": counts["NEEDS_REVIEW"] / len(rows),
        "failure_rate": counts["FAILED"] / len(rows),
        "submitted_failure_rate": counts["FAILED"] / len(rows),
        "submitted_rate_denominator": "submitted_captures_in_this_stratum",
        "bias_equal_target_weight": _mean([x["bias"] for x in accepted_targets]),
        "mae_equal_target_weight": _mean([x["mae"] for x in accepted_targets]),
        "mare_percent_equal_target_weight": _mean([x["mare_percent"] for x in accepted_targets]),
        "maximum_absolute_error": max((x["maximum_absolute_error"] for x in accepted_targets), default=None),
        "repeatability_pooled_sd": pooled,
        "repeatability_pooled_df": df,
        "maximum_within_target_sd": max((x["within_target_sd"] for x in repeated_targets), default=None),
        "exclusion_reasons": dict(sorted(Counter(
            row["exclusion_reason"] for row in rows if row["measurement_status"] != "COMPUTABLE").items())),
        "per_target": target_summaries,
    }


def planned_capture_coverage(rows: list[dict], planned_targets: list[dict]) -> dict:
    """Account for one planned cell/component/metric without inventing readings.

    Missing means no record was submitted for a planned object/repetition.
    It does not establish whether acquisition was attempted, failed, or its file
    was lost. Such noncompletion enters the planned workflow failure rate and
    remains an independent blocking reason. Unplanned rows never enlarge the
    frozen denominator or replace a missing planned repetition.
    """
    expected = {(target["physical_target_id"], index): target["target_design_id"]
                for target in planned_targets
                for index in range(1, target["planned_repeats_per_cell"] + 1)}
    submitted = {}
    unplanned = []
    for row in rows:
        key = (row["physical_target_id"], row["repeat_index"])
        if key in submitted:
            raise ValidationError("duplicate planned capture key in a metric stratum")
        if row["measurement_status"] not in ("COMPUTABLE", "NEEDS_REVIEW", "NOT_COMPUTABLE", "FAILED"):
            raise ValidationError("unknown submitted measurement status")
        if key not in expected:
            unplanned.append({"physical_target_id": key[0], "repeat_index": key[1], "capture_id": row["capture_id"]})
        else:
            submitted[key] = row
    missing = [{"physical_target_id": target, "target_design_id": expected[(target, index)],
                "repeat_index": index, "status": "NO_SUBMITTED_RECORD", "cause": "unknown"}
               for target, index in sorted(set(expected) - set(submitted))]
    counts = Counter(row["measurement_status"] for row in submitted.values())
    total = len(expected)
    computable, failed = counts["COMPUTABLE"], counts["FAILED"]
    return {
        "n_planned_captures": total,
        "n_submitted_planned_captures": len(submitted),
        "n_missing_planned_captures": len(missing),
        "n_unplanned_submissions": len(unplanned),
        "n_computable_planned_captures": computable,
        "n_failed_planned_captures": failed,
        "n_rejected_planned_captures": counts["NOT_COMPUTABLE"],
        "n_review_planned_captures": counts["NEEDS_REVIEW"],
        "planned_missing_rate": len(missing) / total if total else None,
        "planned_failure_rate": (failed + len(missing)) / total if total else None,
        "planned_noncomputable_rate": (total - computable) / total if total else None,
        "planned_failure_definition": "(submitted FAILED + NO_SUBMITTED_RECORD) / frozen planned captures; missing cause remains unknown",
        "missing_planned_captures": missing,
        "unplanned_submissions": unplanned,
    }
