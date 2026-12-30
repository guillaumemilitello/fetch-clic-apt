# Clic Santé Availability Monitor

A lightweight, generic, secret-safe **Python 3.12+** script to monitor appointment availabilities on **Clic Santé** (`api3.clicsante.ca/v3`) and send plain **SMTP email** alerts only when genuinely bookable dates appear.

- **Manual checks (`--once`)** show the full picture: **Available**, **Upcoming**, **Full**, and **Earliest slot**.
- **Automated alerts (`--watch` or scheduled `--once`)** email you **only** for new bookable dates (`availabilities`), never for `upcoming` or `full` dates.
- **No secrets in Git:** Target booking URLs, API headers, and SMTP credentials live strictly in gitignored local files (`.env`, `targets.local.json`, `state.json`, `data/`).
- **Docker ready:** Includes a minimal `python:3.13-alpine` `Dockerfile` and `docker-compose.yml`.

---

## Quick Start (Local Python 3.12+)

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Edit `.env` with your target Clic Santé booking URL (or explicit `CLICSANTE_ESTABLISHMENT_ID` + `CLICSANTE_SERVICE_ID`). Expiring `searchId` parameters in booking URLs are ignored automatically.

### Run a manual check

```powershell
.venv\Scripts\python.exe check_availabilities.py --once
```

Useful options:
- `--url "https://clients3.clicsante.ca/<est>/take-appt?portalPlace=<place>&portalEst=<svc>"` — one-off check without editing `.env`
- `--months 4` — override `CLICSANTE_MONTHS_AHEAD`
- `--json` — machine-readable JSON output
- `--no-email` — dry-run check without sending email
- `--reset-state` — clear deduplication state before checking

### Configure plain email alerts (SMTP)

Fill in the `SMTP_*` and `EMAIL_*` variables in `.env`:

- **Outlook / Hotmail:** `SMTP_HOST=smtp-mail.outlook.com`, `SMTP_PORT=587`, `SMTP_USE_TLS=true` (use an App Password if 2FA is enabled).
- **Gmail:** `SMTP_HOST=smtp.gmail.com`, `SMTP_PORT=587`, `SMTP_USE_TLS=true`, with a [Google App Password](https://myaccount.google.com/apppasswords).
- **Port 465 (SSL):** Set `SMTP_PORT=465` (uses `SMTP_SSL` automatically).
- **Multiple recipients:** Comma-separate addresses in `EMAIL_TO`.

Verify your SMTP setup (includes a live appointment snapshot in the test email):

```powershell
.venv\Scripts\python.exe check_availabilities.py --test-notify
```

### Continuous polling

```powershell
.venv\Scripts\python.exe check_availabilities.py --watch
```

Watch mode enforces a polite floor of `300s` (5 minutes), defaults to `1200s` (20 minutes) with `±60s` random jitter, supports optional quiet hours (`QUIET_HOURS_START=02:00`, `QUIET_HOURS_END=05:00` in `CLICSANTE_TIMEZONE`), supports scheduled summary emails with rolling check history (`DAILY_EMAIL_TIME=19:00` or comma-separated `08:00,19:00`, `DAILY_EMAIL_DAYS=mon,tue,wed,thu,fri`), a startup status email (`SEND_STARTUP_EMAIL=true`, enabled by default in Docker), fetch-error/block alerts (`ERROR_ALERT_ENABLED=true`, `ERROR_ALERT_THRESHOLD=2`, `ERROR_ALERT_COOLDOWN_SECONDS=14400`, immediate on HTTP `401`/`403`, plus recovery email), and applies exponential backoff on HTTP `429` or transient errors.

Check live container logs at any time:

```bash
docker logs --tail 100 -f clicsante-monitor
docker logs --since 24h clicsante-monitor
```

---

## GitHub Actions (Auto-Build & Push to GHCR)

Included workflow: `.github/workflows/docker-publish.yml`.

- Runs `pytest` on every push and pull request to `main`.
- On pushes to `main` (and `v*` tags), builds and pushes a multi-arch (`linux/amd64`, `linux/arm64`) Alpine image to **GitHub Container Registry** (`ghcr.io/<owner>/<repo>:latest`) using the built-in `GITHUB_TOKEN` (zero extra secrets required).
- `.dockerignore` ensures `.env`, `targets.local.json`, `state.json`, and `data/` are never included in the image.
- On any Docker host, you can either build locally (`build: .`) or swap to `image: ghcr.io/<owner>/<repo>:latest` in `docker-compose.yml` (if the repo is private, run `docker login ghcr.io` using a GitHub PAT with `read:packages`).

### Monitoring multiple clinics/services

Copy `targets.example.json` to `targets.local.json` (gitignored), edit your targets, and set in `.env`:

```dotenv
CLICSANTE_TARGETS_FILE=targets.local.json
```

---

## Docker Compose Deployment

1. Copy this folder (without `.venv/`) to your server/host.
2. Copy `.env.example` to `.env` in that folder and fill in your target URL and SMTP credentials.
3. Start the container with Docker Compose:

```bash
docker compose up -d --build
docker compose logs -f
```

Run a one-off manual check or email test inside Docker:

```bash
docker compose run --rm clicsante-monitor python check_availabilities.py --once
docker compose run --rm clicsante-monitor python check_availabilities.py --test-notify
```

If using `targets.local.json`, uncomment the read-only volume mount in `docker-compose.yml`, or keep your mount in a gitignored `docker-compose.override.yml`:

```yaml
services:
  clicsante-monitor:
    volumes:
      - ./targets.local.json:/app/targets.local.json:ro
```

---

## Running Tests

```powershell
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\python.exe -m pytest -v
```

---

## Security & Polite Usage

- **Never commit** `.env`, `targets.local.json`, `targets.json`, `docker-compose.override.yml`, `state.json`, or `data/`. All are excluded in `.gitignore` and `.dockerignore`.
- This tool is strictly read-only: it checks availability and sends alerts; it never automates booking or submits personal information.
- Keep polling intervals polite (5–20+ minutes).
