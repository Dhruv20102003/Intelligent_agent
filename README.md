# Company-Intelligence Agent

An automated B2B research service built to run entirely on free tiers. Add a company name (and optional website) to a Google Sheet, and the app collects public signals, evaluates fit with an LLM using **code-enforced evidence checks**, persists everything in PostgreSQL, writes the verdict back to the Sheet, and displays live updates on a lightweight dashboard.

> **Demo video script:** [docs/demo_script.md](docs/demo_script.md)

---

## Architecture

```mermaid
flowchart LR
    Sheet["Google Sheet<br/>(company_name, website)"]
    Cron["GitHub Actions<br/>(pipeline.yml every 15m)"]
    Poller["Internal Poller<br/>(every 60s when awake)"]
    API["FastAPI Service<br/>(Render Free: 512 MB)"]
    DB[("Neon PostgreSQL<br/>companies, runs, signals, verdicts")]
    Guard["SSRF URL Guard<br/>(DNS + IP + route check)"]
    WD["Wikidata API (P856)"]
    PW["Playwright Chromium<br/>(1 browser, 1 page, lazy)"]
    Feeds["Google News RSS (defusedxml)<br/>+ HN Algolia API"]
    LLM["Gemini (primary)<br/>Groq (fallback)"]
    UI["Autoescaped Dashboard<br/>(GET /)"]

    Cron -->|"wake /healthz + POST /api/runs"| API
    Poller -->|"create_run(poll)"| API
    API <-->|"batch read / RAW batch write"| Sheet
    API <-->|"upsert, leases, run lock, unsynced verdicts"| DB
    API --> Guard
    Guard --> WD
    Guard --> PW
    Guard --> Feeds
    API -->|"fenced untrusted signals"| LLM
    DB --> UI
```

### Pipeline Lifecycle

1. Acquire the **single-active-run lock** in Postgres (`uq_runs_single_active` partial unique index).
2. Read the Sheet **by header name** in one call and upsert into `companies` on `company_key` (normalized domain, else `name:<slug>`). Unchanged rows keep their existing status (`input_hash` match) and are skipped.
3. Load any previously saved verdicts with `synced_at IS NULL` so failed Sheet writes retry **without calling the LLM again**.
4. Reclaim exhausted expired leases (`attempts >= 3` → `failed`) and atomically claim pending rows / expired leases (`FOR UPDATE SKIP LOCKED` on Postgres).
5. If `website` is empty, query Wikidata `P856` and verify the live page matches the company name. If ambiguous or low-confidence, mark `NEEDS_WEBSITE` (never guess).
6. Launch **one** headless Chromium browser lazily (only if a claimed company has a website). Run `website`, `careers`, `news`, and `hackernews` sequentially with per-source timeouts and error isolation.
7. Persist signals first, enforce the persistent daily LLM call cap, call Gemini (fallback Groq on error/429/repeated invalid JSON), verify output in Python, save the verdict (`synced_at = NULL`), and batch-write updates back to the Sheet with `value_input_option=RAW` after re-finding each row by `company_key`.
8. Mark `verdicts.synced_at` only for keys confirmed written; always finish the `Run` record in `finally`.

---

## Fit Definition & Grounding Rules

Configured in [`config/fit.yaml`](config/fit.yaml) (`prompt_version: v2`):

> *"Is this company a good potential client for an AI workflow-automation service?"*

| Criterion | Max Weight |
| :--- | :---: |
| `repeatable manual work visible` | 35 |
| `growth or hiring signals` | 25 |
| `technology readiness` | 20 |
| `size and reachability for a small vendor` | 20 |
| **Total** | **100** |

**Rules enforced in Python ([`app/llm/judge.py`](app/llm/judge.py)), not just in the prompt:**

