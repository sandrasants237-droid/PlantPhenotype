"""Derived CSV tables only; not an archive or database importer."""
import csv
from datetime import datetime
from io import StringIO


def _csv_cell(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str) and value and (value[0] in "=+-@\t\r" or value.lstrip().startswith(("=", "+", "-", "@"))):
        return "'" + value
    return value


def _csv(headers, rows):
    stream = StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(headers)
    writer.writerows([_csv_cell(value) for value in row] for row in rows)
    return stream.getvalue().encode("utf-8")


def _sample_csv(project):
    counts = {}
    for image in project["images"]:
        counts[image["sample_id"]] = counts.get(image["sample_id"], 0) + 1
    fields = ["project_id", "plant_id", "sample_id", "group", "sampled_at", "time_zone", "replicate_kind", "source_sample_id", "data_origin", "sample_kind", "image_count"]
    rows = []
    for sample in project["samples"]:
        dt = sample.get("sampled_at", "")
        zone = datetime.fromisoformat(dt.replace("Z", "+00:00")).strftime("%z") if dt else ""
        rows.append([project["project_id"], sample["plant_id"], sample["sample_id"], sample.get("group", ""), dt, zone,
                     "biological", "", sample["data_origin"], sample["sample_kind"], counts.get(sample["sample_id"], 0)])
    return _csv(fields, rows)


def _measurement_csv(reports):
    fields = ["project_id", "plant_id", "sample_id", "image_id", "mask_id", "run_id", "parent_run_id", "metric", "value", "unit",
              "calculation_status", "review_status", "evidence_grade", "formal_statistics_eligible", "reason_codes"]
    rows = []
    for report in reports:
        for metric, result in report["metrics"].items():
            rows.append([report[k] for k in fields[:7]] + [metric, result["value"], result["unit"], result["status"],
                        report["review_status"], "C", False, "|".join(result["reason_codes"])])
    return _csv(fields, rows)
