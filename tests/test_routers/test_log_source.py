"""Configuring log sources and choosing between several of them."""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.incident import LogSourceConfig, Organisation
from tests.factories import bearer
from utils.log_sources import get_active_log_source

DATADOG = {"source_type": "datadog", "credentials": {"api_key": "a", "app_key": "b"}}
GCP_KEY = {
    "source_type": "gcp",
    "credentials": {"project_id": "acme-prod", "service_account_key": "{}"},
}
INCIDENT = {
    "description": "Auth service returning 500s",
    "github_repo_url": "https://github.com/acme/auth",
    "reported_at": "2026-01-01T10:00:00Z",
}

def _first_of(month: int) -> datetime:
    return datetime(2026, month, 1, tzinfo=timezone.utc)


async def _sources(db: AsyncSession) -> list[LogSourceConfig]:
    return list((await db.execute(select(LogSourceConfig))).scalars())


async def test_two_source_types_get_separate_rows_and_secrets(
    client: httpx.AsyncClient, db: AsyncSession, owner, store_secret: AsyncMock
) -> None:
    for body in (DATADOG, GCP_KEY):
        response = await client.post("/management/log-source", headers=owner, json=body)
        assert response.status_code == 200

    assert len(await _sources(db)) == 2
    secret_names = {call.kwargs["secret_name"] for call in store_secret.await_args_list}
    assert len(secret_names) == 2


async def test_saving_the_same_type_again_updates_the_row(
    client: httpx.AsyncClient, db: AsyncSession, owner, store_secret: AsyncMock
) -> None:
    for _ in range(2):
        await client.post("/management/log-source", headers=owner, json=DATADOG)

    assert len(await _sources(db)) == 1


async def test_only_gcp_key_mode_is_deprecated(
    client: httpx.AsyncClient, owner, store_secret: AsyncMock
) -> None:
    gcp = await client.post("/management/log-source", headers=owner, json=GCP_KEY)
    datadog = await client.post("/management/log-source", headers=owner, json=DATADOG)

    assert gcp.json()["deprecated"] is True
    assert datadog.json()["deprecated"] is False


async def test_incident_can_be_created_with_two_active_sources(
    client: httpx.AsyncClient,
    db: AsyncSession,
    org: Organisation,
    api_key: str,
    run_pipeline: AsyncMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db.add_all(
        [
            LogSourceConfig(
                organisation_id=org.id, source_type="gcp", created_at=_first_of(1)
            ),
            LogSourceConfig(
                organisation_id=org.id, source_type="datadog", created_at=_first_of(2)
            ),
        ]
    )
    await db.commit()

    response = await client.post("/incidents/", headers=bearer(api_key), json=INCIDENT)

    assert response.status_code == 202
    run_pipeline.assert_awaited_once()
    assert "several active log sources" in caplog.text


async def test_the_most_recently_saved_active_source_is_used(
    db: AsyncSession, org: Organisation
) -> None:
    db.add_all(
        [
            LogSourceConfig(
                organisation_id=org.id,
                source_type="gcp",
                created_at=_first_of(1),
                updated_at=_first_of(3),
            ),
            LogSourceConfig(
                organisation_id=org.id, source_type="datadog", created_at=_first_of(2)
            ),
            LogSourceConfig(
                organisation_id=org.id,
                source_type="aws",
                created_at=_first_of(4),
                is_active=0,
            ),
        ]
    )
    await db.commit()

    source = await get_active_log_source(db, org.id)

    assert source is not None
    assert source.source_type == "gcp"
