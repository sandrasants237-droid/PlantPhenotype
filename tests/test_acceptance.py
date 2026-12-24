import json
import unittest
from plantphenotype_acceptance.common import AcceptanceError
from plantphenotype_acceptance.instrumentation import parse_transcript

TOKEN = "0123456789abcdef0123456789abcdef"
NAMES = ["fixture_alpha", "fixture_beta"]


def payload(token=TOKEN, passed=True, kind="physical"):
    tests = [{"name": n, "passed": passed or i == 0} for i, n in enumerate(NAMES)]
    if not passed:
        tests[1]["error"] = "synthetic parser fixture failure"
    return {"format": "plantphenotype-android-instrumentation", "protocol_version": "0.9.0",
            "request_token": token, "app_version": "0.9.0", "native_android_execution": True,
            "operator_declared_device_kind": kind, "physical_validation_passed": False,
            "tests": tests, "failures": 0 if passed else 1, "synthetic_inputs": True,
            "test_database": "instrumentation-01234567-89ab-cdef-0123-456789abcdef.sqlite3"}


def transcript(report=None, code=None):
    report = payload() if report is None else report
    lines = []
    for row in report["tests"]:
        lines.extend([f'INSTRUMENTATION_STATUS: stream={row["name"]}: {str(row["passed"]).lower()}',
                      "INSTRUMENTATION_STATUS_CODE: 0"])
    lines.append("INSTRUMENTATION_RESULT: stream=" + json.dumps(report))
    lines.append("INSTRUMENTATION_CODE: " + str((-1 if not report["failures"] else 0) if code is None else code))
    return "\n".join(lines) + "\n"


def parse(text, **kw):
    return parse_transcript(text, kw.get("expected", NAMES), kw.get("token", TOKEN),
                            kw.get("app_version", "0.9.0"), kw.get("device_kind", "physical"))


class InstrumentationProtocolTests(unittest.TestCase):
    def test_complete_simulated_pass_is_only_transcript_parsing(self):
        r = parse(transcript())
        self.assertTrue(r["passed"]); self.assertEqual(r["passed_checks"], 2)
        self.assertTrue(r["transcript_parsing_only"])
        self.assertFalse(r["device_execution_independently_proven"])
        self.assertFalse(r["physical_validation_passed"])

    def test_complete_simulated_failure_retains_failed_check(self):
        r = parse(transcript(payload(passed=False)))
        self.assertTrue(r["protocol_valid"]); self.assertTrue(r["complete"])
        self.assertFalse(r["passed"]); self.assertEqual(r["failed_checks"], 1)

    def test_old_run_token_rejected(self):
        self.assertIn("run_identity_mismatch", parse(transcript(payload(token="a" * 32)))["protocol_errors"])

    def test_wrong_version_rejected(self):
        p = payload(); p["app_version"] = "0.8.0"
        self.assertFalse(parse(transcript(p))["passed"])

    def test_wrong_device_kind_rejected(self):
        self.assertFalse(parse(transcript(payload(kind="emulator")))["passed"])

    def test_old_protocol_rejected(self):
        p = payload(); p.pop("protocol_version")
        self.assertFalse(parse(transcript(p))["protocol_valid"])

    def test_unknown_report_field_rejected(self):
        p = payload(); p["grade"] = "S"
        self.assertIn("unexpected_final_fields", parse(transcript(p))["protocol_errors"])

    def test_scientific_promotion_rejected(self):
        p = payload(); p["physical_validation_passed"] = True
        self.assertIn("invalid_evidence_scope", parse(transcript(p))["protocol_errors"])

    def test_non_synthetic_scope_rejected(self):
        p = payload(); p["synthetic_inputs"] = False
        self.assertFalse(parse(transcript(p))["passed"])

    def test_boolean_counter_is_not_an_integer(self):
        p = payload(); p["failures"] = False
        self.assertIn("failure_counter_mismatch", parse(transcript(p))["protocol_errors"])

    def test_missing_check_rejected_even_with_success_code(self):
        p = payload(); p["tests"].pop()
        self.assertIn("test_inventory_mismatch", parse(transcript(p))["protocol_errors"])

    def test_duplicate_check_rejected(self):
        p = payload(); p["tests"][1]["name"] = NAMES[0]
        self.assertFalse(parse(transcript(p))["protocol_valid"])

    def test_extra_check_rejected(self):
        p = payload(); p["tests"].append({"name": "unbound_extra", "passed": True})
        self.assertFalse(parse(transcript(p))["protocol_valid"])

    def test_non_boolean_pass_rejected(self):
        p = payload(); p["tests"][0]["passed"] = 1
        self.assertFalse(parse(transcript(p))["protocol_valid"])

    def test_error_on_passing_row_rejected(self):
        p = payload(); p["tests"][0]["error"] = "contradictory"
        self.assertFalse(parse(transcript(p))["protocol_valid"])

    def test_progress_and_final_must_agree(self):
        s = transcript().replace("stream=fixture_alpha: true", "stream=fixture_alpha: false")
        self.assertIn("progress_final_results_mismatch", parse(s)["protocol_errors"])

    def test_missing_progress_is_not_complete(self):
        self.assertFalse(parse("\n".join(transcript().splitlines()[2:]))["passed"])

    def test_truncated_report_rejected(self):
        self.assertFalse(parse("\n".join(transcript().splitlines()[:-1]))["passed"])

    def test_duplicate_final_report_rejected(self):
        self.assertFalse(parse(transcript() + transcript())["passed"])

    def test_aborted_runner_rejected(self):
        self.assertFalse(parse(transcript() + "INSTRUMENTATION_ABORTED: crashed\n")["passed"])

    def test_wrong_completion_code_rejected(self):
        self.assertIn("completion_code_mismatch", parse(transcript(code=0))["protocol_errors"])

    def test_unknown_instrumentation_field_rejected(self):
        self.assertFalse(parse(transcript() + "INSTRUMENTATION_RESULT: unexpected=true\n")["passed"])

    def test_duplicate_json_key_rejected(self):
        s = transcript().replace('"failures": 0', '"failures": 0, "failures": 0')
        self.assertIn("invalid_final_json", parse(s)["protocol_errors"])

    def test_nonfinite_json_rejected(self):
        s = transcript().replace('"failures": 0', '"failures": 1e9999')
        self.assertIn("invalid_final_json", parse(s)["protocol_errors"])

    def test_test_database_name_must_be_run_scoped(self):
        p = payload(); p["test_database"] = "production.sqlite3"
        self.assertIn("invalid_test_database_identity", parse(transcript(p))["protocol_errors"])

    def test_invalid_context_rejected(self):
        with self.assertRaises(AcceptanceError): parse(transcript(), token=None)
        with self.assertRaises(AcceptanceError): parse(transcript(), expected=[])
