# Demo Video Script (3–5 minutes)

Target length: **4 minutes**. Record at 1080p with browser tabs ready:
1. Google Sheet (clean with 1 existing row and 1 blank row ready to paste)
2. Deployed Dashboard (`https://<your-app>.onrender.com/`)
3. GitHub Actions tab (`ci.yml` & `pipeline.yml` runs)
4. Code editor (open `app/security/url_guard.py`, `app/llm/judge.py`, `app/db/models.py`)

---

## 0:00 – 0:30 | Hook & Problem
- **Show:** Google Sheet side-by-side with the live dashboard.
- **Say:**
  > "This is my Company-Intelligence Agent. You paste a company name and optional website into a Google Sheet, and with zero manual work it collects public signals, evaluates fit using an LLM with strict code-enforced grounding, stores everything in Postgres, and writes the verdict back to the Sheet — all on free tiers."

## 0:30 – 1:15 | Live Flow (Happy Path + Failure Handling)
- **Action:** Add 3 rows to the Sheet:
  1. A real company with a website (e.g., logistics/ops firm)
  2. A company with **no website** (empty cell)
  3. A hostile/SSRF test URL: `http://169.254.169.254/latest/meta-data/`
- **Action:** Click **Run now** on the dashboard (mention it's rate-limited 1 per 2 min and never exposes the Bearer token).
- **Wait/cut** briefly while the run executes; refresh the Sheet and dashboard.
- **Say:**
  > "Notice the normal company comes back `done` with score, confidence, reasoning, verbatim evidence quotes, and a follow-up question. The blank-website row checks Wikidata `P856` and refuses to guess — setting `NEEDS_WEBSITE` if ambiguous. And the cloud-metadata URL `169.254.169.254` is rejected without stopping the rest of the batch."

## 1:15 – 2:10 | Architecture & Database Guarantees
- **Show:** Mermaid diagram in `README.md`, then briefly `app/db/models.py` (`uq_runs_single_active`, `verdicts.synced_at`).
- **Say:**
  > "I avoided Redis, Celery, Kubernetes, and LangChain to keep operations simple on Render's 512 MB free tier. PostgreSQL on Neon handles concurrency with a partial unique index so only one run can be active at a time, plus row leases (`FOR UPDATE SKIP LOCKED`) to reclaim crashes after restart. Notice `verdicts.synced_at` is stored separately from `companies.status`: if the Google Sheet write fails, the next run retries syncing from Postgres without spending another LLM call."

## 2:10 – 3:00 | Security & Hostile Input Defenses
- **Show:** `app/security/url_guard.py` and `app/sheets/client.py` (`ValueInputOption.raw`).
- **Say:**
  > "Reviewers can edit the Sheet, so every cell is treated as hostile input. First, writes use `ValueInputOption.RAW` to neutralize formula injection, and we re-find rows by `company_key` before writing so sorting or inserting rows never corrupts neighbors. Second, `url_guard.py` enforces http/https on ports 80/443, resolves DNS, blocks private, loopback, link-local, and IPv4-mapped IPv6 addresses, and intercepts both HTTP redirects and every Playwright sub-request. I also explicitly document the remaining DNS-rebinding TOCTOU risk in the README."

## 3:00 – 3:45 | Grounded LLM Judge
- **Show:** `config/fit.yaml` and `app/llm/judge.py`.
- **Say:**
  > "Fit criteria live in `config/fit.yaml`. Scraped text is fenced inside `<UNTRUSTED_SIGNAL>` tags with closing tags neutralized against prompt injection. Crucially, rules are enforced in **code**, not just the prompt: every quote must appear verbatim inside the cited signal, the score is recomputed from clamped criteria weights, confidence is capped by the number of distinct working sources, and zero valid evidence forces `unclear`. Primary is Gemini free tier; on invalid JSON we retry once with the validation error, then fall back to Groq."

## 3:45 – 4:15 | CI/CD, Scheduling & Wrap-up
- **Show:** GitHub Actions tab (`ci.yml` + `pipeline.yml`).
- **Say:**
  > "Every push runs `ruff`, format check, strict `mypy`, offline `pytest` (no real API keys needed), `gitleaks`, and a Docker build. In production, `pipeline.yml` runs every 15 minutes, wakes Render through its free-tier cold start, and calls `POST /api/runs` with a Bearer token — while an internal poller checks every 60 seconds when awake. Next steps are socket-pinned egress to close DNS rebinding and a Postgres service container in CI. Thanks for watching!"
