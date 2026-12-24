"""Bounded, lossless-orientation image ingestion for the local image pipeline.

Coordinates refer to pixel *edges*, not centres.  EXIF orientation and integer
cropping permute/reindex the decoded raster; neither resamples it.  Original
bytes and decoded private EXIF are kept separate from public metadata.  This
module does not claim to correct perspective, lens distortion, or colour.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from math import isfinite
from pathlib import Path
import struct
from typing import Any
import warnings
import zlib

from PIL import ExifTags, Image, ImageFile, UnidentifiedImageError
from PIL.TiffImagePlugin import IFDRational


MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_ORIGINAL_PIXELS = 24_000_000
MAX_ORIGINAL_DIMENSION = 16_384
MAX_ANALYSIS_PIXELS = 1_048_576
MAX_ANALYSIS_DIMENSION = 4096
MAX_PNG_CHUNKS = 100_000
SUPPORTED_FORMATS = frozenset({"PNG", "JPEG"})
SUPPORTED_MODES = frozenset({"1", "L", "RGB", "RGBA", "LA", "P"})


class ImageInputError(ValueError):
    """A reported image/coordinate failure; ``code`` is stable machine data."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class ImportedImage:
    """An immutable record reference containing a mutable Pillow RGB raster.

    Callers must not edit ``rgb`` in place.  Keep ``original_bytes`` and
    ``private_exif`` in a private project area, not a default shared report.
    The exact metadata, including opaque vendor data, remain in the original.
    """

    original_bytes: bytes
    rgb: Image.Image
    metadata: dict
    private_exif: dict


def _number(value: Any, code: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ImageInputError(code, "坐标及变换参数必须是有限数字，不能是布尔值。")
    try:
        result = float(value)
    except (OverflowError, ValueError) as exc:
        raise ImageInputError(code, "坐标及变换参数超出有限浮点数范围。") from exc
    if not isfinite(result):
        raise ImageInputError(code, "坐标及变换参数不能含 NaN 或 Infinity。")
    return result


def map_point(point: list | tuple, matrix: list | tuple) -> list[float]:
    """Map one finite ``[x,y]`` by a finite homogeneous 3-by-3 matrix.

    Mapping itself does not impose an image-domain bound: rectangle corner
    edges at x=width or y=height are valid coordinates.  Measurement/domain
    checks belong to the caller.  Singular point projections are rejected.
    """
    if not isinstance(point, (list, tuple)) or len(point) != 2:
        raise ImageInputError("INVALID_POINT", "点必须为 [x, y]。")
    x, y = (_number(v, "INVALID_POINT") for v in point)
    if (not isinstance(matrix, (list, tuple)) or len(matrix) != 3
            or any(not isinstance(row, (list, tuple)) or len(row) != 3 for row in matrix)):
        raise ImageInputError("INVALID_TRANSFORM", "坐标变换必须为 3×3 矩阵。")
    m = [[_number(v, "INVALID_TRANSFORM") for v in row] for row in matrix]
    divisor = m[2][0] * x + m[2][1] * y + m[2][2]
    if not isfinite(divisor) or divisor == 0:
        raise ImageInputError("INVALID_TRANSFORM", "该点在此变换下没有有限投影。")
    result = [(m[r][0] * x + m[r][1] * y + m[r][2]) / divisor for r in (0, 1)]
    if not all(isfinite(v) for v in result):
        raise ImageInputError("INVALID_TRANSFORM", "坐标变换结果超出有限浮点数范围。")
    return result


def _orientation_matrices(orientation: int, width: int, height: int) -> tuple[list, list]:
    matrices = {
        1: [[1, 0, 0], [0, 1, 0], [0, 0, 1]],
        2: [[-1, 0, width], [0, 1, 0], [0, 0, 1]],
        3: [[-1, 0, width], [0, -1, height], [0, 0, 1]],
        4: [[1, 0, 0], [0, -1, height], [0, 0, 1]],
        5: [[0, 1, 0], [1, 0, 0], [0, 0, 1]],
        6: [[0, -1, height], [1, 0, 0], [0, 0, 1]],
        7: [[0, -1, height], [-1, 0, width], [0, 0, 1]],
        8: [[0, 1, 0], [-1, 0, width], [0, 0, 1]],
    }
    forward = matrices[orientation]
    a, b, tx = forward[0]
    c, d, ty = forward[1]
    # Orthogonal +/-1 permutation matrices have inverse linear part A^T.
    inverse = [[a, c, -(a * tx + c * ty)],
               [b, d, -(b * tx + d * ty)], [0, 0, 1]]
    return forward, inverse


def _safe_private_value(value: Any, depth: int = 0) -> Any:
    """Preserve decoded EXIF values in JSON without pretending opaque is decoded."""
    if depth > 32:
        return {"encoding": "not_expanded", "reason": "metadata_depth_limit",
                "raw_value_preserved_in_original": True}
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return {"encoding": "unicode_escape", "value": value.encode("unicode_escape").decode("ascii")}
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"encoding": "base64", "value": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, IFDRational):
        return {"encoding": "rational", "numerator": _safe_private_value(value.numerator, depth + 1),
                "denominator": _safe_private_value(value.denominator, depth + 1)}
    if isinstance(value, float):
        if isfinite(value):
            return value
        return {"encoding": "nonfinite_float", "value": repr(value)}
    if isinstance(value, (tuple, list)):
        return [_safe_private_value(v, depth + 1) for v in value]
    if isinstance(value, dict):
        return {str(k): _safe_private_value(v, depth + 1) for k, v in value.items()}
    return {"encoding": "not_expanded", "python_type": type(value).__name__,
            "raw_value_preserved_in_original": True}


