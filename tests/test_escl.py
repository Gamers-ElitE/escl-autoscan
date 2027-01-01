from __future__ import annotations

import asyncio

import httpx
import pytest

from app.escl import (
    EsclClient,
    EsclJobError,
    build_scan_settings_xml,
    normalize_job_location,
    parse_make_and_model,
    parse_scanner_status,
)

SAMPLE_STATUS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<scan:ScannerStatus xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"
                    xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm">
  <pwg:Version>2.63</pwg:Version>
  <pwg:State>Idle</pwg:State>
  <scan:AdfState>ScannerAdfLoaded</scan:AdfState>
</scan:ScannerStatus>
"""

SAMPLE_CAPS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<scan:ScannerCapabilities xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"
                          xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm">
  <pwg:Version>2.63</pwg:Version>
  <pwg:MakeAndModel>HP OfficeJet 8010 series</pwg:MakeAndModel>
</scan:ScannerCapabilities>
"""


def test_parse_scanner_status():
    status = parse_scanner_status(SAMPLE_STATUS_XML)
    assert status.state == "Idle"
    assert status.adf_state == "ScannerAdfLoaded"
    assert status.version == "2.63"


def test_parse_make_and_model():
    assert parse_make_and_model(SAMPLE_CAPS_XML) == "HP OfficeJet 8010 series"


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        (
            "http://hp-printer.local/eSCL/ScanJobs/abc-123",
            "https://192.168.1.100/eSCL/ScanJobs/abc-123",
        ),
        (
            "http://192.168.1.100:80/eSCL/ScanJobs/abc-123/",
            "https://192.168.1.100/eSCL/ScanJobs/abc-123",
        ),
        (
            "/eSCL/ScanJobs/abc-123",
            "https://192.168.1.100/eSCL/ScanJobs/abc-123",
        ),
    ],
)
def test_normalize_job_location(location: str, expected: str):
    assert normalize_job_location("https://192.168.1.100", location) == expected


@pytest.mark.parametrize(
    "bad_location",
    [
        "https://192.168.1.100/admin/reboot",
        "/etc/passwd",
        "/eSCL/../../admin",
    ],
)
def test_normalize_job_location_rejects_invalid_paths(bad_location: str):
    with pytest.raises(EsclJobError):
        normalize_job_location("https://192.168.1.100", bad_location)


def test_build_scan_settings_xml():
    xml = build_scan_settings_xml(input_source="Feeder", dpi=300, color_mode="RGB24")
    assert "<pwg:InputSource>Feeder</pwg:InputSource>" in xml
    assert "<scan:ColorMode>RGB24</scan:ColorMode>" in xml
    assert "<scan:XResolution>300</scan:XResolution>" in xml
    assert "<pwg:DocumentFormat>image/jpeg</pwg:DocumentFormat>" in xml


@pytest.mark.asyncio
async def test_scan_pages_success_with_503_retry():
    calls: list[tuple[str, str]] = []
    next_responses = [
        httpx.Response(503),
        httpx.Response(200, content=b"JPEG_PAGE_1"),
        httpx.Response(200, content=b"JPEG_PAGE_2"),
        httpx.Response(404),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if request.method == "POST" and request.url.path == "/eSCL/ScanJobs":
            return httpx.Response(
                201,
                headers={"Location": "http://hp-printer.local/eSCL/ScanJobs/job-1"},
            )
        if request.method == "GET" and request.url.path == "/eSCL/ScanJobs/job-1/NextDocument":
            return next_responses.pop(0)
        return httpx.Response(500)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        escl = EsclClient(
            "https://192.168.1.100",
            retry_503_attempts=3,
            retry_503_delay=0.01,
            client=http_client,
        )
        progress: list[int] = []
        pages = await escl.scan_pages(
            input_source="Feeder",
            dpi=300,
            color_mode="RGB24",
            on_page=progress.append,
        )

    assert pages == [b"JPEG_PAGE_1", b"JPEG_PAGE_2"]
    assert progress == [1, 2]
    assert calls[0] == ("POST", "https://192.168.1.100/eSCL/ScanJobs")
    assert all(url == "https://192.168.1.100/eSCL/ScanJobs/job-1/NextDocument" for _, url in calls[1:])


@pytest.mark.asyncio
async def test_scan_pages_deletes_job_on_error():
    deleted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(201, headers={"Location": "/eSCL/ScanJobs/job-err"})
        if request.method == "GET":
            return httpx.Response(500)
        if request.method == "DELETE":
            deleted.append(str(request.url))
            return httpx.Response(200)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        escl = EsclClient("https://192.168.1.100", client=http_client)
        with pytest.raises(EsclJobError):
            await escl.scan_pages(input_source="Feeder", dpi=200, color_mode="Grayscale8")

    assert deleted == ["https://192.168.1.100/eSCL/ScanJobs/job-err"]


@pytest.mark.asyncio
async def test_scan_pages_deletes_job_on_cancellation():
    deleted: list[str] = []
    started = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(201, headers={"Location": "/eSCL/ScanJobs/job-cancel"})
        if request.method == "GET":
            started.set()
            await asyncio.sleep(10)
            return httpx.Response(200, content=b"late")
        if request.method == "DELETE":
            deleted.append(str(request.url))
            return httpx.Response(200)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        escl = EsclClient("https://192.168.1.100", client=http_client)
        task = asyncio.create_task(
            escl.scan_pages(input_source="Feeder", dpi=150, color_mode="BlackAndWhite1")
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert deleted == ["https://192.168.1.100/eSCL/ScanJobs/job-cancel"]
