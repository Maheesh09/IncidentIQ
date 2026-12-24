# routers/ingest.py
"""Alerts from monitoring systems. Each firing alert starts an analysis.

AuthMiddleware accepts only ingest tokens here. Every authenticated request
that is valid JSON gets a 200, even if we cannot use it: an error status would
make Cloud Monitoring send the same alert again and again.
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from models.alert_schemas import AlertIncident, AlertPayload, AlertResponse
from models.incident import Incident, Organisation
from pipeline.launcher import new_incident_id, start_if_connected
from pipeline.limit_notice import notify_monthly_limit
from pipeline.quota import BudgetExceededError, BudgetLimit, is_first_skip_this_month
from routers.deps import DbSession

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ingest", tags=["ingest"])

MAX_BODY_BYTES = 256 * 1024

# "Test connection" in the Google Cloud console sends this version
TEST_VERSION = "test"


async def _read_json(request: Request) -> object:
    """Read the body, stopping as soon as it is over the size limit."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Request body is too large")
    try:
        return json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise HTTPException(status_code=400, detail="Body is not valid JSON") from exc


def _reported_at(started_at: int | None) -> datetime:
    """Convert the alert's start time, falling back to now if it is unusable."""
    now = datetime.now(timezone.utc)
    if started_at is None:
        return now
    try:
        return min(datetime.fromtimestamp(started_at, tz=timezone.utc), now)
    except (ValueError, OverflowError, OSError):
        return now


async def _insert_once(
    db: AsyncSession, organisation: Organisation, alert: AlertIncident
) -> str | None:
    """Store the alert as an incident. Return None if it is already stored.

    The unique index decides, so two copies arriving together cannot both win.
    """
    result = await db.execute(
        insert(Incident)
        .values(
            id=new_incident_id(),
            organisation_id=organisation.id,
            external_incident_id=alert.incident_id,
            triggered_by="alert",
            description=alert.description(),
            github_repo_url=organisation.default_github_repo_url,
            affected_services=alert.affected_services(),
            alert_payload=alert.model_dump(),
            reported_at=_reported_at(alert.started_at).isoformat(),
            created_at=datetime.now(timezone.utc).isoformat(),
            status="pending",
        )
        .on_conflict_do_nothing(
            index_elements=["organisation_id", "external_incident_id"]
        )
        .returning(Incident.id)
    )
    return result.scalar_one_or_none()


async def _skip(
    db: AsyncSession,
    background_tasks: BackgroundTasks,
    incident: Incident,
    limit: BudgetLimit,
) -> AlertResponse:
    """Keep the alert on record without analysing it."""
    if limit is BudgetLimit.MONTHLY and await is_first_skip_this_month(
        db, incident.organisation_id
    ):
        background_tasks.add_task(notify_monthly_limit, incident.organisation_id)

    incident.status = "skipped"
    incident.error_message = limit.value
    return AlertResponse(
        status="skipped", incident_id=incident.id, reason=limit.value
    )


@router.post(
    "/gcp/alert",
    status_code=200,
    response_model_exclude_none=True,
    responses={
        400: {"description": "Body is not valid JSON"},
        413: {"description": "Body is larger than 256 KB"},
    },
)
async def receive_gcp_alert(
    request: Request, background_tasks: BackgroundTasks, db: DbSession
) -> AlertResponse:
    """Turn a firing Cloud Monitoring alert into an analysis."""
    organisation_id = uuid.UUID(request.state.organisation_id)

    try:
        payload = AlertPayload.model_validate(await _read_json(request))
    except ValidationError as exc:
        fields = [".".join(map(str, error["loc"])) for error in exc.errors()]
        logger.warning("Unusable alert for organisation %s: %s", organisation_id, fields)
        return AlertResponse(status="ignored", reason="Unrecognised alert payload")

    alert = payload.incident
    if payload.version == TEST_VERSION:
        return AlertResponse(status="ignored", reason="Test notification received")
    if (alert.state or "").lower() != "open":
        return AlertResponse(status="ignored", reason="Alert is not open")

    organisation = await db.get_one(Organisation, organisation_id)
    incident_id = await _insert_once(db, organisation, alert)
    if incident_id is None:
        existing_id = await db.scalar(
            select(Incident.id).where(
                Incident.organisation_id == organisation_id,
                Incident.external_incident_id == alert.incident_id,
            )
        )
        return AlertResponse(status="duplicate", incident_id=existing_id)

    incident = await db.get_one(Incident, incident_id)
    try:
        started = await start_if_connected(db, background_tasks, incident)
    except BudgetExceededError as exc:
        return await _skip(db, background_tasks, incident, exc.limit)

    logger.info("Incident %s created from an alert, started=%s", incident_id, started)
    return AlertResponse(
        status="accepted",
        incident_id=incident_id,
        reason=None if started else "No log source connected, upload logs to analyse",
    )
