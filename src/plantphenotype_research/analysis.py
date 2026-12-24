"""Equal-plant descriptive metrology; repeats never become biological n."""
from __future__ import annotations

from collections import Counter, defaultdict
from itertools import combinations
import math
import random
import statistics

from .contracts import VERSION, METRICS, COMPONENTS, CELL_FIELDS, ValidationError, validate_protocol, utc

STRATUM = ("data_origin", "partition", *CELL_FIELDS, "error_component")


def finite(x):
    if not math.isfinite(x):
        raise ValidationError("research arithmetic exceeded finite numeric range")
    return x


def mean(values):
    if not values:
        return None
    try:
        return finite(math.fsum(v / len(values) for v in values))
    except OverflowError as exc:
        raise ValidationError("research mean overflow") from exc


def stdev(values):
    if len(values) < 2:
        return None
    try:
        return finite(statistics.stdev(values))
    except (OverflowError, ValueError) as exc:
        raise ValidationError("research standard deviation overflow") from exc


def quantile(values, p):
    """Linear interpolation (type 7), explicitly a computational convention."""
    if not values or not 0 <= p <= 1:
        raise ValidationError("quantile requires values and p in [0,1]")
    ordered = sorted(values)
    h = (len(ordered) - 1) * p
    i = int(h)
    if i == len(ordered) - 1:
        return ordered[i]
    return finite(ordered[i] * (1 - (h - i)) + ordered[i + 1] * (h - i))


def bootstrap_plant_mean(values, settings, minimum):
    """Resample independent plants, each of whose inner leaves/repeats is fixed.

    This estimates uncertainty of the equal-plant mean conditional on the
    observed leaves/repeats and reference values. It is not an uncertainty
    propagation model for calibration or a single-capture agreement interval.
    """
    n = len(values)
    if minimum is None or n < minimum or n < 2:
        return {"status": "NOT_ESTIMATED", "reason": "minimum independent plant count not predefined/met", "n_plants": n}
    if settings["resamples"] * n > 2_000_000:
        return {"status": "NOT_ESTIMATED", "reason": "explicit resampling work bound exceeded", "n_plants": n}
    rng = random.Random(settings["seed"])
    samples = [mean([values[rng.randrange(n)] for _ in range(n)]) for _ in range(settings["resamples"])]
    tail = (1 - settings["confidence_level"]) / 2
    return {"status": "COMPUTED_EXPLORATORY", "method": settings["method"], "n_plants": n,
            "resamples": settings["resamples"], "seed": settings["seed"],
            "confidence_level": settings["confidence_level"], "quantile_convention": "linear_type_7",
            "lower": quantile(samples, tail), "upper": quantile(samples, 1 - tail),
            "degenerate_observed_distribution": len(set(values)) == 1,
            "coverage_validated_for_this_design": False}


