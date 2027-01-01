from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from app.config import (
    VALID_COLOR_MODES,
    VALID_DPI,
    ColorMode,
    Settings,
    is_in_quiet_hours,
    seconds_until_quiet_hours_end,
    validate_hhmm,
)
from app.escl import EsclClient, EsclError, ScannerStatus
from app.paperless import PaperlessClient, PaperlessError
from app.pdf_builder import interleave_duplex_pages, prepare_pdf, write_pdf_atomic

logger = logging.getLogger(__name__)

UI_ACTIVE_WINDOW_SECONDS = 15.0

PollingMode = Literal[
    "active",
    "debounce",
    "offline_backoff",
    "ui_only",
    "paused_autoscan_off",
    "paused_quiet_hours",
]


class ScanBusyError(Exception):
    """Raised when a scan action is requested while another scan is running."""


class WorkflowError(Exception):
    """Raised when a workflow precondition is not met."""


@dataclass
class LastScanInfo:
    timestamp: str
    source: str
    pages: int
    filename: str | None
    status: Literal["ok", "error"]
    message: str


class ScanManager:
    """Coordinates power-efficient eSCL polling, debounced auto-scan, duplex, and platen workflows."""

    def __init__(
        self,
        settings: Settings,
        escl_client: EsclClient | None = None,
        paperless_client: PaperlessClient | None = None,
        *,
        now_provider: Callable[[], datetime] | None = None,
    ) -> None:
        self.settings = settings
        self.escl = escl_client or EsclClient(settings.printer_url)
        if paperless_client is not None:
            self.paperless: PaperlessClient | None = paperless_client
        elif settings.paperless_api_enabled:
            self.paperless = PaperlessClient(
                settings.paperless_url,
                settings.paperless_api_token,
                verify_ssl=settings.paperless_verify_ssl,
            )
        else:
            if bool(settings.paperless_url) ^ bool(settings.paperless_api_token):
                logger.warning(
                    "Unvollständige Paperless-API-Konfiguration (PAPERLESS_URL und "
                    "PAPERLESS_API_TOKEN müssen beide gesetzt sein) – nutze CONSUME_DIR."
                )
            self.paperless = None
        self._now_provider = now_provider or datetime.now

        # Runtime configurable scan settings
        self.auto_scan_enabled: bool = settings.auto_scan_enabled
        self.auto_duplex_enabled: bool = settings.auto_duplex_enabled
        self.auto_deskew: bool = settings.auto_deskew
        self.dpi: int = settings.default_dpi
        self.color_mode: ColorMode = settings.default_color_mode
        self.quiet_hours_enabled: bool = settings.quiet_hours_enabled
        self.quiet_hours_start: str = settings.quiet_hours_start
        self.quiet_hours_end: str = settings.quiet_hours_end

        # Printer status
        self.printer_online: bool = False
        self.printer_model: str | None = None
        self.printer_state: str = "Unknown"
        self.adf_state: str = "Unknown"
        self.printer_error: str | None = None
        self.last_poll_at: str | None = None

        # Adaptive polling & power-saving state
        self._consecutive_offline_polls: int = 0
        self._last_ui_seen: float | None = None
        self._polling_mode: PollingMode = "active"
        self._next_poll_delay: float | None = settings.poll_interval

        # Active scan progress
        self._scan_lock = asyncio.Lock()
        self._active_scan_task: asyncio.Task[Any] | None = None
        self.active_operation: str | None = None
        self.active_pages_scanned: int = 0

        # Auto-scan debounce state
        self._adf_loaded_since: float | None = None
        self._adf_wait_for_empty: bool = False

        # Session storage on temporary disk (avoids high RAM usage on large stacks)
        self._temp_root = Path(tempfile.mkdtemp(prefix="escl_autoscan_"))
        self._duplex_dir = self._temp_root / "duplex"
        self._platen_dir = self._temp_root / "platen"
        self._duplex_dir.mkdir(parents=True, exist_ok=True)
        self._platen_dir.mkdir(parents=True, exist_ok=True)

        self._duplex_front_files: list[Path] = []
        self._platen_files: list[Path] = []

        # Last scan summary
        self.last_scan: LastScanInfo | None = None

        # Background polling task & wake signal
        self._poll_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()

    @property
    def is_scanning(self) -> bool:
        return self._scan_lock.locked()

    @property
    def duplex_active(self) -> bool:
        return len(self._duplex_front_files) > 0

    @property
    def platen_active(self) -> bool:
        return len(self._platen_files) > 0

    @property
    def is_ui_active(self) -> bool:
        if self._last_ui_seen is None:
            return False
        return (time.monotonic() - self._last_ui_seen) <= UI_ACTIVE_WINDOW_SECONDS

    def is_quiet_hours_now(self) -> bool:
        return is_in_quiet_hours(
            self.quiet_hours_enabled,
            self.quiet_hours_start,
            self.quiet_hours_end,
            now=self._now_provider(),
        )

    def mark_ui_active(self) -> None:
        """Record that a browser client is viewing the UI; wakes a sleeping poller if needed."""
        was_paused = self._polling_mode in {"paused_autoscan_off", "paused_quiet_hours"}
        self._last_ui_seen = time.monotonic()
        if was_paused:
            self._wake_poller()

    def _wake_poller(self) -> None:
        self._wake_event.set()

    def _now_iso(self) -> str:
        return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

    def _debounce_remaining(self) -> float | None:
        if (
            self._adf_loaded_since is None
            or not self.auto_scan_enabled
            or self.is_quiet_hours_now()
            or (self.duplex_active and not self.auto_duplex_enabled)
            or self.is_scanning
            or self._adf_wait_for_empty
        ):
            return None
        elapsed = time.monotonic() - self._adf_loaded_since
        return round(max(0.0, self.settings.debounce_seconds - elapsed), 1)

    def _should_poll_now(self) -> bool:
        if self.is_ui_active:
            return True
        if not self.auto_scan_enabled:
            return False
        if self.is_quiet_hours_now():
            return False
        return True

    def _compute_offline_backoff(self) -> float:
        failures = max(1, self._consecutive_offline_polls)
        base = max(5.0, self.settings.poll_interval)
        delay = base * (2 ** min(failures - 1, 4))
        return round(min(self.settings.offline_poll_interval, delay), 1)

    def compute_poll_schedule(self) -> tuple[PollingMode, float | None]:
        """
        Determine current polling mode and sleep delay (None = sleep until woken).
        """
        quiet_now = self.is_quiet_hours_now()
        ui_active = self.is_ui_active

        # 1. Background polling paused when Auto-Scan is off or Quiet Hours are active
        if not self.auto_scan_enabled:
            if not ui_active:
                return ("paused_autoscan_off", None)
            if not self.printer_online and self._consecutive_offline_polls > 0:
                return ("offline_backoff", self._compute_offline_backoff())
            return ("ui_only", self.settings.poll_interval)

        if quiet_now:
            if not ui_active:
                until_end = seconds_until_quiet_hours_end(
                    self.quiet_hours_start,
                    self.quiet_hours_end,
                    now=self._now_provider(),
                )
                return ("paused_quiet_hours", min(until_end, 3600.0))
            if not self.printer_online and self._consecutive_offline_polls > 0:
                return ("offline_backoff", self._compute_offline_backoff())
            return ("ui_only", self.settings.poll_interval)

        # 2. Fast cadence while debounce countdown is active
        remaining = self._debounce_remaining()
        if remaining is not None:
            return ("debounce", min(1.0, max(0.25, remaining)))

        # 3. Exponential backoff when printer is offline
        if not self.printer_online and self._consecutive_offline_polls > 0:
            return ("offline_backoff", self._compute_offline_backoff())

        # 4. Normal idle polling
        return ("active", self.settings.poll_interval)

    async def start(self) -> None:
        """Start adaptive background printer polling."""
        self._stop_event.clear()
        self._wake_event.clear()
        if self._should_poll_now():
            await self.poll_once()
        else:
            mode, delay = self.compute_poll_schedule()
            self._polling_mode = mode
            self._next_poll_delay = delay

        self._poll_task = asyncio.create_task(self._poll_loop(), name="escl-poller")
        delivery_desc = (
            f"Paperless-API ({self.settings.paperless_url})"
            if self.paperless is not None
            else f"Consume={self.settings.consume_dir}"
        )
        logger.info(
            "ScanManager gestartet (Drucker=%s, Ausgabe=%s, Poll=%.1fs, OfflineBackoff=%.1fs, "
            "Debounce=%.1fs, QuietHours=%s %s-%s)",
            self.settings.printer_url,
            delivery_desc,
            self.settings.poll_interval,
            self.settings.offline_poll_interval,
            self.settings.debounce_seconds,
            self.quiet_hours_enabled,
            self.quiet_hours_start,
            self.quiet_hours_end,
        )

    async def stop(self) -> None:
        """Stop background poller, cancel active scan cleanly, and remove temp files."""
        self._stop_event.set()
        self._wake_event.set()
        if self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None

        if self._active_scan_task is not None and not self._active_scan_task.done():
            self._active_scan_task.cancel()
            try:
                await self._active_scan_task
            except (asyncio.CancelledError, Exception):
                pass

        await self.escl.aclose()
        if self.paperless is not None:
            await self.paperless.aclose()
        shutil.rmtree(self._temp_root, ignore_errors=True)
        logger.info("ScanManager gestoppt und temporäre Dateien bereinigt.")

    def update_settings(
        self,
        *,
        auto_scan_enabled: bool | None = None,
        auto_duplex_enabled: bool | None = None,
        auto_deskew: bool | None = None,
        dpi: int | None = None,
        color_mode: str | None = None,
        quiet_hours_enabled: bool | None = None,
        quiet_hours_start: str | None = None,
        quiet_hours_end: str | None = None,
    ) -> dict[str, Any]:
        wake_needed = False

        if auto_scan_enabled is not None:
            if not auto_scan_enabled or (auto_scan_enabled and not self.auto_scan_enabled):
                self._adf_loaded_since = None
            if auto_scan_enabled != self.auto_scan_enabled:
                wake_needed = True
            self.auto_scan_enabled = auto_scan_enabled

        if auto_duplex_enabled is not None:
            if auto_duplex_enabled != self.auto_duplex_enabled:
                self._adf_loaded_since = None
                wake_needed = True
            self.auto_duplex_enabled = auto_duplex_enabled

        if auto_deskew is not None:
            self.auto_deskew = auto_deskew

        if dpi is not None:
            if dpi not in VALID_DPI:
                raise WorkflowError(f"Ungültige DPI: {dpi}. Erlaubt: {VALID_DPI}")
            self.dpi = dpi

        if color_mode is not None:
            if color_mode not in VALID_COLOR_MODES:
                raise WorkflowError(
                    f"Ungültiger Farbmodus: {color_mode}. Erlaubt: {VALID_COLOR_MODES}"
                )
            self.color_mode = color_mode  # type: ignore[assignment]

        if quiet_hours_start is not None:
            try:
                self.quiet_hours_start = validate_hhmm(quiet_hours_start)
                wake_needed = True
            except ValueError as exc:
                raise WorkflowError(str(exc)) from exc

        if quiet_hours_end is not None:
            try:
                self.quiet_hours_end = validate_hhmm(quiet_hours_end)
                wake_needed = True
            except ValueError as exc:
                raise WorkflowError(str(exc)) from exc

        if quiet_hours_enabled is not None:
            if quiet_hours_enabled != self.quiet_hours_enabled:
                wake_needed = True
            self.quiet_hours_enabled = quiet_hours_enabled

        if self.is_quiet_hours_now():
            self._adf_loaded_since = None

        if wake_needed:
            self._wake_poller()

        mode, delay = self.compute_poll_schedule()
        self._polling_mode = mode
        self._next_poll_delay = delay
        return self.get_state()

    async def refresh_now(self) -> dict[str, Any]:
        """Reset offline backoff and immediately query the printer status."""
        self.mark_ui_active()
        self._consecutive_offline_polls = 0
        await self.poll_once()
        mode, delay = self.compute_poll_schedule()
        self._polling_mode = mode
        self._next_poll_delay = delay
        self._wake_poller()
        return self.get_state()

    def get_state(self) -> dict[str, Any]:
        quiet_active = self.is_quiet_hours_now()
        mode, delay = self.compute_poll_schedule()
        return {
            "printer": {
                "url": self.settings.printer_url,
                "model": self.printer_model or "HP OfficeJet 8010",
                "online": self.printer_online,
                "state": self.printer_state,
                "adf_state": self.adf_state,
                "error": self.printer_error,
                "last_poll_at": self.last_poll_at,
            },
            "settings": {
                "auto_scan_enabled": self.auto_scan_enabled,
                "auto_duplex_enabled": self.auto_duplex_enabled,
                "auto_deskew": self.auto_deskew,
                "dpi": self.dpi,
                "color_mode": self.color_mode,
                "debounce_seconds": self.settings.debounce_seconds,
                "poll_interval": self.settings.poll_interval,
                "offline_poll_interval": self.settings.offline_poll_interval,
                "quiet_hours_enabled": self.quiet_hours_enabled,
                "quiet_hours_start": self.quiet_hours_start,
                "quiet_hours_end": self.quiet_hours_end,
                "consume_dir": str(self.settings.consume_dir),
                "delivery_mode": "paperless_api" if self.paperless is not None else "consume_dir",
                "delivery_target": (
                    self.settings.paperless_url
                    if self.paperless is not None
                    else str(self.settings.consume_dir)
                ),
            },
            "activity": {
                "is_scanning": self.is_scanning,
                "operation": self.active_operation,
                "pages_scanned": self.active_pages_scanned,
                "debounce_remaining": self._debounce_remaining(),
                "auto_scan_paused_for_duplex": (
                    self.auto_scan_enabled and self.duplex_active and not self.auto_duplex_enabled
                ),
                "auto_duplex_waiting_backs": (
                    self.auto_scan_enabled and self.auto_duplex_enabled and self.duplex_active
                ),
                "quiet_hours_active": quiet_active,
                "polling_mode": mode,
                "next_poll_seconds": round(delay, 1) if delay is not None else None,
                "adf_wait_for_empty": self._adf_wait_for_empty,
            },
            "duplex": {
                "active": self.duplex_active,
                "front_pages": len(self._duplex_front_files),
            },
            "platen": {
                "active": self.platen_active,
                "pages": len(self._platen_files),
            },
            "last_scan": asdict(self.last_scan) if self.last_scan else None,
        }

    async def _wait_for_next_poll(self, delay: float | None) -> bool:
        if self._stop_event.is_set():
            return False

        stop_task = asyncio.create_task(self._stop_event.wait())
        wake_task = asyncio.create_task(self._wake_event.wait())
        try:
            done, pending = await asyncio.wait(
                {stop_task, wake_task},
                timeout=delay,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

            if self._stop_event.is_set():
                return False
            if wake_task in done:
                self._wake_event.clear()
            return True
        except asyncio.CancelledError:
            stop_task.cancel()
            wake_task.cancel()
            await asyncio.gather(stop_task, wake_task, return_exceptions=True)
            raise

    async def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            mode, delay = self.compute_poll_schedule()
            self._polling_mode = mode
            self._next_poll_delay = delay

            should_continue = await self._wait_for_next_poll(delay)
            if not should_continue:
                break

            if not self._should_poll_now():
                continue

            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - defensive guard
                logger.exception("Unerwarteter Fehler in Poll-Schleife: %s", exc)

    async def poll_once(self) -> None:
        """Poll /eSCL/ScannerStatus once and trigger auto-scan if debounce elapsed."""
        try:
            status: ScannerStatus = await self.escl.get_status()
            self.printer_online = True
            self._consecutive_offline_polls = 0
            self.printer_state = status.state
            self.adf_state = status.adf_state
            self.printer_error = None
            self.last_poll_at = self._now_iso()

            if self.printer_model is None:
                self.printer_model = await self.escl.get_model_name()
        except EsclError as exc:
            self.printer_online = False
            self._consecutive_offline_polls += 1
            self.printer_state = "Offline"
            self.adf_state = "Unknown"
            self.printer_error = str(exc)
            self.last_poll_at = self._now_iso()
            self._adf_loaded_since = None
            return

        if status.adf_state != "ScannerAdfLoaded":
            self._adf_loaded_since = None
            self._adf_wait_for_empty = False
            return

        # Paper is loaded in ADF
        duplex_blocks_autoscan = self.duplex_active and not self.auto_duplex_enabled
        should_auto_scan = (
            self.auto_scan_enabled
            and not self.is_quiet_hours_now()
            and not duplex_blocks_autoscan
            and not self.is_scanning
            and not self._adf_wait_for_empty
            and status.state == "Idle"
        )
        if not should_auto_scan:
            if not self.auto_scan_enabled or self.is_quiet_hours_now() or duplex_blocks_autoscan:
                self._adf_loaded_since = None
            return

        now = time.monotonic()
        if self._adf_loaded_since is None:
            self._adf_loaded_since = now
            logger.info(
                "Papier im Einzug erkannt – Auto-Scan startet nach %.1fs Debounce.",
                self.settings.debounce_seconds,
            )

        if now - self._adf_loaded_since >= self.settings.debounce_seconds:
            self._adf_loaded_since = None
            self._adf_wait_for_empty = True
            await self._trigger_auto_scan()

    async def _trigger_auto_scan(self) -> None:
        try:
            if self.auto_duplex_enabled:
                if self.duplex_active:
                    await self.finish_duplex_backs()
                else:
                    await self.start_duplex_fronts()
            else:
                await self._run_adf_to_pdf(source_label="Auto-Scan (ADF)", prefix="auto_adf")
        except ScanBusyError:
            logger.debug("Auto-Scan übersprungen, da bereits ein Scan läuft.")
        except Exception as exc:
            logger.error("Auto-Scan fehlgeschlagen: %s", exc)

    async def _execute_scan(
        self,
        *,
        operation_label: str,
        input_source: Literal["Feeder", "Platen"],
    ) -> list[bytes]:
        if self._scan_lock.locked():
            raise ScanBusyError("Es läuft bereits ein aktiver Scan-Vorgang.")

        async with self._scan_lock:
            self.active_operation = operation_label
            self.active_pages_scanned = 0

            def _on_page(count: int) -> None:
                self.active_pages_scanned = count

            task = asyncio.create_task(
                self.escl.scan_pages(
                    input_source=input_source,
                    dpi=self.dpi,
                    color_mode=self.color_mode,
                    on_page=_on_page,
                )
            )
            self._active_scan_task = task
            try:
                pages = await task
                self.printer_online = True
                self._consecutive_offline_polls = 0
                return pages
            finally:
                self._active_scan_task = None
                self.active_operation = None
                self.active_pages_scanned = 0

    async def cancel_active_scan(self) -> bool:
        """Cancel a currently running scan job (which sends DELETE <Location>)."""
        task = self._active_scan_task
        if task is None or task.done():
            return False
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
        self.last_scan = LastScanInfo(
            timestamp=self._now_iso(),
            source="Abbruch",
            pages=0,
            filename=None,
            status="error",
            message="Scan-Vorgang wurde abgebrochen.",
        )
        return True

    async def _deliver_pdf(self, jpeg_pages: list[bytes], *, prefix: str) -> tuple[str, str]:
        """
        Assemble JPEG pages into a PDF and deliver via Paperless-ngx API (if configured)
        or atomically into CONSUME_DIR.
        Returns (filename, human_readable_delivery_note).
        """
        filename, pdf_bytes = await asyncio.to_thread(
            prepare_pdf,
            jpeg_pages,
            prefix=prefix,
            auto_deskew=self.auto_deskew,
        )

        if self.paperless is not None:
            try:
                await self.paperless.upload_pdf(pdf_bytes, filename)
                return filename, f"per Paperless-API gesendet ({filename})"
            except PaperlessError as exc:
                if self.settings.paperless_fallback_to_consume:
                    saved_path = await asyncio.to_thread(
                        write_pdf_atomic,
                        pdf_bytes,
                        self.settings.consume_dir,
                        filename,
                    )
                    logger.warning(
                        "Paperless-API fehlgeschlagen (%s) – Fallback nach %s gespeichert.",
                        exc,
                        saved_path,
                    )
                    return saved_path.name, (
                        f"API-Fehler – lokal als {saved_path.name} gesichert ({exc})"
                    )
                raise

        saved_path = await asyncio.to_thread(
            write_pdf_atomic,
            pdf_bytes,
            self.settings.consume_dir,
            filename,
        )
        logger.info("PDF gespeichert: %s (%d Seiten)", saved_path, len(jpeg_pages))
        return saved_path.name, f"als {saved_path.name} gespeichert"

    async def _run_adf_to_pdf(self, *, source_label: str, prefix: str) -> LastScanInfo:
        self._adf_wait_for_empty = True
        try:
            pages = await self._execute_scan(
                operation_label=source_label,
                input_source="Feeder",
            )
            if not pages:
                raise WorkflowError("Keine Seiten im Dokumenteneinzug erkannt.")

            filename, delivery_note = await self._deliver_pdf(pages, prefix=prefix)
            info = LastScanInfo(
                timestamp=self._now_iso(),
                source=source_label,
                pages=len(pages),
                filename=filename,
                status="ok",
                message=f"{len(pages)} Seite(n) {delivery_note}.",
            )
            self.last_scan = info
            return info
        except Exception as exc:
            self.last_scan = LastScanInfo(
                timestamp=self._now_iso(),
                source=source_label,
                pages=0,
                filename=None,
                status="error",
                message=str(exc),
            )
            raise

    async def scan_adf_manual(self) -> LastScanInfo:
        """Manually trigger an ADF scan immediately."""
        return await self._run_adf_to_pdf(source_label="Einzug (Manuell)", prefix="adf")

    # ------------------------------------------------------------------
    # Duplex workflow
    # ------------------------------------------------------------------
    def _clear_duplex_files(self) -> None:
        for path in self._duplex_front_files:
            path.unlink(missing_ok=True)
        self._duplex_front_files.clear()

    async def start_duplex_fronts(self) -> dict[str, Any]:
        """Scan front pages via ADF and store them temporarily for duplex assembly."""
        if self._scan_lock.locked():
            raise ScanBusyError("Es läuft bereits ein aktiver Scan-Vorgang.")

        self._adf_wait_for_empty = True
        self._adf_loaded_since = None
        try:
            pages = await self._execute_scan(
                operation_label="Duplex: Vorderseiten",
                input_source="Feeder",
            )
            if not pages:
                raise WorkflowError("Keine Vorderseiten im Einzug erkannt.")

            self._clear_duplex_files()
            for idx, data in enumerate(pages, start=1):
                file_path = self._duplex_dir / f"front_{idx:04d}.jpg"
                await asyncio.to_thread(file_path.write_bytes, data)
                self._duplex_front_files.append(file_path)

            next_hint = (
                "Stapel wenden und einlegen – Rückseiten starten automatisch."
                if self.auto_scan_enabled and self.auto_duplex_enabled
                else "Stapel wenden und Rückseiten scannen."
            )
            self.last_scan = LastScanInfo(
                timestamp=self._now_iso(),
                source="Duplex (Vorderseiten)",
                pages=len(pages),
                filename=None,
                status="ok",
                message=f"{len(pages)} Vorderseite(n) zwischengespeichert. {next_hint}",
            )
            return self.get_state()
        except Exception as exc:
            self.last_scan = LastScanInfo(
                timestamp=self._now_iso(),
                source="Duplex (Vorderseiten)",
                pages=0,
                filename=None,
                status="error",
                message=str(exc),
            )
            raise

    async def finish_duplex_backs(self) -> LastScanInfo:
        """Scan back pages via ADF, reverse them, interleave with fronts, and save PDF."""
        if not self._duplex_front_files:
            raise WorkflowError("Keine Duplex-Vorderseiten vorhanden. Bitte zuerst Vorderseiten scannen.")
        if self._scan_lock.locked():
            raise ScanBusyError("Es läuft bereits ein aktiver Scan-Vorgang.")

        self._adf_wait_for_empty = True
        try:
            backs = await self._execute_scan(
                operation_label="Duplex: Rückseiten",
                input_source="Feeder",
            )
            if not backs:
                raise WorkflowError(
                    "Keine Rückseiten im Einzug erkannt. Vorderseiten bleiben gespeichert – "
                    "bitte Stapel einlegen und erneut versuchen."
                )

            fronts = [await asyncio.to_thread(path.read_bytes) for path in self._duplex_front_files]
            merged = interleave_duplex_pages(fronts, backs)

            filename, delivery_note = await self._deliver_pdf(merged, prefix="duplex")
            self._clear_duplex_files()

            warning = ""
            if len(fronts) != len(backs):
                warning = (
                    f" Hinweis: Ungleiche Seitenzahl ({len(fronts)} Vorder- vs. {len(backs)} Rückseiten)."
                )

            info = LastScanInfo(
                timestamp=self._now_iso(),
                source="Duplex (ADF)",
                pages=len(merged),
                filename=filename,
                status="ok",
                message=f"{len(merged)} Duplex-Seiten {delivery_note}.{warning}",
            )
            self.last_scan = info
            return info
        except Exception as exc:
            self.last_scan = LastScanInfo(
                timestamp=self._now_iso(),
                source="Duplex (Rückseiten)",
                pages=0,
                filename=None,
                status="error",
                message=str(exc),
            )
            raise

    async def send_duplex_fronts_only(self) -> LastScanInfo:
        """Deliver buffered duplex front pages as a simplex PDF (escape hatch for single-sided sheets)."""
        if not self._duplex_front_files:
            raise WorkflowError("Keine gespeicherten Vorderseiten vorhanden.")
        if self._scan_lock.locked():
            raise ScanBusyError("Bitte warten, bis der aktuelle Scan abgeschlossen ist.")

        fronts = [await asyncio.to_thread(path.read_bytes) for path in self._duplex_front_files]
        filename, delivery_note = await self._deliver_pdf(fronts, prefix="adf")
        self._clear_duplex_files()
        self._adf_loaded_since = None

        info = LastScanInfo(
            timestamp=self._now_iso(),
            source="Nur Vorderseiten",
            pages=len(fronts),
            filename=filename,
            status="ok",
            message=f"{len(fronts)} Vorderseite(n) {delivery_note}.",
        )
        self.last_scan = info
        return info

    def cancel_duplex(self) -> dict[str, Any]:
        self._clear_duplex_files()
        self._adf_loaded_since = None
        return self.get_state()

    # ------------------------------------------------------------------
    # Platen (Flachbett) workflow
    # ------------------------------------------------------------------
    def _clear_platen_files(self) -> None:
        for path in self._platen_files:
            path.unlink(missing_ok=True)
        self._platen_files.clear()

    async def scan_platen_page(self) -> dict[str, Any]:
        """Scan a single page from the flatbed (Platen) and add to current platen session."""
        pages = await self._execute_scan(
            operation_label="Flachbett-Scan",
            input_source="Platen",
        )
        if not pages:
            raise WorkflowError("Flachbett-Scan hat keine Bilddaten geliefert.")

        for data in pages:
            idx = len(self._platen_files) + 1
            file_path = self._platen_dir / f"platen_{idx:04d}.jpg"
            await asyncio.to_thread(file_path.write_bytes, data)
            self._platen_files.append(file_path)

        self.last_scan = LastScanInfo(
            timestamp=self._now_iso(),
            source="Flachbett (Entwurf)",
            pages=len(self._platen_files),
            filename=None,
            status="ok",
            message=f"Seite {len(self._platen_files)} vom Flachbett gescannt (noch nicht gesendet).",
        )
        return self.get_state()

    def remove_last_platen_page(self) -> dict[str, Any]:
        if self._platen_files:
            last = self._platen_files.pop()
            last.unlink(missing_ok=True)
        return self.get_state()

    async def finalize_platen(self) -> LastScanInfo:
        """Assemble all scanned flatbed pages into a single PDF and save to CONSUME_DIR."""
        if not self._platen_files:
            raise WorkflowError("Keine Flachbett-Seiten zum Senden vorhanden.")
        if self._scan_lock.locked():
            raise ScanBusyError("Bitte warten, bis der aktuelle Scan abgeschlossen ist.")

        pages = [await asyncio.to_thread(path.read_bytes) for path in self._platen_files]
        filename, delivery_note = await self._deliver_pdf(pages, prefix="platen")
        self._clear_platen_files()

        info = LastScanInfo(
            timestamp=self._now_iso(),
            source="Flachbett",
            pages=len(pages),
            filename=filename,
            status="ok",
            message=f"{len(pages)} Flachbett-Seite(n) {delivery_note}.",
        )
        self.last_scan = info
        return info

    def cancel_platen(self) -> dict[str, Any]:
        self._clear_platen_files()
        return self.get_state()
