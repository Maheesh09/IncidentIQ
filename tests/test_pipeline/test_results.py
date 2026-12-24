from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from models.incident import Organisation
from pipeline.runner import _persist_results
from tests.factories import bearer, create_incident

REPORT = {"summary": "Pool exhausted", "timeline": [], "root_causes": []}


async def test_duration_is_stored_and_returned_with_iso_timestamps(
    client: httpx.AsyncClient, db: AsyncSession, org: Organisation, api_key: str
) -> None:
    started = datetime.now(timezone.utc) - timedelta(seconds=90)
    incident = await create_incident(db, org, status="processing", started_at=started)

    await _persist_results(db, incident.id, {"final_report": REPORT})
    await db.commit()
    body = (
        await client.get(f"/incidents/{incident.id}/report", headers=bearer(api_key))
    ).json()

    assert 90 <= body["analysis_duration_seconds"] < 100
    assert datetime.fromisoformat(body["generated_at"]) > started
