# main.py
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from config import settings
from prometheus_fastapi_instrumentator import Instrumentator
from sqlalchemy.exc import SQLAlchemyError
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from database import engine
from middleware.auth import AuthMiddleware
from pipeline.jobs import fail_stuck_incidents
from pipeline.queue import QueueUnavailableError
from pipeline.quota import BudgetExceededError, BudgetLimit
from utils.log_redaction import redact_access_log
from utils.secret_manager import check_secret_storage
from routers import github, incidents, ingest, ingest_settings, internal, log_sources, management, me

logger = logging.getLogger(__name__)

redact_access_log()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application startup and shutdown events.

    Startup: connection pool is created automatically by SQLAlchemy.
    Shutdown: all connections in the pool are closed cleanly.
    """
    logger.info("IncidentIQ starting up")

    check_secret_storage()

    # Validate CORS configuration at startup
    if not settings.cors_allowed_origins:
        logger.error(
            "CORS_ALLOWED_ORIGINS is not configured. "
            "Set explicit trusted origins in your .env file. "
            "Never use ['*'] in production."
        )
        raise ValueError(
            "CORS_ALLOWED_ORIGINS must be explicitly configured. "
            "Add CORS_ALLOWED_ORIGINS=[\"https://your-domain.com\"] to .env"
        )

    if "*" in settings.cors_allowed_origins:
        logger.warning(
            "CORS is configured with wildcard '*' — this allows any website to call your API. "
            "Replace with explicit trusted origins before deploying to production."
        )

    try:
        await fail_stuck_incidents()
    except (SQLAlchemyError, OSError):
        logger.exception("Could not look for stuck incidents")

    try:
        yield
    finally:
        await engine.dispose()
        logger.info("IncidentIQ shutting down — database connections released")


def _create_api() -> FastAPI:
    """The public API."""
    api = FastAPI(
        title="IncidentIQ",
        description="Multi-agent incident root cause analysis platform",
        version="0.1.0",
        lifespan=lifespan,
    )
    Instrumentator().instrument(api).expose(api)

    # The middleware added last runs first: CORS, then authentication
    api.add_middleware(AuthMiddleware)
    api.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_allowed_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )
    api.add_exception_handler(BudgetExceededError, budget_exceeded)
    api.add_exception_handler(QueueUnavailableError, queue_unavailable)

    for module in (
        incidents, ingest, management, log_sources, ingest_settings, github, me
    ):
        api.include_router(module.router)
    return api


def _create_worker() -> FastAPI:
    """The private service that runs queued analyses. It has no public routes."""
    worker = FastAPI(
        title="IncidentIQ worker", lifespan=lifespan, openapi_url=None
    )
    worker.include_router(internal.router)
    return worker


async def budget_exceeded(_request: Request, exc: BudgetExceededError) -> JSONResponse:
    """Tell callers whether waiting helps (503) or their limit is used up (429)."""
    status_code = 429 if exc.limit is BudgetLimit.MONTHLY else 503
    return JSONResponse(status_code=status_code, content={"detail": exc.limit.value})


async def queue_unavailable(
    _request: Request, _exc: QueueUnavailableError
) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={"detail": "The analysis could not be started, try again later"},
    )


async def health_check() -> dict[str, str]:
    """Health check endpoint for load balancers and uptime monitors."""
    return {"status": "ok"}


def create_app(role: str) -> FastAPI:
    application = _create_worker() if role == "worker" else _create_api()
    application.add_api_route("/health", health_check, methods=["GET"])
    return application


app = create_app(settings.app_role)
