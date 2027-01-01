from __future__ import annotations

import asyncio
import logging
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Callable, Literal
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from app.config import ColorMode

logger = logging.getLogger(__name__)

ESCL_NS = {
    "scan": "http://schemas.hp.com/imaging/escl/2011/05/03",
    "pwg": "http://www.pwg.org/schemas/2010/12/sm",
}

MAX_PAGES_PER_JOB = 100
MAX_PAGE_BYTES = 50 * 1024 * 1024  # 50 MiB safety limit per scanned page

InputSource = Literal["Feeder", "Platen"]


class EsclError(Exception):
    """Base error for eSCL printer communication."""


class EsclJobError(EsclError):
    """Raised when creating or fetching pages from a scan job fails."""


@dataclass(frozen=True)
class ScannerStatus:
    state: str
    adf_state: str
    version: str | None = None


def parse_scanner_status(xml_text: str) -> ScannerStatus:
    """Parse /eSCL/ScannerStatus XML into ScannerStatus."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise EsclError(f"Ungültiges ScannerStatus-XML: {exc}") from exc

    state_el = root.find("pwg:State", ESCL_NS)
    adf_el = root.find("scan:AdfState", ESCL_NS)
    version_el = root.find("pwg:Version", ESCL_NS)

    state = state_el.text.strip() if state_el is not None and state_el.text else "Unknown"
    adf_state = adf_el.text.strip() if adf_el is not None and adf_el.text else "Unknown"
    version = version_el.text.strip() if version_el is not None and version_el.text else None

    return ScannerStatus(state=state, adf_state=adf_state, version=version)


def parse_make_and_model(xml_text: str) -> str | None:
    """Extract pwg:MakeAndModel from /eSCL/ScannerCapabilities XML."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    el = root.find("pwg:MakeAndModel", ESCL_NS)
    return el.text.strip() if el is not None and el.text else None


def normalize_job_location(printer_url: str, location: str) -> str:
    """
    Normalize a Location header returned by POST /eSCL/ScanJobs so scheme and host
    always match PRINTER_URL (HP printers frequently return http:// or .local hosts),
    and enforce that the path stays under /eSCL/.
    """
    base = urlsplit(printer_url.rstrip("/") + "/")
    resolved = urljoin(printer_url.rstrip("/") + "/", location.strip())
    parsed = urlsplit(resolved)
    clean_path = parsed.path.rstrip("/")
    if not clean_path.startswith("/eSCL/") or ".." in clean_path.split("/"):
        raise EsclJobError(f"Ungültiger eSCL-Job-Pfad im Location-Header: {location!r}")
    return urlunsplit((base.scheme, base.netloc, clean_path, parsed.query, ""))


