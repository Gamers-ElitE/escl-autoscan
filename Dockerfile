FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    PRINTER_URL=https://192.168.1.100 \
    CONSUME_DIR=/consume \
    POLL_INTERVAL=4.0 \
    OFFLINE_POLL_INTERVAL=30.0 \
    DEBOUNCE_SECONDS=3.5 \
    QUIET_HOURS="" \
    DEFAULT_DPI=300 \
    DEFAULT_COLOR_MODE=RGB24 \
    AUTO_SCAN_ENABLED=true \
    AUTO_DUPLEX_ENABLED=false \
    AUTO_DESKEW=true

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/

RUN mkdir -p /consume && chown 1000:1000 /consume && chmod 0775 /consume && chmod -R a+rX /app

USER 1000:1000

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)" || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
