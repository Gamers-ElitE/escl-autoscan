from __future__ import annotations

import asyncio
import io
from datetime import datetime
from pathlib import Path
from typing import Callable

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.config import Settings, is_in_quiet_hours, parse_quiet_hours_env
from app.escl import EsclError, ScannerStatus
from app.main import create_app
from app.manager import ScanManager


def _jpeg(rgb: tuple[int, int, int]) -> bytes:
    img = Image.new("RGB", (40, 60), color=rgb)
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


class FakeEsclClient:
    def __init__(self) -> None:
        self.status = ScannerStatus(state="Idle", adf_state="ScannerAdfEmpty", version="2.63")
        self.offline = False
        self.model = "HP OfficeJet 8010 series"
        self.scan_batches: list[list[bytes]] = []
        self.scan_calls: list[tuple[str, int, str]] = []
        self.status_calls: int = 0

    async def aclose(self) -> None:
        return None

    async def get_status(self) -> ScannerStatus:
        self.status_calls += 1
        if self.offline:
            raise EsclError("Drucker offline")
        return self.status

    async def get_model_name(self) -> str | None:
        return self.model

    async def scan_pages(
        self,
        *,
        input_source: str,
        dpi: int,
        color_mode: str,
        on_page: Callable[[int], None] | None = None,
    ) -> list[bytes]:
        self.scan_calls.append((input_source, dpi, color_mode))
        pages = self.scan_batches.pop(0) if self.scan_batches else [_jpeg((10, 20, 30))]
        if on_page:
            on_page(len(pages))
        return pages


def _make_settings(consume_dir: Path, **overrides) -> Settings:
    base = dict(
        printer_url="https://192.168.1.100",
        consume_dir=consume_dir,
        poll_interval=4.0,
        offline_poll_interval=30.0,
        debounce_seconds=0.05,
        default_dpi=300,
        default_color_mode="RGB24",
        auto_scan_enabled=True,
        quiet_hours_enabled=False,
        quiet_hours_start="22:00",
        quiet_hours_end="07:00",
        log_level="INFO",
    )
    base.update(overrides)
    return Settings(**base)


def test_quiet_hours_parsing_and_overnight_windows():
    assert parse_quiet_hours_env("") == (False, "22:00", "07:00")
    assert parse_quiet_hours_env("22:30-06:45") == (True, "22:30", "06:45")
    assert parse_quiet_hours_env("invalid") == (False, "22:00", "07:00")

    # Overnight window 22:00 -> 07:00
    assert is_in_quiet_hours(True, "22:00", "07:00", datetime(2026, 12, 31, 23, 15)) is True
    assert is_in_quiet_hours(True, "22:00", "07:00", datetime(2026, 12, 31, 6, 59)) is True
    assert is_in_quiet_hours(True, "22:00", "07:00", datetime(2026, 12, 31, 7, 0)) is False
    assert is_in_quiet_hours(True, "22:00", "07:00", datetime(2026, 12, 31, 14, 0)) is False

    # Same-day window 12:00 -> 14:00
    assert is_in_quiet_hours(True, "12:00", "14:00", datetime(2026, 12, 31, 13, 0)) is True
    assert is_in_quiet_hours(True, "12:00", "14:00", datetime(2026, 12, 31, 15, 0)) is False

    # Disabled
    assert is_in_quiet_hours(False, "22:00", "07:00", datetime(2026, 12, 31, 23, 30)) is False


@pytest.mark.asyncio
async def test_offline_exponential_backoff_and_refresh_reset(tmp_path: Path):
    fake = FakeEsclClient()
    fake.offline = True
    mgr = ScanManager(_make_settings(tmp_path, poll_interval=4.0, offline_poll_interval=30.0), escl_client=fake)

    try:
        await mgr.poll_once()
        assert mgr.compute_poll_schedule() == ("offline_backoff", 5.0)

        await mgr.poll_once()
        assert mgr.compute_poll_schedule() == ("offline_backoff", 10.0)

        await mgr.poll_once()
        assert mgr.compute_poll_schedule() == ("offline_backoff", 20.0)

        await mgr.poll_once()
        assert mgr.compute_poll_schedule() == ("offline_backoff", 30.0)

        # Printer comes back online -> refresh_now immediately restores active polling
        fake.offline = False
        state = await mgr.refresh_now()
        assert state["printer"]["online"] is True
        assert mgr.compute_poll_schedule() == ("active", 4.0)
    finally:
        await mgr.stop()