def _decode_private_exif(exif: Image.Exif, raw_exif: Any) -> dict:
    record = {
        "source": "Pillow decoded EXIF; opaque values remain encoded",
        "complete_raw_metadata_preserved_in_original_bytes": True,
        "embedded_exif": _safe_private_value(raw_exif),
        "tags": {}, "ifds": {}, "decode_warnings": [],
    }
    with warnings.catch_warnings(record=True) as emitted:
        warnings.simplefilter("always")
        for tag, value in exif.items():
            record["tags"][str(tag)] = {"name": ExifTags.TAGS.get(tag, "Unknown"),
                                        "value": _safe_private_value(value)}
        for ifd in (ExifTags.IFD.Exif, ExifTags.IFD.GPSInfo, ExifTags.IFD.Interop,
                    ExifTags.IFD.MakerNote, ExifTags.IFD.IFD1):
            try:
                # Pillow requires an existing EXIF IFD before parsing its sub-IFDs.
                if ifd in (ExifTags.IFD.Interop, ExifTags.IFD.MakerNote) and ExifTags.IFD.Exif not in exif:
                    continue
                decoded = exif.get_ifd(ifd)
                if decoded:
                    names = ExifTags.GPSTAGS if ifd == ExifTags.IFD.GPSInfo else ExifTags.TAGS
                    record["ifds"][ifd.name] = {
                        str(tag): {"name": names.get(tag, "Unknown"),
                                   "value": _safe_private_value(value)}
                        for tag, value in decoded.items()
                    }
            except (OSError, ValueError, TypeError, KeyError, IndexError, SyntaxError, struct.error) as exc:
                record["decode_warnings"].append({"ifd": ifd.name, "error_type": type(exc).__name__,
                                                   "raw_value_preserved_in_original": True})
        # Warning text can contain camera metadata; it belongs in private data only.
        record["decode_warnings"].extend({"message": _safe_private_value(str(item.message))} for item in emitted)
    return record


