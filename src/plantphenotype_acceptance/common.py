"""Bounded inputs, immutable evidence output and real command recording."""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import json
import math
from pathlib import Path, PurePosixPath
import subprocess
import time

VERSION = "0.9.0"
MAX_LOG_BYTES = 16 * 1024 * 1024


class AcceptanceError(ValueError):
    pass


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def digest(data):
    return sha256(data).hexdigest()


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")


def loads(raw):
    if len(raw) > MAX_LOG_BYTES:
        raise AcceptanceError("JSON exceeds evidence size budget")
    def pairs(values):
        result = {}
        for key, value in values:
            if key in result:
                raise AcceptanceError("duplicate JSON key: " + key)
            result[key] = value
        return result
    def nonfinite(value):
        raise AcceptanceError("non-finite JSON number: " + value)
    def finite_float(value):
        result = float(value)
        if not math.isfinite(result):
            raise AcceptanceError("JSON number exceeds finite range")
        return result
    try:
        return json.loads(raw, object_pairs_hook=pairs, parse_constant=nonfinite, parse_float=finite_float)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise AcceptanceError("invalid evidence JSON") from exc


def bounded_read(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_LOG_BYTES:
        raise AcceptanceError("expected a bounded regular evidence file: " + str(path))
    return path.read_bytes()


def project_file(root, name):
    root = Path(root).resolve(strict=True)
    if not isinstance(name, str) or not name:
        raise AcceptanceError("nonempty project-relative path required")
    rel = PurePosixPath(name)
    if (rel.is_absolute() or rel.as_posix() != name or ".." in rel.parts
            or "\\" in name or ":" in name):
        raise AcceptanceError("unsafe project-relative evidence path")
    p = root.joinpath(*rel.parts)
    if p.is_symlink() or not p.is_file() or not p.resolve().is_relative_to(root):
        raise AcceptanceError("missing or external project evidence: " + name)
    return p


def inventory(root):
    """Bind runtime, tests and launchers, rather than a user-entered pass flag."""
    root = Path(root).resolve(strict=True)
    items = []
    for directory, suffixes in (("src", {".py"}), ("tests", {".py", ".java"}),
                                ("scripts", {".py", ".ps1", ".bat"}),
                                ("android", {".java", ".xml", ".gradle", ".properties", ".txt"})):
        for p in sorted((root / directory).rglob("*")):
            rel = p.relative_to(root)
            if set(rel.parts) & {"build", ".gradle", "artifacts", "__pycache__", "local_runs"}:
                continue
            if p.suffix in suffixes and p.is_file():
                project_file(root, rel.as_posix())
                items.append({"path": rel.as_posix(), "sha256": digest(p.read_bytes())})
    for p in sorted(root.glob("run_*.py")):
        project_file(root, p.name)
        items.append({"path": p.name, "sha256": digest(p.read_bytes())})
    items.sort(key=lambda x: x["path"])
    if not items:
        raise AcceptanceError("project contains no source/test files")
    raw = "".join(f"{i['sha256']}  {i['path']}\n" for i in items).encode()
    return {"scope": "runtime_tests_and_launchers", "sha256": digest(raw), "files": items}


def new_output(root, output):
    root = Path(root).resolve(strict=True)
    output = Path(output).absolute()
    if output.exists() or output.is_symlink():
        raise AcceptanceError("evidence output must be new; previous records are never overwritten")
    resolved = output.resolve()
    for folder in ("src", "android", "tests", "scripts", "docs", "history"):
        if resolved.is_relative_to(root / folder):
            raise AcceptanceError("evidence output cannot overwrite project sources/history")
    output.mkdir(parents=True, exist_ok=False)
    return output


def write_record(output, record):
    output = Path(output)
    with (output / "report.json").open("xb") as f:
        f.write(json_bytes(record))
    files = sorted(p for p in output.rglob("*") if p.is_file() and p.name != "FILE_MANIFEST.sha256")
    with (output / "FILE_MANIFEST.sha256").open("x", encoding="utf-8") as f:
        f.write("".join(f"{digest(p.read_bytes())}  {p.relative_to(output).as_posix()}\n" for p in files))


class CommandRecorder:
    """Run real commands without shell expansion; retain stdout/stderr verbatim."""
    def __init__(self, output, cwd):
        self.output, self.cwd, self.commands = Path(output), Path(cwd), []
        (self.output / "commands").mkdir()

    def run(self, argv, *, timeout=60):
        if not argv or any(not isinstance(v, str) or "\0" in v for v in argv):
            raise AcceptanceError("invalid command arguments")
        index = len(self.commands) + 1
        stdout_path = self.output / "commands" / f"{index:02d}.stdout.txt"
        stderr_path = self.output / "commands" / f"{index:02d}.stderr.txt"
        record = {"argv": list(argv), "cwd": str(self.cwd), "started_at_utc": utc_now(),
                  "exit_code": None, "timed_out": False, "launch_error": None,
                  "stdout": stdout_path.relative_to(self.output).as_posix(),
                  "stderr": stderr_path.relative_to(self.output).as_posix()}
        started = time.monotonic()
        with stdout_path.open("xb") as out, stderr_path.open("xb") as err:
            try:
                child = subprocess.Popen(argv, cwd=self.cwd, stdout=out, stderr=err, shell=False)
                try:
                    record["exit_code"] = child.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    child.kill(); child.wait()
                    record["exit_code"] = child.returncode
                    record["timed_out"] = True
            except OSError as exc:
                record["launch_error"] = {"type": type(exc).__name__, "message": str(exc)}
        record["elapsed_seconds"] = time.monotonic() - started
        record["ended_at_utc"] = utc_now()
        self.commands.append(record)
        with (self.output / "commands.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
        stdout, stderr = bounded_read(stdout_path), bounded_read(stderr_path)
        return record, stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace")
