from __future__ import annotations

import io
import stat
from pathlib import Path

from PIL import Image, ImageDraw

from app.deskew import deskew_jpeg, estimate_skew_angle
from app.pdf_builder import save_pdf_atomic


def _make_text_page_jpeg(skew_degrees: float = 0.0) -> bytes:
    """Create a synthetic white document page with crisp horizontal text-like lines, rotated by skew_degrees."""
    img = Image.new("RGB", (800, 1100), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    for y in range(120, 980, 42):
        # Draw segmented dark bars simulating text words on lines
        for x in range(100, 680, 95):
            draw.rectangle([x, y, x + 70, y + 10], fill=(20, 20, 20))

    if skew_degrees != 0.0:
        img = img.rotate(
            skew_degrees,
            resample=Image.Resampling.BICUBIC,
            expand=False,
            fillcolor=(255, 255, 255),
        )

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92, dpi=(300, 300))
    return buf.getvalue()


def test_deskew_corrects_positive_and_negative_skew():
    # A page rotated +3.0° CCW needs approximately -3.0° to become horizontal again
    skewed_pos = _make_text_page_jpeg(skew_degrees=3.0)
    fixed_pos, angle_pos = deskew_jpeg(skewed_pos)
    assert -3.5 <= angle_pos <= -2.5
    with Image.open(io.BytesIO(fixed_pos)) as result_img:
        residual = estimate_skew_angle(result_img)
        assert abs(residual) <= 0.4

    # A page rotated -2.5° CCW needs approximately +2.5°
    skewed_neg = _make_text_page_jpeg(skew_degrees=-2.5)
    fixed_neg, angle_neg = deskew_jpeg(skewed_neg)
    assert 2.0 <= angle_neg <= 3.0
    with Image.open(io.BytesIO(fixed_neg)) as result_img:
        residual = estimate_skew_angle(result_img)
        assert abs(residual) <= 0.4


def test_deskew_leaves_straight_page_untouched():
    straight = _make_text_page_jpeg(skew_degrees=0.0)
    out, angle = deskew_jpeg(straight)
    assert angle == 0.0
    assert out == straight


def test_deskew_skips_blank_page():
    blank = Image.new("RGB", (600, 800), color=(255, 255, 255))
    buf = io.BytesIO()
    blank.save(buf, format="JPEG")
    raw = buf.getvalue()
    out, angle = deskew_jpeg(raw)
    assert angle == 0.0
    assert out == raw


def test_save_pdf_atomic_with_deskew_and_permissions(tmp_path: Path):
    skewed = _make_text_page_jpeg(skew_degrees=2.5)
    out = save_pdf_atomic([skewed], tmp_path, prefix="deskew", auto_deskew=True)
    assert out.exists()
    assert out.read_bytes().startswith(b"%PDF-")
    mode = stat.S_IMODE(out.stat().st_mode)
    assert mode == 0o664