def _check_png_complete(raw: bytes) -> None:
    """Check every PNG chunk including IEND; no silent truncated-tail acceptance.

    Pillow's decoder is still responsible for pixel stream validity.  The
    strict container profile rejects trailing bytes after IEND and has its own
    chunk count budget.  This function never decompresses pixel data.
    """
    if raw[:8] != b"\x89PNG\r\n\x1a\n":
        raise ImageInputError("CORRUPT_IMAGE", "PNG 文件签名无效。")
    offset, count, saw_idat = 8, 0, False
    view = memoryview(raw)
    while offset < len(raw):
        count += 1
        if count > MAX_PNG_CHUNKS:
            raise ImageInputError("IMAGE_RESOURCE_LIMIT", "PNG 数据块数量超过资源上限。")
        if offset + 12 > len(raw):
            raise ImageInputError("TRUNCATED_IMAGE", "PNG 数据块或文件尾被截断。")
        length = int.from_bytes(raw[offset:offset + 4], "big")
        end = offset + 12 + length
        if end > len(raw):
            raise ImageInputError("TRUNCATED_IMAGE", "PNG 数据块长度超出文件内容。")
        kind = raw[offset + 4:offset + 8]
        if count == 1 and (kind != b"IHDR" or length != 13):
            raise ImageInputError("CORRUPT_IMAGE", "PNG 缺少合法的首个 IHDR 数据块。")
        expected = int.from_bytes(raw[end - 4:end], "big")
        actual = zlib.crc32(view[offset + 4:end - 4]) & 0xFFFFFFFF
        if actual != expected:
            raise ImageInputError("CORRUPT_IMAGE", "PNG 数据块校验失败。")
        saw_idat = saw_idat or kind == b"IDAT"
        if kind == b"IEND":
            if length != 0 or end != len(raw) or not saw_idat:
                raise ImageInputError("CORRUPT_IMAGE", "PNG 的 IEND/IDAT 或尾随数据不符合导入配置。")
            return
        offset = end
    raise ImageInputError("TRUNCATED_IMAGE", "PNG 缺少完整 IEND。")


def _read_bounded(path: str | Path) -> bytes:
    try:
        with Path(path).open("rb") as handle:
            raw = handle.read(MAX_FILE_BYTES + 1)
    except (OSError, TypeError, ValueError) as exc:
        raise ImageInputError("IMAGE_READ_ERROR", "无法读取输入图像文件。") from exc
    if len(raw) > MAX_FILE_BYTES:
        raise ImageInputError("IMAGE_RESOURCE_LIMIT", "原始文件超过 64 MiB 上限。")
    if not raw:
        raise ImageInputError("EMPTY_IMAGE_FILE", "图像文件为空。")
    return raw


