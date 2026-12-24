"""Helpers that insert ready-to-use rows. Each one commits."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from models.incident import APIKey, Incident, Organisation, User
from utils.auth import generate_api_key


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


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