- Every evidence `quote` must actually appear (normalized substring) in the cited `signal_id`'s content with `ok=True`; otherwise that evidence item is dropped.
- `score` is recomputed strictly from configured criteria points clamped to `[0, weight]`; the LLM's own total and invented criteria are ignored.
- `confidence` is capped by distinct working sources cited by surviving evidence: `0 → 0.0`, `1 → 0.4`, `2 → 0.65`, `3+ → 0.9`.
- Zero surviving valid evidence forces `fit = "unclear"`.
- Invalid JSON / Pydantic failure retries **once** on the same provider with the validation error, then falls back to Groq.
- Scraped text is wrapped in `<UNTRUSTED_SIGNAL>` delimiters with closing tags escaped inside untrusted text.

---

## Project Layout

```text
app/
  main.py            FastAPI app factory, security headers, 60s poller
  config.py          Pydantic Settings (env vars & SecretStr)
  logging.py         Structured JSON logging (structlog) + secret redaction
  api/               routes.py, auth.py (constant-time Bearer), rate_limit.py
  db/                models.py, session.py (Neon pooler-aware), repositories.py
  sheets/            client.py (header-safe batch read/RAW write)
  collectors/        base.py, website.py, careers.py, news.py, hackernews.py, wikidata.py
  security/          url_guard.py (SSRF guard + Playwright route interception)
  llm/               base.py, gemini.py, groq.py, judge.py, prompts/judge_v2.txt
  pipeline/          runner.py (leases, retries, idempotency, lazy Chromium)
  static/            dashboard.js (vanilla JS live updates via DOMParser, animations)
  templates/         dashboard.html (autoescaped Jinja2, zero JS framework)
config/fit.yaml      Editable fit definition & weights
migrations/          Alembic config & reversible initial schema (0001_initial_schema)
scripts/             smoke_browser.py (RSS probe), verify_deploy.py (live E2E check)
tests/               Offline pytest suite (no API keys or network required)
.github/workflows/   ci.yml (lint/type/test/secret-scan/docker), pipeline.yml (15m cron)
Dockerfile           mcr.microsoft.com/playwright/python:v1.66.1-noble, non-root pwuser
render.yaml          Render free Docker web service Blueprint
```

---

## API Reference

| Method & Path | Auth | Purpose |
| :--- | :--- | :--- |
| `GET /` | Public | HTML dashboard updating live via `app/static/dashboard.js` (companies, verdicts, evidence, last run, "Run now" button) |
| `POST /ui/runs` | Public (1 / 2 min global limit) | Triggers a run from the dashboard without exposing the API token |
| `GET /healthz` | Public | Liveness probe — **never** touches the database or external services |
| `POST /api/runs` | `Bearer` token | Reserves a DB run lock and starts a run asynchronously (`202` + `run_id`, or `409` if active) |
| `GET /api/runs/{id}` | Public | Run status, timestamps, counts, and error |
| `GET /api/companies` | Public | List/filter companies (`?status=...&limit=...&offset=...`) |
| `GET /api/companies/{id}` | Public | Single company with all collected signals and latest verdict |
| `POST /api/companies/{id}/refresh` | `Bearer` token | Resets company to `pending` (`attempts=0`) for forced refresh |

---

## Environment Variables & Secrets

Copy `.env.example` to `.env` locally. **Never commit `.env` or service-account JSON files.**