def load_image(path: str | Path) -> ImportedImage:
    """Decode one bounded PNG/JPEG, honour EXIF, preserve original bytes.

    No automatic resize, lens correction, perspective correction, exposure
    correction, ICC conversion, alpha compositing, or frame selection occurs.
    Transparent pixels and multi-frame input need an explicit upstream choice
    and are rejected rather than guessed here.
    """
    raw = _read_bounded(path)
    if ImageFile.LOAD_TRUNCATED_IMAGES:
        raise ImageInputError("UNSAFE_DECODER_CONFIG", "截断图像宽容解码开关已开启；本模块要求严格解码。")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(raw)) as header:
                image_format = header.format
                if image_format not in SUPPORTED_FORMATS:
                    raise ImageInputError("UNSUPPORTED_IMAGE_FORMAT", "首版导入支持 PNG 和 JPEG。")
                width, height = header.size
                if (width <= 0 or height <= 0 or width > MAX_ORIGINAL_DIMENSION
                        or height > MAX_ORIGINAL_DIMENSION or width * height > MAX_ORIGINAL_PIXELS):
                    raise ImageInputError("IMAGE_RESOURCE_LIMIT", "原图超过 24,000,000 像素或单边 16384 上限。")
                if getattr(header, "n_frames", 1) != 1 or getattr(header, "is_animated", False):
                    raise ImageInputError("MULTIFRAME_IMAGE", "拒绝动画或多帧文件；需明确导入单帧图像。")
                source_mode = header.mode
                if source_mode not in SUPPORTED_MODES:
                    raise ImageInputError("UNSUPPORTED_IMAGE_MODE", "不支持此像素模式；不静默压缩位深或猜测 CMYK 色彩。")
                if image_format == "PNG":
                    _check_png_complete(raw)
                    # Pillow exposes 16-bit RGB/RGBA PNGs as 8-bit RGB/RGBA
                    # modes.  Inspect IHDR as well as mode to avoid silently
                    # discarding low bytes during the decoder conversion.
                    if raw[24] > 8:
                        raise ImageInputError("UNSUPPORTED_IMAGE_MODE", "首版不接受每通道超过 8 位的 PNG，避免静默降低位深。")
                elif raw[-2:] != b"\xff\xd9":
                    raise ImageInputError("TRUNCATED_IMAGE", "JPEG 缺少文件末尾 EOI；此严格配置不接受尾随数据。")
                header.verify()
            with Image.open(BytesIO(raw)) as decoded:
                decoded.load()
                try:
                    with warnings.catch_warnings(record=True) as exif_warnings:
                        warnings.simplefilter("always")
                        raw_exif = decoded.info.get("exif")
                        orientation_source = "embedded_exif"
                        if raw_exif is None and "Raw profile type exif" in decoded.info:
                            raw_exif = bytes.fromhex("".join(decoded.info["Raw profile type exif"].split("\n")[3:]))
                            orientation_source = "raw_profile_exif"
                        # Image.getexif() can inject an orientation from XMP,
                        # and its XMP regex can take the first digit of an
                        # invalid multi-digit value.  Read actual EXIF bytes
                        # separately; this profile does not guess from XMP.
                        exif = Image.Exif()
                        if raw_exif is not None:
                            if not isinstance(raw_exif, bytes):
                                raise ImageInputError("INVALID_EXIF", "嵌入 EXIF 必须为字节数据。")
                            tiff_bytes = raw_exif[6:] if raw_exif.startswith(b"Exif\x00\x00") else raw_exif
                            if len(tiff_bytes) < 8:
                                raise ImageInputError("INVALID_EXIF", "嵌入 EXIF 没有完整 TIFF 头，不能当作方向缺省。")
                            exif.load(raw_exif)
                        if 274 not in exif:
                            if 274 in decoded.getexif():
                                raise ImageInputError("UNSUPPORTED_ORIENTATION_METADATA", "仅在 XMP 中找到方向；请明确转换为标准 EXIF 方向后导入。")
                            orientation_source = "absent_assumed_identity"
                        orientation = exif.get(274, 1)
                except ImageInputError:
                    raise
                except (OSError, ValueError, TypeError, KeyError, IndexError, SyntaxError, struct.error) as exc:
                    raise ImageInputError("INVALID_EXIF", "EXIF 无法读取，不能确认像素方向。") from exc
                if exif_warnings:
                    raise ImageInputError("INVALID_EXIF", "EXIF 顶层解码产生警告，不能静默接受可能损坏的方向元数据。")
                if isinstance(orientation, bool) or not isinstance(orientation, int) or not 1 <= orientation <= 8:
                    raise ImageInputError("INVALID_EXIF_ORIENTATION", "EXIF 方向必须是 1 至 8 的整数。")
                private = _decode_private_exif(exif, raw_exif)
                if "A" in decoded.getbands() or "transparency" in decoded.info:
                    alpha = decoded.convert("RGBA").getchannel("A")
                    if alpha.getextrema() != (255, 255):
                        raise ImageInputError("TRANSPARENT_IMAGE", "存在非完全不透明像素；不自动以背景色合成。")
                icc_present = bool(decoded.info.get("icc_profile"))
                exif_present = raw_exif is not None
                orientation_present = 274 in exif
                rgb = decoded.convert("RGB")
                operation = {
                    2: Image.Transpose.FLIP_LEFT_RIGHT, 3: Image.Transpose.ROTATE_180,
                    4: Image.Transpose.FLIP_TOP_BOTTOM, 5: Image.Transpose.TRANSPOSE,
                    6: Image.Transpose.ROTATE_270, 7: Image.Transpose.TRANSVERSE,
                    8: Image.Transpose.ROTATE_90,
                }.get(orientation)
                if operation is not None:
                    rgb = rgb.transpose(operation)
                # New raster severs Pillow info/_exif references.  Public PNGs
                # cannot accidentally carry through camera IDs, GPS, or ICC.
                clean = Image.frombytes("RGB", rgb.size, rgb.tobytes())
    except ImageInputError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ImageInputError("IMAGE_RESOURCE_LIMIT", "图像触发解码器的解压资源保护。") from exc
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, struct.error) as exc:
        raise ImageInputError("CORRUPT_IMAGE", "图像解码或完整性检查失败。") from exc
    forward, inverse = _orientation_matrices(orientation, width, height)
    metadata = {
        "original_sha256": sha256(raw).hexdigest(), "source_size_bytes": len(raw),
        "format": image_format, "source_mode": source_mode,
        "original_size": [width, height], "oriented_size": list(clean.size),
        "coordinate_system": "pixel_edges_xy",
        "orientation": orientation, "exif_orientation_present": orientation_present,
        "orientation_source": orientation_source,
        "raw_pixel_edges_to_oriented": forward, "oriented_pixel_edges_to_raw": inverse,
        "exif_present": exif_present, "icc_profile_present": icc_present,
        "exif_decode_has_warnings": bool(private["decode_warnings"]),
        "color_management": "decoded numeric RGB; embedded ICC not applied",
        "metadata_policy": "public allowlist; no EXIF location, identity, or vendor values",
        "operations": [
            {"operation": "mode_to_RGB", "input_mode": source_mode, "color_managed": False},
            {"operation": "exif_orientation", "orientation": orientation, "resampling": False},
            {"operation": "remove_metadata_from_derived_raster"},
        ],
        "perspective_correction_applied": False, "lens_distortion_correction_applied": False,
        "resampled": False,
    }
    return ImportedImage(raw, clean, metadata, private)


