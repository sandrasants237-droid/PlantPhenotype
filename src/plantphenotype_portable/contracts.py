"""Bounded exact-shape portable contracts. These are software evidence only."""
from __future__ import annotations

from datetime import datetime, timedelta
from hashlib import sha256
import json
import math
import re

from plantphenotype.contracts import parse_request, canonical_json_bytes

VERSION = "0.8.0"
FORMAT = "plantphenotype-measurement-portable"
MAX_MEMBER_BYTES = 32 * 1024 * 1024
MAX_JSON_BYTES = 16 * 1024 * 1024
MAX_ARCHIVE_BYTES = 128 * 1024 * 1024
MAX_MEMBERS = 64
ABS_TOLERANCE = 1e-9
REL_TOLERANCE = 1e-10
IDENTIFIERS = ("project_id", "plant_id", "sample_id", "image_id", "mask_id", "run_id", "parent_run_id")
STATUSES = ("COMPUTABLE", "NEEDS_REVIEW", "NOT_COMPUTABLE")


class PortableError(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(f"{code}: {message}")


def fail(code, message):
    raise PortableError(code, message)


def keys(value, expected, field):
    if type(value) is not dict or set(value) != set(expected.split() if isinstance(expected, str) else expected):
        fail("PORTABLE_FIELDS", f"Unexpected, missing, or non-object fields: {field}")
    return value


def text(value, field, maximum=4096, empty=False):
    if type(value) is not str or len(value) > maximum or (not value and not empty):
        fail("PORTABLE_TEXT", f"Invalid text: {field}")
    try:
        value.encode("utf-8", "strict")
    except UnicodeError as exc:
        raise PortableError("PORTABLE_UNICODE", f"Invalid Unicode: {field}") from exc
    return value


def integer(value, field, low=0, high=16384):
    if type(value) is not int or not low <= value <= high:
        fail("PORTABLE_INTEGER", f"Invalid integer: {field}")
    return value


def timestamp(value, field, empty=False, utc=False):
    text(value, field, 64, empty=empty)
    if empty and value == "":
        return value
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PortableError("PORTABLE_TIME", f"Invalid ISO timestamp: {field}") from exc
    if parsed.tzinfo is None or (utc and parsed.utcoffset() != timedelta()):
        fail("PORTABLE_TIME", f"Explicit {'UTC ' if utc else ''}timezone required: {field}")
    return value


def _finite(value, depth=0):
    if depth > 32:
        fail("PORTABLE_RESOURCE", "JSON nesting exceeds 32")
    if value is None or type(value) is bool:
        return
    if type(value) in (int, float):
        try:
            valid = math.isfinite(value)
        except OverflowError:
            valid = False
        if not valid:
            fail("PORTABLE_NONFINITE", "JSON contains non-finite or oversized number")
    elif type(value) is str:
        text(value, "JSON string", 1_048_576, empty=True)
    elif type(value) is list:
        if len(value) > 1_048_576:
            fail("PORTABLE_RESOURCE", "JSON array too large")
        for item in value:
            _finite(item, depth + 1)
    elif type(value) is dict:
        if len(value) > 65536:
            fail("PORTABLE_RESOURCE", "JSON object too large")
        for key, item in value.items():
            text(key, "JSON key", 256)
            _finite(item, depth + 1)
    else:
        fail("PORTABLE_JSON", "Value is not a JSON value")


def json_bytes(value):
    _finite(value)
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_JSON_BYTES:
        fail("PORTABLE_RESOURCE", "JSON document exceeds 16 MiB")
    return raw


def loads(raw):
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_JSON_BYTES:
        fail("PORTABLE_RESOURCE", "JSON must be 1..16 MiB of bytes")
    try:
        source = raw.decode("utf-8", "strict")
    except UnicodeError as exc:
        raise PortableError("PORTABLE_UNICODE", "JSON is not UTF-8") from exc
    depth = 0
    quoted = escaped = False
    for char in source:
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
            if depth > 32:
                fail("PORTABLE_RESOURCE", "JSON nesting exceeds 32")
        elif char in "]}":
            depth -= 1
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                fail("PORTABLE_DUPLICATE_KEY", f"Duplicate JSON field: {key}")
            result[key] = value
        return result
    try:
        value = json.loads(source, object_pairs_hook=unique,
                           parse_constant=lambda token: fail("PORTABLE_NONFINITE", token))
    except (ValueError, RecursionError) as exc:
        if isinstance(exc, PortableError):
            raise
        raise PortableError("PORTABLE_JSON", "Invalid JSON") from exc
    _finite(value)
    return value


def safe_path(name):
    text(name, "archive path", 240)
    if (name.startswith("/") or "\\" in name or ":" in name
            or any(ord(c) < 32 or ord(c) >= 127 for c in name)):
        fail("PORTABLE_PATH", "Only relative ASCII forward-slash paths are accepted")
    for part in name.split("/"):
        if (not part or part in (".", "..") or part.rstrip(" .") != part
                or any(c in '<>"|?*' for c in part)
                or part.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(10)), *(f"LPT{i}" for i in range(10))}):
            fail("PORTABLE_PATH", "Unsafe or Windows-reserved archive path")
    return name


