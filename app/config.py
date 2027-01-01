from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime, time as dtime
from pathlib import Path
from typing import Literal

ColorMode = Literal["RGB24", "Grayscale8", "BlackAndWhite1"]

VALID_DPI: tuple[int, ...] = (150, 200, 300)
VALID_COLOR_MODES: tuple[str, ...] = ("RGB24", "Grayscale8", "BlackAndWhite1")

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
DEFAULT_QUIET_START = "22:00"
DEFAULT_QUIET_END = "07:00"


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_float(value: str | None, default: float, minimum: float = 0.1) -> float:
    if value is None:
        return default
    try:
        parsed = float(value)
        return max(minimum, parsed)
    except ValueError:
        return default


def _parse_dpi(value: str | None, default: int = 300) -> int:
    if value is None:
        return default
    try:
        parsed = int(value)
        return parsed if parsed in VALID_DPI else default
    except ValueError:
        return default


def _parse_color_mode(value: str | None, default: ColorMode = "RGB24") -> ColorMode:
    if value is None:
        return default
    cleaned = value.strip()
    if cleaned in VALID_COLOR_MODES:
        return cleaned  # type: ignore[return-value]
    return default


def validate_hhmm(value: str) -> str:
    """Validate and normalize HH:MM (24-hour) string."""
    cleaned = value.strip()
    if not _TIME_RE.match(cleaned):
        raise ValueError(f"Ungültige Uhrzeit '{value}' (erwartet HH:MM, z. B. 22:00).")
    return cleaned


def parse_hhmm(value: str) -> dtime:
    cleaned = validate_hhmm(value)
    hour, minute = cleaned.split(":")
    return dtime(hour=int(hour), minute=int(minute))


def parse_quiet_hours_env(value: str | None) -> tuple[bool, str, str]:
    """
    Parse QUIET_HOURS env string like '22:00-07:00'.
    Empty or invalid disables quiet hours and returns default placeholder times.
    """
    if not value or not value.strip():
        return False, DEFAULT_QUIET_START, DEFAULT_QUIET_END
    raw = value.strip()
    if "-" not in raw:
        return False, DEFAULT_QUIET_START, DEFAULT_QUIET_END
    start_raw, end_raw = raw.split("-", 1)
    try:
        return True, validate_hhmm(start_raw), validate_hhmm(end_raw)
    except ValueError:
        return False, DEFAULT_QUIET_START, DEFAULT_QUIET_END


def is_in_quiet_hours(
    enabled: bool,
    start_hhmm: str,
    end_hhmm: str,
    now: datetime | None = None,
) -> bool:
    """Return True if current local time falls inside [start, end), supporting overnight spans."""
    if not enabled:
        return False
    start = parse_hhmm(start_hhmm)
    end = parse_hhmm(end_hhmm)
    if start == end:
        return False
    current = (now or datetime.now()).time().replace(second=0, microsecond=0)
    if start < end:
        return start <= current < end
    # Overnight span, e.g. 22:00 -> 07:00
    return current >= start or current < end


def seconds_until_quiet_hours_end(
    start_hhmm: str,
    end_hhmm: str,
    now: datetime | None = None,
) -> float:
    """Return seconds remaining until quiet hours end (at least 1.0s)."""
    ref = now or datetime.now()
    end = parse_hhmm(end_hhmm)
    target = ref.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)
    if target <= ref:
        # Ends tomorrow
        from datetime import timedelta

        target += timedelta(days=1)
    return max(1.0, (target - ref).total_seconds())


@dataclass(frozen=True)
class Settings:
    printer_url: str
    consume_dir: Path
    poll_interval: float
    offline_poll_interval: float
    debounce_seconds: float
    default_dpi: int
    default_color_mode: ColorMode
    auto_scan_enabled: bool
    auto_duplex_enabled: bool = False
    auto_deskew: bool = True
    quiet_hours_enabled: bool = False
    quiet_hours_start: str = DEFAULT_QUIET_START
    quiet_hours_end: str = DEFAULT_QUIET_END
    paperless_url: str = ""
    paperless_api_token: str = ""
    paperless_verify_ssl: bool = True
    paperless_fallback_to_consume: bool = False
    log_level: str = "INFO"

    @property
    def paperless_api_enabled(self) -> bool:
        return bool(self.paperless_url and self.paperless_api_token)

    @classmethod
    def from_env(cls) -> "Settings":
        printer_url = os.getenv("PRINTER_URL", "https://192.168.1.100").strip().rstrip("/")
        consume_dir = Path(os.getenv("CONSUME_DIR", "/consume").strip())
        poll_interval = _parse_float(os.getenv("POLL_INTERVAL"), default=4.0, minimum=0.5)
        offline_poll_interval = _parse_float(
            os.getenv("OFFLINE_POLL_INTERVAL"),
            default=30.0,
            minimum=poll_interval,
        )
        debounce_seconds = _parse_float(os.getenv("DEBOUNCE_SECONDS"), default=3.5, minimum=0.0)
        default_dpi = _parse_dpi(os.getenv("DEFAULT_DPI"), default=300)
        default_color_mode = _parse_color_mode(os.getenv("DEFAULT_COLOR_MODE"), default="RGB24")
        auto_scan_enabled = _parse_bool(os.getenv("AUTO_SCAN_ENABLED"), default=True)
        auto_duplex_enabled = _parse_bool(os.getenv("AUTO_DUPLEX_ENABLED"), default=False)
        auto_deskew = _parse_bool(os.getenv("AUTO_DESKEW"), default=True)
        quiet_enabled, quiet_start, quiet_end = parse_quiet_hours_env(os.getenv("QUIET_HOURS"))
        paperless_url = os.getenv("PAPERLESS_URL", "").strip().rstrip("/")
        paperless_api_token = os.getenv("PAPERLESS_API_TOKEN", "").strip()
        paperless_verify_ssl = _parse_bool(os.getenv("PAPERLESS_VERIFY_SSL"), default=True)
        paperless_fallback_to_consume = _parse_bool(
            os.getenv("PAPERLESS_FALLBACK_TO_CONSUME"),
            default=False,
        )
        log_level = os.getenv("LOG_LEVEL", "INFO").strip().upper()

        return cls(
            printer_url=printer_url,
            consume_dir=consume_dir,
            poll_interval=poll_interval,
            offline_poll_interval=offline_poll_interval,
            debounce_seconds=debounce_seconds,
            default_dpi=default_dpi,
            default_color_mode=default_color_mode,
            auto_scan_enabled=auto_scan_enabled,
            auto_duplex_enabled=auto_duplex_enabled,
            auto_deskew=auto_deskew,
            quiet_hours_enabled=quiet_enabled,
            quiet_hours_start=quiet_start,
            quiet_hours_end=quiet_end,
            paperless_url=paperless_url,
            paperless_api_token=paperless_api_token,
            paperless_verify_ssl=paperless_verify_ssl,
            paperless_fallback_to_consume=paperless_fallback_to_consume,
            log_level=log_level,
        )
