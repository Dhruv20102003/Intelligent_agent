"""HTTP API and server-rendered dashboard routes."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy.orm import Session, sessionmaker

from app.api.auth import require_bearer_token
from app.api.rate_limit import CooldownRateLimiter
from app.db.models import COMPANY_STATUSES, Run
from app.db.repositories import (
    ActiveRunExistsError,
    create_run,
    finish_run,
    get_latest_run,
    get_latest_verdict,
    list_companies,
    list_signals_for_company,
    request_company_refresh,
)
from app.db.session import session_scope

logger = structlog.get_logger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
_jinja_env = Environment(
    loader=FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=select_autoescape(["html", "xml"]),
)

_NOTICE_MESSAGES: dict[str, tuple[str, str]] = {
    "started": ("ok", "Pipeline run started. Refresh in a moment to view updates."),
    "busy": ("warn", "A pipeline run is already in progress. Please wait for it to finish."),
    "rate_limited": ("warn", "Please wait before triggering another manual run (1 per 2 min)."),
    "not_configured": ("error", "Pipeline services are not fully configured on this server."),
}

RunExecutor = Callable[[int, str], Awaitable[None]]


@dataclass(slots=True)
class AppServices:
    """Injected runtime dependencies stored on app.state.services."""

    session_factory: sessionmaker[Session] | None
    rate_limiter: CooldownRateLimiter
    run_executor: RunExecutor | None = None
    background_tasks: set[asyncio.Task[Any]] = field(default_factory=set)


router = APIRouter()


def _get_services(request: Request) -> AppServices:
    services: AppServices = request.app.state.services
    return services


def _require_db(services: AppServices) -> sessionmaker[Session]:
    if services.session_factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database is not configured.",
        )
    return services.session_factory


def _serialize_run(run: Run) -> dict[str, Any]:
    return {
        "id": run.id,
        "trigger": run.trigger,
        "status": run.status,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "counts": run.counts,
        "error": run.error,
    }


def _schedule_run(services: AppServices, run_id: int, trigger: str) -> None:
    """Launch the pipeline asynchronously while retaining a strong task reference."""
    executor = services.run_executor
    session_factory = services.session_factory
    if executor is None or session_factory is None:
        return

    async def _runner_wrapper() -> None:
        try:
            await executor(run_id, trigger)
        except Exception as exc:
            logger.exception("background_run_failed", run_id=run_id, error=type(exc).__name__)
            with session_scope(session_factory) as session:
                finish_run(
                    session,
                    run_id,
                    status="failed",
                    error=f"{type(exc).__name__}: {exc}",
                )

    task = asyncio.create_task(_runner_wrapper())
    services.background_tasks.add(task)
    task.add_done_callback(services.background_tasks.discard)


def _load_dashboard_context(
    services: AppServices,
    *,
    status_filter: str | None = None,
    notice_key: str | None = None,
    notice_override: str | None = None,
) -> dict[str, Any]:
    notice: dict[str, str] | None = None
    if notice_key and notice_key in _NOTICE_MESSAGES:
        kind, text = _NOTICE_MESSAGES[notice_key]
        notice = {"kind": kind, "text": notice_override or text}

    if services.session_factory is None:
        return {
            "db_configured": False,
            "last_run": None,
            "companies": [],
            "status_filter": status_filter,
            "statuses": COMPANY_STATUSES,
            "notice": notice,
        }

    company_cards: list[dict[str, Any]] = []
    with session_scope(services.session_factory) as session:
        latest_run = get_latest_run(session)
        last_run_data = _serialize_run(latest_run) if latest_run is not None else None
        rows = list_companies(session, status=status_filter, limit=100)
        for company in rows:
            verdict = get_latest_verdict(session, company.id)
            verdict_data: dict[str, Any] | None = None
            if verdict is not None:
                verdict_data = {
                    "fit": verdict.fit,
                    "score": verdict.score,
                    "confidence": verdict.confidence,
                    "reasoning": verdict.reasoning,
                    "evidence": verdict.evidence,
                    "follow_up_question": verdict.follow_up_question,
                    "model": verdict.model,
                    "prompt_version": verdict.prompt_version,
                    "synced_at": verdict.synced_at.isoformat() if verdict.synced_at else None,
                }
            company_cards.append(
                {
                    "id": company.id,
                    "name": company.name,
                    "website": company.website,
                    "status": company.status,
                    "attempts": company.attempts,
                    "last_error": company.last_error,
                    "updated_at": company.updated_at.isoformat() if company.updated_at else None,
                    "verdict": verdict_data,
                }
            )

    return {
        "db_configured": True,
        "last_run": last_run_data,
        "companies": company_cards,
        "status_filter": status_filter,
        "statuses": COMPANY_STATUSES,
        "notice": notice,
    }


def _render_dashboard(context: dict[str, Any], *, status_code: int = 200) -> HTMLResponse:
    template = _jinja_env.get_template("dashboard.html")
    html = template.render(**context)
    return HTMLResponse(content=html, status_code=status_code)


@router.get("/", response_class=HTMLResponse, tags=["ui"])
async def dashboard(
    request: Request,
    status_filter: str | None = Query(default=None, alias="status"),
    notice: str | None = Query(default=None),
) -> HTMLResponse:
    """Render the HTML dashboard with autoescaped company verdicts and evidence."""
    valid_filter = status_filter if status_filter in COMPANY_STATUSES else None
    services = _get_services(request)
    context = _load_dashboard_context(services, status_filter=valid_filter, notice_key=notice)
    return _render_dashboard(context)


@router.post("/ui/runs", tags=["ui"])
async def trigger_ui_run(request: Request) -> Response:
    """Public rate-limited 'Run now' action (1 per 2 min); never exposes the Bearer token."""
    services = _get_services(request)
    allowed, retry_after = services.rate_limiter.try_acquire()
    if not allowed:
        context = _load_dashboard_context(
            services,
            notice_key="rate_limited",
            notice_override=(
                f"Rate limit reached. Please wait {retry_after}s before running again."
            ),
        )
        return _render_dashboard(context, status_code=status.HTTP_429_TOO_MANY_REQUESTS)

    if services.session_factory is None or services.run_executor is None:
        return RedirectResponse(
            url="/?notice=not_configured", status_code=status.HTTP_303_SEE_OTHER
        )

    try:
        with session_scope(services.session_factory) as session:
            run = create_run(session, trigger="ui")
            run_id = run.id
    except ActiveRunExistsError:
        return RedirectResponse(url="/?notice=busy", status_code=status.HTTP_303_SEE_OTHER)

    _schedule_run(services, run_id, "ui")
    return RedirectResponse(url="/?notice=started", status_code=status.HTTP_303_SEE_OTHER)


@router.post(
    "/api/runs",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_bearer_token)],
    tags=["runs"],
)
async def start_run(request: Request) -> dict[str, Any]:
    """Start a pipeline run (Bearer token required). Returns 202 and run_id."""
    services = _get_services(request)
    session_factory = _require_db(services)
    if services.run_executor is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Pipeline runner is not configured.",
        )

    try:
        with session_scope(session_factory) as session:
            run = create_run(session, trigger="api")
            run_id = run.id
    except ActiveRunExistsError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Another pipeline run is already active.",
        ) from exc

    _schedule_run(services, run_id, "api")
    return {"run_id": run_id, "status": "running"}


@router.get("/api/runs/{run_id}", tags=["runs"])
async def get_run_status(request: Request, run_id: int) -> dict[str, Any]:
    """Return status and counts for a single pipeline run."""
    services = _get_services(request)
    session_factory = _require_db(services)

    with session_scope(session_factory) as session:
        run = session.get(Run, run_id)
        if run is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found.")
        return _serialize_run(run)


@router.get("/api/companies", tags=["companies"])
async def api_list_companies(
    request: Request,
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> list[dict[str, Any]]:
    """List tracked companies with optional status filter and latest verdict summary."""
    if status_filter is not None and status_filter not in COMPANY_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid status filter. Allowed: {', '.join(COMPANY_STATUSES)}",
        )

    services = _get_services(request)
    session_factory = _require_db(services)

    items: list[dict[str, Any]] = []
    with session_scope(session_factory) as session:
        companies = list_companies(session, status=status_filter, limit=limit, offset=offset)
        for company in companies:
            verdict = get_latest_verdict(session, company.id)
            items.append(
                {
                    "id": company.id,
                    "company_key": company.company_key,
                    "name": company.name,
                    "website": company.website,
                    "status": company.status,
                    "attempts": company.attempts,
                    "last_error": company.last_error,
                    "updated_at": company.updated_at.isoformat() if company.updated_at else None,
                    "verdict": (
                        {
                            "fit": verdict.fit,
                            "score": verdict.score,
                            "confidence": verdict.confidence,
                            "model": verdict.model,
                            "synced_at": (
                                verdict.synced_at.isoformat() if verdict.synced_at else None
                            ),
                        }
                        if verdict is not None
                        else None
                    ),
                }
            )
    return items


@router.get("/api/companies/{company_id}", tags=["companies"])
async def api_get_company(request: Request, company_id: int) -> dict[str, Any]:
    """Return a single company along with its collected signals and latest verdict."""
    services = _get_services(request)
    session_factory = _require_db(services)

    with session_scope(session_factory) as session:
        from app.db.models import Company

        company = session.get(Company, company_id)
        if company is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")

        signals = list_signals_for_company(session, company_id)
        verdict = get_latest_verdict(session, company_id)
        return {
            "id": company.id,
            "company_key": company.company_key,
            "name": company.name,
            "website": company.website,
            "status": company.status,
            "attempts": company.attempts,
            "last_error": company.last_error,
            "updated_at": company.updated_at.isoformat() if company.updated_at else None,
            "signals": [
                {
                    "id": s.id,
                    "run_id": s.run_id,
                    "source": s.source,
                    "url": s.url,
                    "ok": s.ok,
                    "error": s.error,
                    "content": s.content,
                    "fetched_at": s.fetched_at.isoformat() if s.fetched_at else None,
                }
                for s in signals
            ],
            "verdict": (
                {
                    "id": verdict.id,
                    "run_id": verdict.run_id,
                    "fit": verdict.fit,
                    "score": verdict.score,
                    "confidence": verdict.confidence,
                    "reasoning": verdict.reasoning,
                    "evidence": verdict.evidence,
                    "follow_up_question": verdict.follow_up_question,
                    "model": verdict.model,
                    "prompt_version": verdict.prompt_version,
                    "synced_at": verdict.synced_at.isoformat() if verdict.synced_at else None,
                }
                if verdict is not None
                else None
            ),
        }


@router.post(
    "/api/companies/{company_id}/refresh",
    dependencies=[Depends(require_bearer_token)],
    tags=["companies"],
)
async def api_refresh_company(request: Request, company_id: int) -> dict[str, Any]:
    """Reset a company to pending so the next run forces re-collection (Bearer token required)."""
    services = _get_services(request)
    session_factory = _require_db(services)

    with session_scope(session_factory) as session:
        company = request_company_refresh(session, company_id)
        if company is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")
        return {"id": company.id, "company_key": company.company_key, "status": company.status}