def crop_image(imported: ImportedImage, box: list | tuple | None = None) -> tuple[Image.Image, dict]:
    """Select an explicitly requested integer rectangle in oriented coordinates.

    The returned analysis raster is bounded for the S01 kernel.  A large
    original is accepted for inspection, but must be explicitly cropped before
    measurement.  This function never shrinks it or selects a target silently.
    """
    width, height = imported.rgb.size
    if box is None:
        selected = [0, 0, width, height]
    else:
        if (not isinstance(box, (list, tuple)) or len(box) != 4
                or any(isinstance(v, bool) or not isinstance(v, int) for v in box)):
            raise ImageInputError("INVALID_CROP", "裁切框必须为四个整数 [x0, y0, x1, y1]。")
        selected = list(box)
    x0, y0, x1, y1 = selected
    if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
        raise ImageInputError("INVALID_CROP", "裁切框须为原图方向校正后边界内的非空矩形。")
    crop_width, crop_height = x1 - x0, y1 - y0
    if (crop_width > MAX_ANALYSIS_DIMENSION or crop_height > MAX_ANALYSIS_DIMENSION
            or crop_width * crop_height > MAX_ANALYSIS_PIXELS):
        raise ImageInputError("ANALYSIS_RESOURCE_LIMIT", "分析图超过核心像素上限；请明确裁切目标区域，不会自动缩图。")
    crop = imported.rgb.crop(tuple(selected))
    clean = Image.frombytes("RGB", crop.size, crop.tobytes())
    metadata = {
        "coordinate_system": "pixel_edges_xy", "crop_box": selected,
        "analysis_size": [crop_width, crop_height],
        "oriented_to_analysis": [[1, 0, -x0], [0, 1, -y0], [0, 0, 1]],
        "analysis_to_oriented": [[1, 0, x0], [0, 1, y0], [0, 0, 1]],
        "resampled": False, "pixel_size_unchanged": True,
    }
    return clean, metadata


def save_clean_png(image: Image.Image, path: str | Path) -> None:
    """Write an untagged derived PNG, without carrying input metadata forward."""
    if image.mode == "P":
        # Convert the palette to actual channel values before making a fresh
        # image, otherwise frombytes would lose its palette/transparency.
        image = image.convert("RGBA")
    if image.mode not in {"1", "L", "LA", "RGB", "RGBA"}:
        raise ImageInputError("UNSUPPORTED_IMAGE_MODE", "派生 PNG 只支持明确的 1/8 位灰度或 RGB(A) 像素。")
    clean = Image.frombytes(image.mode, image.size, image.tobytes())
    try:
        clean.save(path, format="PNG")
    except (OSError, ValueError) as exc:
        raise ImageInputError("IMAGE_WRITE_ERROR", "派生 PNG 写入失败。") from exc
