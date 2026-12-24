"""Image diagnostics and conservative acquisition declarations.

Thresholds are documented engineering review triggers, NOT a validated
sharpness/accuracy classifier. White backgrounds are not counted as specimen
overexposure. Human review is still required for complex backgrounds, shadows,
anatomy, physical planarity and hidden acquisition defects.
"""
from __future__ import annotations

import numpy as np

QUALITY_VERSION = "simple-background-review-1"


def assess_quality(image, rows, config, metadata):
    rgb = np.asarray(image, dtype=np.int32)
    gray = (77 * rgb[:, :, 0] + 150 * rgb[:, :, 1] + 29 * rgb[:, :, 2] + 128) // 256
    mask = np.array([[v == "1" for v in row] for row in rows], dtype=bool)
    issues = []
    def add(code, severity, message):
        issues.append({"code": code, "severity": severity, "message": message, "source": "image_qc"})
    fg = gray[mask]
    bg = gray[~mask]
    contrast = abs(float(fg.mean()) - float(bg.mean())) if fg.size and bg.size else None
    # Boundary gradient avoids the all-white-background dominating blur proxy.
    gradients = []
    for a, b, ma, mb in ((gray[:, 1:], gray[:, :-1], mask[:, 1:], mask[:, :-1]),
                         (gray[1:, :], gray[:-1, :], mask[1:, :], mask[:-1, :])):
        selected = np.abs(a - b)[ma != mb]
        if selected.size:
            gradients.append(selected)
    boundary_gradient = float(np.concatenate(gradients).mean()) if gradients else None
    clipped_fraction = float(np.all(rgb[mask] >= 250, axis=1).mean()) if fg.size else None
    diagnostics = {
        "quality_algorithm_version": QUALITY_VERSION,
        "threshold_evidence": "engineering_review_triggers_not_physical_acceptance",
        "gray_dynamic_range": int(gray.max() - gray.min()),
        "foreground_background_mean_contrast": contrast,
        "mean_boundary_gray_step": boundary_gradient,
        "foreground_all_channels_ge_250_fraction": clipped_fraction,
        "thresholds": {"gray_dynamic_range_min": 16, "fg_bg_contrast_min": 12,
                       "boundary_step_min": 8, "foreground_clipped_fraction_max": 0.2},
        "human_quality_reviewed": config["context"]["quality_reviewed"],
        "not_detected_automatically": ["physical_planarity", "perspective", "lens_distortion",
                                      "curl", "occlusion", "petiolule", "true_leaflet_identity"],
    }
    if diagnostics["gray_dynamic_range"] < 16:
        add("LOW_IMAGE_CONTRAST", "review", "灰度动态范围较小，需检查曝光与前景可分性。")
    if contrast is not None and contrast < 12:
        add("LOW_SEGMENTATION_CONTRAST", "review", "前景与背景灰度均值接近，需检查掩膜。")
    if boundary_gradient is not None and boundary_gradient < 8:
        add("WEAK_BOUNDARY_GRADIENT", "review", "候选边界灰度变化较弱，需检查模糊或分割位置。")
    if clipped_fraction is not None and clipped_fraction > 0.2:
        add("FOREGROUND_HIGHLIGHT_REVIEW", "review", "较多前景像素接近白色，需检查高光与目标选择。")
    if not config["context"]["quality_reviewed"]:
        add("IMAGE_QUALITY_UNREVIEWED", "review", "照片质量尚未人工复核；自动诊断不能确认拍摄合格。")
    if not config["context"]["mask_reviewed"]:
        add("SEGMENTATION_UNREVIEWED", "review", "阈值分割尚未人工复核，不能确认边界和小叶柄排除。")
    geometry = config["geometry"]
    if geometry["view"] == "strong_perspective":
        add("UNSUPPORTED_PERSPECTIVE", "error", "已声明强透视；本版本没有平面重映射，须垂直重拍。")
    elif geometry["view"] == "unverified":
        add("CAMERA_VIEW_UNVERIFIED", "review", "镜头与样品平面的垂直关系尚未确认；单标尺不能纠正透视。")
    if geometry["lens_distortion"] == "strong":
        add("UNSUPPORTED_LENS_DISTORTION", "error", "已声明明显镜头畸变；本版本不支持相机内参矫正，须换镜头或重拍。")
    elif geometry["lens_distortion"] == "unverified":
        add("LENS_DISTORTION_UNVERIFIED", "review", "镜头畸变程度尚未确认。")
    if metadata.get("icc_profile_present", False):
        add("ICC_PROFILE_NOT_APPLIED", "review", "原图含 ICC 配置；本版本保留其来源但未作颜色管理，颜色阈值须复核。")
    if metadata.get("exif_decode_has_warnings", False):
        add("PRIVATE_EXIF_PARTIALLY_DECODED", "review", "部分私有 EXIF 未能完整解码，原始字节已保留；请核对来源记录。")
    return {"diagnostics": diagnostics, "issues": issues}

