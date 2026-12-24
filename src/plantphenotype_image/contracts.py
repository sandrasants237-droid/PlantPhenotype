"""Strict, bounded image-analysis configuration, independent of the S01 contract."""
from __future__ import annotations

from copy import deepcopy
import json
from math import isfinite

from plantphenotype.contracts import canonical_json_bytes, parse_request
from . import PIPELINE_SCHEMA_VERSION

MAX_CONFIG_BYTES = 4 * 1024 * 1024
MAX_EDITS = 128


class ImageContractError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def fail(message):
    raise ImageContractError("INVALID_IMAGE_CONFIG", message)


def keys(value, required, optional=()):
    if not isinstance(value, dict) or set(value) - set(required) - set(optional) or set(required) - set(value):
        fail("字段缺失、多余或对象类型错误；要求字段：" + ", ".join(sorted(required)))


def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        fail("坐标/数值须为有限数字。")
    try:
        finite = isfinite(value)
    except OverflowError:
        finite = False
    if not finite or abs(value) > 1e9:
        fail("坐标/数值须为有限数且绝对值不超过 1e9。")


def point(value, integer=False):
    if not isinstance(value, list) or len(value) != 2:
        fail("点必须为 [x,y]。")
    for x in value:
        number(x)
        if integer and type(x) is not int:
            fail("像素索引必须是整数。")


def box(value):
    if not isinstance(value, list) or len(value) != 4 or any(type(x) is not int for x in value):
        fail("矩形必须是 4 个整数的 [x0,y0,x1,y1]。")
    if not (0 <= value[0] < value[2] <= 16384 and 0 <= value[1] < value[3] <= 16384):
        fail("矩形坐标次序或边界不合法。")


def parse_config(value: dict) -> dict:
    """Validate semantics and return an independent copy, never silently infer review."""
    if not isinstance(value, dict):
        fail("配置必须为对象。")
    try:
        raw = canonical_json_bytes(value)
    except (ValueError, TypeError, RecursionError, OverflowError) as exc:
        fail("配置不是有限、可编码的 JSON：" + str(exc))
    if len(raw) > MAX_CONFIG_BYTES:
        fail("配置超过 4 MiB。")
    required = {"pipeline_schema_version", "project_id", "plant_id", "sample_id", "image_id", "mask_id",
                "run_id", "parent_run_id", "data_origin", "sample_kind", "crop_box", "segmentation",
                "mask_edits", "calibration", "landmarks", "geometry", "context"}
    keys(value, required)
    if value["pipeline_schema_version"] != PIPELINE_SCHEMA_VERSION:
        fail("不支持的图像配置版本。")
    if value["crop_box"] is not None:
        box(value["crop_box"])
    seg = value["segmentation"]
    if not isinstance(seg, dict):
        fail("segmentation 必须是对象。")
    if seg.get("method") == "otsu":
        keys(seg, {"method", "foreground"}, {"roi"})
        if seg["foreground"] not in ("dark", "light"):
            fail("foreground 必须为 dark 或 light。")
    elif seg.get("method") == "rgb_range":
        keys(seg, {"method", "lower", "upper"}, {"roi"})
        for name in ("lower", "upper"):
            if not isinstance(seg[name], list) or len(seg[name]) != 3 or any(type(x) is not int or not 0 <= x <= 255 for x in seg[name]):
                fail("RGB 范围须为 3 个 0..255 整数。")
        if any(a > b for a, b in zip(seg["lower"], seg["upper"])):
            fail("RGB lower 不能大于 upper。")
    else:
        fail("仅支持 otsu 与 rgb_range。")
    if "roi" in seg:
        box(seg["roi"])
    edits = value["mask_edits"]
    if not isinstance(edits, list) or len(edits) > MAX_EDITS:
        fail("mask_edits 必须为至多 128 项的数组。")
    for edit in edits:
        if not isinstance(edit, dict):
            fail("每条编辑必须为对象。")
        op = edit.get("op")
        if op == "keep_component":
            keys(edit, {"op", "seed"})
            point(edit["seed"], integer=True)
        elif op in ("paint_rect", "paint_pixels"):
            key = "box" if op == "paint_rect" else "points"
            keys(edit, {"op", key, "value"})
            if type(edit["value"]) is not int or edit["value"] not in (0, 1):
                fail("编辑 value 必须为整数 0 或 1。")
            if key == "box":
                box(edit[key])
            else:
                if not isinstance(edit[key], list) or not 1 <= len(edit[key]) <= 65536:
                    fail("paint_pixels 需要 1..65536 个像素。")
                for p in edit[key]:
                    point(p, integer=True)
        else:
            fail("不支持的掩膜编辑操作。")
    cal = value["calibration"]
    if cal is not None:
        keys(cal, {"calibration_id", "start_xy", "end_xy", "reference_length_mm"})
        point(cal["start_xy"])
        point(cal["end_xy"])
        number(cal["reference_length_mm"])
        if cal["reference_length_mm"] <= 0:
            fail("reference_length_mm 必须为正数。")
        # Reuse the frozen core ID/type validation without pretending its mask
        # is the photo. Geometric domain errors are assessed by the pipeline.
        if not isinstance(cal["calibration_id"], str) or not cal["calibration_id"].strip() or len(cal["calibration_id"]) > 128:
            fail("calibration_id 非法。")
    keys(value["geometry"], {"view", "lens_distortion"})
    if value["geometry"]["view"] not in ("perpendicular_declared", "unverified", "strong_perspective"):
        fail("不支持的 view 声明。")
    if value["geometry"]["lens_distortion"] not in ("negligible_declared", "unverified", "strong"):
        fail("不支持的 lens_distortion 声明。")
    context = value["context"]
    if not isinstance(context, dict) or "quality_reviewed" not in context or type(context["quality_reviewed"]) is not bool:
        fail("context.quality_reviewed 必须为布尔值。")
    core_context = {k: v for k, v in context.items() if k != "quality_reviewed"}
    core = {k: value[k] for k in ("project_id", "plant_id", "sample_id", "image_id", "mask_id", "run_id",
                                  "parent_run_id", "data_origin", "sample_kind", "landmarks")}
    check_cal = None if cal is None else {"calibration_id": cal["calibration_id"], "method": "uniform_scale", "unit": "mm",
                                          "coordinate_system": "pixel_edges_xy", "geometry_status": "unverified", "mm_per_pixel": 1}
    core.update(schema_version="0.1.0", mask={"encoding": "binary_rows", "coordinate_system": "pixel_edges_xy", "rows": ["1"]},
                calibration=check_cal, context=core_context)
    parse_request(core)
    return deepcopy(value)


def loads_config(raw: bytes | str) -> dict:
    if isinstance(raw, str):
        try:
            raw = raw.encode("utf-8")
        except UnicodeError as exc:
            fail(str(exc))
    if not isinstance(raw, bytes) or len(raw) > MAX_CONFIG_BYTES:
        fail("配置必须为 UTF-8 JSON，最多 4 MiB。")
    def unique(pairs):
        obj = {}
        for k, v in pairs:
            if k in obj:
                fail("JSON 重复字段：" + k)
            obj[k] = v
        return obj
    def constant(value):
        fail("不允许 JSON 常量：" + value)
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=constant)
        return parse_config(value)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        fail("无效 JSON：" + str(exc))

