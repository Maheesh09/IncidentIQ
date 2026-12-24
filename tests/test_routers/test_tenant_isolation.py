"""Organisation A can never see or change organisation B's data."""
from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.incident import Feedback, Incident, Organisation
from pipeline.calibration import fetch_calibration_context
from tests.factories import bearer, create_incident, create_org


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
