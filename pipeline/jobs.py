# pipeline/jobs.py
"""Run one queued analysis from start to end, exactly once.

    queued -> processing -> completed | failed
       ^          |
       +----------+  an unexpected error, if another attempt is allowed

Every change checks the current status in the same statement, so two workers
with the same incident cannot both act on it.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, or_, update

from database import AsyncSessionLocal
from models.incident import Incident
from pipeline.runner import run_pipeline
from utils.log_uploads import load_logs

logger = logging.getLogger(__name__)

# The worker's requests end after 30 minutes, so nothing runs longer than this
MAX_PROCESSING_TIME = timedelta(minutes=45)
MAX_QUEUED_TIME = timedelta(hours=6)

INTERNAL_ERROR = (
    "The analysis stopped because of an internal error. "
    "Create the incident again to repeat it."
)
STUCK_ERROR = "The analysis did not finish in time. Create the incident again to repeat it."


class RetryAnalysisError(Exception):
    """The analysis failed, and the incident waits for another attempt."""


async def _claim(incident_id: str) -> Incident | None:
    """Take the incident, or return None if somebody else already did."""
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            update(Incident)
            .where(Incident.id == incident_id, Incident.status == "queued")
            .values(status="processing", started_at=datetime.now(timezone.utc))
            .returning(Incident)
        )
        incident = result.scalar_one_or_none()
        await db.commit()
    return incident


async def _leave_processing(incident_id: str, **values: object) -> None:
    """Change an incident that is still processing. A finished one stays as it is."""
    async with AsyncSessionLocal() as db:
        await db.execute(
            update(Incident)
            .where(Incident.id == incident_id, Incident.status == "processing")
            .values(**values)
        )
        await db.commit()


async def run_analysis(
    incident_id: str,
    *,
    raw_logs: str = "",
    logs_object: str | None = None,
    is_last_attempt: bool = True,
) -> None:
    """Analyse a queued incident. A repeated delivery does nothing.

    Raises:
        RetryAnalysisError: If it failed and is_last_attempt is False.
    """
    incident = await _claim(incident_id)
    if incident is None:
        logger.info("Incident %s is not queued, nothing to do", incident_id)
        return

    try:
        if logs_object:
            raw_logs = await load_logs(logs_object)
        await run_pipeline(
            incident_id=incident.id,
            description=incident.description,
            raw_logs=raw_logs,
            github_repo_url=incident.github_repo_url,
            reported_at=incident.reported_at.isoformat(),
            organisation_id=str(incident.organisation_id),
            affected_services=incident.affected_services,
        )
    except Exception as exc:
        logger.exception("Analysis of incident %s failed", incident_id)
        if is_last_attempt:
            await _leave_processing(
                incident_id,
                status="failed",
                error_message=INTERNAL_ERROR,
                completed_at=datetime.now(timezone.utc),
            )
            return
        await _leave_processing(incident_id, status="queued")
        raise RetryAnalysisError(incident_id) from exc


async def fail_stuck_incidents() -> int:
    """Mark incidents failed whose worker disappeared. Return how many."""
    now = datetime.now(timezone.utc)
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            update(Incident)
            .where(
                or_(
                    and_(
                        Incident.status == "processing",
                        Incident.started_at < now - MAX_PROCESSING_TIME,
                    ),
                    and_(
                        Incident.status == "queued",
                        Incident.started_at < now - MAX_QUEUED_TIME,
                    ),
                )
            )
            .values(status="failed", error_message=STUCK_ERROR, completed_at=now)
        )
        await db.commit()

    if result.rowcount:
        logger.warning("Marked %d stuck incidents as failed", result.rowcount)
    return result.rowcount