@pytest.mark.asyncio
async def test_polling_pauses_when_autoscan_off_or_quiet_hours(tmp_path: Path):
    fake = FakeEsclClient()
    fake.status = ScannerStatus(state="Idle", adf_state="ScannerAdfLoaded")
    night_clock = lambda: datetime(2026, 12, 31, 23, 30)

    # 1. Auto-Scan OFF + no UI -> paused indefinitely
    mgr_off = ScanManager(_make_settings(tmp_path, auto_scan_enabled=False), escl_client=fake)
    try:
        assert mgr_off.compute_poll_schedule() == ("paused_autoscan_off", None)
        mgr_off.mark_ui_active()
        assert mgr_off.compute_poll_schedule() == ("ui_only", 4.0)
    finally:
        await mgr_off.stop()

    # 2. Quiet hours active -> paused without UI, and auto-scan suppressed even if polled
    mgr_quiet = ScanManager(
        _make_settings(
            tmp_path,
            auto_scan_enabled=True,
            quiet_hours_enabled=True,
            quiet_hours_start="22:00",
            quiet_hours_end="07:00",
            debounce_seconds=0.0,
        ),
        escl_client=fake,
        now_provider=night_clock,
    )
    try:
        mode, delay = mgr_quiet.compute_poll_schedule()
        assert mode == "paused_quiet_hours"
        assert delay is not None and delay > 60.0

        await mgr_quiet.poll_once()
        assert len(fake.scan_calls) == 0  # Auto-scan suppressed during quiet hours
    finally:
        await mgr_quiet.stop()


@pytest.mark.asyncio
async def test_auto_scan_two_stage_debounce_and_wait_for_empty(tmp_path: Path):
    fake = FakeEsclClient()
    fake.scan_batches = [[_jpeg((255, 0, 0)), _jpeg((0, 255, 0))]]
    mgr = ScanManager(_make_settings(tmp_path, debounce_seconds=0.05), escl_client=fake)

    try:
        fake.status = ScannerStatus(state="Idle", adf_state="ScannerAdfLoaded")
        await mgr.poll_once()
        assert len(fake.scan_calls) == 0
        # While debounce is active, scheduler switches to fast cadence <= 1.0s
        mode, delay = mgr.compute_poll_schedule()
        assert mode == "debounce"
        assert delay is not None and delay <= 1.0

        await asyncio.sleep(0.06)
        await mgr.poll_once()
        assert len(fake.scan_calls) == 1
        assert fake.scan_calls[0] == ("Feeder", 300, "RGB24")
        assert len(list(tmp_path.glob("auto_adf_*.pdf"))) == 1

        # Must not trigger again while ADF stays loaded
        await asyncio.sleep(0.06)
        await mgr.poll_once()
        assert len(fake.scan_calls) == 1

        # Reloading after empty triggers next scan
        fake.status = ScannerStatus(state="Idle", adf_state="ScannerAdfEmpty")
        await mgr.poll_once()
        fake.scan_batches = [[_jpeg((0, 0, 255))]]
        fake.status = ScannerStatus(state="Idle", adf_state="ScannerAdfLoaded")
        await mgr.poll_once()
        await asyncio.sleep(0.06)
        await mgr.poll_once()
        assert len(fake.scan_calls) == 2
    finally:
        await mgr.stop()


@pytest.mark.asyncio
async def test_duplex_workflow_pauses_autoscan_and_interleaves(tmp_path: Path):
    fake = FakeEsclClient()
    fake.scan_batches = [
        [_jpeg((255, 0, 0)), _jpeg((0, 255, 0))],  # Fronts
        [_jpeg((0, 0, 255)), _jpeg((255, 255, 0))],  # Backs (reversed)
    ]
    mgr = ScanManager(_make_settings(tmp_path, debounce_seconds=0.01), escl_client=fake)

    try:
        state = await mgr.start_duplex_fronts()
        assert state["duplex"]["active"] is True
        assert state["duplex"]["front_pages"] == 2

        # Putting flipped pages in ADF while duplex is active must NOT fire auto-scan
        fake.status = ScannerStatus(state="Idle", adf_state="ScannerAdfEmpty")
        await mgr.poll_once()
        fake.status = ScannerStatus(state="Idle", adf_state="ScannerAdfLoaded")
        await mgr.poll_once()
        await asyncio.sleep(0.02)
        await mgr.poll_once()
        assert len(fake.scan_calls) == 1

        info = await mgr.finish_duplex_backs()
        assert info.status == "ok"
        assert info.pages == 4
        assert info.filename is not None and info.filename.startswith("duplex_")
        assert (tmp_path / info.filename).exists()
        assert mgr.duplex_active is False
    finally:
        await mgr.stop()


@pytest.mark.asyncio
async def test_platen_workflow_multipage_and_remove_last(tmp_path: Path):
    fake = FakeEsclClient()
    fake.scan_batches = [
        [_jpeg((10, 10, 10))],
        [_jpeg((20, 20, 20))],
        [_jpeg((30, 30, 30))],
    ]
    mgr = ScanManager(_make_settings(tmp_path), escl_client=fake)

    try:
        await mgr.scan_platen_page()
        await mgr.scan_platen_page()
        assert mgr.get_state()["platen"]["pages"] == 2

        mgr.remove_last_platen_page()
        assert mgr.get_state()["platen"]["pages"] == 1

        await mgr.scan_platen_page()
        assert mgr.get_state()["platen"]["pages"] == 2

        info = await mgr.finalize_platen()
        assert info.pages == 2
        assert info.filename is not None and info.filename.startswith("platen_")
        assert (tmp_path / info.filename).exists()
        assert mgr.platen_active is False
        assert all(src == "Platen" for src, _, _ in fake.scan_calls)
    finally:
        await mgr.stop()


