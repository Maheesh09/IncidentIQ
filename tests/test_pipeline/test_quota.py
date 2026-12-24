"""Monthly limit per organisation and the global hourly safety stop."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.incident import Incident, NotificationConfig, Organisation
from pipeline import limit_notice, quota
from tests.factories import (
    basic,
    bearer,
    connect_log_source,
    create_incident,
    create_org,
)

ALERT = json.loads(
    (Path(__file__).resolve().parent.parent / "fixtures/gcp_alert_open.json").read_text()
)
INCIDENT = {
    "description": "Auth service returning 500s",
    "reported_at": "2026-01-01T10:00:00Z",
}


def _now(**ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(**ago)).isoformat()


def _alert(alert_id: str) -> dict:
    return {**ALERT, "incident": {**ALERT["incident"], "incident_id": alert_id}}


@pytest.fixture
async def limited_org(db: AsyncSession, org: Organisation) -> Organisation:
    """An organisation that may run one analysis per month."""
    org.monthly_analysis_limit = 1
    await connect_log_source(db, org)
    return org


@pytest.fixture
def notice(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    fake = AsyncMock(name="notify_monthly_limit")
    monkeypatch.setattr("routers.ingest.notify_monthly_limit", fake)
    return fake


async def test_alerts_over_the_limit_are_skipped_with_one_notice(
    client: httpx.AsyncClient,
    db: AsyncSession,
    limited_org: Organisation,
    ingest_token: str,
    run_pipeline: AsyncMock,
    notice: AsyncMock,
) -> None:
    results = [
        (
            await client.post(
                "/ingest/gcp/alert", headers=basic(ingest_token), json=_alert(f"a-{n}")
            )
        ).json()
        for n in range(3)
    ]

    assert [result["status"] for result in results] == ["accepted", "skipped", "skipped"]
    run_pipeline.assert_awaited_once()
    notice.assert_awaited_once_with(limited_org.id)
    skipped = await db.get_one(Incident, results[1]["incident_id"])
    assert skipped.status == "skipped"
    assert skipped.error_message == "Monthly analysis limit reached"


async def test_parallel_alerts_cannot_pass_the_limit_together(
    client: httpx.AsyncClient,
    limited_org: Organisation,
    ingest_token: str,
    run_pipeline: AsyncMock,
    notice: AsyncMock,
) -> None:
    responses = await asyncio.gather(
        *(
            client.post(
                "/ingest/gcp/alert", headers=basic(ingest_token), json=_alert(f"a-{n}")
            )
            for n in range(8)
        )
    )

    assert {response.status_code for response in responses} == {200}
    run_pipeline.assert_awaited_once()
    notice.assert_awaited_once()


async def test_manual_creation_over_the_limit_is_429(
    client: httpx.AsyncClient,
    db: AsyncSession,
    limited_org: Organisation,
    api_key: str,
    run_pipeline: AsyncMock,
) -> None:
    await create_incident(db, limited_org, started_at=_now())

    response = await client.post("/incidents/", headers=bearer(api_key), json=INCIDENT)

    assert response.status_code == 429
    assert response.json() == {"detail": "Monthly analysis limit reached"}
    assert await db.scalar(select(func.count(Incident.id))) == 1
    run_pipeline.assert_not_called()


async def test_log_upload_over_the_limit_is_429_and_can_be_repeated_later(
    client: httpx.AsyncClient, db: AsyncSession, limited_org: Organisation, api_key: str
) -> None:
    await create_incident(db, limited_org, started_at=_now())
    waiting = await create_incident(db, limited_org)

    response = await client.post(
        f"/incidents/{waiting.id}/logs",
        headers=bearer(api_key),
        files={"file": ("app.log", b"ERROR boom")},
    )

    assert response.status_code == 429
    await db.refresh(waiting)
    assert waiting.status == "pending"


async def test_only_analyses_started_this_month_count(
    db: AsyncSession, limited_org: Organisation
) -> None:
    last_month = quota.month_start() - timedelta(days=1)
    await create_incident(db, limited_org, started_at=last_month.isoformat())
    await create_incident(db, limited_org)

    decision = await quota.check_analysis_budget(db, limited_org.id)

    assert decision.allowed


async def test_global_stop_logs_one_error_per_skipped_analysis(
    client: httpx.AsyncClient,
    db: AsyncSession,
    org: Organisation,
    ingest_token: str,
    api_key: str,
    notice: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(quota.settings, "global_max_analyses_per_hour", 1)
    await connect_log_source(db, org)
    other_org = await create_org(db, "Globex")
    await create_incident(db, other_org, started_at=_now(minutes=5))

    alert = await client.post(
        "/ingest/gcp/alert", headers=basic(ingest_token), json=ALERT
    )
    manual = await client.post("/incidents/", headers=bearer(api_key), json=INCIDENT)

    assert alert.json()["status"] == "skipped"
    assert manual.status_code == 503
    notice.assert_not_called()
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 2
    assert all("GLOBAL_ANALYSIS_LIMIT" in r.getMessage() for r in errors)


async def test_notice_goes_to_every_configured_channel(
    db: AsyncSession, org: Organisation, monkeypatch: pytest.MonkeyPatch
) -> None:
    for channel in ("slack", "pagerduty"):
        db.add(
            NotificationConfig(
                organisation_id=org.id, notification_type=channel, secret_name=channel
            )
        )
    await db.commit()
    slack, pagerduty = AsyncMock(), AsyncMock()
    monkeypatch.setattr(limit_notice, "send_slack_text", slack)
    monkeypatch.setattr(limit_notice, "send_pagerduty_warning", pagerduty)

    await limit_notice.notify_monthly_limit(org.id)

    assert "200 analyses" in slack.await_args.args[1]
    pagerduty.assert_awaited_once()