def summarize(rows, metric, protocol):
    leaves = defaultdict(list)
    for row in rows:
        leaves[(row["plant_id"], row["sample_id"])].append(row)
    per_leaf, by_plant = [], defaultdict(list)
    for (plant, sample), group in sorted(leaves.items()):
        valid = [r for r in group if r["measurement_status"] == "COMPUTABLE"]
        vals = [r["measured_values"][metric] for r in valid]
        errors = [finite(r["measured_values"][metric] - r["reference_values"][metric]) for r in valid]
        m = {"plant_id": plant, "sample_id": sample, "submitted": len(group), "computable": len(valid),
             "bias": mean(errors), "mae": mean([abs(x) for x in errors]),
             "mare_percent": mean([finite(100 * abs(x / r["reference_values"][metric])) for x, r in zip(errors, valid)]),
             "measurement_mean": mean(vals), "reference_mean": mean([r["reference_values"][metric] for r in valid]),
             "within_leaf_sd": stdev(vals)}
        per_leaf.append(m)
        if valid:
            by_plant[plant].append(m)
    per_plant = [{"plant_id": plant, "n_computable_leaflets": len(values),
                  **{m: mean([v[m] for v in values]) for m in ("bias", "mae", "mare_percent", "measurement_mean", "reference_mean")}}
                 for plant, values in sorted(by_plant.items())]
    counts = Counter(r["measurement_status"] for r in rows)
    biases = [v["bias"] for v in per_plant]
    sd = stdev(biases)
    minimum = protocol["minimum_independent_plants"]
    assumptions = protocol["agreement"]["normal_homoscedastic_errors_reviewed"]
    agreement = {"status": "NOT_ESTIMATED", "estimand": "plant_mean_error",
                 "single_capture_limits_of_agreement": None,
                 "reason": "assumptions not reviewed, or independent plant minimum not met"}
    if assumptions and sd is not None and minimum is not None and len(per_plant) >= minimum:
        bias = mean(biases)
        agreement = {"status": "EXPLORATORY_NORMAL_LIMITS_FOR_PLANT_MEANS", "estimand": "plant_mean_error",
                     "lower": finite(bias - 1.959963984540054 * sd), "upper": finite(bias + 1.959963984540054 * sd),
                     "plant_mean_error_sd": sd, "single_capture_limits_of_agreement": None,
                     "assumptions": "independent plant summaries, approximately normal constant-variance errors; review is an operator assertion",
                     "coverage_validated_for_this_design": False}
    return {
        "metric": metric, "unit": METRICS[metric],
        "independent_unit": "plant; equal leaflet weight within plant; equal capture weight within leaflet",
        "n_plants_submitted": len({r["plant_id"] for r in rows}), "n_plants_computable": len(per_plant),
        "n_leaflets_submitted": len(leaves), "n_leaflets_computable": sum(x["computable"] > 0 for x in per_leaf),
        "n_submitted": len(rows), "n_computable": counts["COMPUTABLE"], "status_counts": dict(sorted(counts.items())),
        "submitted_noncomputable_rate": (len(rows) - counts["COMPUTABLE"]) / len(rows) if rows else None,
        "bias_equal_plant_weight": mean(biases), "mae_equal_plant_weight": mean([v["mae"] for v in per_plant]),
        "mare_percent_equal_plant_weight": mean([v["mare_percent"] for v in per_plant]),
        "maximum_within_leaf_sd": max((x["within_leaf_sd"] for x in per_leaf if x["within_leaf_sd"] is not None), default=None),
        "bias_bootstrap_ci": bootstrap_plant_mean(biases, protocol["uncertainty"], minimum),
        "mae_bootstrap_ci": bootstrap_plant_mean([v["mae"] for v in per_plant], protocol["uncertainty"], minimum),
        "agreement": agreement, "per_leaf": per_leaf, "per_plant": per_plant,
        "exclusion_reasons": dict(sorted(Counter(r["exclusion_reason"] for r in rows if r["measurement_status"] != "COMPUTABLE").items())),
    }


def cross_device(strata):
    """Paired leaflet means, matched on every non-device acquisition dimension."""
    groups = defaultdict(dict)
    fields = ("data_origin", "partition", "operator_id", "session_id", "condition_id", "image_position", "error_component", "metric")
    for s in strata:
        groups[tuple(s[k] for k in fields)][(s["device_id"], s["lens_id"])] = s
    result = []
    for key, devices in sorted(groups.items()):
        for a, b in combinations(sorted(devices), 2):
            one = {(r["plant_id"], r["sample_id"]): r for r in devices[a]["per_leaf"] if r["computable"]}
            two = {(r["plant_id"], r["sample_id"]): r for r in devices[b]["per_leaf"] if r["computable"]}
            matched = sorted(set(one) & set(two))
            differences, perplant = [], defaultdict(list)
            for k in matched:
                difference = finite(one[k]["measurement_mean"] - two[k]["measurement_mean"])
                differences.append({"plant_id": k[0], "sample_id": k[1], "difference": difference})
                perplant[k[0]].append(difference)
            result.append({**dict(zip(fields, key)), "device_a": list(a), "device_b": list(b),
                           "difference_direction": "A minus B", "matched_leaflets": differences,
                           "n_matched_plants": len(perplant), "n_matched_leaflets": len(matched),
                           "unmatched_in_a": [list(k) for k in sorted(set(one) - set(two))],
                           "unmatched_in_b": [list(k) for k in sorted(set(two) - set(one))],
                           "mean_difference_equal_plant_weight": mean([mean(v) for v in perplant.values()]),
                           "single_capture_limits_of_agreement": None,
                           "interpretation": "paired leaf means in the same declared operator/session/condition/position; not device causality or single-photo precision"})
    return result


