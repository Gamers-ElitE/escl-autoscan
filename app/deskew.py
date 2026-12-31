from __future__ import annotations

import io
import logging
from typing import Sequence

import numpy as np
from PIL import Image, ImageOps

logger = logging.getLogger(__name__)


def _otsu_threshold(gray: np.ndarray) -> int:
    """Compute Otsu binarization threshold on a uint8 grayscale array."""
    hist = np.bincount(gray.ravel(), minlength=256).astype(np.float64)
    total = hist.sum()
    if total <= 0:
        return 128

    bins = np.arange(256, dtype=np.float64)
    sum_total = float(np.dot(hist, bins))
    weight_bg = np.cumsum(hist)
    weight_fg = total - weight_bg
    sum_bg = np.cumsum(hist * bins)

    valid = (weight_bg > 0) & (weight_fg > 0)
    if not np.any(valid):
        return 128

    mean_bg = np.zeros(256, dtype=np.float64)
    mean_fg = np.zeros(256, dtype=np.float64)
    mean_bg[valid] = sum_bg[valid] / weight_bg[valid]
    mean_fg[valid] = (sum_total - sum_bg[valid]) / weight_fg[valid]

    between_var = weight_bg * weight_fg * ((mean_bg - mean_fg) ** 2)
    return int(np.argmax(between_var))


def _projection_score(mask_img: Image.Image, angle: float) -> float:
    """Score horizontal text-line sharpness after rotating binary ink mask by `angle` degrees."""
    rotated = mask_img.rotate(angle, resample=Image.Resampling.BILINEAR, fillcolor=0)
    arr = np.asarray(rotated, dtype=np.float64)
    profile = arr.sum(axis=1)
    diffs = np.diff(profile)
    return float(np.dot(diffs, diffs))


def estimate_skew_angle(
    image: Image.Image,
    *,
    max_angle: float = 7.0,
    min_angle: float = 0.3,
    min_improvement: float = 1.03,
) -> float:
    """
    Estimate the counter-clockwise rotation angle (in degrees) needed to straighten a scanned page.
    Returns 0.0 if the page is already straight or has insufficient text/line structure.
    """
    gray_img = image.convert("L")

    # Downscale to ~700px width for fast, noise-resistant estimation
    max_dim = 700
    if gray_img.width > max_dim:
        scale = max_dim / gray_img.width
        new_h = max(1, int(gray_img.height * scale))
        gray_img = gray_img.resize((max_dim, new_h), Image.Resampling.BILINEAR)

    arr = np.asarray(gray_img, dtype=np.uint8)

    # Crop 4% margins to ignore dark ADF border shadows
    h, w = arr.shape
    my, mx = max(1, int(h * 0.04)), max(1, int(w * 0.04))
    if h > 2 * my + 20 and w > 2 * mx + 20:
        arr = arr[my : h - my, mx : w - mx]

    threshold = min(_otsu_threshold(arr), 220)
    ink_mask = (arr < threshold).astype(np.uint8) * 255
    ink_ratio = float(np.count_nonzero(ink_mask)) / float(ink_mask.size)

    # Skip blank sheets or dark full-bleed photos
    if ink_ratio < 0.003 or ink_ratio > 0.65:
        return 0.0

    mask_img = Image.fromarray(ink_mask)
    zero_score = _projection_score(mask_img, 0.0)
    if zero_score <= 0.0:
        return 0.0

    # Pass 1: coarse search in 0.5° steps
    coarse_angles = np.arange(-max_angle, max_angle + 0.01, 0.5)
    best_angle = 0.0
    best_score = zero_score
    for angle in coarse_angles:
        score = _projection_score(mask_img, float(angle))
        if score > best_score:
            best_score = score
            best_angle = float(angle)

    # Pass 2: fine search ±0.5° around best coarse angle in 0.1° steps
    fine_start = max(-max_angle, best_angle - 0.5)
    fine_end = min(max_angle, best_angle + 0.5)
    for angle in np.arange(fine_start, fine_end + 0.001, 0.1):
        score = _projection_score(mask_img, float(angle))
        if score > best_score:
            best_score = score
            best_angle = float(angle)

    best_angle = round(best_angle, 2)
    if abs(best_angle) < min_angle:
        return 0.0
    if best_score < zero_score * min_improvement:
        return 0.0

    return best_angle


def _pick_fill_color(image: Image.Image) -> int | tuple[int, int, int]:
    """Use clean paper white for rotated corners."""
    if image.mode == "RGB":
        return (255, 255, 255)
    return 255


def deskew_jpeg(
    jpeg_bytes: bytes,
    *,
    max_angle: float = 7.0,
    min_angle: float = 0.3,
) -> tuple[bytes, float]:
    """
    Straighten a slightly skewed JPEG page.
    Returns (resulting_jpeg_bytes, applied_angle_degrees).
    If no correction is needed, returns the original bytes untouched (no re-encoding).
    """
    with Image.open(io.BytesIO(jpeg_bytes)) as raw_img:
        dpi = raw_img.info.get("dpi")
        img = ImageOps.exif_transpose(raw_img)
        angle = estimate_skew_angle(img, max_angle=max_angle, min_angle=min_angle)
        if angle == 0.0:
            return jpeg_bytes, 0.0

        work = img if img.mode in ("RGB", "L") else img.convert("RGB")
        fill = _pick_fill_color(work)
        rotated = work.rotate(
            angle,
            resample=Image.Resampling.BICUBIC,
            expand=False,
            fillcolor=fill,
        )

        out = io.BytesIO()
        save_kwargs: dict[str, object] = {"format": "JPEG", "quality": 92}
        if work.mode == "RGB":
            save_kwargs["subsampling"] = 0
        if dpi:
            save_kwargs["dpi"] = dpi
        rotated.save(out, **save_kwargs)
        return out.getvalue(), angle


def deskew_pages(jpeg_pages: Sequence[bytes]) -> list[bytes]:
    """Apply auto-deskew to a sequence of JPEG page buffers."""
    processed: list[bytes] = []
    for idx, page in enumerate(jpeg_pages, start=1):
        try:
            fixed, angle = deskew_jpeg(page)
            if angle != 0.0:
                logger.info("Auto-Deskew: Seite %d um %+.1f° geradegerückt.", idx, angle)
            processed.append(fixed)
        except Exception as exc:
            logger.warning("Auto-Deskew für Seite %d übersprungen: %s", idx, exc)
            processed.append(page)
    return processed
