"""Strict, versioned inputs for physical-target validation.

This is a validation-data contract, not a modification of the measurement
contract. A user declaration of physical origin remains a declaration.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

VERSION = "0.5.0"
METRICS = {
    "projected_area_cm2": "cm2",
    "leaflet_length_mm": "mm",
    "leaflet_width_mm": "mm",
    "aspect_ratio": "1",
}
COMPONENTS = ("total_error", "geometry_reference_mask", "same_image_segmentation")
CELL_FIELDS = ("device_id", "lens_id", "operator_id", "session_id", "condition_id", "image_position")
CRITERIA = ("max_abs_bias", "max_mae", "max_mare_percent", "max_within_target_sd", "max_noncomputable_rate")
COLUMNS = (
    "observation_id", "capture_id", "physical_target_id", "target_design_id",
    *CELL_FIELDS, "repeat_index", "acquired_at_utc", "data_origin", "partition",
    "error_component", "mask_origin", "measurement_status", "exclusion_reason",
    "image_path", "image_sha256", "run_directory", "run_id", "metric", "unit",
    "reference_value", "reference_kind", "reference_record_path",
    "reference_record_sha256", "measured_value",
)
MAX_DOCUMENT_BYTES = 32 * 1024 * 1024
MAX_ASSET_BYTES = 64 * 1024 * 1024
MAX_ROWS = 20_000
MAX_TEXT = 512
SHA = re.compile(r"[0-9a-f]{64}\Z")


class ValidationError(ValueError):
    """An invalid validation record; never silently omit the offending row."""


def exact_keys(value: Any, required: set[str], label: str) -> dict:
    if not isinstance(value, dict) or set(value) != required:
        raise ValidationError(f"{label}: expected exactly {sorted(required)}")
    return value


def text(value: Any, label: str, *, empty: bool = False) -> str:
    if not isinstance(value, str) or len(value) > MAX_TEXT or (not empty and not value.strip()):
        raise ValidationError(f"{label}: expected nonempty text up to {MAX_TEXT} characters")
    if any(ord(c) < 32 for c in value) or value != value.strip():
        raise ValidationError(f"{label}: controls and surrounding whitespace are forbidden")
    return value


def number(value: Any, label: str, *, positive: bool = False, nullable: bool = False) -> float | None:
    if value is None and nullable:
        return None
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        raise ValidationError(f"{label}: expected a finite number")
    try:
        result = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValidationError(f"{label}: number outside finite range") from exc
    if not math.isfinite(result) or (result <= 0 if positive else result < 0):
        raise ValidationError(f"{label}: expected {'positive' if positive else 'nonnegative'} finite number")
    return result


def utc(value: Any, label: str) -> datetime:
    text(value, label)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValidationError(f"{label}: invalid ISO UTC timestamp") from exc
    if not value.endswith(("Z", "+00:00")) or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        raise ValidationError(f"{label}: UTC with Z or +00:00 is required")
    return parsed


def sha(value: Any, label: str) -> str:
    if not isinstance(value, str) or SHA.fullmatch(value) is None:
        raise ValidationError(f"{label}: expected lowercase SHA-256")
    return value


def read_bytes(path: Path, limit: int = MAX_DOCUMENT_BYTES) -> bytes:
    if not path.is_file() or path.is_symlink():
        raise ValidationError(f"not a regular file: {path}")
    with path.open("rb") as handle:
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise ValidationError(f"file exceeds {limit} bytes: {path}")
    return raw


def loads(raw: bytes | str) -> Any:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValidationError(f"duplicate JSON key: {key}")
            result[key] = value
        return result

    def nonfinite(token):
        raise ValidationError(f"non-finite JSON token: {token}")

    try:
        result = json.loads(raw, object_pairs_hook=pairs, parse_constant=nonfinite)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValidationError("invalid or excessively nested JSON") from exc
    stack = [(result, 0)]
    while stack:
        value, depth = stack.pop()
        if depth > 64:
            raise ValidationError("JSON nesting exceeds 64")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValidationError("non-finite JSON number")
        if isinstance(value, dict):
            stack.extend((v, depth + 1) for v in value.values())
        elif isinstance(value, list):
            stack.extend((v, depth + 1) for v in value)
    return result


def load_json(path: Path) -> Any:
    return loads(read_bytes(path))


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def resolve_asset(root: Path, relative: str, *, directory: bool = False) -> Path:
    text(relative, "asset path")
    parts = PurePosixPath(relative).parts
    if (not parts or PurePosixPath(relative).is_absolute() or "\\" in relative
            or ":" in relative or any(p in (".", "..") for p in relative.split("/"))
            or relative.endswith("/") or "//" in relative):
        raise ValidationError(f"unsafe relative asset path: {relative}")
    base = root.resolve(strict=True)
    current = base
    for part in parts:
        current = current / part
        if current.is_symlink():
            raise ValidationError(f"symlink asset is forbidden: {relative}")
    if not current.resolve(strict=True).is_relative_to(base):
        raise ValidationError(f"asset escapes evidence root: {relative}")
    if directory and not current.is_dir():
        raise ValidationError(f"expected directory: {relative}")
    if not directory and not current.is_file():
        raise ValidationError(f"expected file: {relative}")
    return current


def protocol_template() -> dict:
    return {
        "validation_schema_version": VERSION,
        "protocol_id": "P0_TARGET_VALIDATION_DRAFT",
        "status": "draft",
        "frozen_at_utc": None,
        "approved_by": None,
        "intended_use": "P0 physical geometric targets; intended scientific precision has not been approved.",
        "required_components": list(COMPONENTS),
        "planned_cells": [],
        "planned_targets": [],
        "minimum_independent_targets": None,
        "minimum_repeats_per_target_cell": None,
        "criteria": {component: {metric: {key: None for key in CRITERIA} for metric in METRICS}
                     for component in COMPONENTS},
    }


def validate_protocol(protocol: Any) -> dict:
    expected = set(protocol_template())
    p = exact_keys(protocol, expected, "protocol")
    if p["validation_schema_version"] != VERSION or p["status"] not in ("draft", "frozen"):
        raise ValidationError("unsupported validation protocol version or status")
    for key in ("protocol_id", "intended_use"):
        text(p[key], key)
    for key in ("minimum_independent_targets", "minimum_repeats_per_target_cell"):
        value = p[key]
        if value is not None and (type(value) is not int or not 2 <= value <= MAX_ROWS):
            raise ValidationError(f"{key}: expected integer >= 2 or null")
    if p["required_components"] != list(COMPONENTS):
        raise ValidationError("all three error components are required for this P0 protocol")
    if not isinstance(p["planned_cells"], list) or len(p["planned_cells"]) > 1000:
        raise ValidationError("planned_cells must be a list of at most 1000 cells")
    cells = set()
    for c in p["planned_cells"]:
        exact_keys(c, set(CELL_FIELDS), "planned cell")
        key = tuple(text(c[f], f) for f in CELL_FIELDS)
        if key in cells:
            raise ValidationError("duplicate planned cell")
        cells.add(key)
    if not isinstance(p["planned_targets"], list) or len(p["planned_targets"]) > 1000:
        raise ValidationError("planned_targets must be a list of at most 1000 independently identified objects")
    targets = set()
    for target in p["planned_targets"]:
        exact_keys(target, {"physical_target_id", "target_design_id", "reference_record_sha256", "planned_repeats_per_cell"}, "planned target")
        text(target["physical_target_id"], "planned physical_target_id")
        text(target["target_design_id"], "planned target_design_id")
        sha(target["reference_record_sha256"], "planned reference_record_sha256")
        repeats = target["planned_repeats_per_cell"]
        if type(repeats) is not int or not 2 <= repeats <= 999999:
            raise ValidationError("planned_repeats_per_cell must be an integer >= 2")
        if target["physical_target_id"] in targets:
            raise ValidationError("duplicate planned physical target")
        targets.add(target["physical_target_id"])
    exact_keys(p["criteria"], set(COMPONENTS), "criteria")
    for comp in COMPONENTS:
        exact_keys(p["criteria"][comp], set(METRICS), "component criteria")
        for metric in METRICS:
            rules = exact_keys(p["criteria"][comp][metric], set(CRITERIA), "metric criteria")
            for key, value in rules.items():
                number(value, f"criteria.{comp}.{metric}.{key}", nullable=True)
                if key == "max_noncomputable_rate" and value is not None and value > 1:
                    raise ValidationError("noncomputable rate limit must be between 0 and 1")
    if p["status"] == "frozen":
        utc(p["frozen_at_utc"], "frozen_at_utc")
        text(p["approved_by"], "approved_by")
        if not cells or not targets or any(p[k] is None for k in ("minimum_independent_targets", "minimum_repeats_per_target_cell")):
            raise ValidationError("frozen protocol requires planned cells, identified targets and minimum sample counts")
        if len(targets) < p["minimum_independent_targets"]:
            raise ValidationError("planned targets cannot be fewer than the independent target minimum")
        if any(target["planned_repeats_per_cell"] < p["minimum_repeats_per_target_cell"] for target in p["planned_targets"]):
            raise ValidationError("planned repetitions cannot be fewer than the valid repetition minimum")
        if sum(t["planned_repeats_per_cell"] for t in p["planned_targets"]) * len(cells) * len(COMPONENTS) * len(METRICS) > MAX_ROWS:
            raise ValidationError("planned dataset exceeds the supported observation row limit")
        if len({cell[-1] for cell in cells}) < 2:
            raise ValidationError("frozen P0 protocol requires at least two image positions")
        if any(value is None for comp in p["criteria"].values() for rules in comp.values() for value in rules.values()):
            raise ValidationError("frozen protocol cannot contain unset criteria")
    else:
        if p["frozen_at_utc"] is not None or p["approved_by"] is not None:
            raise ValidationError("draft protocol cannot claim a freeze timestamp or approval")
    return p


def read_observations(path: Path) -> list[dict]:
    raw = read_bytes(path)
    try:
        source = io.StringIO(raw.decode("utf-8-sig"), newline="")
        reader = csv.DictReader(source, strict=True)
        if reader.fieldnames != list(COLUMNS):
            raise ValidationError("observations CSV header must exactly match the template order")
        rows = []
        for index, row in enumerate(reader, 2):
            if len(rows) >= MAX_ROWS or None in row or None in row.values():
                raise ValidationError(f"CSV row {index}: too many rows or wrong column count")
            for field, value in row.items():
                if value.startswith("'") and len(value) > 1 and value[1] in "'=+-@":
                    row[field] = value = value[1:]
                text(value, f"row {index}.{field}", empty=True)
            for field in ("reference_value", "measured_value"):
                token = row[field]
                try:
                    row[field] = None if token == "" else float(token)
                except (ValueError, OverflowError) as exc:
                    raise ValidationError(f"row {index}.{field}: invalid numeric text") from exc
                number(row[field], field, positive=True, nullable=(field == "measured_value"))
            if not re.fullmatch(r"[1-9][0-9]{0,5}", row["repeat_index"]):
                raise ValidationError(f"CSV row {index}: repeat_index must be a positive integer")
            row["repeat_index"] = int(row["repeat_index"])
            rows.append(row)
    except (UnicodeError, csv.Error) as exc:
        raise ValidationError("invalid UTF-8 CSV") from exc
    return rows


def csv_bytes(rows: list[dict]) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=COLUMNS, lineterminator="\n", extrasaction="raise")
    writer.writeheader()
    for row in rows:
        rendered = {}
        for key in COLUMNS:
            value = "" if row[key] is None else row[key]
            if isinstance(value, str) and value.startswith(("'", "=", "+", "-", "@")):
                value = "'" + value
            rendered[key] = value
        writer.writerow(rendered)
    return buf.getvalue().encode("utf-8")
