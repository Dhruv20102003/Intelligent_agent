"""Pipeline runner: Sheet sync, atomic leases, isolated collection, judge, and retryable sync."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
import structlog
from playwright.async_api import Browser, async_playwright
from sqlalchemy.orm import Session, sessionmaker

from app.collectors.base import DEFAULT_TIMEOUT_SECONDS, CollectedSignal
from app.collectors.careers import collect_careers
from app.collectors.hackernews import collect_hackernews
from app.collectors.news import collect_news
from app.collectors.website import collect_website
from app.collectors.wikidata import resolve_official_website
from app.db.models import Company, Verdict
from app.db.repositories import (
    claim_pending_companies,
    count_verdicts_since,
    create_run,
    finish_run,
    get_unsynced_verdicts_with_company,
    mark_company_status,
    mark_verdict_synced,
    reclaim_exhausted_leases,
    release_company_for_retry,
    save_signals,
    save_verdict,
    set_company_website,
    upsert_company,
)
from app.db.session import session_scope
from app.llm.base import LLMProvider, SignalInput
from app.llm.judge import FitConfig, JudgmentFailedError, judge_company
from app.sheets.client import (
    SheetClient,
    SheetRowUpdate,
    format_evidence_for_sheet,
)

logger = structlog.get_logger(__name__)

# Matches Render's single-process runtime; avoid sleeping minutes on a 429 inside a web worker.
DEFAULT_MAX_RETRY_WAIT_SECONDS = 30.0
DEFAULT_LEASE_SECONDS = 300
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_BATCH_SIZE = 10
DEFAULT_COLLECTOR_TIMEOUT_SECONDS = 25.0

COLLECTOR_NAMES: tuple[str, ...] = ("website", "careers", "news", "hackernews")

SleepFn = Callable[[float], Awaitable[None]]
CollectSignalsFn = Callable[
    [str, str | None, httpx.AsyncClient, Browser | None],
    Awaitable[list[CollectedSignal]],
]
ResolveWebsiteFn = Callable[[httpx.AsyncClient, str], Awaitable[str | None]]


@dataclass(slots=True)
class PipelineConfig:
    """Operational limits and lease/retry settings for one pipeline run."""

    batch_size: int = DEFAULT_BATCH_SIZE
    lease_seconds: int = DEFAULT_LEASE_SECONDS
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    collector_timeout_seconds: float = DEFAULT_COLLECTOR_TIMEOUT_SECONDS
    max_retry_wait_seconds: float = DEFAULT_MAX_RETRY_WAIT_SECONDS
    max_llm_calls_per_day: int = 100


@dataclass(slots=True)
class PipelineResult:
    """Summary returned after a pipeline run finishes."""

    run_id: int
    status: str
    counts: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


def _utc_day_start(now: datetime | None = None) -> datetime:
    current = datetime.now(UTC) if now is None else now.astimezone(UTC)
    return current.replace(hour=0, minute=0, second=0, microsecond=0)


def _format_iso_utc(dt: datetime | None = None) -> str:
    value = datetime.now(UTC) if dt is None else dt.astimezone(UTC)
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _verdict_to_sheet_update(verdict: Verdict, company: Company) -> SheetRowUpdate:
    return SheetRowUpdate(
        company_key=company.company_key,
        status=company.status,
        fit=verdict.fit,
        score=verdict.score,
        confidence=verdict.confidence,
        reasoning=verdict.reasoning,
        evidence=format_evidence_for_sheet(verdict.evidence),
        follow_up_question=verdict.follow_up_question,
        last_updated=_format_iso_utc(verdict.created_at),
        error=company.last_error or "",
    )


async def _run_single_collector(
    source: str,
    coro: Awaitable[CollectedSignal],
    timeout_seconds: float,
) -> CollectedSignal:
    try:
        return await asyncio.wait_for(coro, timeout=timeout_seconds)
    except TimeoutError:
        return CollectedSignal(
            source=source,
            url=None,
            content="",
            ok=False,
            error=f"timeout after {timeout_seconds}s",
        )
    except Exception as exc:
        return CollectedSignal(
            source=source,
            url=None,
            content="",
            ok=False,
            error=f"collector_error: {type(exc).__name__}: {exc}",
        )


async def default_collect_signals(
    company_name: str,
    website: str | None,
    http_client: httpx.AsyncClient,
    browser: Browser | None,
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> list[CollectedSignal]:
    """Run all 4 collectors sequentially (one page at a time for 512 MB RAM safety)."""
    signals: list[CollectedSignal] = []

    if website:
        signals.append(
            await _run_single_collector(
                "website",
                collect_website(
                    website,
                    http_client=http_client,
                    browser=browser,
                    timeout_seconds=timeout_seconds,
                ),
                timeout_seconds + 5.0,
            )
        )
        signals.append(
            await _run_single_collector(
                "careers",
                collect_careers(
                    website,
                    http_client=http_client,
                    browser=browser,
                    timeout_seconds=timeout_seconds,
                ),
                timeout_seconds + 5.0,
            )
        )
    else:
        signals.append(
            CollectedSignal(
                source="website", url=None, content="", ok=False, error="missing website"
            )
        )
        signals.append(
            CollectedSignal(
                source="careers", url=None, content="", ok=False, error="missing website"
            )
        )

    signals.append(
        await _run_single_collector(
            "news",
            collect_news(
                company_name,
                http_client=http_client,
                timeout_seconds=timeout_seconds,
            ),
            timeout_seconds + 5.0,
        )
    )
    signals.append(
        await _run_single_collector(
            "hackernews",
            collect_hackernews(
                company_name,
                http_client=http_client,
                timeout_seconds=timeout_seconds,
            ),
            timeout_seconds + 5.0,
        )
    )
    return signals


async def _default_resolve_website(client: httpx.AsyncClient, company_name: str) -> str | None:
    return await resolve_official_website(client, company_name)


def _sync_sheet_updates(
    *,
    session_factory: sessionmaker[Session],
    sheet_client: SheetClient,
    verdict_entries: list[tuple[int, str]],
    extra_updates: list[SheetRowUpdate],
    counts: dict[str, Any],
) -> None:
    """Batch-write verdicts and status rows to the Sheet; mark synced_at only on success."""
    updates: list[SheetRowUpdate] = list(extra_updates)
    verdict_ids_by_key: dict[str, list[int]] = {}

    if verdict_entries:
        with session_scope(session_factory) as session:
            for verdict_id, key in verdict_entries:
                verdict = session.get(Verdict, verdict_id)
                if verdict is None or verdict.synced_at is not None:
                    continue
                company = session.get(Company, verdict.company_id)
                if company is None:
                    continue
                updates.append(_verdict_to_sheet_update(verdict, company))
                verdict_ids_by_key.setdefault(key, []).append(verdict_id)

    if not updates:
        return

    try:
        report = sheet_client.batch_write_results(updates)
    except Exception as exc:
        counts["sheet_write_error"] = f"{type(exc).__name__}: {exc}"
        logger.warning("sheet_sync_failed", error=counts["sheet_write_error"])
        return

    synced_ids: list[int] = []
    for key in report.updated_keys:
        synced_ids.extend(verdict_ids_by_key.get(key, ()))

    if synced_ids:
        with session_scope(session_factory) as session:
            for vid in synced_ids:
                mark_verdict_synced(session, vid)
    counts["verdicts_synced"] = counts.get("verdicts_synced", 0) + len(synced_ids)
    if report.missing_keys:
        counts["sheet_missing_keys"] = len(report.missing_keys)
    if report.duplicate_keys:
        counts["sheet_duplicate_keys"] = len(report.duplicate_keys)


def _utc_now() -> datetime:
    return datetime.now(UTC)


async def run_pipeline(
    *,
    trigger: str,
    session_factory: sessionmaker[Session],
    sheet_client: SheetClient,
    fit_config: FitConfig,
    primary_llm: LLMProvider,
    fallback_llm: LLMProvider | None = None,
    http_client: httpx.AsyncClient,
    config: PipelineConfig | None = None,
    collect_signals_fn: CollectSignalsFn | None = None,
    resolve_website_fn: ResolveWebsiteFn | None = None,
    sleep_fn: SleepFn = asyncio.sleep,
    use_playwright: bool = True,
    now_fn: Callable[[], datetime] | None = None,
    existing_run_id: int | None = None,
) -> PipelineResult:
    """Execute one full pipeline run with DB locking, leases, retries, and idempotency."""
    cfg = config if config is not None else PipelineConfig()
    collector = collect_signals_fn if collect_signals_fn is not None else default_collect_signals
    resolver = resolve_website_fn if resolve_website_fn is not None else _default_resolve_website
    current_time: Callable[[], datetime] = _utc_now if now_fn is None else now_fn

    counts: dict[str, Any] = {
        "inserted": 0,
        "updated": 0,
        "unchanged": 0,
        "exhausted_reclaimed": 0,
        "claimed": 0,
        "done": 0,
        "needs_website": 0,
        "requeued": 0,
        "failed": 0,
        "verdicts_synced": 0,
        "llm_skipped_daily_cap": 0,
    }

    # Reuse an already-reserved run_id (from POST /api/runs), or acquire the DB lock now.
    if existing_run_id is not None:
        run_id = existing_run_id
    else:
        with session_scope(session_factory) as session:
            run = create_run(session, trigger=trigger)
            run_id = run.id

    run_status = "completed"
    run_error: str | None = None
    extra_sheet_updates: list[SheetRowUpdate] = []
    pending_verdict_entries: list[tuple[int, str]] = []

    try:
        # 1. Sync Sheet rows into Postgres (upsert on company_key; unchanged rows skipped).
        # Keep only the first row per company_key so two rows sharing a key with different
        # names cannot ping-pong input_hash and re-trigger the LLM on every poll.
        sheet_rows = sheet_client.read_input_rows()
        seen_keys: set[str] = set()
        unique_rows = []
        duplicate_rows = 0
        for row in sheet_rows:
            if row.company_key in seen_keys:
                duplicate_rows += 1
                continue
            seen_keys.add(row.company_key)
            unique_rows.append(row)
        if duplicate_rows:
            counts["duplicate_sheet_rows"] = duplicate_rows
            logger.warning("duplicate_sheet_rows_skipped", count=duplicate_rows)

        with session_scope(session_factory) as session:
            for row in unique_rows:
                _company, action = upsert_company(
                    session,
                    name=row.company_name,
                    website=row.website,
                )
                counts[action] = counts.get(action, 0) + 1

            # Collect any verdicts from earlier runs that still need Sheet write-back.
            for verdict, company in get_unsynced_verdicts_with_company(session, limit=100):
                pending_verdict_entries.append((verdict.id, company.company_key))

            counts["exhausted_reclaimed"] = reclaim_exhausted_leases(
                session,
                max_attempts=cfg.max_attempts,
                now=current_time(),
            )

        # 2. Claim pending rows / expired leases atomically.
        with session_scope(session_factory) as session:
            claimed = claim_pending_companies(
                session,
                limit=cfg.batch_size,
                lease_seconds=cfg.lease_seconds,
                max_attempts=cfg.max_attempts,
                now=current_time(),
            )
            claimed_snapshots = [
                (c.id, c.company_key, c.name, c.website, c.attempts) for c in claimed
            ]
        counts["claimed"] = len(claimed_snapshots)

        # 3. Resolve missing websites via Wikidata before deciding whether Chromium is needed.
        work_items: list[tuple[int, str, str, str, int]] = []
        for company_id, company_key, name, website, attempts in claimed_snapshots:
            resolved_site = website
            if not resolved_site:
                try:
                    resolved_site = await resolver(http_client, name)
                except Exception as exc:
                    logger.warning("wikidata_lookup_error", company=name, error=type(exc).__name__)
                    resolved_site = None

                if not resolved_site:
                    with session_scope(session_factory) as session:
                        mark_company_status(
                            session,
                            company_id,
                            status="needs_website",
                            last_error="No confident official website found via Wikidata.",
                        )
                    extra_sheet_updates.append(
                        SheetRowUpdate(
                            company_key=company_key,
                            status="NEEDS_WEBSITE",
                            last_updated=_format_iso_utc(current_time()),
                            error="Please provide a website URL; Wikidata match not confident.",
                        )
                    )
                    counts["needs_website"] += 1
                    continue

                with session_scope(session_factory) as session:
                    set_company_website(session, company_id, resolved_site)

            work_items.append((company_id, company_key, name, resolved_site, attempts))

        # 4. Launch ONE headless Chromium browser lazily only if we have sites to scrape.
        if work_items:
            if use_playwright and collect_signals_fn is None:
                async with async_playwright() as pw:
                    browser = await pw.chromium.launch(
                        headless=True,
                        args=[
                            "--no-sandbox",
                            "--disable-dev-shm-usage",
                            "--disable-gpu",
                            "--disable-extensions",
                            "--no-zygote",
                        ],
                    )
                    try:
                        await _process_work_items(
                            work_items=work_items,
                            run_id=run_id,
                            browser=browser,
                            session_factory=session_factory,
                            fit_config=fit_config,
                            primary_llm=primary_llm,
                            fallback_llm=fallback_llm,
                            http_client=http_client,
                            cfg=cfg,
                            collector=collector,
                            sleep_fn=sleep_fn,
                            current_time=current_time,
                            counts=counts,
                            pending_verdict_entries=pending_verdict_entries,
                            extra_sheet_updates=extra_sheet_updates,
                        )
                    finally:
                        await browser.close()
            else:
                await _process_work_items(
                    work_items=work_items,
                    run_id=run_id,
                    browser=None,
                    session_factory=session_factory,
                    fit_config=fit_config,
                    primary_llm=primary_llm,
                    fallback_llm=fallback_llm,
                    http_client=http_client,
                    cfg=cfg,
                    collector=collector,
                    sleep_fn=sleep_fn,
                    current_time=current_time,
                    counts=counts,
                    pending_verdict_entries=pending_verdict_entries,
                    extra_sheet_updates=extra_sheet_updates,
                )

        # 5. Batch-write all unsynced verdicts & status updates without re-calling the LLM.
        _sync_sheet_updates(
            session_factory=session_factory,
            sheet_client=sheet_client,
            verdict_entries=pending_verdict_entries,
            extra_updates=extra_sheet_updates,
            counts=counts,
        )
    except Exception as exc:
        run_status = "failed"
        run_error = f"{type(exc).__name__}: {exc}"
        logger.exception("pipeline_run_failed", run_id=run_id, error=run_error)
    finally:
        with session_scope(session_factory) as session:
            finish_run(session, run_id, status=run_status, counts=counts, error=run_error)

    return PipelineResult(run_id=run_id, status=run_status, counts=counts, error=run_error)


async def _process_work_items(
    *,
    work_items: list[tuple[int, str, str, str, int]],
    run_id: int,
    browser: Browser | None,
    session_factory: sessionmaker[Session],
    fit_config: FitConfig,
    primary_llm: LLMProvider,
    fallback_llm: LLMProvider | None,
    http_client: httpx.AsyncClient,
    cfg: PipelineConfig,
    collector: CollectSignalsFn,
    sleep_fn: SleepFn,
    current_time: Callable[[], datetime],
    counts: dict[str, Any],
    pending_verdict_entries: list[tuple[int, str]],
    extra_sheet_updates: list[SheetRowUpdate],
) -> None:
    for company_id, company_key, name, website, attempts in work_items:
        # Enforce persistent daily LLM call budget before judging.
        with session_scope(session_factory) as session:
            calls_today = count_verdicts_since(session, _utc_day_start(current_time()))
            if calls_today >= cfg.max_llm_calls_per_day:
                release_company_for_retry(
                    session,
                    company_id,
                    error="daily_llm_cap_reached",
                    refund_attempt=True,
                )
                counts["llm_skipped_daily_cap"] += 1
                counts["requeued"] += 1
                continue

        # Collect signals (each isolated) and persist before calling the LLM.
        collected = await collector(name, website, http_client, browser)
        with session_scope(session_factory) as session:
            saved = save_signals(
                session,
                company_id=company_id,
                run_id=run_id,
                items=[
                    {
                        "source": s.source,
                        "url": s.url,
                        "content": s.content,
                        "ok": s.ok,
                        "error": s.error,
                    }
                    for s in collected
                ],
            )
            signal_inputs = [
                SignalInput(
                    id=sig.id,
                    source=sig.source,
                    url=sig.url,
                    content=sig.content,
                    ok=sig.ok,
                )
                for sig in saved
            ]

        try:
            verdict_out = await judge_company(
                company_name=name,
                signals=signal_inputs,
                fit_config=fit_config,
                primary=primary_llm,
                fallback=fallback_llm,
            )
        except JudgmentFailedError as exc:
            err_msg = str(exc)[:500]
            if exc.retry_after_seconds is not None and 0 < exc.retry_after_seconds <= (
                cfg.max_retry_wait_seconds
            ):
                await sleep_fn(exc.retry_after_seconds)
            elif attempts < cfg.max_attempts:
                await sleep_fn(min(2.0**attempts, cfg.max_retry_wait_seconds))

            with session_scope(session_factory) as session:
                if attempts >= cfg.max_attempts:
                    mark_company_status(session, company_id, status="failed", last_error=err_msg)
                    counts["failed"] += 1
                    extra_sheet_updates.append(
                        SheetRowUpdate(
                            company_key=company_key,
                            status="failed",
                            last_updated=_format_iso_utc(current_time()),
                            error=err_msg,
                        )
                    )
                else:
                    release_company_for_retry(session, company_id, error=err_msg)
                    counts["requeued"] += 1
            continue

        with session_scope(session_factory) as session:
            verdict_row = save_verdict(
                session,
                company_id=company_id,
                run_id=run_id,
                fit=verdict_out.fit,
                score=verdict_out.score,
                confidence=verdict_out.confidence,
                reasoning=verdict_out.reasoning,
                evidence=[e.model_dump() for e in verdict_out.evidence],
                follow_up_question=verdict_out.follow_up_question,
                model=verdict_out.model,
                prompt_version=verdict_out.prompt_version,
            )
            mark_company_status(session, company_id, status="done", last_error=None)
            pending_verdict_entries.append((verdict_row.id, company_key))
        counts["done"] += 1
