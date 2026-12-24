"""Strict, offline JSON contracts for the Stage 01 measurement reference core.

The schema describes software inputs; a successful parse does not establish
physical planarity, correct calibration, specimen identity, or measurement
accuracy. Caller declarations are retained as declarations. The runtime uses
only Python's standard library.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any


SCHEMA_VERSION = "0.1.0"
MAX_JSON_BYTES = 16 * 1024 * 1024
MAX_JSON_DEPTH = 64
MAX_MASK_DIMENSION = 4096
MAX_MASK_CELLS = 1_048_576
MAX_COORDINATE_ABS = 1_000_000_000.0
ID_FIELDS = (
    "project_id", "plant_id", "sample_id", "image_id", "mask_id", "run_id",
)
METRIC_UNITS = {
    "projected_area_cm2": "cm2",
    "leaflet_length_mm": "mm",
    "leaflet_width_mm": "mm",
    "aspect_ratio": "1",
}
_REVIEW_STATUSES = ("unreviewed", "auto_accepted", "manual_confirmed")
_DATA_ORIGINS = ("synthetic", "user_supplied")
_SAMPLE_KINDS = ("tomato_leaflet", "geometry_target")
_HEX_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_CODE = re.compile(r"[A-Z][A-Z0-9_]*\Z")


class ContractError(ValueError):
    """An invalid interchange document, with a stable code and field path."""

    def __init__(self, code: str, message: str, path: str = "$") -> None:
        self.code = code
        self.message = message
        self.path = path
        super().__init__(f"{code} at {path}: {message}")

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message, "path": self.path}


def _object(
    value: Any, path: str, required: set[str], optional: set[str] | None = None,
) -> dict[str, Any]:
    if type(value) is not dict:
        raise ContractError("TYPE_MISMATCH", "Expected a JSON object.", path)
    if any(type(key) is not str for key in value):
        raise ContractError("TYPE_MISMATCH", "Object keys must be strings.", path)
    keys = set(value)
    missing = required - keys
    unknown = keys - required - (optional or set())
    if missing:
        raise ContractError("MISSING_FIELD", f"Missing fields: {', '.join(sorted(missing))}.", path)
    if unknown:
        raise ContractError("UNKNOWN_FIELD", f"Unknown fields: {', '.join(sorted(unknown))}.", path)
    return value


def _enum(value: Any, choices: tuple[str, ...], path: str, code: str = "INVALID_ENUM") -> str:
    if type(value) is not str or value not in choices:
        raise ContractError(code, f"Expected one of {', '.join(choices)}.", path)
    return value


def _text(value: Any, path: str, *, maximum: int = 4096, allow_empty: bool = False) -> str:
    if type(value) is not str or (not value and not allow_empty) or len(value) > maximum:
        raise ContractError("INVALID_STRING", f"Expected a string of length {'0' if allow_empty else '1'}..{maximum}.", path)
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ContractError("INVALID_UNICODE", "Unpaired Unicode surrogates are not accepted.", path) from exc
    return value


def _identifier(value: Any, path: str) -> str:
    value = _text(value, path, maximum=128)
    if value != value.strip() or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ContractError("INVALID_ID", "An ID cannot contain control characters or surrounding whitespace.", path)
    return value


def _number(value: Any, path: str, *, positive: bool = False) -> float:
    if type(value) not in (int, float):
        raise ContractError("INVALID_NUMBER", "Expected a finite number; booleans are not numbers.", path)
    try:
        number = float(value)
    except (ValueError, OverflowError) as exc:
        raise ContractError("NONFINITE_NUMBER", "Number is outside finite binary64 range.", path) from exc
    if not math.isfinite(number):
        raise ContractError("NONFINITE_NUMBER", "NaN and infinity are not accepted.", path)
    if positive and number <= 0.0:
        raise ContractError("NONPOSITIVE_NUMBER", "Expected a strictly positive finite number.", path)
    # JSON has no need for two encodings of zero in this coordinate convention.
    return 0.0 if number == 0.0 else number


def _boolean(value: Any, path: str, *, nullable: bool = False) -> bool | None:
    if nullable and value is None:
        return None
    if type(value) is not bool:
        raise ContractError("TYPE_MISMATCH", "Expected a boolean" + (" or null." if nullable else "."), path)
    return value


def _point(value: Any, path: str) -> list[float]:
    if type(value) is not list or len(value) != 2:
        raise ContractError("INVALID_POINT", "Expected [x, y].", path)
    point = [_number(value[0], path + "[0]"), _number(value[1], path + "[1]")]
    if max(abs(n) for n in point) > MAX_COORDINATE_ABS:
        raise ContractError("COORDINATE_RANGE", "Coordinate exceeds the numerical resource bound.", path)
    return point


def _nonnegative_integer(value: Any, path: str) -> int:
    if type(value) is not int or value < 0:
        raise ContractError("INVALID_INTEGER", "Expected a nonnegative integer; booleans are not integers.", path)
    return value


def _nullable_positive(value: Any, path: str) -> float | None:
    return None if value is None else _number(value, path, positive=True)


def _mask(value: Any) -> dict[str, Any]:
    path = "$.mask"
    value = _object(value, path, {"encoding", "coordinate_system", "rows"})
    _enum(value["encoding"], ("binary_rows",), path + ".encoding", "UNSUPPORTED_ENCODING")
    _enum(value["coordinate_system"], ("pixel_edges_xy",), path + ".coordinate_system", "COORDINATE_SYSTEM")
    rows = value["rows"]
    if type(rows) is not list or not rows:
        raise ContractError("INVALID_MASK", "Expected a nonempty list of binary row strings.", path + ".rows")
    if len(rows) > MAX_MASK_DIMENSION:
        raise ContractError("RESOURCE_LIMIT", "Mask height exceeds the Stage 01 resource bound.", path + ".rows")
    if type(rows[0]) is not str or not rows[0]:
        raise ContractError("INVALID_MASK", "Mask rows must be nonempty strings.", path + ".rows[0]")
    width = len(rows[0])
    if width > MAX_MASK_DIMENSION or width * len(rows) > MAX_MASK_CELLS:
        raise ContractError("RESOURCE_LIMIT", "Mask width or cell count exceeds the Stage 01 resource bound.", path + ".rows")
    for row_index, row in enumerate(rows):
        row_path = path + f".rows[{row_index}]"
        if type(row) is not str or len(row) != width:
            raise ContractError("INVALID_MASK", "All binary row strings must have equal nonzero length.", row_path)
        if any(ch not in "01" for ch in row):
            raise ContractError("INVALID_MASK", "Mask accepts only the characters 0 and 1.", row_path)
    return {"encoding": "binary_rows", "coordinate_system": "pixel_edges_xy", "rows": list(rows)}


def _calibration(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    path = "$.calibration"
    if type(value) is not dict:
        raise ContractError("TYPE_MISMATCH", "Calibration must be an object or null.", path)
    common = {"calibration_id", "method", "unit", "coordinate_system", "geometry_status"}
    if "method" not in value:
        raise ContractError("MISSING_FIELD", "Calibration method is required.", path)
    method = _enum(value["method"], ("uniform_scale", "manual_line"), path + ".method")
    if method == "uniform_scale":
        _object(value, path, common | {"mm_per_pixel"})
    else:
        _object(value, path, common | {"start_xy", "end_xy", "reference_length"}, {"mm_per_pixel"})
    normalized: dict[str, Any] = {
        "calibration_id": _identifier(value["calibration_id"], path + ".calibration_id"),
        "method": method,
        "unit": _enum(value["unit"], ("mm",), path + ".unit", "UNIT_MISMATCH"),
        "coordinate_system": _enum(value["coordinate_system"], ("pixel_edges_xy",), path + ".coordinate_system", "COORDINATE_SYSTEM"),
        "geometry_status": _enum(value["geometry_status"], ("uniform_planar", "unverified"), path + ".geometry_status"),
    }
    if method == "uniform_scale":
        normalized["mm_per_pixel"] = _number(value["mm_per_pixel"], path + ".mm_per_pixel", positive=True)
        return normalized
    start = _point(value["start_xy"], path + ".start_xy")
    end = _point(value["end_xy"], path + ".end_xy")
    length = _number(value["reference_length"], path + ".reference_length", positive=True)
    pixel_length = math.hypot(end[0] - start[0], end[1] - start[1])
    if pixel_length == 0.0:
        raise ContractError("DEGENERATE_CALIBRATION", "Calibration endpoints must be distinct.", path)
    scale = _number(length / pixel_length, path + ".mm_per_pixel", positive=True)
    if "mm_per_pixel" in value:
        supplied = _number(value["mm_per_pixel"], path + ".mm_per_pixel", positive=True)
        if not math.isclose(scale, supplied, rel_tol=1e-12, abs_tol=0.0):
            raise ContractError("CALIBRATION_CONFLICT", "Supplied scale disagrees with the reference line.", path + ".mm_per_pixel")
    normalized.update(start_xy=start, end_xy=end, reference_length=length, mm_per_pixel=scale)
    return normalized


def parse_request(payload: Any) -> dict[str, Any]:
    """Validate and copy a request, normalizing numeric values to binary64.

    All documented keys are preserved; unknown keys are rejected. A
    ``manual_line`` calibration gains its derived ``mm_per_pixel`` field.
    The caller's object is never mutated. Null calibration/landmarks and an
    all-background mask are accepted here, so the measurement layer can return
    traceable domain refusal records rather than silently omitting a sample.
    """
    required = set(ID_FIELDS) | {
        "schema_version", "parent_run_id", "data_origin", "sample_kind", "mask",
        "calibration", "landmarks", "context",
    }
    source = _object(payload, "$", required)
    _enum(source["schema_version"], (SCHEMA_VERSION,), "$.schema_version", "UNSUPPORTED_SCHEMA")
    normalized: dict[str, Any] = {"schema_version": SCHEMA_VERSION}
    for key in ID_FIELDS:
        normalized[key] = _identifier(source[key], "$." + key)
    parent_id = source["parent_run_id"]
    normalized["parent_run_id"] = None if parent_id is None else _identifier(parent_id, "$.parent_run_id")
    if normalized["parent_run_id"] == normalized["run_id"]:
        raise ContractError("SELF_PARENT_RUN", "A run cannot be its own parent.", "$.parent_run_id")
    normalized["data_origin"] = _enum(source["data_origin"], _DATA_ORIGINS, "$.data_origin")
    normalized["sample_kind"] = _enum(source["sample_kind"], _SAMPLE_KINDS, "$.sample_kind")
    normalized["mask"] = _mask(source["mask"])
    normalized["calibration"] = _calibration(source["calibration"])
    landmarks = source["landmarks"]
    if landmarks is None:
        normalized["landmarks"] = None
    else:
        landmarks = _object(landmarks, "$.landmarks", {"base_xy", "tip_xy", "confirmed"})
        normalized["landmarks"] = {
            "base_xy": _point(landmarks["base_xy"], "$.landmarks.base_xy"),
            "tip_xy": _point(landmarks["tip_xy"], "$.landmarks.tip_xy"),
            "confirmed": _boolean(landmarks["confirmed"], "$.landmarks.confirmed"),
        }
    nullable_flags = ("planar_confirmed", "petiole_excluded", "obstruction_present", "clipped", "severe_curl")
    context = _object(source["context"], "$.context", set(nullable_flags) | {"mask_reviewed", "holes_reviewed", "review_status"})
    normalized["context"] = {key: _boolean(context[key], "$.context." + key, nullable=True) for key in nullable_flags}
    normalized["context"].update(
        mask_reviewed=_boolean(context["mask_reviewed"], "$.context.mask_reviewed"),
        holes_reviewed=_boolean(context["holes_reviewed"], "$.context.holes_reviewed"),
        review_status=_enum(context["review_status"], _REVIEW_STATUSES, "$.context.review_status"),
    )
    return normalized


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ContractError("DUPLICATE_JSON_KEY", f"Duplicate JSON key: {key!r}.")
        result[key] = value
    return result


def _reject_json_constant(token: str) -> None:
    raise ContractError("NONFINITE_NUMBER", f"Nonstandard JSON number {token!r} is forbidden.")


def _check_json_depth(text: str) -> None:
    # Bound nesting before json.loads allocates nested containers. Brackets in
    # quoted strings are ordinary characters and must not count as containers.
    depth = 0
    quoted = False
    escaped = False
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
            if depth > MAX_JSON_DEPTH:
                raise ContractError("RESOURCE_LIMIT", f"JSON nesting exceeds {MAX_JSON_DEPTH} containers.")
        elif char in "]}":
            depth -= 1
    # Balanced syntax itself is checked by json.loads below.


def loads_request(raw: bytes | str) -> dict[str, Any]:
    """Parse one already-read request, allowing its exact bytes to be archived.

    UTF-8, maximum byte size, duplicate keys and nonfinite JSON extensions are
    checked before semantic validation. Strings use their UTF-8 byte length.
    """
    if type(raw) not in (bytes, str):
        raise ContractError("TYPE_MISMATCH", "Request must be UTF-8 bytes or text.")
    if len(raw) > MAX_JSON_BYTES:
        raise ContractError("RESOURCE_LIMIT", f"Request exceeds {MAX_JSON_BYTES} bytes.")
    if type(raw) is bytes:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ContractError("INVALID_ENCODING", "Request must be UTF-8.") from exc
    else:
        try:
            byte_count = len(raw.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise ContractError("INVALID_UNICODE", "Unpaired Unicode surrogates are not accepted.") from exc
        if byte_count > MAX_JSON_BYTES:
            raise ContractError("RESOURCE_LIMIT", f"Request exceeds {MAX_JSON_BYTES} bytes.")
        text = raw
    _check_json_depth(text)
    try:
        payload = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, RecursionError, ValueError) as exc:
        if isinstance(exc, ContractError):
            raise
        raise ContractError("INVALID_JSON", "Request is not a valid bounded JSON document.") from exc
    return parse_request(payload)


def load_request(path: str | Path) -> dict[str, Any]:
    """Read a size-limited UTF-8 JSON request without permissive extensions."""
    with Path(path).open("rb") as stream:
        raw = stream.read(MAX_JSON_BYTES + 1)
    return loads_request(raw)


def canonical_json_bytes(payload: Any) -> bytes:
    """Deterministic UTF-8 serialization; rejects nonfinite values.

    This is this project's serialization profile, not a claim of implementing
    an external JSON canonicalization standard. No normalization of arbitrary
    numeric inputs is implicit: use ``parse_request`` for requests first.
    """
    try:
        _finite_json(payload)
        return json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    except (ValueError, TypeError, UnicodeEncodeError, RecursionError, OverflowError) as exc:
        raise ContractError("INVALID_JSON_VALUE", "Document is not finite serializable UTF-8 JSON.") from exc


def request_sha256(payload: Any) -> str:
    """SHA-256 of the normalized request under the local serialization profile."""
    return hashlib.sha256(canonical_json_bytes(parse_request(payload))).hexdigest()


def mask_sha256(rows: list[str]) -> str:
    """SHA-256 of binary rows joined with LF and one final LF, ASCII encoded."""
    return hashlib.sha256(("\n".join(rows) + "\n").encode("ascii")).hexdigest()


def _sha256(value: Any, path: str) -> str:
    if type(value) is not str or not _HEX_SHA256.fullmatch(value):
        raise ContractError("INVALID_HASH", "Expected a lowercase hexadecimal SHA-256 digest.", path)
    return value


def _reason_codes(value: Any, path: str) -> list[str]:
    if type(value) is not list or any(type(v) is not str or not _CODE.fullmatch(v) for v in value):
        raise ContractError("INVALID_REASON_CODES", "Expected a list of uppercase machine-readable reason codes.", path)
    if len(value) != len(set(value)):
        raise ContractError("DUPLICATE_REASON", "Reason codes must be unique.", path)
    return list(value)


def _finite_json(value: Any, path: str = "$") -> None:
    """Validate arbitrary diagnostics as actual JSON, preserving every key."""
    if value is None or type(value) in (bool, str):
        if type(value) is str:
            _text(value, path, maximum=65_536, allow_empty=True)
        return
    if type(value) in (int, float):
        _number(value, path)
        return
    if type(value) is list:
        for index, item in enumerate(value):
            _finite_json(item, path + f"[{index}]")
        return
    if type(value) is dict and all(type(key) is str for key in value):
        for key, item in value.items():
            _text(key, path, maximum=256, allow_empty=True)
            _finite_json(item, path + "." + key)
        return
    raise ContractError("INVALID_JSON_VALUE", "Expected a finite JSON value.", path)


def validate_result(payload: Any) -> None:
    """Validate the Stage 01 result shape and critical cross-field invariants.

    This verifies record consistency, not measurement accuracy. A result must
    remain exploratory C and ineligible for formal statistics in this stage.
    Returns None on success; raises ContractError on an inconsistency.
    """
    required = set(ID_FIELDS) | {
        "schema_version", "software_version", "algorithm_version", "measurement_contract_version",
        "computed_at_utc", "parent_run_id", "data_origin", "sample_kind", "status", "evidence_grade",
        "formal_statistics_eligible", "review_status", "metrics", "issues", "geometry",
        "derived_scale_mm_per_pixel", "input", "provenance",
    }
    source = _object(payload, "$", required)
    _enum(source["schema_version"], (SCHEMA_VERSION,), "$.schema_version", "UNSUPPORTED_SCHEMA")
    _enum(source["measurement_contract_version"], ("0.1.0",), "$.measurement_contract_version", "UNSUPPORTED_CONTRACT")
    _enum(source["software_version"], ("0.1.1",), "$.software_version", "UNSUPPORTED_SOFTWARE_VERSION")
    _enum(source["algorithm_version"], ("pixel-cell-chord-1",), "$.algorithm_version", "UNSUPPORTED_ALGORITHM_VERSION")
    timestamp = _text(source["computed_at_utc"], "$.computed_at_utc", maximum=64)
    # Parse, do not merely match an ISO-looking string such as February 30.
    from datetime import datetime
    try:
        parsed_time = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ContractError("INVALID_TIMESTAMP", "Expected an ISO-8601 UTC timestamp.", "$.computed_at_utc") from exc
    if parsed_time.tzinfo is None or parsed_time.utcoffset().total_seconds() != 0.0:
        raise ContractError("INVALID_TIMESTAMP", "Result timestamp must explicitly be UTC.", "$.computed_at_utc")
    request = parse_request(source["input"])
    if canonical_json_bytes(request) != canonical_json_bytes(source["input"]):
        raise ContractError("INPUT_NOT_NORMALIZED", "Embedded input must be the normalized request.", "$.input")
    for key in ID_FIELDS + ("parent_run_id", "data_origin", "sample_kind"):
        if source[key] != request[key] or type(source[key]) is not type(request[key]):
            raise ContractError("PROVENANCE_MISMATCH", "Result identity disagrees with embedded input.", "$." + key)
    status = _enum(source["status"], ("COMPUTABLE", "NEEDS_REVIEW", "NOT_COMPUTABLE"), "$.status")
    if source["evidence_grade"] != "C":
        raise ContractError("EVIDENCE_PROMOTION", "Stage 01 results must remain exploratory C.", "$.evidence_grade")
    if source["formal_statistics_eligible"] is not False:
        raise ContractError("EVIDENCE_PROMOTION", "Stage 01 is ineligible for formal research statistics.", "$.formal_statistics_eligible")
    if source["review_status"] != request["context"]["review_status"]:
        raise ContractError("PROVENANCE_MISMATCH", "Review status disagrees with embedded input.", "$.review_status")
    _enum(source["review_status"], _REVIEW_STATUSES, "$.review_status")
    metrics = _object(source["metrics"], "$.metrics", set(METRIC_UNITS))
    present = 0
    for key, unit in METRIC_UNITS.items():
        path = "$.metrics." + key
        item = _object(metrics[key], path, {"value", "unit", "status", "reason_codes"})
        _enum(item["unit"], (unit,), path + ".unit", "UNIT_MISMATCH")
        reasons = _reason_codes(item["reason_codes"], path + ".reason_codes")
        if item["value"] is None:
            if item["status"] != "missing" or not reasons:
                raise ContractError("MISSING_VALUE_REASON", "Null values require missing status and at least one reason.", path)
        else:
            _number(item["value"], path + ".value", positive=True)
            if item["status"] != "computed_candidate" or reasons:
                raise ContractError("METRIC_STATE_MISMATCH", "A computed candidate must have no missing-value reasons.", path)
            present += 1
    if status == "COMPUTABLE" and present != len(METRIC_UNITS):
        raise ContractError("STATUS_MISMATCH", "COMPUTABLE requires all four candidate values.", "$.status")
    if status == "NOT_COMPUTABLE" and present != 0:
        raise ContractError("STATUS_MISMATCH", "NOT_COMPUTABLE cannot contain candidate values.", "$.status")
    issues = source["issues"]
    if type(issues) is not list:
        raise ContractError("TYPE_MISMATCH", "Issues must be a list.", "$.issues")
    actionable = 0
    for index, item in enumerate(issues):
        path = "$.issues" + f"[{index}]"
        item = _object(item, path, {"code", "severity", "message", "metrics"})
        _reason_codes([item["code"]], path + ".code")
        severity = _enum(item["severity"], ("error", "review", "info"), path + ".severity")
        _text(item["message"], path + ".message")
        if type(item["metrics"]) is not list or any(type(key) is not str or key not in METRIC_UNITS for key in item["metrics"]):
            raise ContractError("INVALID_METRIC_REFERENCE", "Issue metrics must reference defined metric keys.", path + ".metrics")
        if len(item["metrics"]) != len(set(item["metrics"])):
            raise ContractError("INVALID_METRIC_REFERENCE", "Issue metric references must be unique.", path + ".metrics")
        actionable += severity in ("error", "review")
    if status == "COMPUTABLE" and actionable:
        raise ContractError("STATUS_MISMATCH", "COMPUTABLE cannot have error or review issues.", "$.issues")
    if status in ("NEEDS_REVIEW", "NOT_COMPUTABLE") and not actionable:
        raise ContractError("STATUS_MISMATCH", "Review/refusal status needs an actionable issue.", "$.issues")
    geometry = _object(source["geometry"], "$.geometry", {
        "foreground_pixels", "component_count", "hole_count", "touches_border", "length_px", "width_px", "width_chord",
    })
    for key in ("foreground_pixels", "component_count", "hole_count"):
        _nonnegative_integer(geometry[key], "$.geometry." + key)
    foreground = sum(row.count("1") for row in request["mask"]["rows"])
    if geometry["foreground_pixels"] != foreground:
        raise ContractError("GEOMETRY_MISMATCH", "Foreground count disagrees with the embedded mask.", "$.geometry.foreground_pixels")
    _boolean(geometry["touches_border"], "$.geometry.touches_border")
    _nullable_positive(geometry["length_px"], "$.geometry.length_px")
    _nullable_positive(geometry["width_px"], "$.geometry.width_px")
    chord = geometry["width_chord"]
    if chord is not None:
        chord = _object(chord, "$.geometry.width_chord", {
            "width_px", "chord_start_xy", "chord_end_xy", "axis_position_px", "support_kind", "diagnostics",
        })
        _number(chord["width_px"], "$.geometry.width_chord.width_px", positive=True)
        start = _point(chord["chord_start_xy"], "$.geometry.width_chord.chord_start_xy")
        end = _point(chord["chord_end_xy"], "$.geometry.width_chord.chord_end_xy")
        _number(chord["axis_position_px"], "$.geometry.width_chord.axis_position_px")
        _enum(chord["support_kind"], ("attained", "one_sided_limit"), "$.geometry.width_chord.support_kind")
        if type(chord["diagnostics"]) is not dict:
            raise ContractError("TYPE_MISMATCH", "Chord diagnostics must be a JSON object.", "$.geometry.width_chord.diagnostics")
        _finite_json(chord["diagnostics"], "$.geometry.width_chord.diagnostics")
        chord_length = math.hypot(end[0] - start[0], end[1] - start[1])
        if geometry["width_px"] is None or not math.isclose(chord["width_px"], geometry["width_px"], rel_tol=1e-10, abs_tol=1e-10):
            raise ContractError("GEOMETRY_MISMATCH", "Chord width disagrees with width_px.", "$.geometry.width_chord.width_px")
        if not math.isclose(chord_length, chord["width_px"], rel_tol=1e-10, abs_tol=1e-10):
            raise ContractError("GEOMETRY_MISMATCH", "Chord endpoint distance disagrees with width.", "$.geometry.width_chord")
    elif geometry["width_px"] is not None:
        raise ContractError("GEOMETRY_MISMATCH", "A computed width requires its reproducible chord.", "$.geometry.width_chord")
    scale = _nullable_positive(source["derived_scale_mm_per_pixel"], "$.derived_scale_mm_per_pixel")
    calibration = request["calibration"]
    expected_scale = None if calibration is None else calibration["mm_per_pixel"]
    if (scale is None) != (expected_scale is None) or scale != expected_scale:
        raise ContractError("CALIBRATION_CONFLICT", "Result scale differs from embedded calibration.", "$.derived_scale_mm_per_pixel")
    if any(metrics[k]["value"] is not None for k in METRIC_UNITS if k != "aspect_ratio") and scale is None:
        raise ContractError("CALIBRATION_CONFLICT", "Physical units require a valid scale.", "$.derived_scale_mm_per_pixel")
    if scale is not None:
        area_value = metrics["projected_area_cm2"]["value"]
        if area_value is not None:
            try:
                expected_area = foreground * (scale / 10.0) ** 2
            except OverflowError as exc:
                raise ContractError("METRIC_RELATION_MISMATCH", "Area cannot be represented with this scale.", "$.metrics.projected_area_cm2") from exc
            if not math.isfinite(expected_area) or expected_area <= 0.0 or not math.isclose(area_value, expected_area, rel_tol=1e-12, abs_tol=0.0):
                raise ContractError("METRIC_RELATION_MISMATCH", "Area disagrees with this mask and scale.", "$.metrics.projected_area_cm2")
        for metric_key, pixel_key in (("leaflet_length_mm", "length_px"), ("leaflet_width_mm", "width_px")):
            value = metrics[metric_key]["value"]
            px_value = geometry[pixel_key]
            if value is not None and (px_value is None or not math.isclose(value, px_value * scale, rel_tol=1e-12, abs_tol=0.0)):
                raise ContractError("METRIC_RELATION_MISMATCH", "Physical metric disagrees with its pixel value and scale.", "$.metrics." + metric_key)
    ratio = metrics["aspect_ratio"]["value"]
    length = metrics["leaflet_length_mm"]["value"]
    width = metrics["leaflet_width_mm"]["value"]
    if ratio is not None:
        if length is None or width is None or not math.isclose(ratio, length / width, rel_tol=1e-12, abs_tol=0.0):
            raise ContractError("METRIC_RELATION_MISMATCH", "Aspect ratio requires the unrounded length/width of this run.", "$.metrics.aspect_ratio")
    provenance = _object(source["provenance"], "$.provenance", {
        "input_sha256", "mask_sha256", "input_is_normalized", "calibration_id",
    })
    if provenance["input_is_normalized"] is not True:
        raise ContractError("PROVENANCE_MISMATCH", "Stage 01 input hash must use the documented normalized request.", "$.provenance.input_is_normalized")
    if _sha256(provenance["input_sha256"], "$.provenance.input_sha256") != request_sha256(request):
        raise ContractError("HASH_MISMATCH", "Embedded input digest does not match.", "$.provenance.input_sha256")
    if _sha256(provenance["mask_sha256"], "$.provenance.mask_sha256") != mask_sha256(request["mask"]["rows"]):
        raise ContractError("HASH_MISMATCH", "Mask digest does not match.", "$.provenance.mask_sha256")
    expected_id = None if calibration is None else calibration["calibration_id"]
    if provenance["calibration_id"] != expected_id:
        raise ContractError("PROVENANCE_MISMATCH", "Calibration ID disagrees with embedded input.", "$.provenance.calibration_id")
    canonical_json_bytes(payload)
