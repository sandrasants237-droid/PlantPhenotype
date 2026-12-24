"""Transactional, local-only project persistence for S03/S04.

The SQLite database stores immutable source bytes and complete S02 run bundles
as content-addressed BLOBs.  A run is committed with all of its payload files or
not at all.  Drafts are mutable work in progress and never count as results.
No SQL from an imported document is evaluated; project IDs are data, not paths.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import math
import os
from pathlib import Path, PurePosixPath
import sqlite3
import threading
from uuid import uuid4

from plantphenotype.contracts import canonical_json_bytes, validate_result
from plantphenotype_image.contracts import parse_config, loads_config
from plantphenotype_image.image_io import load_image, MAX_FILE_BYTES


PROJECT_SCHEMA_VERSION = "0.4.0"
STORE_SCHEMA_VERSION = PROJECT_SCHEMA_VERSION
APPLICATION_ID = 0x50504845
SQLITE_USER_VERSION = 400
MAX_JSON_BYTES = 32 * 1024 * 1024
MAX_RUN_BYTES = 256 * 1024 * 1024
MAX_DATABASE_BYTES = 2 * 1024 * 1024 * 1024


class ProjectError(ValueError):
    """A recoverable project error with a stable, machine-readable code."""

    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def _fail(code, message):
    raise ProjectError(code, message)


def _text(value, field, maximum=128, empty=False):
    if type(value) is not str or len(value) > maximum or (not value and not empty):
        _fail("INVALID_PROJECT_FIELD", f"{field} 必须是长度有效的文本。")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ProjectError("INVALID_PROJECT_FIELD", f"{field} 含无效 Unicode。") from exc
    if value != value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value):
        _fail("INVALID_PROJECT_FIELD", f"{field} 不可含控制字符或首尾空白。")
    return value


def _utc_now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _time(value, field, *, empty=False, utc=False):
    _text(value, field, maximum=64, empty=empty)
    if value == "" and empty:
        return value
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ProjectError("INVALID_PROJECT_TIME", f"{field} 必须为带时区的 ISO 8601 时间。") from exc
    if result.tzinfo is None or (utc and result.utcoffset() != timedelta(0)):
        _fail("INVALID_PROJECT_TIME", f"{field} 的时区不符合要求。")
    return value


def _json_bytes(value):
    """Finite canonical bytes, including strict booleans versus numbers."""
    try:
        return canonical_json_bytes(value)
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise ProjectError("INVALID_PROJECT_JSON", "记录不是有效的有限 JSON。") from exc


def strict_json_load(raw, *, maximum=MAX_JSON_BYTES):
    """Reject duplicate keys, invalid UTF-8, non-finite numbers and deep input."""
    if isinstance(raw, str):
        try:
            raw = raw.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ProjectError("INVALID_PROJECT_JSON", "JSON 不是有效 UTF-8。") from exc
    if not isinstance(raw, bytes) or len(raw) > maximum:
        _fail("PROJECT_RESOURCE_LIMIT", "JSON 超出允许的字节范围。")

    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                _fail("INVALID_PROJECT_JSON", "JSON 含重复字段。")
            value[key] = item
        return value

    def constant(value):
        _fail("INVALID_PROJECT_JSON", "JSON 含非有限数字。")

    def finite(value, depth=0):
        if depth > 64:
            _fail("PROJECT_RESOURCE_LIMIT", "JSON 嵌套超过 64 层。")
        if isinstance(value, float) and not math.isfinite(value):
            _fail("INVALID_PROJECT_JSON", "JSON 含超出有限范围的数字。")
        if isinstance(value, str):
            try:
                value.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ProjectError("INVALID_PROJECT_JSON", "JSON 含无效 Unicode。") from exc
        if isinstance(value, dict):
            for k, v in value.items():
                finite(k, depth + 1)
                finite(v, depth + 1)
        elif isinstance(value, list):
            for v in value:
                finite(v, depth + 1)

    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)
        finite(value)
        return value
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, OverflowError) as exc:
        raise ProjectError("INVALID_PROJECT_JSON", "JSON 解码失败。") from exc


def _new_id(prefix):
    return prefix + "-" + uuid4().hex


_TABLES = {
    "project": """CREATE TABLE project (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        schema_version TEXT NOT NULL,
        project_id TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        created_at_utc TEXT NOT NULL,
        updated_at_utc TEXT NOT NULL
    )""",
    "samples": """CREATE TABLE samples (
        sample_id TEXT PRIMARY KEY,
        plant_id TEXT NOT NULL,
        group_label TEXT NOT NULL,
        sampled_at TEXT NOT NULL,
        data_origin TEXT NOT NULL CHECK (data_origin IN ('synthetic','user_supplied')),
        sample_kind TEXT NOT NULL CHECK (sample_kind IN ('tomato_leaflet','geometry_target')),
        created_at_utc TEXT NOT NULL
    )""",
    "blobs": """CREATE TABLE blobs (
        sha256 TEXT PRIMARY KEY CHECK (length(sha256) = 64),
        size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
        payload BLOB NOT NULL
    )""",
    "images": """CREATE TABLE images (
        image_id TEXT PRIMARY KEY,
        sample_id TEXT NOT NULL REFERENCES samples(sample_id),
        original_sha256 TEXT NOT NULL UNIQUE REFERENCES blobs(sha256),
        source_name TEXT NOT NULL,
        metadata_json TEXT NOT NULL,
        technical_index INTEGER NOT NULL CHECK (technical_index >= 1),
        created_at_utc TEXT NOT NULL,
        UNIQUE (sample_id, technical_index)
    )""",
    "drafts": """CREATE TABLE drafts (
        image_id TEXT PRIMARY KEY REFERENCES images(image_id),
        config_json TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK (revision >= 1),
        updated_at_utc TEXT NOT NULL
    )""",
    "runs": """CREATE TABLE runs (
        run_id TEXT PRIMARY KEY,
        image_id TEXT NOT NULL REFERENCES images(image_id),
        parent_run_id TEXT REFERENCES runs(run_id),
        mask_id TEXT NOT NULL,
        final_mask_sha256 TEXT NOT NULL,
        report_json TEXT NOT NULL,
        report_sha256 TEXT NOT NULL,
        bundle_sha256 TEXT NOT NULL,
        saved_at_utc TEXT NOT NULL,
        CHECK (parent_run_id IS NULL OR parent_run_id != run_id)
    )""",
    "run_files": """CREATE TABLE run_files (
        run_id TEXT NOT NULL REFERENCES runs(run_id),
        path TEXT NOT NULL,
        blob_sha256 TEXT NOT NULL REFERENCES blobs(sha256),
        PRIMARY KEY (run_id, path)
    )""",
    "batches": """CREATE TABLE batches (
        batch_id TEXT PRIMARY KEY,
        report_json TEXT NOT NULL,
        report_sha256 TEXT NOT NULL
    )""",
}


def _schema_sql(value):
    return " ".join(value.strip().rstrip(";").split())


def _safe_payload_path(name):
    if type(name) is not str or not name or len(name) > 512:
        _fail("INVALID_RUN_PAYLOAD", "运行文件路径无效。")
    p = PurePosixPath(name)
    if (p.is_absolute() or ".." in p.parts or "." in p.parts or "\\" in name or ":" in name
            or p.as_posix() != name or any(ord(c) < 32 for c in name)):
        _fail("INVALID_RUN_PAYLOAD", "运行文件路径不安全。")
    return name


def _bundle_digest(files):
    listing = "".join(f"{sha256(data).hexdigest()}  {name}\n" for name, data in sorted(files.items()))
    return sha256(listing.encode("utf-8")).hexdigest()


def validate_bundle(files):
    """Validate S02 bundle membership, hashes, documents and C-grade invariants.

    This is integrity/contract validation, not an independent physical or
    numerical remeasurement. S04's replay command performs a full recompute.
    """
    if not isinstance(files, dict) or not 1 <= len(files) <= 1000:
        _fail("INVALID_RUN_PAYLOAD", "运行载荷必须为有限文件字典。")
    total = 0
    for name, data in files.items():
        _safe_payload_path(name)
        if not isinstance(data, bytes):
            _fail("INVALID_RUN_PAYLOAD", "运行文件必须为字节。")
        total += len(data)
    if total > MAX_RUN_BYTES:
        _fail("PROJECT_RESOURCE_LIMIT", "单次运行载荷超过 256 MiB。")
    if "FILE_MANIFEST.sha256" not in files or "share/FILE_MANIFEST.sha256" not in files:
        _fail("INVALID_RUN_PAYLOAD", "运行载荷缺少摘要清单。")

    def check_manifest(prefix):
        manifest_name = prefix + "FILE_MANIFEST.sha256"
        raw = files[manifest_name]
        if len(raw) > 1024 * 1024:
            _fail("PROJECT_RESOURCE_LIMIT", "运行清单超出范围。")
        entries = {}
        try:
            lines = raw.decode("utf-8").splitlines()
        except UnicodeDecodeError as exc:
            raise ProjectError("INVALID_RUN_PAYLOAD", "运行清单不是 UTF-8。") from exc
        for line in lines:
            digest, separator, name = line.partition("  ")
            _safe_payload_path(name)
            if (not separator or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest)
                    or name in entries or prefix + name == manifest_name):
                _fail("INVALID_RUN_PAYLOAD", "运行清单字段或重复项无效。")
            entries[name] = digest
        expected = {name.removeprefix(prefix) for name in files if name.startswith(prefix) and name != manifest_name}
        if set(entries) != expected:
            _fail("INVALID_RUN_PAYLOAD", "运行清单成员不一致。")
        for name, digest in entries.items():
            if sha256(files[prefix + name]).hexdigest() != digest:
                _fail("INVALID_RUN_PAYLOAD", "运行文件内容校验失败。")

    check_manifest("")
    check_manifest("share/")
    required = {"report.json", "config.original.json", "config.normalized.json", "README.md",
                "private/exif.json", "share/report.json", "share/analysis.png", "share/overlay.png",
                "share/mask.auto.png", "share/mask.final.png", "share/masks.json", "share/measurements.csv",
                "share/README.md", "share/FILE_MANIFEST.sha256", "FILE_MANIFEST.sha256"}
    originals = {name for name in files if name in ("private/original.png", "private/original.jpg")}
    if len(originals) != 1 or set(files) != required | originals:
        _fail("INVALID_RUN_PAYLOAD", "运行载荷不是当前 S02 完整格式。")
    report = strict_json_load(files["report.json"])
    if not isinstance(report, dict):
        _fail("INVALID_RUN_PAYLOAD", "运行报告必须是对象。")
    if (report.get("pipeline_schema_version") != "0.2.0" or report.get("software_version") != "0.2.0"
            or report.get("core_software_version") != "0.1.1"
            or report.get("pipeline_algorithm_version") != "oriented-crop-threshold-1"
            or report.get("evidence_grade") != "C"
            or report.get("formal_statistics_eligible") is not False):
        _fail("UNSUPPORTED_RUN_VERSION", "运行版本或科研证据等级不受支持。")
    _time(report.get("created_at_utc"), "created_at_utc", utc=True)
    if _json_bytes(report) != _json_bytes(strict_json_load(files["share/report.json"])):
        _fail("INVALID_RUN_PAYLOAD", "私有和分享报告不一致。")
    config = parse_config(report.get("config"))
    if (_json_bytes(loads_config(files["config.original.json"])) != _json_bytes(config)
            or _json_bytes(loads_config(files["config.normalized.json"])) != _json_bytes(config)):
        _fail("INVALID_RUN_PAYLOAD", "运行配置与报告不一致。")
    for key in ("project_id", "plant_id", "sample_id", "image_id", "mask_id", "run_id", "parent_run_id", "data_origin", "sample_kind"):
        if type(report.get(key)) is not type(config[key]) or report.get(key) != config[key]:
            _fail("INVALID_RUN_PAYLOAD", "运行身份与配置不一致。")
    provenance = report.get("provenance")
    if not isinstance(provenance, dict):
        _fail("INVALID_RUN_PAYLOAD", "运行来源字段缺失。")
    original = files[next(iter(originals))]
    if sha256(original).hexdigest() != provenance.get("original_sha256"):
        _fail("INVALID_RUN_PAYLOAD", "运行原图摘要不一致。")
    if sha256(_json_bytes(config)).hexdigest() != provenance.get("config_sha256"):
        _fail("INVALID_RUN_PAYLOAD", "运行配置摘要不一致。")
    fingerprint = sha256(_json_bytes({"original_sha256": provenance["original_sha256"],
                                      "config_sha256": provenance["config_sha256"]})).hexdigest()
    if fingerprint != provenance.get("pipeline_input_sha256"):
        _fail("INVALID_RUN_PAYLOAD", "运行输入摘要不一致。")
    masks = strict_json_load(files["share/masks.json"])
    if not isinstance(masks, dict) or masks.get("encoding") != "binary_rows":
        _fail("INVALID_RUN_PAYLOAD", "掩膜编码无效。")
    for key, digest_key in (("auto_rows", "auto_mask_sha256"), ("final_rows", "final_mask_sha256")):
        rows = masks.get(key)
        if (not isinstance(rows, list) or not rows or any(type(row) is not str or not row or set(row) - {"0", "1"} for row in rows)
                or len({len(row) for row in rows}) != 1 or len(rows) * len(rows[0]) > 1048576):
            _fail("INVALID_RUN_PAYLOAD", "保存的掩膜格式无效。")
        if sha256(("\n".join(rows) + "\n").encode("ascii")).hexdigest() != provenance.get(digest_key):
            _fail("INVALID_RUN_PAYLOAD", "掩膜摘要不一致。")
    measurement = report.get("measurement")
    if measurement is not None:
        validate_result(measurement)
        if _json_bytes(measurement["metrics"]) != _json_bytes(report.get("metrics")):
            _fail("INVALID_RUN_PAYLOAD", "图像指标与核心指标不一致。")
        if _json_bytes(measurement["input"]["mask"]["rows"]) != _json_bytes(masks["final_rows"]):
            _fail("INVALID_RUN_PAYLOAD", "核心掩膜与保存掩膜不一致。")
    else:
        metrics = report.get("metrics")
        if (report.get("status") != "NOT_COMPUTABLE" or not isinstance(metrics, dict)
                or set(metrics) != {"projected_area_cm2", "leaflet_length_mm", "leaflet_width_mm", "aspect_ratio"}
                or any(not isinstance(m, dict) or m.get("value") is not None for m in metrics.values())):
            _fail("INVALID_RUN_PAYLOAD", "图像拒测报告含不一致的数值。")
    if report.get("status") not in ("COMPUTABLE", "NEEDS_REVIEW", "NOT_COMPUTABLE"):
        _fail("INVALID_RUN_PAYLOAD", "运行状态无效。")
    return report


class ProjectStore:
    """One project database. Methods serialize access; values are copied on read."""

    def __init__(self, path, connection):
        self.path = Path(path).absolute()
        self._connection = connection
        self._lock = threading.RLock()
        self._closed = False

    @staticmethod
    def _connect(path):
        connection = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=rw", uri=True,
                                     isolation_level=None, timeout=5, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA trusted_schema = OFF")
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    @classmethod
    def create(cls, path, name, project_id=None):
        """Create a new SQLite file exclusively; never replace an existing path."""
        name = _text(name, "name", maximum=256)
        project_id = _text(_new_id("project") if project_id is None else project_id, "project_id")
        path = Path(path).absolute()
        if path.is_symlink() or path.exists():
            raise FileExistsError("项目路径已存在，不能覆盖。")
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        os.close(fd)
        connection = None
        try:
            connection = cls._connect(path)
            connection.execute("PRAGMA journal_mode = DELETE")
            connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")
            connection.execute(f"PRAGMA user_version = {SQLITE_USER_VERSION}")
            store = cls(path, connection)
            now = _utc_now()
            with store.transaction():
                for sql in _TABLES.values():
                    connection.execute(sql)
                connection.execute("INSERT INTO project VALUES (1,?,?,?,?,?)",
                                   (PROJECT_SCHEMA_VERSION, project_id, name, now, now))
            return store
        except BaseException:
            if connection is not None:
                connection.close()
            path.unlink(missing_ok=True)
            Path(str(path) + "-journal").unlink(missing_ok=True)
            raise

    @classmethod
    def open(cls, path):
        path = Path(path).absolute()
        if path.is_symlink() or not path.is_file():
            _fail("PROJECT_NOT_FOUND", "项目文件不存在或不是普通文件。")
        if path.stat().st_size > MAX_DATABASE_BYTES:
            _fail("PROJECT_RESOURCE_LIMIT", "项目文件超过 2 GiB 资源限制。")
        with path.open("rb") as stream:
            if stream.read(16) != b"SQLite format 3\x00":
                _fail("INVALID_PROJECT_DATABASE", "文件不是受支持的 SQLite 项目。")
        connection = None
        try:
            connection = cls._connect(path)
            store = cls(path, connection)
            store.integrity_check()
            return store
        except (sqlite3.DatabaseError, KeyError, TypeError) as exc:
            if connection is not None:
                connection.close()
            raise ProjectError("INVALID_PROJECT_DATABASE", "项目数据库结构或内容损坏。") from exc
        except BaseException:
            if connection is not None:
                connection.close()
            raise

    def __enter__(self):
        self._ensure_open()
        return self

    def __exit__(self, *args):
        self.close()

    def _ensure_open(self):
        if self._closed:
            _fail("PROJECT_CLOSED", "项目已经关闭。")

    def close(self):
        with self._lock:
            if not self._closed:
                self._connection.close()
                self._closed = True

    @contextmanager
    def transaction(self):
        """Nested calls use savepoints; outer failure rolls back the whole group."""
        with self._lock:
            self._ensure_open()
            conn = self._connection
            nested = conn.in_transaction
            savepoint = "s_" + uuid4().hex
            conn.execute("SAVEPOINT " + savepoint if nested else "BEGIN IMMEDIATE")
            try:
                yield self
                conn.execute("RELEASE SAVEPOINT " + savepoint if nested else "COMMIT")
            except BaseException:
                if conn.in_transaction:
                    if nested:
                        conn.execute("ROLLBACK TO SAVEPOINT " + savepoint)
                        conn.execute("RELEASE SAVEPOINT " + savepoint)
                    else:
                        conn.execute("ROLLBACK")
                raise

    def _checkpoint(self, label):
        """No-op failure-injection seam exercised by transaction regression tests."""
        return None

    def _project(self):
        row = self._connection.execute("SELECT * FROM project WHERE singleton=1").fetchone()
        if row is None or row["schema_version"] != PROJECT_SCHEMA_VERSION:
            _fail("UNSUPPORTED_PROJECT_SCHEMA", "未知或缺失的项目 schema_version。")
        return dict(row)

    @property
    def project_id(self):
        with self._lock:
            self._ensure_open()
            return self._project()["project_id"]

    @property
    def name(self):
        with self._lock:
            self._ensure_open()
            return self._project()["name"]

    def _touch(self):
        self._connection.execute("UPDATE project SET updated_at_utc=? WHERE singleton=1", (_utc_now(),))

    def _put_blob(self, data):
        digest = sha256(data).hexdigest()
        existing = self._connection.execute("SELECT size_bytes,payload FROM blobs WHERE sha256=?", (digest,)).fetchone()
        if existing:
            if existing["size_bytes"] != len(data) or bytes(existing["payload"]) != data:
                _fail("BLOB_CONFLICT", "相同摘要对应不同内容或已有BLOB损坏。")
        else:
            self._connection.execute("INSERT INTO blobs VALUES (?,?,?)", (digest, len(data), data))
        return digest

    def _blob(self, digest):
        row = self._connection.execute("SELECT size_bytes,payload FROM blobs WHERE sha256=?", (digest,)).fetchone()
        if row is None:
            _fail("MISSING_PROJECT_BLOB", "项目引用的文件内容缺失。")
        data = bytes(row["payload"])
        if len(data) != row["size_bytes"] or sha256(data).hexdigest() != digest:
            _fail("CORRUPT_PROJECT_BLOB", "项目文件内容的摘要不一致。")
        return data

    def list_samples(self):
        with self._lock:
            self._ensure_open()
            project_id = self.project_id
            return [{"project_id": project_id, "sample_id": row["sample_id"], "plant_id": row["plant_id"],
                     "group": row["group_label"], "sampled_at": row["sampled_at"], "data_origin": row["data_origin"],
                     "sample_kind": row["sample_kind"], "created_at_utc": row["created_at_utc"],
                     "replicate_kind": "biological", "source_sample_id": ""}
                    for row in self._connection.execute("SELECT * FROM samples ORDER BY rowid")]

    def _image_dict(self, row):
        metadata = strict_json_load(row["metadata_json"])
        if not isinstance(metadata, dict):
            _fail("INVALID_PROJECT_DATABASE", "图像元数据不是对象。")
        return {"image_id": row["image_id"], "project_id": self.project_id, "plant_id": row["plant_id"],
                "sample_id": row["sample_id"], "group": row["group_label"], "sampled_at": row["sampled_at"],
                "data_origin": row["data_origin"], "sample_kind": row["sample_kind"],
                "format": metadata["format"], "original_sha256": row["original_sha256"],
                "source_name": row["source_name"], "technical_index": row["technical_index"],
                "created_at_utc": row["created_at_utc"], "metadata": metadata,
                "original_size": metadata["original_size"], "oriented_size": metadata["oriented_size"]}

    def list_images(self):
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute("""SELECT images.*,samples.plant_id,samples.group_label,samples.sampled_at,
                samples.data_origin,samples.sample_kind FROM images JOIN samples USING(sample_id) ORDER BY images.rowid""").fetchall()
            return [self._image_dict(row) for row in rows]

    def image_info(self, image_id):
        _text(image_id, "image_id")
        with self._lock:
            self._ensure_open()
            row = self._connection.execute("""SELECT images.*,samples.plant_id,samples.group_label,samples.sampled_at,
                samples.data_origin,samples.sample_kind FROM images JOIN samples USING(sample_id) WHERE image_id=?""", (image_id,)).fetchone()
            if row is None:
                _fail("IMAGE_NOT_FOUND", "项目中没有指定图像。")
            return self._image_dict(row)

    def get_image_bytes(self, image_id):
        with self._lock:
            info = self.image_info(image_id)
            return self._blob(info["original_sha256"])

    def add_image(self, image_path, plant_id, sample_id, group="", sampled_at="", data_origin="user_supplied",
                  sample_kind="tomato_leaflet", *, image_id=None, created_at_utc=None):
        """Keep an immutable source, deduplicating content without new samples.

        Reimport into another sample/plant is an identity conflict, not a new
        biological replicate. Original filenames are kept, not absolute paths.
        """
        plant_id, sample_id = _text(plant_id, "plant_id"), _text(sample_id, "sample_id")
        group = _text(group, "group", maximum=1024, empty=True)
        sampled_at = _time(sampled_at, "sampled_at", empty=True)
        if data_origin not in ("user_supplied", "synthetic") or sample_kind not in ("tomato_leaflet", "geometry_target"):
            _fail("INVALID_PROJECT_FIELD", "图像来源或样品类型无效。")
        if image_id is not None:
            _text(image_id, "image_id")
        created = _time(created_at_utc, "created_at_utc", utc=True) if created_at_utc is not None else _utc_now()
        imported = load_image(image_path)
        raw, metadata = imported.original_bytes, imported.metadata
        if len(raw) > MAX_FILE_BYTES:
            _fail("PROJECT_RESOURCE_LIMIT", "原图超过导入上限。")
        source_name = _text(Path(image_path).name, "source_name", maximum=255)
        expected_sample = (plant_id, group, sampled_at, data_origin, sample_kind)
        with self.transaction():
            existing_sample = self._connection.execute("SELECT * FROM samples WHERE sample_id=?", (sample_id,)).fetchone()
            if existing_sample:
                observed = tuple(existing_sample[k] for k in ("plant_id", "group_label", "sampled_at", "data_origin", "sample_kind"))
                if observed != expected_sample:
                    _fail("SAMPLE_ID_CONFLICT", "已有样品ID的植株、分组、采样时间或来源不能被静默改写。")
            duplicate = self._connection.execute("SELECT image_id,sample_id FROM images WHERE original_sha256=?", (metadata["original_sha256"],)).fetchone()
            if duplicate:
                if duplicate["sample_id"] != sample_id or (image_id is not None and duplicate["image_id"] != image_id):
                    _fail("IMAGE_IDENTITY_CONFLICT", "同一原图已属于另一图像或生物样品身份。")
                return self.image_info(duplicate["image_id"])
            chosen_id = image_id or _new_id("image")
            if self._connection.execute("SELECT 1 FROM images WHERE image_id=?", (chosen_id,)).fetchone():
                _fail("IMAGE_ID_CONFLICT", "该图像ID已对应另一原图，不能覆盖。")
            if existing_sample is None:
                self._connection.execute("INSERT INTO samples VALUES (?,?,?,?,?,?,?)", (sample_id, *expected_sample, created))
            self._checkpoint("after_sample")
            digest = self._put_blob(raw)
            self._checkpoint("after_image_blob")
            technical_index = self._connection.execute("SELECT COALESCE(MAX(technical_index),0)+1 FROM images WHERE sample_id=?", (sample_id,)).fetchone()[0]
            self._connection.execute("INSERT INTO images VALUES (?,?,?,?,?,?,?)",
                                     (chosen_id, sample_id, digest, source_name, _json_bytes(metadata).decode(), technical_index, created))
            self._checkpoint("after_image")
            info = self.image_info(chosen_id)
            draft = self.default_config(info)
            self._connection.execute("INSERT INTO drafts VALUES (?,?,1,?)", (chosen_id, _json_bytes(draft).decode(), created))
            self._touch()
            self._checkpoint("before_image_commit")
        return info

    @staticmethod
    def default_config(image):
        config = {"pipeline_schema_version": "0.2.0", **{k: image[k] for k in ("project_id", "plant_id", "sample_id", "image_id", "data_origin", "sample_kind")},
                  "mask_id": _new_id("mask"), "run_id": _new_id("run"), "parent_run_id": None,
                  "crop_box": None, "segmentation": {"method": "otsu", "foreground": "dark"}, "mask_edits": [],
                  "calibration": None, "landmarks": None,
                  "geometry": {"view": "unverified", "lens_distortion": "unverified"},
                  "context": {"planar_confirmed": None, "petiole_excluded": None, "obstruction_present": None,
                              "clipped": None, "severe_curl": None, "mask_reviewed": False, "holes_reviewed": False,
                              "review_status": "unreviewed", "quality_reviewed": False}}
        return parse_config(config)

    def _check_identity(self, config, image):
        for key in ("project_id", "plant_id", "sample_id", "image_id", "data_origin", "sample_kind"):
            if type(config.get(key)) is not type(image[key]) or config.get(key) != image[key]:
                _fail("RUN_IDENTITY_CONFLICT", "运行或草稿身份与项目原图不一致：" + key)
        parent = config["parent_run_id"]
        if parent is not None:
            row = self._connection.execute("SELECT image_id FROM runs WHERE run_id=?", (parent,)).fetchone()
            if row is None or row["image_id"] != image["image_id"]:
                _fail("INVALID_PARENT_RUN", "父运行必须是本图像已保存的运行版本。")

    def get_draft(self, image_id):
        with self._lock:
            image = self.image_info(image_id)
            row = self._connection.execute("SELECT config_json FROM drafts WHERE image_id=?", (image_id,)).fetchone()
            if row is None:
                return None
            config = parse_config(strict_json_load(row["config_json"]))
            self._check_identity(config, image)
            return config

    def save_draft(self, image_id, config):
        config = parse_config(config)
        with self.transaction():
            self._check_identity(config, self.image_info(image_id))
            encoded = _json_bytes(config).decode()
            row = self._connection.execute("SELECT config_json,revision FROM drafts WHERE image_id=?", (image_id,)).fetchone()
            if row is not None and row["config_json"] == encoded:
                return config
            revision = row["revision"] + 1 if row else 1
            self._connection.execute("INSERT INTO drafts VALUES (?,?,?,?) ON CONFLICT(image_id) DO UPDATE SET config_json=excluded.config_json,revision=excluded.revision,updated_at_utc=excluded.updated_at_utc",
                                     (image_id, encoded, revision, _utc_now()))
            self._touch()
            self._checkpoint("before_draft_commit")
        return config

    def run_bundle(self, run_id):
        _text(run_id, "run_id")
        with self._lock:
            self._ensure_open()
            row = self._connection.execute("SELECT bundle_sha256,report_json,report_sha256 FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                _fail("RUN_NOT_FOUND", "项目中没有指定运行。")
            files = {r["path"]: self._blob(r["blob_sha256"]) for r in self._connection.execute("SELECT path,blob_sha256 FROM run_files WHERE run_id=? ORDER BY path", (run_id,))}
            if _bundle_digest(files) != row["bundle_sha256"]:
                _fail("CORRUPT_RUN_BUNDLE", "运行载荷集合摘要不一致。")
            report = validate_bundle(files)
            encoded = _json_bytes(report)
            if encoded != row["report_json"].encode() or sha256(encoded).hexdigest() != row["report_sha256"]:
                _fail("CORRUPT_RUN_BUNDLE", "运行报告与数据库索引不同。")
            self._check_identity(report["config"], self.image_info(report["image_id"]))
            return files

    def list_runs(self, image_id=None):
        with self._lock:
            self._ensure_open()
            if image_id is not None:
                self.image_info(image_id)
            query = "SELECT report_json,report_sha256 FROM runs"
            rows = self._connection.execute(query + (" WHERE image_id=?" if image_id is not None else "") + " ORDER BY rowid",
                                            (image_id,) if image_id is not None else ()).fetchall()
            reports = []
            for row in rows:
                report = strict_json_load(row["report_json"])
                if sha256(_json_bytes(report)).hexdigest() != row["report_sha256"]:
                    _fail("CORRUPT_RUN_BUNDLE", "运行报告摘要不一致。")
                reports.append(report)
            return reports

    def latest_run(self, image_id):
        runs = self.list_runs(image_id)
        return runs[-1] if runs else None

    @staticmethod
    def _validate_batch(report):
        report = strict_json_load(_json_bytes(report))
        if not isinstance(report, dict):
            _fail("INVALID_BATCH", "批次记录必须为 JSON 对象。")
        required = {"schema_version", "batch_id", "kind", "created_at_utc", "updated_at_utc", "status", "items"}
        if not required <= report.keys() or report["schema_version"] != PROJECT_SCHEMA_VERSION:
            _fail("INVALID_BATCH", "批次记录缺少字段或格式版本不受支持。")
        _text(report["batch_id"], "batch_id")
        if report["kind"] not in ("import", "analysis") or report["status"] not in ("running", "completed", "cancelled", "interrupted"):
            _fail("INVALID_BATCH", "批次类型或状态无效。")
        for key in ("created_at_utc", "updated_at_utc"):
            _time(report[key], key, utc=True)
        if datetime.fromisoformat(report["updated_at_utc"].replace("Z", "+00:00")) < datetime.fromisoformat(report["created_at_utc"].replace("Z", "+00:00")):
            _fail("INVALID_BATCH", "批次更新时间早于创建时间。")
        if not isinstance(report["items"], list) or any(not isinstance(item, dict) for item in report["items"]):
            _fail("INVALID_BATCH", "逐项批次记录必须是对象数组。")
        counts = {name: 0 for name in ("success", "error", "cancelled", "pending", "running")}
        for item in report["items"]:
            status = item.get("status")
            if type(status) is not str or status not in counts:
                _fail("INVALID_BATCH", "批次项状态无效。")
            counts[status] += 1
            if "evidence_grade" in item and item["evidence_grade"] != "C":
                _fail("INVALID_BATCH", "批次不得提升当前 C 级科研证据。")
            if "formal_statistics_eligible" in item and item["formal_statistics_eligible"] is not False:
                _fail("INVALID_BATCH", "批次不得自行启用正式科研统计。")
        if "counts" in report and _json_bytes(report["counts"]) != _json_bytes({"total": len(report["items"]), **counts}):
            _fail("INVALID_BATCH", "批次数量与实际逐项状态不一致。")
        return report

    def _check_batch_references(self, report):
        if "project_id" in report and report["project_id"] != self.project_id:
            _fail("INVALID_BATCH", "批次项目身份与本项目不一致。")
        for item in report["items"]:
            if item["status"] != "success":
                continue
            if "image_id" not in item:
                _fail("INVALID_BATCH", "成功批次项缺少图像身份。")
            image = self.image_info(item["image_id"])
            if report["kind"] == "import":
                expected = {key: image[key] for key in ("image_id", "plant_id", "sample_id", "original_sha256")}
                if type(item.get("duplicate")) is not bool:
                    _fail("INVALID_BATCH", "成功导入项缺少明确的重复状态。")
            else:
                if "run_id" not in item:
                    _fail("INVALID_BATCH", "成功分析项缺少运行身份。")
                _text(item["run_id"], "run_id")
                row = self._connection.execute("SELECT report_json,report_sha256 FROM runs WHERE run_id=?", (item["run_id"],)).fetchone()
                if row is None:
                    _fail("INVALID_BATCH", "成功分析项引用不存在的运行。")
                run = strict_json_load(row["report_json"])
                if sha256(_json_bytes(run)).hexdigest() != row["report_sha256"]:
                    _fail("INVALID_BATCH", "成功分析项引用的运行摘要损坏。")
                expected = {key: run[key] for key in ("run_id", "image_id", "parent_run_id", "plant_id", "sample_id", "evidence_grade", "formal_statistics_eligible")}
                expected.update(measurement_status=run["status"], issue_codes=[issue["code"] for issue in run["issues"]])
                if run["image_id"] != image["image_id"]:
                    _fail("INVALID_BATCH", "成功分析项的图像与运行不匹配。")
            if not expected.keys() <= item.keys() or _json_bytes({key: item[key] for key in expected}) != _json_bytes(expected):
                _fail("INVALID_BATCH", "成功批次项的身份、结果状态或证据与权威记录不一致。")

    def save_batch(self, report):
        report = self._validate_batch(report)
        encoded = _json_bytes(report)
        with self.transaction():
            self._check_batch_references(report)
            previous = self._connection.execute("SELECT report_json FROM batches WHERE batch_id=?", (report["batch_id"],)).fetchone()
            if previous:
                old = strict_json_load(previous[0])
                if old["kind"] != report["kind"] or old["created_at_utc"] != report["created_at_utc"]:
                    _fail("BATCH_ID_CONFLICT", "已有批次身份不能改写。")
                if datetime.fromisoformat(report["updated_at_utc"].replace("Z", "+00:00")) < datetime.fromisoformat(old["updated_at_utc"].replace("Z", "+00:00")):
                    _fail("BATCH_ID_CONFLICT", "不能以较旧状态覆盖当前批次。")
                if previous[0].encode() == encoded:
                    return report
            self._connection.execute("INSERT INTO batches VALUES (?,?,?) ON CONFLICT(batch_id) DO UPDATE SET report_json=excluded.report_json,report_sha256=excluded.report_sha256",
                                     (report["batch_id"], encoded.decode(), sha256(encoded).hexdigest()))
            self._touch()
            self._checkpoint("before_batch_commit")
        return report

    def list_batches(self):
        with self._lock:
            self._ensure_open()
            reports = []
            for row in self._connection.execute("SELECT report_json,report_sha256 FROM batches ORDER BY rowid"):
                report = self._validate_batch(strict_json_load(row[0]))
                if sha256(_json_bytes(report)).hexdigest() != row[1]:
                    _fail("CORRUPT_BATCH", "批次记录摘要不一致。")
                self._check_batch_references(report)
                reports.append(report)
            return reports

    def summary(self):
        with self._lock:
            self._ensure_open()
            project = self._project()
            project.pop("singleton", None)
            counts = {name: self._connection.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
                      for name, table in (("samples", "samples"), ("images", "images"), ("runs", "runs"), ("drafts", "drafts"), ("batches", "batches"))}
            counts["plants"] = self._connection.execute("SELECT COUNT(DISTINCT plant_id) FROM samples").fetchone()[0]
            statuses = {"UNANALYZED": 0, "COMPUTABLE": 0, "NEEDS_REVIEW": 0, "NOT_COMPUTABLE": 0}
            for image in self.list_images():
                run = self.latest_run(image["image_id"])
                statuses[run["status"] if run else "UNANALYZED"] += 1
            return {**project, "counts": counts, "plant_count": counts["plants"], "sample_count": counts["samples"],
                    "image_count": counts["images"], "run_count": counts["runs"], "draft_count": counts["drafts"], "batch_count": counts["batches"],
                    "status_counts": statuses, "formal_statistics_eligible": False, "evidence_grade": "C"}

    def integrity_check(self):
        """Check the supported schema, relational references, JSON and BLOBs."""
        with self._lock:
            self._ensure_open()
            conn = self._connection
            if (conn.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID
                    or conn.execute("PRAGMA user_version").fetchone()[0] != SQLITE_USER_VERSION):
                _fail("UNSUPPORTED_PROJECT_SCHEMA", "文件的应用标记或模式版本不受支持。")
            schema = conn.execute("SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
            observed = {r["name"]: r for r in schema}
            if set(observed) != set(_TABLES) or any(observed[name]["type"] != "table" or _schema_sql(observed[name]["sql"]) != _schema_sql(sql) for name, sql in _TABLES.items()):
                _fail("UNSUPPORTED_PROJECT_SCHEMA", "数据库含未知表、触发器、视图或结构变更。")
            if [r[0] for r in conn.execute("PRAGMA quick_check")] != ["ok"] or conn.execute("PRAGMA foreign_key_check").fetchone():
                _fail("INVALID_PROJECT_DATABASE", "SQLite 完整性或外键检查失败。")
            project = self._project()
            if conn.execute("SELECT COUNT(*) FROM project").fetchone()[0] != 1:
                _fail("INVALID_PROJECT_DATABASE", "项目元数据必须唯一。")
            _text(project["project_id"], "project_id")
            _text(project["name"], "name", maximum=256)
            for key in ("created_at_utc", "updated_at_utc"):
                _time(project[key], key, utc=True)
            for sample in self.list_samples():
                for key in ("sample_id", "plant_id"):
                    _text(sample[key], key)
                _text(sample["group"], "group", maximum=1024, empty=True)
                _time(sample["sampled_at"], "sampled_at", empty=True)
                _time(sample["created_at_utc"], "created_at_utc", utc=True)
            blobs = conn.execute("SELECT sha256 FROM blobs").fetchall()
            for row in blobs:
                self._blob(row[0])
            images = self.list_images()
            self.list_batches()
            for image in images:
                _text(image["image_id"], "image_id")
                _time(image["created_at_utc"], "created_at_utc", utc=True)
                if image["metadata"].get("original_sha256") != image["original_sha256"] or image["format"] not in ("PNG", "JPEG"):
                    _fail("INVALID_PROJECT_DATABASE", "图像来源元数据不一致。")
                self.get_draft(image["image_id"])
            for row in conn.execute("SELECT run_id FROM runs").fetchall():
                self.run_bundle(row[0])
            # Parent creation checks prevent cycles; also reject a hand-edited
            # database that bypassed those checks while leaving valid FKs.
            parents = {row[0]: row[1] for row in conn.execute("SELECT run_id,parent_run_id FROM runs")}
            for start in parents:
                seen, cursor = set(), start
                while cursor is not None:
                    if cursor in seen or cursor not in parents:
                        _fail("INVALID_PARENT_RUN", "运行父版本链缺失或成环。")
                    seen.add(cursor)
                    cursor = parents[cursor]
            return {"schema_version": PROJECT_SCHEMA_VERSION, "blob_count": len(blobs), "image_count": len(images),
                    "run_count": len(parents), "integrity_checked": True, "physical_validation": False}

