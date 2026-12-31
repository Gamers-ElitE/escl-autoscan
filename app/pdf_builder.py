from __future__ import annotations

import os
import secrets
from datetime import datetime
from pathlib import Path
from typing import Sequence

import img2pdf

from app.deskew import deskew_pages


def interleave_duplex_pages(fronts: Sequence[bytes], backs: Sequence[bytes]) -> list[bytes]:
    """
    Combine front pages and reversed back pages in alternating order:
    [F1, B_last, F2, B_last-1, ...].

    If front and back counts differ, remaining pages are appended so no page is lost.
    """
    reversed_backs = list(reversed(backs))
    merged: list[bytes] = []
    max_len = max(len(fronts), len(reversed_backs))
    for idx in range(max_len):
        if idx < len(fronts):
            merged.append(fronts[idx])
        if idx < len(reversed_backs):
            merged.append(reversed_backs[idx])
    return merged


def build_pdf_bytes(jpeg_pages: Sequence[bytes]) -> bytes:
    """Convert one or more JPEG byte buffers into a single PDF using img2pdf."""
    if not jpeg_pages:
        raise ValueError("Keine gescannten Seiten zum Erstellen der PDF vorhanden.")
    return img2pdf.convert(list(jpeg_pages), rotation=img2pdf.Rotation.ifvalid)


def save_pdf_atomic(
    jpeg_pages: Sequence[bytes],
    consume_dir: Path,
    *,
    prefix: str = "scan",
    auto_deskew: bool = False,
) -> Path:
    """
    Optionally deskew JPEG pages, build a PDF, and atomically write it into consume_dir
    via a hidden .tmp file followed by os.replace().
    """
    final_pages = deskew_pages(jpeg_pages) if auto_deskew else jpeg_pages
    pdf_bytes = build_pdf_bytes(final_pages)
    consume_dir.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    token = secrets.token_hex(3)
    final_name = f"{prefix}_{timestamp}_{token}.pdf"
    tmp_path = consume_dir / f".{final_name}.tmp"
    final_path = consume_dir / final_name

    try:
        with open(tmp_path, "wb") as handle:
            handle.write(pdf_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp_path, 0o664)
        except OSError:
            pass
        os.replace(tmp_path, final_path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise

    return final_path
