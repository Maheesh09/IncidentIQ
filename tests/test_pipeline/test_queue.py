"""Handing analyses over to Cloud Tasks."""
from __future__ import annotations

import base64
import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from config import Settings, settings
from models.incident import Incident, Organisation
from tests.factories import bearer, create_incident
from utils import google_api
from utils.google_api import GoogleApiError

QUEUE = "projects/p/locations/l/queues/q"
WORKER = "https://worker.test"


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Turn the queue on and record the calls to Google."""
    monkeypatch.setattr(settings, "tasks_queue", QUEUE)
    monkeypatch.setattr(settings, "worker_url", f"{WORKER}/")
    monkeypatch.setattr(settings, "tasks_invoker_sa", "invoker@p.test")
    monkeypatch.setattr(settings, "uploads_bucket", "uploads")
    fake = AsyncMock(name="call_google")
    monkeypatch.setattr("pipeline.queue.call_google", fake)
    monkeypatch.setattr("utils.log_uploads.call_google", fake)
    return fake


async def _upload(
    client: httpx.AsyncClient, api_key: str, incident: Incident, content: bytes
) -> httpx.Response:
    return await client.post(
        f"/incidents/{incident.id}/logs",
        headers=bearer(api_key),
        files={"file": ("app.log", content)},
    )


async def test_large_upload_goes_to_the_bucket_and_the_task_stays_small(
    client: httpx.AsyncClient,
    db: AsyncSession,
    org: Organisation,
    api_key: str,
    google: AsyncMock,
    run_pipeline: AsyncMock,
) -> None:
    incident = await create_incident(db, org)
    logs = b"ERROR boom\n" * 900_000

    response = await _upload(client, api_key, incident, logs)

    upload, task = google.await_args_list
    request = task.kwargs["json"]["task"]["httpRequest"]
    assert response.json()["status"] == "queued"
    assert upload.kwargs["data"] == logs
    assert task.args == ("POST", f"https://cloudtasks.googleapis.com/v2/{QUEUE}/tasks")
    assert request["url"] == f"{WORKER}/internal/tasks/run-analysis"
    assert request["oidcToken"] == {
        "serviceAccountEmail": "invoker@p.test",
        "audience": WORKER,
    }
    assert json.loads(base64.b64decode(request["body"])) == {
        "incident_id": incident.id,
        "logs_object": f"{org.id}/{incident.id}.log",
    }
    run_pipeline.assert_not_called()


async def test_incident_is_committed_before_the_task_exists(
    client: httpx.AsyncClient,
    db: AsyncSession,
    org: Organisation,
    api_key: str,
    google: AsyncMock,
) -> None:
    incident = await create_incident(db, org)
    seen = []

    async def read_status(*_args: object, **_kwargs: object) -> None:
        await db.refresh(incident)
        seen.append(incident.status)

    google.side_effect = read_status
    await _upload(client, api_key, incident, b"ERROR boom")

    assert seen == ["queued", "queued"]


async def test_failure_to_queue_is_visible(
    client: httpx.AsyncClient,
    db: AsyncSession,
    org: Organisation,
    api_key: str,
    google: AsyncMock,
) -> None:
    incident = await create_incident(db, org)
    google.side_effect = GoogleApiError("HTTP 403")

    response = await _upload(client, api_key, incident, b"ERROR boom")

    await db.refresh(incident)
    assert response.status_code == 503
    assert "403" not in response.text
    assert incident.status == "failed"
    assert incident.started_at is None


def test_incomplete_queue_settings_stop_the_app() -> None:
    with pytest.raises(ValidationError, match="WORKER_URL"):
        Settings(tasks_queue=QUEUE, worker_url=None)


async def test_refused_google_calls_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    refused = MagicMock(ok=False, status_code=403, text="denied")
    monkeypatch.setattr(google_api, "_send", MagicMock(return_value=refused))

    with pytest.raises(GoogleApiError, match="HTTP 403: denied"):
        await google_api.call_google("GET", "https://example.test")
