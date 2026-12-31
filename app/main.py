"""FastAPI application entrypoint wiring config, DB, API routes, dashboard, and poller."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import httpx
import structlog
from fastapi import FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session, sessionmaker

from app.api.rate_limit import CooldownRateLimiter
from app.api.routes import AppServices, RunExecutor, router
from app.config import Settings, get_settings
from app.db.repositories import ActiveRunExistsError, create_run, finish_run
from app.db.session import build_engine, build_session_factory, session_scope
from app.llm.base import LLMProvider
from app.llm.gemini import GeminiProvider
from app.llm.groq import GroqProvider
from app.llm.judge import load_fit_config
from app.logging import configure_logging
from app.pipeline.runner import PipelineConfig, run_pipeline
from app.sheets.client import SheetClient, open_worksheet

logger = structlog.get_logger(__name__)


def _build_runtime_services(settings: Settings) -> tuple[AppServices, Callable[[], None]]:
    """Build production services when env vars are configured; degrade cleanly otherwise."""
    rate_limiter = CooldownRateLimiter(cooldown_seconds=float(settings.ui_run_cooldown_seconds))

    if settings.database_url is None or not settings.database_url.get_secret_value().strip():
        return AppServices(session_factory=None, rate_limiter=rate_limiter), lambda: None

    engine = build_engine(settings.database_url.get_secret_value())
    session_factory = build_session_factory(engine)
    executor = _build_run_executor(settings, session_factory)
    return (
        AppServices(
            session_factory=session_factory,
            rate_limiter=rate_limiter,
            run_executor=executor,
        ),
        engine.dispose,
    )


def _build_run_executor(
    settings: Settings,
    session_factory: sessionmaker[Session],
) -> RunExecutor | None:
    """Create the real pipeline executor when Sheets + at least one LLM provider are set."""
    sheet_id = (settings.google_sheet_id or "").strip()
    sa_secret = settings.google_service_account_json
    sa_json = sa_secret.get_secret_value().strip() if sa_secret is not None else ""

    gem_key_secret = settings.gemini_api_key
    gem_key = gem_key_secret.get_secret_value().strip() if gem_key_secret is not None else ""
    gem_model = (settings.gemini_model or "").strip()

    groq_key_secret = settings.groq_api_key
    groq_key = groq_key_secret.get_secret_value().strip() if groq_key_secret is not None else ""
    groq_model = (settings.groq_model or "").strip()

    has_sheets = bool(sheet_id and sa_json)
    has_gemini = bool(gem_key and gem_model)
    has_groq = bool(groq_key and groq_model)
    if not (has_sheets and (has_gemini or has_groq)):
        return None

    async def _execute(run_id: int, trigger: str) -> None:
        fit_config = load_fit_config(settings.fit_config_path)
        worksheet = open_worksheet(
            service_account_json=sa_json,
            sheet_id=sheet_id,
            worksheet_name=settings.google_sheet_worksheet,
        )
        sheet_client = SheetClient(worksheet, max_rows=settings.max_sheet_rows_per_run)

        async with httpx.AsyncClient() as http_client:
            providers: list[LLMProvider] = []
            if has_gemini:
                providers.append(
                    GeminiProvider(api_key=gem_key, model=gem_model, http_client=http_client)
                )
            if has_groq:
                providers.append(
                    GroqProvider(api_key=groq_key, model=groq_model, http_client=http_client)
                )
            primary = providers[0]
            fallback = providers[1] if len(providers) > 1 else None
            await run_pipeline(
                trigger=trigger,
                session_factory=session_factory,
                sheet_client=sheet_client,
                fit_config=fit_config,
                primary_llm=primary,
                fallback_llm=fallback,
                http_client=http_client,
                config=PipelineConfig(max_llm_calls_per_day=settings.max_llm_calls_per_day),
                existing_run_id=run_id,
            )

    return _execute


async def _internal_poller_loop(
    services: AppServices,
    interval_seconds: int,
    stop_event: asyncio.Event,
) -> None:
    """Poll the Sheet periodically while the web service is awake."""
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
            break
        except TimeoutError:
            pass

        if services.session_factory is None or services.run_executor is None:
            continue

        try:
            with session_scope(services.session_factory) as session:
                run = create_run(session, trigger="poll")
                run_id = run.id
        except ActiveRunExistsError:
            continue
        except Exception as exc:
            logger.warning("poller_run_create_failed", error=type(exc).__name__)
            continue

        try:
            await services.run_executor(run_id, "poll")
        except Exception as exc:
            logger.exception("poller_run_failed", run_id=run_id, error=type(exc).__name__)
            with session_scope(services.session_factory) as session:
                finish_run(
                    session,
                    run_id,
                    status="failed",
                    error=f"{type(exc).__name__}: {exc}",
                )


def create_app(
    settings: Settings | None = None,
    services: AppServices | None = None,
) -> FastAPI:
    """Create and configure the FastAPI app instance."""
    resolved = settings if settings is not None else get_settings()

    def _noop_cleanup() -> None:
        return None

    cleanup_fn: Callable[[], None] = _noop_cleanup
    if services is not None:
        app_services = services
    else:
        app_services, cleanup_fn = _build_runtime_services(resolved)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        configure_logging(resolved.log_level)
        logger.info(
            "app_starting",
            app_name=resolved.app_name,
            app_env=resolved.app_env,
            port=resolved.port,
        )

        # Render free tier has no SSH/Shell, so this opt-in flag lets us measure
        # headless Chromium memory usage directly in deploy logs during Phase 1.
        if resolved.run_browser_smoke_on_startup:
            from scripts.smoke_browser import run_smoke_test

            try:
                metrics = await run_smoke_test()
                logger.info("browser_smoke_completed", **metrics)
            except Exception:
                logger.exception("browser_smoke_failed")

        stop_event = asyncio.Event()
        poller_task: asyncio.Task[None] | None = None
        if (
            resolved.enable_internal_poller
            and app_services.session_factory is not None
            and app_services.run_executor is not None
        ):
            poller_task = asyncio.create_task(
                _internal_poller_loop(app_services, resolved.poll_interval_seconds, stop_event)
            )

        try:
            yield
        finally:
            stop_event.set()
            if poller_task is not None:
                poller_task.cancel()
                with suppress(asyncio.CancelledError):
                    await poller_task
            cleanup_fn()
            logger.info("app_stopping", app_name=resolved.app_name)

    application = FastAPI(
        title="Company-Intelligence Agent",
        version="0.1.0",
        lifespan=lifespan,
    )
    application.state.settings = resolved
    application.state.services = app_services

    @application.middleware("http")
    async def add_security_headers(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'unsafe-inline'; "
            "frame-ancestors 'none'; form-action 'self'"
        )
        return response

    @application.get("/healthz", tags=["health"])
    async def healthz() -> dict[str, str]:
        """Liveness probe — must never touch the database or external services."""
        return {"status": "ok"}

    static_dir = Path(__file__).resolve().parent / "static"
    application.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    application.include_router(router)
    return application


app = create_app()