| Variable | Required | Where to Set | Notes |
| :--- | :---: | :--- | :--- |
| `APP_ENV` | Yes | Render / local | `development`, `test`, or `production` |
| `LOG_LEVEL` | Yes | Render / local | `INFO` default |
| `PORT` | Auto | Render injects | Default `10000` |
| `RUN_BROWSER_SMOKE_ON_STARTUP` | No | Render (temp) | Set `true` once to log Chromium RSS on Render, then revert to `false` |
| `DATABASE_URL` | Yes | `.env`, Render | Neon **pooled** (`-pooler`) URL with `?sslmode=require` |
| `DIRECT_DATABASE_URL` | Migrations | `.env`, migration shell | Neon **direct** (no `-pooler`) URL for Alembic |
| `GOOGLE_SHEET_ID` | Yes | `.env`, Render | ID from spreadsheet URL `/d/<ID>/edit` |
| `GOOGLE_SHEET_WORKSHEET` | No | `.env`, Render | Tab name (blank = first tab) |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | Yes | `.env`, Render | Single-line JSON key for the shared service account |
| `GEMINI_API_KEY` | Primary | `.env`, Render | From Google AI Studio |
| `GEMINI_MODEL` | Primary | `.env`, Render | Free-tier model ID from Google AI Studio Rate Limits |
| `GROQ_API_KEY` | Fallback | `.env`, Render | From Groq Console |
| `GROQ_MODEL` | Fallback | `.env`, Render | Free-tier model ID from Groq Console Limits |
| `MAX_LLM_CALLS_PER_DAY` | No | `.env`, Render | Default `100` (enforced via Postgres) |
| `MAX_SHEET_ROWS_PER_RUN` | No | `.env`, Render | Default `500` |
| `FIT_CONFIG_PATH` | No | `.env`, Render | Default `config/fit.yaml` |
| `API_BEARER_TOKEN` | Yes | `.env`, Render, **GitHub Secrets** | Generate via `python -c "import secrets; print(secrets.token_urlsafe(32))"` |
| `APP_BASE_URL` | Yes | **GitHub Secrets** | Live `https://<your-app>.onrender.com` URL (no trailing slash) |
| `ENABLE_INTERNAL_POLLER` | No | `.env`, Render | Default `true` |
| `POLL_INTERVAL_SECONDS` | No | `.env`, Render | Default `60` |
| `UI_RUN_COOLDOWN_SECONDS` | No | `.env`, Render | Default `120` |

---

## Setup Guide

### 1. Local development (no real keys needed for tests)

```bash
python3.12 -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"
cp .env.example .env

ruff check .
ruff format --check .
mypy app scripts tests
pytest

uvicorn app.main:app --reload --port 10000
```

### 2. Docker & 512 MB Chromium memory smoke test

```bash
docker build -t company-intelligence-agent:local .
docker run --rm --memory=512m --memory-swap=512m --init company-intelligence-agent:local \
  python -m scripts.smoke_browser
```

The script reports `python_rss_mb`, `children_rss_mb`, `total_rss_mb`, and `elapsed_ms` across the full Chromium process tree via `/proc/<pid>/status`.

### 3. Neon PostgreSQL