def build_scan_settings_xml(
    input_source: InputSource,
    dpi: int,
    color_mode: ColorMode,
    version: str = "2.63",
) -> str:
    """Build eSCL ScanSettings XML payload for JPEG scanning."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<scan:ScanSettings xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03" '
        'xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm">\n'
        f"  <pwg:Version>{version}</pwg:Version>\n"
        f"  <pwg:InputSource>{input_source}</pwg:InputSource>\n"
        f"  <scan:ColorMode>{color_mode}</scan:ColorMode>\n"
        f"  <scan:XResolution>{dpi}</scan:XResolution>\n"
        f"  <scan:YResolution>{dpi}</scan:YResolution>\n"
        "  <pwg:DocumentFormat>image/jpeg</pwg:DocumentFormat>\n"
        "  <scan:Intent>Document</scan:Intent>\n"
        "</scan:ScanSettings>\n"
    )


class EsclClient:
    """Async eSCL HTTP client with SSL verification disabled for self-signed printer certs."""

    def __init__(
        self,
        printer_url: str,
        *,
        status_timeout: float = 4.0,
        connect_timeout: float = 2.0,
        scan_timeout: float = 90.0,
        retry_503_attempts: int = 8,
        retry_503_delay: float = 1.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.printer_url = printer_url.rstrip("/")
        self.status_timeout = httpx.Timeout(
            connect=connect_timeout,
            read=status_timeout,
            write=status_timeout,
            pool=status_timeout,
        )
        self.scan_timeout = scan_timeout
        self.retry_503_attempts = retry_503_attempts
        self.retry_503_delay = retry_503_delay
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            verify=False,
            follow_redirects=False,
            timeout=httpx.Timeout(connect=connect_timeout, read=scan_timeout, write=15.0, pool=5.0),
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def get_status(self) -> ScannerStatus:
        url = f"{self.printer_url}/eSCL/ScannerStatus"
        try:
            resp = await self._client.get(url, timeout=self.status_timeout)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise EsclError(f"Drucker nicht erreichbar ({url}): {exc}") from exc
        return parse_scanner_status(resp.text)

    async def get_model_name(self) -> str | None:
        url = f"{self.printer_url}/eSCL/ScannerCapabilities"
        try:
            resp = await self._client.get(url, timeout=self.status_timeout)
            resp.raise_for_status()
        except httpx.HTTPError:
            return None
        return parse_make_and_model(resp.text)

    async def create_scan_job(
        self,
        *,
        input_source: InputSource,
        dpi: int,
        color_mode: ColorMode,
    ) -> str:
        url = f"{self.printer_url}/eSCL/ScanJobs"
        payload = build_scan_settings_xml(
            input_source=input_source,
            dpi=dpi,
            color_mode=color_mode,
        )
        try:
            resp = await self._client.post(
                url,
                content=payload.encode("utf-8"),
                headers={"Content-Type": "text/xml; charset=utf-8"},
                timeout=15.0,
            )
        except httpx.HTTPError as exc:
            raise EsclJobError(f"Scan-Job konnte nicht erstellt werden: {exc}") from exc

        if resp.status_code != 201:
            detail = resp.text.strip()[:300]
            raise EsclJobError(
                f"Drucker lehnte Scan-Job ab (HTTP {resp.status_code})"
                + (f": {detail}" if detail else "")
            )

        location = resp.headers.get("Location") or resp.headers.get("location")
        if not location:
            raise EsclJobError("Drucker hat keinen Location-Header bei 201 Created geliefert.")

        job_url = normalize_job_location(self.printer_url, location)
        logger.info("eSCL Scan-Job erstellt: %s (Quelle=%s, DPI=%s, Farbe=%s)", job_url, input_source, dpi, color_mode)
        return job_url

    async def delete_job(self, job_url: str) -> None:
        try:
            resp = await self._client.delete(job_url, timeout=10.0)
            logger.info("eSCL Scan-Job beendet (DELETE %s -> HTTP %s)", job_url, resp.status_code)
        except httpx.HTTPError as exc:
            logger.warning("DELETE %s fehlgeschlagen: %s", job_url, exc)

    async def scan_pages(
        self,
        *,
        input_source: InputSource,
        dpi: int,
        color_mode: ColorMode,
        on_page: Callable[[int], None] | None = None,
    ) -> list[bytes]:
        """
        Execute a full eSCL scan job and return all scanned JPEG pages.
        Ensures DELETE <Location> is sent on any error or cancellation.
        """
        job_url = await self.create_scan_job(
            input_source=input_source,
            dpi=dpi,
            color_mode=color_mode,
        )
        pages: list[bytes] = []
        next_url = f"{job_url}/NextDocument"

        try:
            while True:
                resp = await self._fetch_next_document(next_url)
                if resp.status_code == 404:
                    logger.info("Scan-Job %s abgeschlossen (%d Seite(n)).", job_url, len(pages))
                    break

                if resp.status_code == 200:
                    data = resp.content
                    if not data:
                        raise EsclJobError("Leere Bilddaten vom Drucker empfangen.")
                    if len(data) > MAX_PAGE_BYTES:
                        raise EsclJobError(
                            f"Gescannte Seite überschreitet Größenlimit ({len(data)} Bytes)."
                        )
                    if len(pages) >= MAX_PAGES_PER_JOB:
                        raise EsclJobError(
                            f"Maximale Seitenanzahl pro Job ({MAX_PAGES_PER_JOB}) überschritten."
                        )
                    pages.append(data)
                    logger.info("Seite %d empfangen (%d Bytes).", len(pages), len(data))
                    if on_page is not None:
                        on_page(len(pages))
                    continue

                raise EsclJobError(
                    f"Unerwarteter HTTP-Status beim Abrufen von NextDocument: {resp.status_code}"
                )

            return pages
        except (Exception, asyncio.CancelledError):
            logger.warning("Scan-Job %s wird wegen Fehler/Abbruch per DELETE bereinigt.", job_url)
            await self.delete_job(job_url)
            raise

    async def _fetch_next_document(self, next_url: str) -> httpx.Response:
        for attempt in range(self.retry_503_attempts + 1):
            try:
                resp = await self._client.get(next_url, timeout=self.scan_timeout)
            except httpx.HTTPError as exc:
                raise EsclJobError(f"Fehler beim Abrufen von {next_url}: {exc}") from exc

            if resp.status_code == 503 and attempt < self.retry_503_attempts:
                logger.debug(
                    "NextDocument meldete 503 (Versuch %d/%d), warte %.1fs...",
                    attempt + 1,
                    self.retry_503_attempts,
                    self.retry_503_delay,
                )
                await asyncio.sleep(self.retry_503_delay)
                continue

            return resp

        raise EsclJobError("Drucker blieb bei NextDocument dauerhaft auf HTTP 503.")