@pytest.mark.asyncio
async def test_auto_duplex_batch_workflow_and_send_fronts_only(tmp_path: Path):
    fake = FakeEsclClient()
    fake.scan_batches = [
        [_jpeg((255, 0, 0)), _jpeg((0, 255, 0))],  # Doc 1 fronts
        [_jpeg((0, 0, 255)), _jpeg((255, 255, 0))],  # Doc 1 backs
        [_jpeg((50, 50, 50))],  # Doc 2 single-sided front (sent via send-fronts)
    ]
    mgr = ScanManager(
        _make_settings(tmp_path, debounce_seconds=0.02, auto_scan_enabled=True, auto_duplex_enabled=True),
        escl_client=fake,
    )

    try:
        # 1. Load Doc 1 fronts -> auto-starts duplex front scan
        fake.status = ScannerStatus(state="Idle", adf_state="ScannerAdfLoaded")
        await mgr.poll_once()
        await asyncio.sleep(0.03)
        await mgr.poll_once()
        assert mgr.duplex_active is True
        assert mgr.get_state()["duplex"]["front_pages"] == 2
        assert mgr.get_state()["activity"]["auto_duplex_waiting_backs"] is True
        assert mgr.get_state()["activity"]["auto_scan_paused_for_duplex"] is False

        # 2. Empty ADF, then load flipped Doc 1 backs -> auto-finishes duplex PDF
        fake.status = ScannerStatus(state="Idle", adf_state="ScannerAdfEmpty")
        await mgr.poll_once()
        fake.status = ScannerStatus(state="Idle", adf_state="ScannerAdfLoaded")
        await mgr.poll_once()
        await asyncio.sleep(0.03)
        await mgr.poll_once()
        assert mgr.duplex_active is False
        duplex_pdfs = list(tmp_path.glob("duplex_*.pdf"))
        assert len(duplex_pdfs) == 1
        assert not any(ch.isdigit() for ch in duplex_pdfs[0].name)

        # 3. Empty ADF, load Doc 2 (turns out to be single-sided) -> send fronts only
        fake.status = ScannerStatus(state="Idle", adf_state="ScannerAdfEmpty")
        await mgr.poll_once()
        fake.status = ScannerStatus(state="Idle", adf_state="ScannerAdfLoaded")
        await mgr.poll_once()
        await asyncio.sleep(0.03)
        await mgr.poll_once()
        assert mgr.duplex_active is True

        info = await mgr.send_duplex_fronts_only()
        assert info.status == "ok"
        assert info.pages == 1
        assert mgr.duplex_active is False
        assert len(list(tmp_path.glob("adf_*.pdf"))) == 1
    finally:
        await mgr.stop()


def test_fastapi_ui_quiet_hours_and_refresh(tmp_path: Path):
    fake = FakeEsclClient()
    fake.scan_batches = [[_jpeg((100, 150, 200))]]
    mgr = ScanManager(_make_settings(tmp_path), escl_client=fake)
    app = create_app(settings=mgr.settings, manager=mgr)

    with TestClient(app) as client:
        html_resp = client.get("/")
        assert html_resp.status_code == 200
        assert html_resp.headers.get("x-content-type-options") == "nosniff"
        assert "Nachtruhe (Quiet Hours)" in html_resp.text
        assert "Auto-Duplex (Stapel-Modus)" in html_resp.text
        assert "Nur Vorderseiten senden" in html_resp.text
        assert "Aktualisieren" in html_resp.text

        # Cross-site CSRF attempts must be blocked
        csrf_site = client.post("/api/refresh", headers={"Sec-Fetch-Site": "cross-site"})
        assert csrf_site.status_code == 403
        csrf_origin = client.post("/api/refresh", headers={"Origin": "https://evil.example"})
        assert csrf_origin.status_code == 403

        patch = client.post(
            "/api/settings",
            json={
                "auto_scan_enabled": False,
                "auto_duplex_enabled": True,
                "auto_deskew": False,
                "dpi": 200,
                "color_mode": "Grayscale8",
                "quiet_hours_enabled": True,
                "quiet_hours_start": "21:30",
                "quiet_hours_end": "06:30",
            },
        )
        assert patch.status_code == 200
        body = patch.json()
        assert body["settings"]["auto_scan_enabled"] is False
        assert body["settings"]["auto_duplex_enabled"] is True
        assert body["settings"]["auto_deskew"] is False
        assert body["settings"]["dpi"] == 200
        assert body["settings"]["color_mode"] == "Grayscale8"
        assert body["settings"]["quiet_hours_enabled"] is True
        assert body["settings"]["quiet_hours_start"] == "21:30"
        assert body["settings"]["quiet_hours_end"] == "06:30"

        bad = client.post("/api/settings", json={"quiet_hours_start": "25:99"})
        assert bad.status_code == 400

        refresh = client.post("/api/refresh")
        assert refresh.status_code == 200
        assert refresh.json()["printer"]["online"] is True

        scan_resp = client.post("/api/platen/scan")
        assert scan_resp.status_code == 200
        send_resp = client.post("/api/platen/send")
        assert send_resp.status_code == 200
        assert len(list(tmp_path.glob("platen_*.pdf"))) == 1