def analyze(checked_rows, protocol, evidence_summary):
    p = validate_protocol(protocol)
    groups = defaultdict(list)
    for r in checked_rows:
        groups[tuple(r[k] for k in STRATUM)].append(r)
    strata = [{**dict(zip(STRATUM, key)), **summarize(rows, m, p)}
              for key, rows in sorted(groups.items()) for m in METRICS]
    blockers, coverage, recommendations = set(), [], []
    physical = [r for r in checked_rows if r["data_origin"] == "physical"]
    holdout = [r for r in physical if r["partition"] == "holdout"]
    if not physical:
        blockers.add("NO_REAL_LEAFLET_OBSERVATIONS")
    if not holdout:
        blockers.add("NO_REAL_HOLDOUT_PLANTS")
    for r in holdout:
        blockers.update(r["blockers"])
    if len({r["device_id"] for r in holdout}) < 2:
        blockers.add("FEWER_THAN_TWO_OBSERVED_DEVICES")
    if len({r["operator_id"] for r in holdout}) < 2:
        blockers.add("FEWER_THAN_TWO_OBSERVED_OPERATORS")
    if p["status"] != "frozen":
        blockers.add("PROTOCOL_AND_THRESHOLDS_NOT_FROZEN")
    else:
        frozen = utc(p["frozen_at_utc"], "freeze time")
        samples = {s["sample_id"]: s for s in p["planned_samples"]}
        cells = {tuple(c[k] for k in CELL_FIELDS) for c in p["planned_cells"]}
        expected = {(s["sample_id"], i) for s in p["planned_samples"] for i in range(1, s["planned_repeats_per_cell"] + 1)}
        for r in holdout:
            sample = samples.get(r["sample_id"])
            if utc(r["acquired_at_utc"], "capture") <= frozen:
                blockers.add("HOLDOUT_NOT_AFTER_PROTOCOL_FREEZE")
            if sample is None or tuple(r[k] for k in CELL_FIELDS) not in cells or (r["sample_id"], r["repeat_index"]) not in expected:
                blockers.add("UNPLANNED_HOLDOUT_OBSERVATION")
            elif sample["plant_id"] != r["plant_id"]:
                blockers.add("FROZEN_PLANT_IDENTITY_CHANGED")
            elif r["error_component"] != "same_image_segmentation" and sample["reference_sha256"] != r["reference"]["sha256"]:
                blockers.add("FROZEN_INDEPENDENT_REFERENCE_CHANGED")
        for cell in sorted(cells):
            for component in COMPONENTS:
                submitted = [r for r in holdout if tuple(r[k] for k in CELL_FIELDS) == cell and r["error_component"] == component]
                planned = {(r["sample_id"], r["repeat_index"]): r for r in submitted if (r["sample_id"], r["repeat_index"]) in expected}
                missing = [{"sample_id": s, "repeat_index": i, "cause": "unknown"} for s, i in sorted(expected - set(planned))]
                computable = sum(r["measurement_status"] == "COMPUTABLE" for r in planned.values())
                failed = sum(r["measurement_status"] == "FAILED" for r in planned.values())
                account = {**dict(zip(CELL_FIELDS, cell)), "error_component": component,
                           "n_planned": len(expected), "n_submitted_planned": len(planned), "n_missing": len(missing),
                           "n_computable": computable, "n_failed": failed,
                           "planned_noncomputable_rate": (len(expected) - computable) / len(expected),
                           "planned_failure_or_missing_rate": (failed + len(missing)) / len(expected),
                           "missing_slots": missing,
                           "missing_semantics": "missing record cause unknown; counted as workflow noncompletion, not invented hardware failure"}
                coverage.append(account)
                if missing:
                    blockers.add("PLANNED_HOLDOUT_CAPTURE_OR_COMPONENT_MISSING")
                for metric in METRICS:
                    summary = summarize(list(planned.values()), metric, p)
                    enough = summary["n_plants_computable"] >= p["minimum_independent_plants"]
                    perleaf = {r["sample_id"]: r for r in summary["per_leaf"]}
                    repeats_met = all(s in perleaf and perleaf[s]["computable"] >= p["minimum_valid_repeats_per_leaf_cell"] for s in samples)
                    observed = {"max_abs_bias": None if summary["bias_equal_plant_weight"] is None else abs(summary["bias_equal_plant_weight"]),
                                "max_mae": summary["mae_equal_plant_weight"], "max_mare_percent": summary["mare_percent_equal_plant_weight"],
                                "max_within_leaf_sd": summary["maximum_within_leaf_sd"],
                                "max_noncomputable_rate": account["planned_noncomputable_rate"]}
                    checks = [{"criterion": k, "observed": observed[k], "limit": v,
                               "met": observed[k] is not None and observed[k] <= v} for k, v in p["criteria"][component][metric].items()]
                    met = enough and repeats_met and not missing and all(c["met"] for c in checks)
                    recommendations.append({**dict(zip(CELL_FIELDS, cell)), "error_component": component, "metric": metric,
                                            "unit": METRICS[metric], "independent_plant_minimum_met": enough,
                                            "valid_repeat_minimum_met": repeats_met, "checks": checks,
                                            "numeric_criteria_met": met,
                                            "recommendation": "REVIEW_NUMERIC_SCOPE" if met else "KEEP_EXPERIMENTAL",
                                            "granted_grade": "C", "formal_statistics_eligible": False})
    numeric_met = bool(recommendations) and all(r["numeric_criteria_met"] for r in recommendations)
    status = "BLOCKED_PHYSICAL_VALIDATION" if blockers else ("CRITERIA_MET_REQUIRES_EXTERNAL_REVIEW" if numeric_met else "FAIL_PREDEFINED_CRITERIA")
    return {"research_schema_version": VERSION, "protocol_id": p["protocol_id"], "protocol_status": p["status"],
            "analysis_status": "COMPLETED", "physical_validation_status": status,
            "P2_passed": False, "evidence_grade": "C", "formal_statistics_eligible": False,
            "blockers": sorted(blockers), "numeric_criteria_met": numeric_met if not blockers else None,
            "submitted_component_records": len(checked_rows),
            "physical_capture_count": len({r["capture_id"] for r in physical}),
            "synthetic_capture_count": len({r["capture_id"] for r in checked_rows if r["data_origin"] == "synthetic"}),
            "physical_holdout_plant_count": len({r["plant_id"] for r in holdout}),
            "strata": strata, "planned_capture_accounting": coverage, "scope_recommendations": recommendations,
            "cross_device": cross_device(strata), "evidence_checks": evidence_summary,
            "limits": [
                "Identity, independence, physical origin and approval are operator assertions. Hashes and replay prove file/computation consistency, not authenticity.",
                "Whole plants remain in one partition. Capture versions and repeated photos do not enlarge biological sample size.",
                "Each plant has equal weight; leaflets are equal within plant and valid captures equal within leaflet. Missing/rejected captures remain in frozen plan denominators.",
                "Bootstrap intervals condition on these observed leaves/repeats and reference values; they exclude calibration/reference uncertainty propagation. Finite-sample coverage has not been established.",
                "Optional normal agreement limits apply only to plant-mean errors, never single photos. They require an attached assumption review and do not establish empirical 95% coverage.",
                "Reference-mask error includes annotation uncertainty. Same-image comparison controls the calibration/axis/frame; error components are not subtractable independent variances.",
                "P0/P1/native-platform and external-operator gates remain separate prerequisites. No grade/eligibility or scientific release is granted automatically.",
            ]}
