"""Alerts from Cloud Monitoring."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.incident import Incident, Organisation
from tests.factories import (
    basic,
    connect_log_source,
    create_incident,
    create_ingest_token,
    create_org,
)
from utils.auth import INGEST_TOKEN_GRACE
from utils.log_redaction import RedactSecretParameters

URL = "/ingest/gcp/alert"
FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


@pytest.fixture
def open_alert() -> dict:
    return json.loads((FIXTURES / "gcp_alert_open.json").read_text())


@pytest.fixture
def closed_alert() -> dict:
    return json.loads((FIXTURES / "gcp_alert_closed.json").read_text())


async def _incidents(db: AsyncSession) -> list[Incident]:
    return list((await db.execute(select(Incident))).scalars())


async def test_open_alert_creates_an_incident_and_starts_the_pipeline(
    client: httpx.AsyncClient,
    db: AsyncSession,
    org: Organisation,
    ingest_token: str,
    run_pipeline: AsyncMock,
    open_alert: dict,
) -> None:
    org.default_github_repo_url = "https://github.com/acme/checkout"
    await connect_log_source(db, org)

    response = await client.post(URL, headers=basic(ingest_token), json=open_alert)

    assert response.status_code == 200
    assert response.json()["status"] == "accepted"
    (incident,) = await _incidents(db)
    assert incident.id == response.json()["incident_id"]
    assert incident.organisation_id == org.id
    assert incident.triggered_by == "alert"
    assert incident.status == "processing"
    assert incident.description.startswith("Sandbox checkout errors: Log match")
    assert incident.reported_at.isoformat() == "2026-01-01T10:00:00+00:00"
    assert incident.github_repo_url == "https://github.com/acme/checkout"
    assert "observed_value" not in incident.alert_payload
    assert run_pipeline.await_args.kwargs["affected_services"] == ["sandbox-checkout"]


async def test_alert_without_a_log_source_waits_for_logs(
    client: httpx.AsyncClient,
    db: AsyncSession,
    ingest_token: str,
    run_pipeline: AsyncMock,
    open_alert: dict,
) -> None:
    response = await client.post(URL, headers=basic(ingest_token), json=open_alert)

    assert response.json()["status"] == "accepted"
    assert "upload logs" in response.json()["reason"]
    assert (await _incidents(db))[0].status == "pending"
    run_pipeline.assert_not_called()


async def test_repeated_alert_is_a_duplicate(
    client: httpx.AsyncClient, db: AsyncSession, ingest_token: str, open_alert: dict
) -> None:
    first = await client.post(URL, headers=basic(ingest_token), json=open_alert)
    second = await client.post(URL, headers=basic(ingest_token), json=open_alert)

    assert second.json() == {
        "status": "duplicate",
        "incident_id": first.json()["incident_id"],
    }
    assert len(await _incidents(db)) == 1


async def test_the_same_alert_arriving_in_parallel_is_analysed_once(
    client: httpx.AsyncClient,
    db: AsyncSession,
    org: Organisation,
    ingest_token: str,
    open_alert: dict,
    run_pipeline: AsyncMock,
) -> None:
    await connect_log_source(db, org)

    responses = await asyncio.gather(
        *(
            client.post(URL, headers=basic(ingest_token), json=open_alert)
            for _ in range(8)
        )
    )

    statuses = [response.json()["status"] for response in responses]
    assert sorted(statuses) == ["accepted"] + ["duplicate"] * 7
    assert len({response.json()["incident_id"] for response in responses}) == 1
    assert len(await _incidents(db)) == 1
    run_pipeline.assert_awaited_once()


async def test_a_repeated_alert_over_the_limit_stays_skipped(
    client: httpx.AsyncClient,
    db: AsyncSession,
    org: Organisation,
    ingest_token: str,
    open_alert: dict,
    run_pipeline: AsyncMock,
) -> None:
    org.monthly_analysis_limit = 0
    await connect_log_source(db, org)

    first = await client.post(URL, headers=basic(ingest_token), json=open_alert)
    second = await client.post(URL, headers=basic(ingest_token), json=open_alert)

    assert first.json()["status"] == "skipped"
    assert second.json()["status"] == "duplicate"
    assert [incident.status for incident in await _incidents(db)] == ["skipped"]
    run_pipeline.assert_not_called()


@pytest.mark.parametrize(
    ("age", "status_code"),
    [
        (INGEST_TOKEN_GRACE - timedelta(minutes=1), 200),
        (INGEST_TOKEN_GRACE + timedelta(minutes=1), 401),
    ],
)
async def test_a_replaced_token_works_until_the_grace_period_ends(
    client: httpx.AsyncClient,
    db: AsyncSession,
    org: Organisation,
    open_alert: dict,
    age: timedelta,
    status_code: int,
) -> None:
    rotated_at = datetime.now(timezone.utc) - age
    old_token, _ = await create_ingest_token(
        db, org, is_active=False, rotated_at=rotated_at
    )

    response = await client.post(URL, headers=basic(old_token), json=open_alert)

    assert response.status_code == status_code


async def test_same_alert_id_in_another_organisation_is_not_a_duplicate(
    client: httpx.AsyncClient, db: AsyncSession, ingest_token: str, open_alert: dict
) -> None:
    other_org = await create_org(db, "Globex")
    await create_incident(
        db, other_org, external_incident_id=open_alert["incident"]["incident_id"]
    )

    response = await client.post(URL, headers=basic(ingest_token), json=open_alert)

    assert response.json()["status"] == "accepted"


async def test_closed_and_test_alerts_are_ignored(
    client: httpx.AsyncClient,
    db: AsyncSession,
    ingest_token: str,
    open_alert: dict,
    closed_alert: dict,
) -> None:
    for alert in (closed_alert, {**open_alert, "version": "test"}):
        response = await client.post(URL, headers=basic(ingest_token), json=alert)
        assert response.status_code == 200
        assert response.json()["status"] == "ignored"

    assert await _incidents(db) == []


@pytest.mark.parametrize(
    "incident",
    [
        {"incident_id": "a-1", "state": "open"},
        {"incident_id": "a-2", "state": "open", "resource": None, "metadata": None},
        {"incident_id": "a-3", "state": "open", "resource": {"labels": None}},
        {"incident_id": "a-4", "state": "open", "started_at": 10**18},
        {"incident_id": "a-5", "state": "open", "summary": "bad\u0000byte"},
    ],
)
async def test_missing_and_odd_optional_fields_are_accepted(
    client: httpx.AsyncClient, ingest_token: str, incident: dict
) -> None:
    response = await client.post(
        URL, headers=basic(ingest_token), json={"incident": incident}
    )

    assert response.status_code == 200
    assert response.json()["status"] == "accepted"


@pytest.mark.parametrize(
    "payload", [{}, [], {"incident": {}}, {"incident": {"incident_id": "x" * 256}}]
)
async def test_unusable_payload_is_ignored_so_google_does_not_retry(
    client: httpx.AsyncClient, ingest_token: str, payload: object
) -> None:
    response = await client.post(URL, headers=basic(ingest_token), json=payload)

    assert response.status_code == 200
    assert response.json()["status"] == "ignored"


async def test_body_that_is_not_json_is_400(
    client: httpx.AsyncClient, ingest_token: str
) -> None:
    response = await client.post(URL, headers=basic(ingest_token), content=b"nope")

    assert response.status_code == 400


async def test_body_over_256_kb_is_413(
    client: httpx.AsyncClient, ingest_token: str
) -> None:
    response = await client.post(
        URL, headers=basic(ingest_token), content=b" " * (256 * 1024 + 1)
    )

    assert response.status_code == 413


async def test_token_in_the_query_string_works(
    client: httpx.AsyncClient, ingest_token: str, closed_alert: dict
) -> None:
    response = await client.post(f"{URL}?auth_token={ingest_token}", json=closed_alert)

    assert response.status_code == 200


async def test_missing_credentials_ask_for_basic_auth(
    client: httpx.AsyncClient, open_alert: dict
) -> None:
    response = await client.post(URL, json=open_alert)

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"].startswith("Basic ")


def test_the_token_is_removed_from_access_log_lines() -> None:
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4", "POST", f"{URL}?auth_token=iqi_live_secret&code=c0de&x=1", "1.1", 200),
        None,
    )

    RedactSecretParameters().filter(record)

    assert "iqi_live_secret" not in record.getMessage()
    assert "c0de" not in record.getMessage()
    assert "x=1" in record.getMessage()


async def test_the_token_never_reaches_the_application_log(
    client: httpx.AsyncClient,
    ingest_token: str,
    open_alert: dict,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    logging.getLogger("httpx").setLevel(logging.WARNING)

    await client.post(URL, headers=basic(ingest_token), json=open_alert)
    await client.post(f"{URL}?auth_token={ingest_token}", json=open_alert)

    assert ingest_token not in caplog.text
