"""Rules the database itself enforces for alerts and ingest tokens."""
from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agents.deploy_correlation import correlate_deploys_node
from models.incident import Incident, IngestToken, Organisation
from tests.factories import bearer, create_incident, create_org
from utils.auth import API_KEY_PREFIX, generate_ingest_token, hash_api_key


async def test_an_alert_is_stored_once_per_organisation(
    db: AsyncSession, org: Organisation
) -> None:
    other_org = await create_org(db, "Globex")
    await create_incident(db, org, external_incident_id="alert-1")
    await create_incident(db, other_org, external_incident_id="alert-1")

    with pytest.raises(IntegrityError):
        await create_incident(db, org, external_incident_id="alert-1")


async def test_manual_incidents_never_clash(db: AsyncSession, org: Organisation) -> None:
    first = await create_incident(db, org)
    await create_incident(db, org)

    await db.refresh(first)
    assert first.triggered_by == "manual"


def _token(org: Organisation, *, is_active: bool) -> IngestToken:
    _, token_hash, prefix = generate_ingest_token()
    return IngestToken(
        organisation_id=org.id,
        token_hash=token_hash,
        token_prefix=prefix,
        is_active=is_active,
    )


async def test_an_organisation_has_one_active_token(
    db: AsyncSession, org: Organisation
) -> None:
    db.add_all([_token(org, is_active=True), _token(org, is_active=False)])
    await db.commit()

    db.add(_token(org, is_active=True))
    with pytest.raises(IntegrityError):
        await db.commit()


def test_ingest_tokens_cannot_be_mistaken_for_api_keys() -> None:
    raw, token_hash, prefix = generate_ingest_token()

    assert raw.startswith("iqi_live_")
    assert not raw.startswith(API_KEY_PREFIX)
    assert token_hash == hash_api_key(raw)
    assert raw.startswith(prefix)


async def test_incident_without_a_repo_uses_the_organisations_default(
    client: httpx.AsyncClient, db: AsyncSession, org: Organisation, api_key: str
) -> None:
    org.default_github_repo_url = "https://github.com/acme/default"
    await db.commit()

    response = await client.post(
        "/incidents/",
        headers=bearer(api_key),
        json={
            "description": "Auth service returning 500s",
            "reported_at": "2026-01-01T10:00:00Z",
        },
    )

    assert response.status_code == 202
    incident = (await db.execute(select(Incident))).scalar_one()
    assert incident.github_repo_url == "https://github.com/acme/default"


async def test_deploy_correlation_is_skipped_without_a_repo() -> None:
    result = await correlate_deploys_node(
        {"incident_id": "INC-1", "github_repo_url": None}
    )

    assert "errors" not in result
    assert result["deploy_findings"]["skipped_reason"]
