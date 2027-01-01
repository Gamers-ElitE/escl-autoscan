from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from app.config import VALID_COLOR_MODES, VALID_DPI, Settings
from app.escl import EsclError
from app.manager import ScanBusyError, ScanManager, WorkflowError
from app.paperless import PaperlessError

load_dotenv()

logger = logging.getLogger(__name__)
BASE_DIR = Path(__file__).resolve().parent


class SettingsPatch(BaseModel):
    auto_scan_enabled: bool | None = None
    auto_duplex_enabled: bool | None = None
    auto_deskew: bool | None = None
    dpi: int | None = None
    color_mode: str | None = None
    quiet_hours_enabled: bool | None = None
    quiet_hours_start: str | None = None
    quiet_hours_end: str | None = None


def _configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def create_app(
    settings: Settings | None = None,
    manager: ScanManager | None = None,
) -> FastAPI:
    cfg = settings or Settings.from_env()
    _configure_logging(cfg.log_level)

    scan_manager = manager or ScanManager(cfg)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.manager = scan_manager
        await scan_manager.start()
        try:
            yield
        finally:
            await scan_manager.stop()

    app = FastAPI(
        title="HP OfficeJet 8010 eSCL Auto-Scanner",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.manager = scan_manager

    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
    templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

    @app.middleware("http")
    async def security_middleware(request: Request, call_next):
        # Block cross-site browser CSRF on mutating API calls while keeping curl/HA clients working
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and request.url.path.startswith("/api/"):
            fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
            if fetch_site == "cross-site":
                return JSONResponse(status_code=403, content={"detail": "Cross-site Anfrage blockiert."})

            origin = (request.headers.get("origin") or "").strip()
            if origin:
                origin_host = urlsplit(origin).netloc.lower()
                allowed_hosts = {
                    h.strip().lower()
                    for h in (
                        request.headers.get("host"),
                        request.headers.get("x-forwarded-host"),
                    )
                    if h and h.strip()
                }
                if not origin_host or origin_host not in allowed_hosts:
                    return JSONResponse(status_code=403, content={"detail": "Ungültiger Origin-Header."})

        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    def _get_manager(request: Request) -> ScanManager:
        return request.app.state.manager

    def _handle_error(exc: Exception) -> HTTPException:
        if isinstance(exc, ScanBusyError):
            return HTTPException(status_code=409, detail=str(exc))
        if isinstance(exc, WorkflowError):
            return HTTPException(status_code=400, detail=str(exc))
        if isinstance(exc, (EsclError, PaperlessError)):
            return HTTPException(status_code=502, detail=str(exc))
        logger.exception("Unerwarteter Serverfehler: %s", exc)
        return HTTPException(status_code=500, detail="Interner Serverfehler.")

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> HTMLResponse:
        mgr = _get_manager(request)
        mgr.mark_ui_active()
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "state": mgr.get_state(),
                "valid_dpi": VALID_DPI,
                "valid_color_modes": VALID_COLOR_MODES,
            },
        )

    @app.get("/health")
    async def health(request: Request) -> dict[str, Any]:
        mgr = _get_manager(request)
        return {
            "status": "ok",
            "printer_online": mgr.printer_online,
            "is_scanning": mgr.is_scanning,
        }

    @app.get("/api/status")
    async def api_status(request: Request) -> dict[str, Any]:
        mgr = _get_manager(request)
        mgr.mark_ui_active()
        return mgr.get_state()

    @app.post("/api/refresh")
    async def api_refresh(request: Request) -> dict[str, Any]:
        mgr = _get_manager(request)
        return await mgr.refresh_now()

    @app.post("/api/settings")
    async def api_settings(payload: SettingsPatch, request: Request) -> dict[str, Any]:
        mgr = _get_manager(request)
        mgr.mark_ui_active()
        try:
            return mgr.update_settings(
                auto_scan_enabled=payload.auto_scan_enabled,
                auto_duplex_enabled=payload.auto_duplex_enabled,
                auto_deskew=payload.auto_deskew,
                dpi=payload.dpi,
                color_mode=payload.color_mode,
                quiet_hours_enabled=payload.quiet_hours_enabled,
                quiet_hours_start=payload.quiet_hours_start,
                quiet_hours_end=payload.quiet_hours_end,
            )
        except Exception as exc:
            raise _handle_error(exc) from exc

    @app.post("/api/scan/adf")
    async def api_scan_adf(request: Request) -> dict[str, Any]:
        mgr = _get_manager(request)
        try:
            info = await mgr.scan_adf_manual()
            return {"result": asdict(info), "state": mgr.get_state()}
        except Exception as exc:
            raise _handle_error(exc) from exc

    @app.post("/api/scan/cancel")
    async def api_scan_cancel(request: Request) -> dict[str, Any]:
        mgr = _get_manager(request)
        cancelled = await mgr.cancel_active_scan()
        return {"cancelled": cancelled, "state": mgr.get_state()}

    @app.post("/api/duplex/start")
    async def api_duplex_start(request: Request) -> dict[str, Any]:
        mgr = _get_manager(request)
        try:
            state = await mgr.start_duplex_fronts()
            return {"state": state}
        except Exception as exc:
            raise _handle_error(exc) from exc

    @app.post("/api/duplex/finish")
    async def api_duplex_finish(request: Request) -> dict[str, Any]:
        mgr = _get_manager(request)
        try:
            info = await mgr.finish_duplex_backs()
            return {"result": asdict(info), "state": mgr.get_state()}
        except Exception as exc:
            raise _handle_error(exc) from exc

    @app.post("/api/duplex/send-fronts")
    async def api_duplex_send_fronts(request: Request) -> dict[str, Any]:
        mgr = _get_manager(request)
        try:
            info = await mgr.send_duplex_fronts_only()
            return {"result": asdict(info), "state": mgr.get_state()}
        except Exception as exc:
            raise _handle_error(exc) from exc

    @app.post("/api/duplex/cancel")
    async def api_duplex_cancel(request: Request) -> dict[str, Any]:
        mgr = _get_manager(request)
        return {"state": mgr.cancel_duplex()}

    @app.post("/api/platen/scan")
    async def api_platen_scan(request: Request) -> dict[str, Any]:
        mgr = _get_manager(request)
        try:
            state = await mgr.scan_platen_page()
            return {"state": state}
        except Exception as exc:
            raise _handle_error(exc) from exc

    @app.post("/api/platen/remove-last")
    async def api_platen_remove_last(request: Request) -> dict[str, Any]:
        mgr = _get_manager(request)
        return {"state": mgr.remove_last_platen_page()}

    @app.post("/api/platen/send")
    async def api_platen_send(request: Request) -> dict[str, Any]:
        mgr = _get_manager(request)
        try:
            info = await mgr.finalize_platen()
            return {"result": asdict(info), "state": mgr.get_state()}
        except Exception as exc:
            raise _handle_error(exc) from exc

    @app.post("/api/platen/cancel")
    async def api_platen_cancel(request: Request) -> dict[str, Any]:
        mgr = _get_manager(request)
        return {"state": mgr.cancel_platen()}

    return app


app = create_app()
