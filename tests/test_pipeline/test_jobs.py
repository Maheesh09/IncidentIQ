"""An analysis runs once, is repeated after an error and never stays stuck."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from main import create_app
from models.incident import Incident, Organisation
from pipeline import jobs
from pipeline.jobs import fail_stuck_incidents, run_analysis
from tests.factories import create_incident

RUN = "/internal/tasks/run-analysis"


@pytest.fixture
async def queued(db: AsyncSession, org: Organisation) -> Incident:
    return await create_incident(db, org, status="queued")


@pytest.fixture
async def worker() -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_app("worker"))
    async with httpx.AsyncClient(transport=transport, base_url="http://worker") as http:
        yield http


async def test_two_deliveries_run_the_pipeline_once(
    worker: httpx.AsyncClient, queued: Incident, run_pipeline: AsyncMock
) -> None:
    responses = await asyncio.gather(
        *(worker.post(RUN, json={"incident_id": queued.id}) for _ in range(2))
    )

    assert [response.status_code for response in responses] == [204, 204]
    run_pipeline.assert_awaited_once()


async def test_error_is_retried_until_the_last_attempt(
    worker: httpx.AsyncClient,
    db: AsyncSession,
    queued: Incident,
    run_pipeline: AsyncMock,
) -> None:
    run_pipeline.side_effect = ConnectionError("Gemini is down")

    outcomes = []
    for retry_count in range(3):
        response = await worker.post(
            RUN,
            json={"incident_id": queued.id},
            headers={"X-CloudTasks-TaskRetryCount": str(retry_count)},
        )
        await db.refresh(queued)
        outcomes.append((response.status_code, queued.status))

    assert outcomes == [(503, "queued"), (503, "queued"), (204, "failed")]
    assert "internal error" in queued.error_message


async def test_uploaded_logs_are_read_from_the_bucket(
    worker: httpx.AsyncClient,
    queued: Incident,
    run_pipeline: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    load_logs = AsyncMock(return_value="ERROR boom")
    monkeypatch.setattr(jobs, "load_logs", load_logs)

    await worker.post(RUN, json={"incident_id": queued.id, "logs_object": "o/i.log"})

    load_logs.assert_awaited_once_with("o/i.log")
    assert run_pipeline.await_args.kwargs["raw_logs"] == "ERROR boom"


async def test_an_error_after_completion_does_not_undo_it(
    db: AsyncSession, queued: Incident, run_pipeline: AsyncMock
) -> None:
    async def complete_then_fail(**_kwargs: object) -> None:
        await db.refresh(queued)
        queued.status = "completed"
        await db.commit()
        raise ConnectionError("too late")

    run_pipeline.side_effect = complete_then_fail

    await run_analysis(queued.id)

    await db.refresh(queued)
    assert queued.status == "completed"


async def test_only_stuck_incidents_are_failed(
    worker: httpx.AsyncClient, db: AsyncSession, org: Organisation
) -> None:
    now = datetime.now(timezone.utc)
    started = {
        "stuck": ("processing", now - timedelta(minutes=46)),
        "running": ("processing", now - timedelta(minutes=44)),
        "waiting": ("queued", now - timedelta(minutes=46)),
        "lost": ("queued", now - timedelta(hours=7)),
    }
    incidents = {
        name: await create_incident(db, org, status=status, started_at=started_at)
        for name, (status, started_at) in started.items()
    }

    response = await worker.post("/internal/tasks/fail-stuck")
    for incident in incidents.values():
        await db.refresh(incident)

    assert response.json() == {"failed": 2}
    assert {name: incident.status for name, incident in incidents.items()} == {
        "stuck": "failed",
        "running": "processing",
        "waiting": "queued",
        "lost": "failed",
    }
    assert await fail_stuck_incidents() == 0


async def test_api_and_worker_do_not_share_routes(
    client: httpx.AsyncClient, worker: httpx.AsyncClient, api_key: str
) -> None:
    on_api = await client.post(RUN, headers={"Authorization": f"Bearer {api_key}"})
    on_worker = await worker.get("/incidents")

    assert on_api.status_code == 403
    assert on_worker.status_code == 404
