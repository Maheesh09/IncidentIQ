# config.py
from __future__ import annotations

from typing import Literal, Self

from pydantic import model_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Application-wide configuration loaded from environment variables.

    All values are read from a .env file at startup via pydantic-settings.
    Never hardcode secrets — add them to .env and reference them here.
    """

    # Development features stay off unless they are asked for
    env: Literal["development", "test", "production"] = "production"

    # Database
    database_url: str

    # LLM
    gemini_api_key: str

    # GitHub App (see docs/github-app.md)
    github_app_id: str | None = None
    github_app_slug: str | None = None
    github_app_client_id: str | None = None
    github_app_client_secret: str | None = None
    github_app_private_key: str | None = None
    github_state_secret: str | None = None

    # GCP
    gcp_project_id: str | None = None

    # API key pepper for hashing
    api_key_pepper: str

    # CORS configuration
    cors_allowed_origins: list[str] = ["http://localhost:3000"]

    # Pipeline behaviour
    default_lookback_minutes: int = 30
    max_log_size_bytes: int = 10 * 1024 * 1024  # 10MB
    # Safety stop across all organisations, see pipeline/quota.py
    global_max_analyses_per_hour: int = 100

    firebase_project_id: str | None = None

    # Where customers reach this API, used to build the alert webhook URL
    public_base_url: str = "http://localhost:8080"

    # Where the browser goes after it comes back from GitHub
    frontend_base_url: str = "http://localhost:3000"

    # GCP project that holds one service account per tenant (see docs/infra.md)
    tenant_sa_project_id: str | None = None

    # "worker" runs queued analyses and serves nothing else
    app_role: Literal["api", "worker"] = "api"

    # Analysis queue (see docs/analysis-worker.md). Without it, analyses run in
    # the API process.
    tasks_queue: str | None = None
    tasks_max_attempts: int = 3
    worker_url: str | None = None
    tasks_invoker_sa: str | None = None
    uploads_bucket: str | None = None

    # High-risk file patterns for deploy correlation
    high_risk_file_patterns: list[str] = [
        ".yaml",
        ".yml",
        ".env",
        "migration",
        "auth",
        "config",
    ]

    @model_validator(mode="after")
    def queue_settings_belong_together(self) -> Self:
        needed = (self.worker_url, self.tasks_invoker_sa, self.uploads_bucket)
        if self.tasks_queue and not all(needed):
            raise ValueError(
                "TASKS_QUEUE also needs WORKER_URL, TASKS_INVOKER_SA and UPLOADS_BUCKET"
            )
        return self

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        extra = "ignore"


settings = Settings()