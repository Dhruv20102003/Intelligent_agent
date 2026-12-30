"""Live end-to-end deployment verifier.

Reads APP_BASE_URL and API_BEARER_TOKEN from environment variables (never hardcoded or logged).
Usage:
    APP_BASE_URL=https://your-app.onrender.com API_BEARER_TOKEN=... python -m scripts.verify_deploy
"""

import os
import sys
import time
from typing import Any

import httpx


def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"Missing required environment variable: {name}")
    return value


def _check_health_and_dashboard(client: httpx.Client, base_url: str, token: str) -> None:
    health = client.get(f"{base_url}/healthz", timeout=30.0)
    if health.status_code != 200 or health.json().get("status") != "ok":
        raise SystemExit(f"/healthz failed: HTTP {health.status_code} {health.text[:200]}")
    print("OK  GET /healthz -> 200")

    dashboard = client.get(f"{base_url}/", timeout=30.0)
    if dashboard.status_code != 200:
        raise SystemExit(f"GET / failed: HTTP {dashboard.status_code}")
    if token in dashboard.text:
        raise SystemExit("SECURITY FAIL: API_BEARER_TOKEN appeared in dashboard HTML!")
    print("OK  GET / -> 200 (token not leaked)")

    unauth = client.post(f"{base_url}/api/runs", timeout=30.0)
    if unauth.status_code != 401:
        raise SystemExit(f"AUTH FAIL: unauthenticated POST /api/runs returned {unauth.status_code}")
    print("OK  POST /api/runs (no token) -> 401")


def _trigger_and_wait(
    client: httpx.Client,
    base_url: str,
    token: str,
    *,
    poll_timeout_seconds: float = 180.0,
) -> dict[str, Any] | None:
    headers = {"Authorization": f"Bearer {token}"}
    start = client.post(f"{base_url}/api/runs", headers=headers, timeout=30.0)
    if start.status_code == 409:
        print("OK  POST /api/runs -> 409 (another run already active)")
        return None
    if start.status_code != 202:
        raise SystemExit(f"POST /api/runs failed: HTTP {start.status_code} {start.text[:200]}")

    run_id = int(start.json()["run_id"])
    print(f"OK  POST /api/runs -> 202 (run_id={run_id})")

    deadline = time.monotonic() + poll_timeout_seconds
    while time.monotonic() < deadline:
        resp = client.get(f"{base_url}/api/runs/{run_id}", timeout=30.0)
        if resp.status_code != 200:
            raise SystemExit(f"GET /api/runs/{run_id} failed: HTTP {resp.status_code}")
        data: dict[str, Any] = resp.json()
        status = data.get("status")
        if status in ("completed", "failed"):
            print(f"END Run #{run_id} status={status} counts={data.get('counts')}")
            if status == "failed":
                raise SystemExit(f"Run #{run_id} failed: {data.get('error')}")
            return data
        time.sleep(5.0)

    raise SystemExit(f"Timed out waiting for run #{run_id} after {poll_timeout_seconds}s")


def main() -> None:
    base_url = _require_env("APP_BASE_URL").rstrip("/")
    token = _require_env("API_BEARER_TOKEN")
    if not base_url.startswith("https://") and not base_url.startswith("http://localhost"):
        raise SystemExit("APP_BASE_URL must start with https:// (or http://localhost for local)")

    with httpx.Client() as client:
        _check_health_and_dashboard(client, base_url, token)
        _trigger_and_wait(client, base_url, token)
        companies = client.get(f"{base_url}/api/companies", timeout=30.0)
        if companies.status_code != 200:
            raise SystemExit(f"GET /api/companies failed: HTTP {companies.status_code}")
        rows = companies.json()
        print(f"OK  GET /api/companies -> {len(rows)} tracked companies")

    print("All live end-to-end checks passed.")
    sys.exit(0)


if __name__ == "__main__":
    main()