def digest_members(members):
    """Independent of ZIP timestamps and JSON reserialisation; binds exact bytes."""
    listing = "".join(f"{sha256(data).hexdigest()} {len(data)} {path}\n"
                      for path, data in sorted(members.items()))
    return sha256(listing.encode("ascii")).hexdigest()


def metadata(value, request):
    keys(value, "schema_version created_at_utc producer sample source_frame auto_mask mask_edits pipeline review evidence_grade formal_statistics_eligible", "measurement")
    if value["schema_version"] != VERSION:
        fail("PORTABLE_VERSION", "Unsupported measurement schema")
    if value["evidence_grade"] != "C" or value["formal_statistics_eligible"] is not False:
        fail("PORTABLE_EVIDENCE", "Portable measurements remain C and ineligible for formal statistics")
    timestamp(value["created_at_utc"], "created_at_utc", utc=True)
    producer = keys(value["producer"], "platform implementation version", "producer")
    if producer["platform"] not in ("python", "android", "host_jvm"):
        fail("PORTABLE_PRODUCER", "Unknown producer platform")
    text(producer["implementation"], "producer.implementation", 128)
    if producer["version"] != VERSION:
        fail("PORTABLE_VERSION", "Unknown portable producer version")
    sample = keys(value["sample"], "group sampled_at time_zone technical_index", "sample")
    text(sample["group"], "sample.group", 256, empty=True)
    timestamp(sample["sampled_at"], "sample.sampled_at", empty=True)
    text(sample["time_zone"], "sample.time_zone", 128)
    integer(sample["technical_index"], "sample.technical_index", 1, 1_000_000)
    frame = keys(value["source_frame"], "encoded_width encoded_height exif_orientation crop coordinate_system resampling_applied", "source_frame")
    w = integer(frame["encoded_width"], "encoded_width", 1)
    h = integer(frame["encoded_height"], "encoded_height", 1)
    if w * h > 24_000_000:
        fail("PORTABLE_RESOURCE", "Original image exceeds 24 million pixels")
    orientation = integer(frame["exif_orientation"], "exif_orientation", 1, 8)
    if orientation >= 5:
        w, h = h, w
    crop = keys(frame["crop"], "left top width height", "crop")
    for k in crop:
        integer(crop[k], "crop." + k, 1 if k in ("width", "height") else 0)
    if crop["left"] + crop["width"] > w or crop["top"] + crop["height"] > h:
        fail("PORTABLE_CROP", "Crop exceeds EXIF-oriented image")
    rows = request["mask"]["rows"]
    if crop["width"] != len(rows[0]) or crop["height"] != len(rows):
        fail("PORTABLE_CROP", "Core mask and crop dimensions differ")
    if frame["coordinate_system"] != "analysis_pixel_edges_xy" or frame["resampling_applied"] is not False:
        fail("PORTABLE_TRANSFORM", "Only EXIF orientation plus integer crop without resampling supported")
    auto_request = dict(request, mask=value["auto_mask"])
    normalized_auto = parse_request(auto_request)["mask"]
    if len(normalized_auto["rows"]) != len(rows) or len(normalized_auto["rows"][0]) != len(rows[0]):
        fail("PORTABLE_MASK", "Auto and final mask dimensions differ")
    if type(value["mask_edits"]) is not list or len(value["mask_edits"]) > 128:
        fail("PORTABLE_EDITS", "At most 128 effective mask edits accepted")
    pipeline = keys(value["pipeline"], "algorithm_version parameters quality_issues status", "pipeline")
    text(pipeline["algorithm_version"], "pipeline.algorithm_version", 128)
    if type(pipeline["parameters"]) is not dict or type(pipeline["quality_issues"]) is not list or len(pipeline["quality_issues"]) > 256:
        fail("PORTABLE_PIPELINE", "Invalid pipeline parameters or QC issues")
    seen = set()
    for issue in pipeline["quality_issues"]:
        keys(issue, "code severity message", "pipeline.quality_issue")
        if (type(issue["code"]) is not str or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", issue["code"])
                or issue["code"] in seen or issue["severity"] not in ("info", "review", "error")):
            fail("PORTABLE_PIPELINE", "Invalid or duplicate QC issue")
        seen.add(issue["code"])
        text(issue["message"], "issue.message")
    if pipeline["status"] not in STATUSES:
        fail("PORTABLE_STATUS", "Unknown pipeline status")
    review = keys(value["review"], "decision note base_run_id", "review")
    if review["decision"] not in ("candidate", "confirmed", "revised"):
        fail("PORTABLE_REVIEW", "Unknown review decision")
    text(review["note"], "review.note", empty=True)
    if review["base_run_id"] != request["parent_run_id"]:
        fail("PORTABLE_PARENT", "Review parent and request parent disagree")
    if review["decision"] in ("confirmed", "revised") and request["context"]["review_status"] != "manual_confirmed":
        fail("PORTABLE_REVIEW", "Confirmed review requires manual_confirmed core context")
    return value


