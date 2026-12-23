"""Shared fixtures: test database, HTTP client and credentials."""
from __future__ import annotations

import os

# config.Settings() is built at import time, so the environment must be ready
# before any application module is imported. Plain assignment (not setdefault)
# keeps a developer's real .env values out of the test run.
TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://postgres@localhost:5434/incidentiq_test",
)
FIREBASE_PROJECT_ID = "incidentiq-test"

os.environ.update(
    {
        "ENV": "test",
        "DATABASE_URL": TEST_DATABASE_URL,
        "GEMINI_API_KEY": "test-gemini-key",
        "API_KEY_PEPPER": "test-pepper",
        "FIREBASE_PROJECT_ID": FIREBASE_PROJECT_ID,
        "GITHUB_APP_ID": "1",
        "GITHUB_APP_SLUG": "incidentiq-test",
        "GITHUB_APP_CLIENT_ID": "test-client-id",
        "GITHUB_APP_CLIENT_SECRET": "test-client-secret",
        "GITHUB_STATE_SECRET": "test-state-secret",
        "FRONTEND_BASE_URL": "http://localhost:3000",
        "TENANT_SA_PROJECT_ID": "test-tenants",
        "CORS_ALLOWED_ORIGINS": '["http://localhost:3000"]',
    }
)

import subprocess  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
from collections.abc import AsyncIterator, Callable  # noqa: E402
from pathlib import Path  # noqa: E402
from unittest.mock import AsyncMock  # noqa: E402

import httpx  # noqa: E402
import jwt  # noqa: E402
import pytest  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: E402

from config import settings  # noqa: E402
from database import AsyncSessionLocal, Base, engine  # noqa: E402
from main import app  # noqa: E402
from models.incident import Organisation  # noqa: E402
from tests.factories import (  # noqa: E402
    bearer,
    create_api_key,
    create_ingest_token,
    create_org,
    create_user,
)
from tests.github_fake import FakeGitHub  # noqa: E402
from tools import github_app  # noqa: E402
from utils import firebase_auth  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def migrated_database() -> None:
    """Bring the test database to the latest migration, once per run."""
    # Every test truncates every table, so never touch a non-test database.
    database_name = make_url(TEST_DATABASE_URL).database or ""
    if not database_name.endswith("_test"):
        pytest.exit(f"Refusing to run: database '{database_name}' must end in '_test'")

    # A subprocess, because alembic's logging setup would silence the app's
    # loggers for the rest of the run.
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=PROJECT_ROOT,
        check=True,
    )


@pytest.fixture
async def db(migrated_database: None) -> AsyncIterator[AsyncSession]:
    """A session on a database that is empty at the start of every test."""
    tables = ", ".join(table.name for table in Base.metadata.sorted_tables)
    async with engine.begin() as connection:
        await connection.execute(text(f"TRUNCATE {tables} CASCADE"))

    async with AsyncSessionLocal() as session:
        yield session


@pytest.fixture
async def client(db: AsyncSession) -> AsyncIterator[httpx.AsyncClient]:
    """HTTP client that calls the app in-process, middleware included."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


@pytest.fixture(autouse=True)
def run_pipeline(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Replace the pipeline entry point, so no test ever calls Gemini."""
    fake = AsyncMock(name="run_pipeline")
    monkeypatch.setattr("pipeline.launcher.run_pipeline", fake)
    return fake


@pytest.fixture(autouse=True)
def provision_tenant_account(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Stop organisation creation from calling Google IAM."""
    fake = AsyncMock(name="provision_tenant_account")
    monkeypatch.setattr("routers.me.provision_tenant_account", fake)
    return fake


@pytest.fixture
async def org(db: AsyncSession) -> Organisation:
    return await create_org(db, "Acme")


@pytest.fixture
async def api_key(db: AsyncSession, org: Organisation) -> str:
    """The raw API key of an active key that belongs to `org`."""
    raw_key, _ = await create_api_key(db, org)
    return raw_key


@pytest.fixture
async def ingest_token(db: AsyncSession, org: Organisation) -> str:
    """The raw value of `org`'s active ingest token."""
    raw_token, _ = await create_ingest_token(db, org)
    return raw_token


@pytest.fixture(scope="session")
def google_signing_key() -> rsa.RSAPrivateKey:
    """Stands in for the private key Google signs ID tokens with."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def fetch_certs(
    monkeypatch: pytest.MonkeyPatch, google_signing_key: rsa.RSAPrivateKey
) -> AsyncMock:
    """Trust the test signing key and stop any call to Google."""
    fake = AsyncMock(name="_fetch_certs")
    monkeypatch.setattr(firebase_auth, "_fetch_certs", fake)
    monkeypatch.setattr(
        firebase_auth, "_keys", {"test-kid": google_signing_key.public_key()}
    )
    monkeypatch.setattr(firebase_auth, "_expires_at", float("inf"))
    monkeypatch.setattr(firebase_auth, "_last_fetch", float("-inf"))
    return fake


@pytest.fixture
def firebase_token(
    fetch_certs: AsyncMock, google_signing_key: rsa.RSAPrivateKey
) -> Callable[..., str]:
    """Build a signed Firebase ID token. Keyword arguments override claims."""

    def build(
        uid: str = "user-1",
        email: str = "owner@acme.test",
        signing_key: rsa.RSAPrivateKey = google_signing_key,
        **claim_overrides: object,
    ) -> str:
        now = int(time.time())
        claims = {
            "sub": uid,
            "email": email,
            "email_verified": True,
            "aud": FIREBASE_PROJECT_ID,
            "iss": f"https://securetoken.google.com/{FIREBASE_PROJECT_ID}",
            "iat": now,
            "auth_time": now,
            "exp": now + 3600,
            **claim_overrides,
        }
        return jwt.encode(
            claims, signing_key, algorithm="RS256", headers={"kid": "test-kid"}
        )

    return build


@pytest.fixture
async def owner(
    db: AsyncSession, org: Organisation, firebase_token: Callable[..., str]
) -> dict[str, str]:
    """Authorization header of a signed-in owner of `org`."""
    await create_user(db, org, uid="owner")
    return bearer(firebase_token("owner"))


@pytest.fixture
def store_secret(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Replace the Secret Manager write used by the management endpoints."""
    fake = AsyncMock(name="store_secret")
    monkeypatch.setattr("routers.management.store_secret", fake)
    monkeypatch.setattr("routers.log_sources.store_secret", fake)
    return fake


@pytest.fixture
def github(
    monkeypatch: pytest.MonkeyPatch, google_signing_key: rsa.RSAPrivateKey
) -> FakeGitHub:
    """Route the App's calls to a fake GitHub instead of the real one."""
    fake = FakeGitHub()
    private_key = google_signing_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ).decode()
    monkeypatch.setattr(settings, "github_app_private_key", private_key)
    monkeypatch.setattr(github_app, "_tokens", {})

    def open_client(token: str | None = None) -> httpx.AsyncClient:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return httpx.AsyncClient(
            headers=headers, transport=httpx.MockTransport(fake.handle)
        )

    monkeypatch.setattr(github_app, "_open_client", open_client)
    return fake
