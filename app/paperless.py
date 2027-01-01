from __future__ import annotations

import logging
import httpx

logger = logging.getLogger(__name__)


class PaperlessError(Exception):
    """Raised when uploading a PDF document to the Paperless-ngx API fails."""


class PaperlessClient:
    """Async client for uploading scanned PDFs directly to Paperless-ngx."""

    def __init__(
        self,
        base_url: str,
        api_token: str,
        *,
        verify_ssl: bool = True,
        timeout: float = 60.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_token = api_token
        self.timeout = timeout
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            verify=verify_ssl,
            follow_redirects=False,
            timeout=httpx.Timeout(connect=5.0, read=timeout, write=timeout, pool=5.0),
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def upload_pdf(self, pdf_bytes: bytes, filename: str) -> str:
        """
        Upload a PDF via POST /api/documents/post_document/.
        Returns the Paperless-ngx Celery task ID.
        """
        url = f"{self.base_url}/api/documents/post_document/"
        headers = {"Authorization": f"Token {self.api_token}"}
        files = {"document": (filename, pdf_bytes, "application/pdf")}

        try:
            resp = await self._client.post(
                url,
                headers=headers,
                files=files,
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            raise PaperlessError(f"Paperless-API nicht erreichbar ({self.base_url}): {exc}") from exc

        if resp.status_code in (401, 403):
            raise PaperlessError(
                f"Paperless-API Authentifizierung fehlgeschlagen (HTTP {resp.status_code}) – API-Token prüfen."
            )

        if resp.status_code not in (200, 201, 202):
            detail = resp.text.strip()[:300]
            raise PaperlessError(
                f"Paperless-API lehnte Upload ab (HTTP {resp.status_code})"
                + (f": {detail}" if detail else "")
            )

        task_id = resp.text.strip().strip('"')
        logger.info("PDF an Paperless-API gesendet: %s (Task-ID: %s)", filename, task_id or "n/a")
        return task_id