def close_number(a, b, path):
    if type(a) not in (int, float) or type(b) not in (int, float) or not math.isfinite(a) or not math.isfinite(b):
        fail("PORTABLE_NUMERICAL", "Non-numeric comparison at " + path)
    if abs(a - b) > ABS_TOLERANCE + REL_TOLERANCE * max(abs(a), abs(b)):
        fail("PORTABLE_CORE_MISMATCH", f"Cross-runtime difference exceeds frozen software tolerance: {path}")


def same_structure(a, b, path):
    if a is None or b is None or type(a) is bool or type(b) is bool or isinstance(a, str) or isinstance(b, str):
        if type(a) is not type(b) or a != b:
            fail("PORTABLE_CORE_MISMATCH", "Different value at " + path)
    elif type(b) in (int, float):
        close_number(a, b, path)
    elif isinstance(b, list):
        if not isinstance(a, list) or len(a) != len(b):
            fail("PORTABLE_CORE_MISMATCH", "Different list at " + path)
        for i, (x, y) in enumerate(zip(a, b)):
            same_structure(x, y, path + f"[{i}]")
    elif isinstance(b, dict):
        if not isinstance(a, dict) or set(a) != set(b):
            fail("PORTABLE_CORE_MISMATCH", "Different object fields at " + path)
        for key in b:
            same_structure(a[key], b[key], path + "." + key)
    else:
        fail("PORTABLE_CORE_MISMATCH", "Unexpected value at " + path)


def compare_core(report, expected, request):
    if type(report) is not dict:
        fail("PORTABLE_REPORT", "Producer report must be an object")
    if report.get("implementation") == "java-measurement-core":
        if report.get("implementation_version") != VERSION:
            fail("PORTABLE_VERSION", "Unknown Java kernel implementation")
        keys(report, "schema_version measurement_contract_version algorithm_version implementation implementation_version computed_at_utc project_id plant_id sample_id image_id mask_id run_id parent_run_id data_origin sample_kind status evidence_grade formal_statistics_eligible review_status metrics issues geometry derived_scale_mm_per_pixel input", "java core report")
        timestamp(report["computed_at_utc"], "core.computed_at_utc", utc=True)
    else:
        from plantphenotype.contracts import validate_result
        validate_result(report)
    for key in ("schema_version", "measurement_contract_version", "algorithm_version", *IDENTIFIERS,
                "data_origin", "sample_kind", "status", "evidence_grade", "formal_statistics_eligible", "review_status"):
        if key not in report or type(report[key]) is not type(expected[key]) or report[key] != expected[key]:
            fail("PORTABLE_CORE_MISMATCH", "Producer identity/state differs: " + key)
    if canonical_json_bytes(parse_request(report.get("input"))) != canonical_json_bytes(request):
        fail("PORTABLE_CORE_MISMATCH", "Producer input differs from preserved request")
    same_structure(report.get("metrics"), expected["metrics"], "metrics")
    same_structure(report.get("derived_scale_mm_per_pixel"), expected["derived_scale_mm_per_pixel"], "scale")
    geometry = report.get("geometry")
    if not isinstance(geometry, dict) or set(geometry) != set(expected["geometry"]):
        fail("PORTABLE_CORE_MISMATCH", "Geometry field set differs")
    for key in ("foreground_pixels", "component_count", "hole_count", "touches_border"):
        if type(geometry[key]) is not type(expected["geometry"][key]) or geometry[key] != expected["geometry"][key]:
            fail("PORTABLE_CORE_MISMATCH", "Discrete geometry differs: " + key)
    for key in ("length_px", "width_px"):
        same_structure(geometry[key], expected["geometry"][key], "geometry." + key)
    actual_chord, expected_chord = geometry["width_chord"], expected["geometry"]["width_chord"]
    if expected_chord is None:
        same_structure(actual_chord, None, "width_chord")
    else:
        keys(actual_chord, "width_px chord_start_xy chord_end_xy axis_position_px support_kind diagnostics", "width_chord")
        for key in ("width_px", "chord_start_xy", "chord_end_xy", "axis_position_px", "support_kind"):
            same_structure(actual_chord[key], expected_chord[key], "width_chord." + key)
        if not isinstance(actual_chord["diagnostics"], dict):
            fail("PORTABLE_REPORT", "Chord diagnostics must be preserved as object")
        same_structure(actual_chord["diagnostics"], expected_chord["diagnostics"], "width_chord.diagnostics")
    if type(report.get("issues")) is not list:
        fail("PORTABLE_REPORT", "Missing producer issues")
    def issue_signature(issues):
        result = []
        for issue in issues:
            keys(issue, "code severity message metrics", "core.issue")
            text(issue["message"], "core.issue.message")
            result.append({key: issue[key] for key in ("code", "severity", "metrics")})
        return result
    if issue_signature(report["issues"]) != issue_signature(expected["issues"]):
        fail("PORTABLE_CORE_MISMATCH", "Producer QC/missing reasons differ")
