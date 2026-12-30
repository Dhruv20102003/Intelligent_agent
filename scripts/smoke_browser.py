"""Headless Chromium smoke test to measure memory usage inside a 512 MB container."""

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

from playwright.async_api import Route, async_playwright

BLOCKED_RESOURCE_TYPES: frozenset[str] = frozenset({"image", "font", "media"})

DEFAULT_HTML_URL = (
    "data:text/html,<html><head><title>Chromium Smoke OK</title></head>"
    "<body><h1>Smoke Test</h1><p>Headless shell rendered cleanly.</p></body></html>"
)

CHROMIUM_ARGS: tuple[str, ...] = (
    # Render's container runtime restricts user namespaces, so Chromium's inner
    # sandbox fails unless disabled. The container itself still runs as non-root.
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-extensions",
    "--no-zygote",
)


def _read_proc_status_kb(proc_dir: Path, field: str) -> int | None:
    status_path = proc_dir / "status"
    try:
        text = status_path.read_text(encoding="utf-8")
    except OSError:
        return None

    prefix = f"{field}:"
    for line in text.splitlines():
        if line.startswith(prefix):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1])
    return None


def read_process_tree_rss_mb(
    root_pid: int | None = None,
    proc_root: Path | None = None,
) -> dict[str, float | None]:
    """Read RSS memory (MB) for the current process and all descendant processes on Linux."""
    resolved_proc = Path("/proc") if proc_root is None else proc_root
    if not resolved_proc.is_dir():
        return {"python_rss_mb": None, "children_rss_mb": None, "total_rss_mb": None}

    target_pid = os.getpid() if root_pid is None else root_pid
    children_map: dict[int, list[int]] = {}
    rss_kb_by_pid: dict[int, int] = {}

    for entry in resolved_proc.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        ppid = _read_proc_status_kb(entry, "PPid")
        rss_kb = _read_proc_status_kb(entry, "VmRSS")
        if rss_kb is not None:
            rss_kb_by_pid[pid] = rss_kb
        if ppid is not None:
            children_map.setdefault(ppid, []).append(pid)

    python_kb = rss_kb_by_pid.get(target_pid, 0)
    descendant_kb = 0
    stack = list(children_map.get(target_pid, ()))
    visited: set[int] = {target_pid}
    while stack:
        pid = stack.pop()
        if pid in visited:
            continue
        visited.add(pid)
        descendant_kb += rss_kb_by_pid.get(pid, 0)
        stack.extend(children_map.get(pid, ()))

    python_mb = round(python_kb / 1024, 2)
    children_mb = round(descendant_kb / 1024, 2)
    return {
        "python_rss_mb": python_mb,
        "children_rss_mb": children_mb,
        "total_rss_mb": round(python_mb + children_mb, 2),
    }


async def run_smoke_test(url: str = DEFAULT_HTML_URL, timeout_ms: int = 15_000) -> dict[str, Any]:
    """Launch headless Chromium, block heavy resources, load one page, and report RSS."""
    start = time.monotonic()

    async def block_heavy_resources(route: Route) -> None:
        if route.request.resource_type in BLOCKED_RESOURCE_TYPES:
            await route.abort()
        else:
            await route.continue_()

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True, args=list(CHROMIUM_ARGS))
        context = await browser.new_context()
        page = await context.new_page()
        try:
            await page.route("**/*", block_heavy_resources)
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            title = await page.title()
            memory = read_process_tree_rss_mb()
        finally:
            await page.close()
            await context.close()
            await browser.close()

    elapsed_ms = round((time.monotonic() - start) * 1000, 1)
    return {
        "ok": True,
        "title": title,
        "elapsed_ms": elapsed_ms,
        **memory,
    }


def main() -> None:
    """Run the smoke test from the command line and print metrics as JSON."""
    result = asyncio.run(run_smoke_test())
    print(json.dumps(result))


if __name__ == "__main__":
    main()
