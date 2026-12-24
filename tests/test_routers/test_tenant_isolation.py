"""Organisation A can never see or change organisation B's data."""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agents.deploy_correlation import correlate_deploys_node
from models.incident import APIKey, Feedback, Incident, Organisation
from pipeline.calibration import fetch_calibration_context
from tests.factories import (
    bearer,
    connect_github,
    connect_log_source,
    create_api_key,
    create_incident,
    create_ingest_token,
    create_org,
    create_user,
)
from tests.github_fake import INSTALLATION_ID, FakeGitHub


@pytest.fixture
async def foreign_incident(db: AsyncSession) -> Incident:
    """A completed incident that belongs to another organisation."""
    other_org = await create_org(db, "Globex")
    return await create_incident(db, other_org, status="completed")


@pytest.mark.parametrize("suffix", ["", "/report"])
async def test_reading_a_foreign_incident_returns_404(
    client: httpx.AsyncClient, api_key: str, foreign_incident: Incident, suffix: str
) -> None:
    response = await client.get(
        f"/incidents/{foreign_incident.id}{suffix}", headers=bearer(api_key)
    )

    assert response.status_code == 404


async def test_feedback_on_a_foreign_incident_returns_404(
    client: httpx.AsyncClient,
    db: AsyncSession,
    api_key: str,
    foreign_incident: Incident,
) -> None:
    response = await client.post(
        f"/incidents/{foreign_incident.id}/feedback",
        headers=bearer(api_key),
        json={"hypothesis_rank": 1, "verdict": "confirmed"},
    )

    assert response.status_code == 404
    assert (await db.execute(select(Feedback))).first() is None


async def test_uploading_logs_to_a_foreign_incident_returns_404(
    client: httpx.AsyncClient, db: AsyncSession, api_key: str, run_pipeline
) -> None:
    other_org = await create_org(db, "Globex")
    incident = await create_incident(db, other_org)

    response = await client.post(
        f"/incidents/{incident.id}/logs",
        headers=bearer(api_key),
        files={"file": ("app.log", b"ERROR boom")},
    )

    assert response.status_code == 404
    run_pipeline.assert_not_called()


async def test_calibration_uses_only_the_organisations_own_feedback(
    db: AsyncSession, org: Organisation, foreign_incident: Incident
) -> None:
    own_incident = await create_incident(db, org, status="completed")
    for incident, cause in ((own_incident, "own cause"), (foreign_incident, "secret cause")):
        db.add(
            Feedback(
                incident_id=incident.id,
                hypothesis_rank=1,
                verdict="rejected",
                actual_cause=cause,
            )
        )
    await db.commit()

    context = await fetch_calibration_context(db, str(org.id), None, None)

    assert "own cause" in context
    assert "secret cause" not in context


async def test_the_list_never_contains_foreign_incidents(
    client: httpx.AsyncClient,
    db: AsyncSession,
    org: Organisation,
    api_key: str,
    foreign_incident: Incident,
) -> None:
    own_incident = await create_incident(db, org)

    # Parameters that do not exist must not change anything
    response = await client.get(
        "/incidents",
        headers=bearer(api_key),
        params={"organisation_id": str(foreign_incident.organisation_id)},
    )

    assert [item["id"] for item in response.json()["items"]] == [own_incident.id]


async def test_a_foreign_api_key_cannot_be_revoked(
    client: httpx.AsyncClient, db: AsyncSession, owner: dict
) -> None:
    raw_key, foreign_key = await create_api_key(db, await create_org(db, "Globex"))

    revoked = await client.delete(
        f"/management/api-keys/{foreign_key.id}", headers=owner
    )
    still_works = await client.get("/incidents", headers=bearer(raw_key))

    assert revoked.status_code == 404
    assert still_works.status_code == 200
    assert (await db.get_one(APIKey, foreign_key.id)).is_active == 1


async def test_settings_pages_show_nothing_of_other_organisations(
    client: httpx.AsyncClient,
    db: AsyncSession,
    org: Organisation,
    firebase_token: Callable[..., str],
) -> None:
    other = await create_org(db, "Globex")
    await create_api_key(db, other)
    await create_ingest_token(db, other)
    await connect_log_source(db, other)
    await connect_github(db, other, installation_id=1, account_login="globex")
    await create_user(db, org, uid="owner")
    headers = bearer(firebase_token("owner"))

    keys = await client.get("/management/api-keys", headers=headers)
    ingest = await client.get("/management/ingest", headers=headers)
    github = await client.get("/management/github", headers=headers)
    details = await client.get("/management/organisations/me", headers=headers)

    assert keys.json() == []
    assert ingest.json()["has_token"] is False
    assert github.json()["installations"] == []
    assert details.json()["organisation_id"] == str(org.id)
    assert details.json()["log_source_target_project_id"] is None


async def test_a_foreign_github_installation_is_never_used(
    db: AsyncSession, org: Organisation, github: FakeGitHub
) -> None:
    other = await create_org(db, "Globex")
    await connect_github(
        db, other, installation_id=INSTALLATION_ID, account_login="globex"
    )
    now = datetime.now(timezone.utc).isoformat()

    result = await correlate_deploys_node(
        {
            "incident_id": "INC-1",
            "organisation_id": str(org.id),
            "github_repo_url": "https://github.com/globex/auth-service",
            "investigation_window": {"start": now, "end": now},
        }
    )

    assert "not connected" in result["deploy_findings"]["skipped_reason"]
    assert github.requests == []
