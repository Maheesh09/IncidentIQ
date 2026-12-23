"""Helpers that insert ready-to-use rows. Each one commits."""
from __future__ import annotations

import base64
import uuid
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from models.incident import (
    APIKey,
    GitHubInstallation,
    Incident,
    IngestToken,
    LogSourceConfig,
    Organisation,
    User,
)
from utils.auth import generate_api_key, generate_ingest_token


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def basic(password: str, username: str = "incidentiq") -> dict[str, str]:
    credentials = base64.b64encode(f"{username}:{password}".encode()).decode()
    return {"Authorization": f"Basic {credentials}"}


async def create_org(
    db: AsyncSession, name: str, *, is_active: bool = True
) -> Organisation:
    org = Organisation(name=name, is_active=int(is_active))
    db.add(org)
    await db.commit()
    return org


async def create_api_key(
    db: AsyncSession, org: Organisation, **overrides: object
) -> tuple[str, APIKey]:
    """Return the raw key together with its stored row."""
    raw_key, key_hash, key_prefix = generate_api_key()
    values = {
        "name": "test key",
        "key_hash": key_hash,
        "key_prefix": key_prefix,
        "hash_version": 2,
        "is_active": 1,
        **overrides,
    }
    api_key = APIKey(organisation_id=org.id, **values)
    db.add(api_key)
    await db.commit()
    return raw_key, api_key


async def create_user(
    db: AsyncSession, org: Organisation | None, *, uid: str, role: str = "owner"
) -> User:
    user = User(
        firebase_uid=uid,
        email=f"{uid}@acme.test",
        organisation_id=org.id if org else None,
        role=role,
    )
    db.add(user)
    await db.commit()
    return user


async def create_incident(
    db: AsyncSession, org: Organisation, **overrides: object
) -> Incident:
    now = datetime.now(timezone.utc).isoformat()
    values = {
        "id": f"INC-20260101-{uuid.uuid4().hex[:8].upper()}",
        "description": "Auth service returning 500s",
        "github_repo_url": "https://github.com/acme/auth-service",
        "reported_at": now,
        "created_at": now,
        "status": "pending",
        **overrides,
    }
    incident = Incident(organisation_id=org.id, **values)
    db.add(incident)
    await db.commit()
    return incident


async def create_ingest_token(
    db: AsyncSession, org: Organisation, **overrides: object
) -> tuple[str, IngestToken]:
    """Return the raw token together with its stored row."""
    raw_token, token_hash, token_prefix = generate_ingest_token()
    token = IngestToken(
        organisation_id=org.id,
        token_hash=token_hash,
        token_prefix=token_prefix,
        **overrides,
    )
    db.add(token)
    await db.commit()
    return raw_token, token


async def connect_log_source(db: AsyncSession, org: Organisation) -> None:
    """Give the organisation a source that analyses can read from."""
    db.add(
        LogSourceConfig(
            organisation_id=org.id,
            source_type="gcp",
            auth_mode="impersonation",
            target_project_id="acme-prod",
        )
    )
    await db.commit()


async def connect_github(
    db: AsyncSession, org: Organisation, *, installation_id: int, account_login: str
) -> None:
    db.add(
        GitHubInstallation(
            organisation_id=org.id,
            installation_id=installation_id,
            account_login=account_login,
            account_type="Organization",
            repository_selection="selected",
        )
    )
    await db.commit()
