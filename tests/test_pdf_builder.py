from __future__ import annotations

import io
from pathlib import Path

from PIL import Image

from app.pdf_builder import (
    build_pdf_bytes,
    generate_scan_filename,
    interleave_duplex_pages,
    save_pdf_atomic,
)


def _make_jpeg(color: tuple[int, int, int]) -> bytes:
    img = Image.new("RGB", (60, 80), color=color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def test_interleave_duplex_equal_counts():
    fronts = [b"F1", b"F2", b"F3"]
    # When flipping the stack, backs are scanned in reverse order: B3, B2, B1
    backs = [b"B3", b"B2", b"B1"]
    assert interleave_duplex_pages(fronts, backs) == [b"F1", b"B1", b"F2", b"B2", b"F3", b"B3"]


def test_interleave_duplex_unequal_counts_preserves_all_pages():
    fronts = [b"F1", b"F2", b"F3"]
    backs = [b"B2", b"B1"]
    assert interleave_duplex_pages(fronts, backs) == [b"F1", b"B1", b"F2", b"B2", b"F3"]


def test_generate_scan_filename_has_no_digits():
    for prefix in ("auto_adf", "duplex", "platen"):
        name = generate_scan_filename(prefix)
        assert name.startswith(f"{prefix}_")
        assert name.endswith(".pdf")
        assert not any(ch.isdigit() for ch in name), f"Filename should not contain digits: {name}"


def test_save_pdf_atomic_creates_valid_pdf_without_tmp_leftover(tmp_path: Path):
    pages = [_make_jpeg((255, 0, 0)), _make_jpeg((0, 0, 255))]
    pdf_bytes = build_pdf_bytes(pages)
    assert pdf_bytes.startswith(b"%PDF-")

    out_path = save_pdf_atomic(pages, tmp_path, prefix="test")
    assert out_path.exists()
    assert out_path.suffix == ".pdf"
    assert out_path.name.startswith("test_")
    assert out_path.read_bytes().startswith(b"%PDF-")

    # Ensure no .tmp files remain in consume_dir
    leftovers = [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []
