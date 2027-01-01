# eSCL Auto-Scanner für HP OfficeJet 8010 → Paperless-ngx

Schlankes, Docker-fähiges Python-Projekt (`FastAPI` + `uvicorn` + `httpx` + `img2pdf` + `Jinja2`), das per eSCL-Protokoll den Dokumenteneinzug (ADF) und das Flachbett eines eSCL-Scanners (getestet mit HP OfficeJet 8010) steuert und gescannte Dokumente direkt als PDF an Paperless-ngx übergibt – wahlweise per **Paperless-API** oder atomar in den **`consume`-Ordner**.

## Funktionen

- **Stromsparendes, adaptives Polling:**
  - **Offline-Backoff:** Ist der Drucker ausgeschaltet, drosselt der Poller automatisch bis auf `OFFLINE_POLL_INTERVAL` (Default `30s`) bei kurzem 2s-Connect-Timeout.
  - **Funkstille bei `Auto-Scan = Aus`:** Kein Hintergrund-Polling – der Drucker wird nur abgefragt, solange die Web-UI aktiv geöffnet ist.
  - **Zweistufiger Takt:** Entspanntes Leerlauf-Intervall (`POLL_INTERVAL`, Default `4.0s`), schneller 1s-Takt während eines aktiven Debounce-Countdowns.
  - **Nachtruhe (`QUIET_HOURS`):** Pausiert Hintergrund-Polling und Auto-Scan im gewünschten Zeitraum (z. B. `22:00-07:00`) – per `.env` und live in der Web-UI änderbar.
  - **Smart-UI-Polling:** Pausiert im Hintergrund-Tab (`Page Visibility API`) und passt den Takt dynamisch an (`1s` beim Scannen, `4s` im Leerlauf, `10s` bei Offline-Drucker).
- **Robuste eSCL-Steuerung:** Deaktivierte SSL-Prüfung (`verify=False`), Normalisierung des `Location`-Headers auf `PRINTER_URL`, `NextDocument`-Abruf inkl. 503-Retry bis `404` sowie saubere Job-Bereinigung via `DELETE <Location>` bei Fehlern oder Abbruch.
- **Automatisches Geraderücken (`AUTO_DESKEW`):** Korrigiert leicht schief eingezogene Seiten (±7°) automatisch vor dem PDF-Export (per `.env` oder live in der Web-UI umschaltbar).
- **Flexible Übergabe an Paperless-ngx (API oder `consume`-Ordner):**
  - **Paperless-API (empfohlen für getrennte LXCs/Server):** Sobald `PAPERLESS_URL` + `PAPERLESS_API_TOKEN` gesetzt sind, werden fertige PDFs direkt an `POST /api/documents/post_document/` hochgeladen – ganz ohne Volume-Mount oder Rechte-Probleme (optional mit lokalem Backup-Fallback über `PAPERLESS_FALLBACK_TO_CONSUME=true`).
  - **Lokaler `consume`-Ordner:** Ohne API-Konfiguration erfolgt atomares Schreiben (`.<datei>.pdf.tmp` → `.pdf`, Modus `0664`) mit `PUID`/`PGID` (Default `1000:1000`).
- **Mobilfreundliche Dark-Mode Web-UI:** Drucker-/ADF-Status mit „Aktualisieren“-Button, Auto-Scan-, **Auto-Duplex-** & Nachtruhe-Steuerung, DPI (`150`/`200`/`300`), Farbmodus (`RGB24`/`Grayscale8`/`BlackAndWhite1`), Duplex- (inkl. „Nur Vorderseiten senden“) und Flachbett-Workflow.
- **Datumsfreie Dateinamen:** Eindeutige Buchstaben-IDs ohne Ziffern (z. B. `duplex_kmpqxtrv.pdf`), damit Paperless-ngx immer das erkannte Dokumentdatum nutzt statt des Scan-Datums.

## Konfiguration

`.env.example` nach `.env` kopieren und bei Bedarf anpassen:

