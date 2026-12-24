# main.py
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from config import settings
from prometheus_fastapi_instrumentator import Instrumentator
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from database import engine
from middleware.auth import AuthMiddleware
from pipeline.quota import BudgetExceededError, BudgetLimit
from utils.log_redaction import redact_access_log
from utils.secret_manager import check_secret_storage
from routers import github, incidents, ingest, ingest_settings, log_sources, management, me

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
        yield
    finally:
        await engine.dispose()
        logger.info("IncidentIQ shutting down — database connections released")


app = FastAPI(
    title="IncidentIQ",
    description="Multi-agent incident root cause analysis platform",
    version="0.1.0",
    lifespan=lifespan,
)
Instrumentator().instrument(app).expose(app)
# Register middleware — runs on every request before route handlers
# Authentication must be registered first, then CORS
app.add_middleware(AuthMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_allowed_origins,
    allow_credentials=False,
    allow_methods=["GET","POST","PUT","PATCH","DELETE","OPTIONS"],
    allow_headers=["Authorization","Content-Type"],
    
)
app.include_router(incidents.router)
app.include_router(ingest.router)
app.include_router(management.router)
app.include_router(log_sources.router)
app.include_router(ingest_settings.router)
app.include_router(github.router)
app.include_router(me.router)


@app.exception_handler(BudgetExceededError)
async def budget_exceeded(_request: Request, exc: BudgetExceededError) -> JSONResponse:
    """Tell callers whether waiting helps (503) or their limit is used up (429)."""
    status_code = 429 if exc.limit is BudgetLimit.MONTHLY else 503
    return JSONResponse(status_code=status_code, content={"detail": exc.limit.value})


@app.get("/health")
async def health_check() -> dict[str, str]:
    """Health check endpoint for load balancers and uptime monitors."""
    return {"status": "ok"}
