# pipeline/launcher.py
"""The one place that starts an analysis."""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

from fastapi import BackgroundTasks
from sqlalchemy.ext.asyncio import AsyncSession

from models.incident import Incident
from pipeline.queue import QueueUnavailableError, enqueue_analysis
from pipeline.quota import BudgetExceededError, check_analysis_budget
from utils.log_sources import get_active_log_source

logger = logging.getLogger(__name__)


def new_incident_id() -> str:
    """Build a readable id like INC-20260718-A3F9C12B."""
    date = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"INC-{date}-{uuid.uuid4().hex[:8].upper()}"


async def start_analysis(
    db: AsyncSession,
    background_tasks: BackgroundTasks,
    incident: Incident,
    raw_logs: str = "",
) -> None:
    """Queue the analysis of an incident. Commits the caller's transaction.

    Raises:
        BudgetExceededError: If no analysis may start. Nothing has changed.
        QueueUnavailableError: If it could not be queued. The incident is failed.
    """
    decision = await check_analysis_budget(db, incident.organisation_id)
    if decision.exceeded is not None:
        raise BudgetExceededError(decision.exceeded)

    # Set now, so analyses that wait in the queue count towards the budget
    incident.started_at = datetime.now(timezone.utc)
    incident.status = "queued"
    await db.commit()

    try:
        await enqueue_analysis(
            background_tasks, str(incident.organisation_id), incident.id, raw_logs
        )
    except QueueUnavailableError:
        logger.exception("Incident %s could not be queued", incident.id)
        incident.status = "failed"
        incident.started_at = None
        incident.error_message = (
            "The analysis could not be started. Create the incident again."
        )
        await db.commit()
        raise


async def start_if_connected(
    db: AsyncSession, background_tasks: BackgroundTasks, incident: Incident
) -> bool:
    """Start the analysis if the organisation has a log source to read from.

    Returns:
        False if the incident has to wait for a manual log upload.

    Raises:
        BudgetExceededError: If no analysis may start right now.
        QueueUnavailableError: If it could not be queued.
    """
    log_source = await get_active_log_source(db, incident.organisation_id)
    if log_source is None or log_source.source_type == "manual":
        return False
    await start_analysis(db, background_tasks, incident)
    return True
