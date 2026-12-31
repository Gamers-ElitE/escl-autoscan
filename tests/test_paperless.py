from __future__ import annotations

import io
from pathlib import Path
from typing import Callable

import httpx
import pytest
from PIL import Image

from app.config import Settings
from app.escl import ScannerStatus
from app.manager import ScanManager
from app.paperless import PaperlessClient, PaperlessError


def _jpeg() -> bytes:
    img = Image.new("RGB", (40, 60), color=(240, 240, 240))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


class _FakeEscl:
    async def aclose(self) -> None:
        return None

    async def get_status(self) -> ScannerStatus:
        return ScannerStatus(state="Idle", adf_state="ScannerAdfEmpty")

    async def get_model_name(self) -> str | None:
        return "HP OfficeJet 8010 series"

    async def scan_pages(
        self,
        *,
        input_source: str,
        dpi: int,
        color_mode: str,
        on_page: Callable[[int], None] | None = None,
    ) -> list[bytes]:
        return [_jpeg()]


@pytest.mark.asyncio
async def test_paperless_client_uploads_pdf_with_token_header():
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("Authorization")
        captured["body"] = request.read()
        return httpx.Response(200, text='"task-uuid-1234"')

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = PaperlessClient("http://paperless.local:8000/", "secret-token", client=http_client)
        task_id = await client.upload_pdf(b"%PDF-1.4 sample", "scan_test.pdf")

    assert task_id == "task-uuid-1234"
    assert captured["method"] == "POST"
    assert captured["url"] == "http://paperless.local:8000/api/documents/post_document/"
    assert captured["auth"] == "Token secret-token"
    assert b"scan_test.pdf" in captured["body"]
    assert b"%PDF-1.4 sample" in captured["body"]


@pytest.mark.asyncio
async def test_paperless_client_raises_on_auth_error():
    transport = httpx.MockTransport(lambda req: httpx.Response(401, text="Invalid token"))
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = PaperlessClient("http://paperless.local:8000", "bad-token", client=http_client)
        with pytest.raises(PaperlessError, match="Authentifizierung"):
            await client.upload_pdf(b"%PDF-1.4", "test.pdf")


@pytest.mark.asyncio
async def test_manager_uses_paperless_api_mode_and_fallback(tmp_path: Path):
    uploaded: list[tuple[str, bytes]] = []

    class FakePaperless:
        def __init__(self, fail: bool = False) -> None:
            self.fail = fail

        async def aclose(self) -> None:
            return None

        async def upload_pdf(self, pdf_bytes: bytes, filename: str) -> str:
            if self.fail:
                raise PaperlessError("Paperless offline")
            uploaded.append((filename, pdf_bytes))
            return "task-1"

    # 1. Successful API upload writes nothing to consume_dir
    settings = Settings(
        printer_url="https://192.168.1.100",
        consume_dir=tmp_path,
        poll_interval=4.0,
        offline_poll_interval=30.0,
        debounce_seconds=0.05,
        default_dpi=300,
        default_color_mode="RGB24",
        auto_scan_enabled=False,
        auto_deskew=False,
        paperless_url="http://paperless.local:8000",
        paperless_api_token="tok",
        paperless_fallback_to_consume=False,
    )
    mgr = ScanManager(settings, escl_client=_FakeEscl(), paperless_client=FakePaperless(fail=False))
    try:
        state = mgr.get_state()
        assert state["settings"]["delivery_mode"] == "paperless_api"
        assert state["settings"]["delivery_target"] == "http://paperless.local:8000"
        assert "paperless_api_token" not in state["settings"]

        info = await mgr.scan_adf_manual()
        assert info.status == "ok"
        assert len(uploaded) == 1
        assert uploaded[0][1].startswith(b"%PDF-")
        assert list(tmp_path.glob("*.pdf")) == []
    finally:
        await mgr.stop()

    # 2. Failed API upload with fallback enabled writes locally to consume_dir
    settings_fb = Settings(
        printer_url="https://192.168.1.100",
        consume_dir=tmp_path,
        poll_interval=4.0,
        offline_poll_interval=30.0,
        debounce_seconds=0.05,
        default_dpi=300,
        default_color_mode="RGB24",
        auto_scan_enabled=False,
        auto_deskew=False,
        paperless_url="http://paperless.local:8000",
        paperless_api_token="tok",
        paperless_fallback_to_consume=True,
    )
    mgr_fb = ScanManager(settings_fb, escl_client=_FakeEscl(), paperless_client=FakePaperless(fail=True))
    try:
        info_fb = await mgr_fb.scan_adf_manual()
        assert info_fb.status == "ok"
        assert "Fallback" in info_fb.message or "lokal" in info_fb.message
        assert len(list(tmp_path.glob("adf_*.pdf"))) == 1
    finally:
        await mgr_fb.stop()