1. Create a free project at [neon.tech](https://neon.tech).
2. Save the **pooled** URL (`-pooler`) as `DATABASE_URL` and the **direct** URL as `DIRECT_DATABASE_URL` (keep `?sslmode=require`).
3. Apply migrations:
   ```bash
   alembic upgrade head
   ```

### 4. Google Service Account & Sheet

1. In [Google Cloud Console](https://console.cloud.google.com/), create a project and enable **Google Sheets API**.
2. Create a service account (*IAM & Admin → Service Accounts*), then create and download a **JSON key**.
3. Create a Google Sheet with row 1 headers `company_name`, `website` (the 9 output columns are added automatically on first write).
4. Share the Sheet as **Editor** with the service account's `client_email`.
5. Store the minified single-line JSON in `GOOGLE_SERVICE_ACCOUNT_JSON` and delete the downloaded `.json` file.

### 5. Gemini & Groq API Keys

1. **Gemini (primary)**: Google AI Studio → create API key → copy a current free-tier model ID from your Rate Limit page into `GEMINI_MODEL`.
2. **Groq (fallback)**: Groq Console → create API key → copy a current free-tier model ID from Limits into `GROQ_MODEL`.

### 6. Deploy to Render (Free Tier)

1. Push this repository to GitHub (confirm **CI** passes).
2. On Render, create a **Blueprint** (reads `render.yaml`) or Docker **Web Service** on the **Free** plan with health check path `/healthz`.
3. Fill in all `sync: false` secrets in **Render → Environment**.
4. Because Render free web services have **no SSH/Shell**, temporarily set `RUN_BROWSER_SMOKE_ON_STARTUP=true`, deploy, inspect `browser_smoke_completed` in **Logs**, and set it back to `false`.

### 7. GitHub Actions Scheduling (`pipeline.yml`) & Live Check

1. Add `APP_BASE_URL` and `API_BEARER_TOKEN` in **GitHub → Settings → Secrets and variables → Actions**.
2. Manually run **Actions → Pipeline Trigger → Run workflow** once to confirm end-to-end execution.
3. Optional CLI verifier:
   ```bash
   APP_BASE_URL="https://<your-app>.onrender.com" API_BEARER_TOKEN="<token>" \
     python -m scripts.verify_deploy
   ```

---

## Key Engineering Choices & Trade-offs

- **No Redis, Celery, Kubernetes, LangChain, or SPA framework**: Postgres handles durable queues, leases, and single-run locking (`uq_runs_single_active`); FastAPI + Jinja2 serves the dashboard cleanly with zero build step. Fewer moving parts = easier to reason about and free to host.
- **Sync SQLAlchemy 2 + Psycopg 3 (instead of async SQLAlchemy + `asyncpg`)**: One driver handles both Alembic migrations and runtime queries, directly supports Neon's `sslmode=require`, sets `prepare_threshold=None` on `-pooler` endpoints, and avoids `greenlet`/`MissingGreenlet` complexity at low QPS.
- **Official `mcr.microsoft.com/playwright/python:v1.66.1-noble` base image**: Installing Chromium on a slim Python base image failed during the build (exit code 127). The official image already includes Chromium and its system libraries; the trade-off is a larger image and slower deploys.
- **Lazy single Chromium browser**: Only launched when a claimed company actually needs scraping; idle 60-second polls use 0 MB of browser RAM.
- **Plain `httpx` REST for Gemini & Groq**: Avoids heavy SDK dependency trees, exposes `Retry-After` headers directly on HTTP `429`, and keeps testing trivial with `httpx.MockTransport`.
- **`value_input_option=RAW` + individual A1 cells**: Prevents formula injection (`=IMPORTDATA(...)`) and guarantees user columns inserted between output columns are never overwritten.
- **Global cooldown rate limiter on `"Run now"`**: Cannot be bypassed via spoofed `X-Forwarded-For` headers on a single free-tier service.

---

## Known Limitations & Security Notes

- **DNS-rebinding risk (residual TOCTOU)**: `app/security/url_guard.py` resolves and validates DNS *before* `httpx` or Chromium opens the TCP socket. A malicious domain with TTL=0 could return a public IP during validation and rebind to `127.0.0.1` or `169.254.169.254` during connect. Fully eliminating this requires pinning the resolved IP at socket-connect time or routing egress through a hardened proxy.
- **GitHub Actions cron caveats**: Cron runs (`*/15 * * * *`) can be **delayed under load** and are **automatically disabled after 60 days without new commits** in public repositories (re-enable in Actions UI or via `gh workflow enable`).
- **Render free-tier constraints**: 512 MB RAM, 0.1 CPU, spins down after 15 minutes of inactivity (~30–60s cold start), 750 free instance hours/month, ephemeral disk, and no SSH/Shell.
- **Chromium `--no-sandbox` inside Render**: Render restricts Linux user namespaces, so Chromium's inner sandbox is disabled. The container itself still runs as non-root `pwuser`.
- **Free-tier LLM privacy & quotas**: Gemini and Groq adjust free-tier RPM/TPM/RPD dynamically, and free-tier prompts/outputs may be used for product improvement — only send public web signals.
- **SQLite unit tests vs Postgres locking**: Tests verify lease math, expiry, and `max_attempts` on SQLite; concurrent `FOR UPDATE SKIP LOCKED` behavior is exercised only on PostgreSQL (Neon).
- **`gitleaks-action@v3` licensing**: Free for personal GitHub accounts; organization repos require `GITLEAKS_LICENSE` or running the MIT `gitleaks` CLI directly.

---

## Next Steps

- Pin validated IPs via a custom `httpx` transport / hardened egress proxy to eliminate DNS rebinding.
- Add a Postgres service-container job in `ci.yml` to test `FOR UPDATE SKIP LOCKED` and Alembic migrations against real PostgreSQL.
- Add optional email/Slack webhook alerts when a run fails or repeated `429`s exhaust retries.
- Add a small admin UI view showing per-source collector error rates and daily LLM budget usage.
- Run `alembic upgrade head` automatically in a Render pre-deploy step (once on a plan supporting pre-deploy commands).