| Variable | Default | Beschreibung |
| --- | --- | --- |
| `PRINTER_URL` | `https://192.168.1.100` | Basis-URL des eSCL-Druckers (z. B. HP OfficeJet 8010) |
| `PAPERLESS_URL` | *(leer)* | Optional: Paperless-ngx Basis-URL (z. B. `http://192.168.1.50:8000`) für API-Upload |
| `PAPERLESS_API_TOKEN` | *(leer)* | Optional: Paperless-ngx API-Token (*Mein Profil → API-Auth-Token*) |
| `PAPERLESS_VERIFY_SSL` | `true` | SSL-Zertifikat für `PAPERLESS_URL` prüfen (`false` bei selbstsigniertem Zertifikat) |
| `PAPERLESS_FALLBACK_TO_CONSUME` | `false` | Bei Paperless-API-Fehler PDF als Backup in `CONSUME_DIR` sichern |
| `CONSUME_DIR` | `/consume` | Ausgabeordner im Container (bei Ordner-Modus oder Fallback) |
| `HOST_CONSUME_DIR` | `./consume` | Pfad zum Paperless-ngx `consume`-Ordner auf dem Host |
| `PUID` / `PGID` | `1000` / `1000` | Benutzer-/Gruppen-ID im Container für Dateirechte im `consume`-Ordner |
| `PORT` | `8080` | Host-Port für die Web-UI |
| `TZ` | `Europe/Berlin` | Zeitzone für Zeitstempel (UI/Logs) und `QUIET_HOURS` |
| `POLL_INTERVAL` | `4.0` | Leerlauf-Abfrageintervall (Sekunden) |
| `OFFLINE_POLL_INTERVAL` | `30.0` | Maximales Backoff-Intervall bei Offline-Drucker (Sekunden) |
| `DEBOUNCE_SECONDS` | `3.5` | Wartezeit nach Papiererkennung im ADF |
| `QUIET_HOURS` | *(leer)* | Optionale Nachtruhe im Format `HH:MM-HH:MM` (z. B. `22:00-07:00`) |
| `DEFAULT_DPI` | `300` | Standard-Auflösung (`150`, `200`, `300`) |
| `DEFAULT_COLOR_MODE` | `RGB24` | `RGB24`, `Grayscale8` oder `BlackAndWhite1` |
| `AUTO_SCAN_ENABLED` | `true` | Auto-Scan beim Start aktivieren |
| `AUTO_DUPLEX_ENABLED` | `false` | Auto-Scan im Duplex-Stapelmodus (1. Einlegen Vorderseiten, 2. Einlegen Rückseiten) |
| `AUTO_DESKEW` | `true` | Leicht schiefe Seiten (±7°) automatisch geraderücken |

## Start mit Docker Compose (lokal mit Build)

```bash
cp .env.example .env
# HOST_CONSUME_DIR in .env auf den Paperless-ngx consume-Ordner setzen
docker compose up -d --build
```

Danach ist die Web-UI unter `http://<host>:8080` erreichbar.

## Deployment (GHCR-Image / Paperless-Stack)

Bei jedem Push auf `main` baut `.github/workflows/docker.yml` nach bestandenen Tests automatisch das `linux/amd64`-Image `ghcr.io/gamers-elite/escl-autoscan:latest`.

Direkt als zusätzlicher Service in einer bestehenden Paperless-ngx `docker-compose.yml`:

```yaml
  escl-autoscan:
    image: ghcr.io/gamers-elite/escl-autoscan:latest
    container_name: escl-autoscan
    restart: unless-stopped
    user: "1000:1000"  # passend zu /opt/paperless/consume
    ports:
      - "8080:8000"
    environment:
      PRINTER_URL: "https://192.168.1.100"
      TZ: "Europe/Berlin"
    volumes:
      - /opt/paperless/consume:/consume
    cap_drop:
      - ALL
    tmpfs:
      - /tmp
```

Für getrennte Hosts/LXCs steht außerdem [docker-compose.prod.yml](docker-compose.prod.yml) (inkl. Paperless-API-Upload ohne Volume-Mount) bereit.

## GitHub Dependabot & Auto-Merge aktivieren

`.github/dependabot.yml` prüft monatlich gruppiert `pip`, `docker` und `github-actions`. Minor- und Patch-Updates werden über `.github/workflows/dependabot-auto-merge.yml` automatisch gemergt (Major-Updates bleiben manuell), sobald CI grün ist.

Dafür einmalig im GitHub-Repo einstellen:
1. **Settings → General → Pull Requests:** **Allow auto-merge** aktivieren.
2. **Settings → Actions → General → Workflow permissions:** **Allow GitHub Actions to create and approve pull requests** aktivieren.
3. **Settings → Rules → Rulesets (auf `main`):** **Require status checks to pass** mit `Run pytest` und `Verify Docker build (amd64)` aktivieren.

