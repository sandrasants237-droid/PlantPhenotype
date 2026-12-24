"""Strict parser for this project's public Android Instrumentation protocol.

Parsing a saved transcript is not evidence that a device was executed now.
Only the command runner binds a fresh token, actual APK hashes and source set.
"""
from __future__ import annotations

import re
from pathlib import Path
from .common import AcceptanceError, MAX_LOG_BYTES, loads

FORMAT = "plantphenotype-android-instrumentation"
NAME = re.compile(r"[a-z][a-z0-9_]{0,159}\Z")
TOKEN = re.compile(r"[0-9a-f]{32}\Z")


def expected_checks(root):
    paths = sorted((Path(root) / "android/app/src/androidTest").rglob("*.java"))
    names = []
    for path in paths:
        # These are this repository's explicit check("constant", action) calls,
        # not an inference about arbitrary JUnit or dynamically generated tests.
        for name in re.findall(r'\bcheck\s*\(\s*"([a-z][a-z0-9_]*)"\s*,', path.read_text(encoding="utf-8")):
            if not NAME.fullmatch(name):
                raise AcceptanceError("invalid explicit instrumentation check name")
            names.append(name)
    if not names or len(names) != len(set(names)):
        raise AcceptanceError("missing or duplicate instrumentation check names")
    return sorted(names)


def parse_transcript(text, expected, token, app_version, device_kind):
    if (not isinstance(text, str) or len(text.encode("utf-8")) > MAX_LOG_BYTES
            or not isinstance(token, str) or not TOKEN.fullmatch(token)
            or not isinstance(app_version, str) or not app_version
            or device_kind not in ("physical", "emulator")):
        raise AcceptanceError("invalid transcript context")
    if (not isinstance(expected, list) or not expected or len(expected) != len(set(expected))
            or any(not isinstance(n, str) or not NAME.fullmatch(n) for n in expected)):
        raise AcceptanceError("invalid expected check inventory")
    progress, final_codes, payloads = [], [], []
    protocol_errors = []
    pending_progress = None
    collecting = False
    payload_lines = []
    for line in text.splitlines():
        if line.startswith("INSTRUMENTATION_FAILED:") or line.startswith("INSTRUMENTATION_ABORTED:"):
            protocol_errors.append("instrumentation_aborted")
        if line.startswith("INSTRUMENTATION_STATUS: stream="):
            if pending_progress is not None:
                protocol_errors.append("progress_without_status_code")
            value = line.removeprefix("INSTRUMENTATION_STATUS: stream=").strip()
            match = re.fullmatch(r"([a-z][a-z0-9_]{0,159}): (true|false)", value)
            if match:
                pending_progress = {"name": match[1], "passed": match[2] == "true"}
            else:
                protocol_errors.append("unexpected_progress_message")
        elif line.startswith("INSTRUMENTATION_STATUS_CODE:"):
            try: code = int(line.split(":", 1)[1].strip())
            except ValueError: code = None
            if code != 0 or pending_progress is None:
                protocol_errors.append("unexpected_progress_status_code")
            else:
                progress.append(pending_progress)
            pending_progress = None
        elif line.startswith("INSTRUMENTATION_RESULT: stream="):
            if collecting or payloads:
                protocol_errors.append("duplicate_final_report")
            collecting = True
            payload_lines = [line.removeprefix("INSTRUMENTATION_RESULT: stream=")]
        elif line.startswith("INSTRUMENTATION_CODE:"):
            try: final_codes.append(int(line.split(":", 1)[1].strip()))
            except ValueError: protocol_errors.append("invalid_final_code")
            if collecting:
                payloads.append("\n".join(payload_lines).strip()); collecting = False
        elif collecting:
            payload_lines.append(line)
        elif line.startswith("INSTRUMENTATION_"):
            protocol_errors.append("unexpected_instrumentation_field")
    if pending_progress is not None or collecting:
        protocol_errors.append("truncated_transcript")
    if len(payloads) != 1 or len(final_codes) != 1:
        protocol_errors.append("missing_or_duplicate_final_status")
        report = None
    else:
        try:
            report = loads(payloads[0].encode("utf-8"))
        except (ValueError, TypeError):
            report = None; protocol_errors.append("invalid_final_json")
    tests = []
    if not isinstance(report, dict):
        protocol_errors.append("missing_final_object")
    else:
        required = {"format", "protocol_version", "request_token", "app_version", "native_android_execution",
                    "operator_declared_device_kind", "physical_validation_passed", "tests", "failures",
                    "synthetic_inputs", "test_database"}
        if set(report) != required:
            protocol_errors.append("unexpected_final_fields")
        if (report.get("format") != FORMAT or report.get("protocol_version") != "0.9.0"
                or report.get("request_token") != token or report.get("app_version") != app_version
                or report.get("operator_declared_device_kind") != device_kind):
            protocol_errors.append("run_identity_mismatch")
        if (report.get("native_android_execution") is not True or report.get("synthetic_inputs") is not True
                or report.get("physical_validation_passed") is not False):
            protocol_errors.append("invalid_evidence_scope")
        if not isinstance(report.get('test_database'), str) or not re.fullmatch(
                r'instrumentation-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.sqlite3', report['test_database']):
            protocol_errors.append('invalid_test_database_identity')
        rows = report.get("tests")
        if not isinstance(rows, list) or len(rows) > 1000:
            protocol_errors.append("invalid_test_array")
        else:
            for row in rows:
                if (not isinstance(row, dict) or not {"name", "passed"} <= set(row)
                        or set(row) - {"name", "passed", "error"}
                        or not isinstance(row.get("name"), str) or not NAME.fullmatch(row["name"])
                        or type(row.get("passed")) is not bool
                        or ("error" in row and (not isinstance(row["error"], str) or row["passed"]))):
                    protocol_errors.append("invalid_test_result")
                else:
                    tests.append(row)
        names = [r["name"] for r in tests]
        if len(names) != len(set(names)) or sorted(names) != sorted(expected):
            protocol_errors.append("test_inventory_mismatch")
        if progress != [{"name": r["name"], "passed": r["passed"]} for r in tests]:
            protocol_errors.append("progress_final_results_mismatch")
        failure_count = sum(r["passed"] is False for r in tests)
        if type(report.get("failures")) is not int or report["failures"] != failure_count:
            protocol_errors.append("failure_counter_mismatch")
        expected_code = 0 if failure_count else -1
        if final_codes != [expected_code]:
            protocol_errors.append("completion_code_mismatch")
    failures = [r for r in tests if not r["passed"]]
    complete = not protocol_errors and len(tests) == len(expected)
    return {"protocol_valid": not protocol_errors, "protocol_errors": sorted(set(protocol_errors)),
            "expected_checks": len(expected), "reported_checks": len(tests),
            "passed_checks": sum(r["passed"] is True for r in tests), "failed_checks": len(failures),
            "complete": complete, "passed": complete and not failures,
            "tests": tests, "final_code": final_codes[0] if len(final_codes) == 1 else None,
            "transcript_parsing_only": True, "device_execution_independently_proven": False,
            "physical_validation_passed": False}
