# pipeline/launcher.py
"""The one place that starts an analysis."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import BackgroundTasks
from sqlalchemy.ext.asyncio import AsyncSession

from models.incident import Incident
from pipeline.quota import BudgetExceededError, check_analysis_budget
from pipeline.runner import run_pipeline
from utils.log_sources import get_active_log_source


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
    """Mark the incident as processing and run the pipeline after the response.

    Raises BudgetExceededError, and changes nothing, if no analysis may start.

    ORDERING INVARIANT: run_pipeline opens its own session and reads this
    incident by ID. That read only succeeds because FastAPI (>=0.106) runs the
    get_db dependency's commit BEFORE background tasks execute. Do not move the
    commit, and do not replace BackgroundTasks with an out-of-process queue
    without reading the note in run_pipeline's docstring first.
    """
    decision = await check_analysis_budget(db, incident.organisation_id)
    if decision.exceeded is not None:
        raise BudgetExceededError(decision.exceeded)

    incident.status = "processing"
    incident.started_at = datetime.now(timezone.utc)

    background_tasks.add_task(
        run_pipeline,
        incident_id=incident.id,
        description=incident.description,
        raw_logs=raw_logs,
        github_repo_url=incident.github_repo_url,
        reported_at=incident.reported_at.isoformat(),
        organisation_id=str(incident.organisation_id),
        affected_services=incident.affected_services,
    )


async def start_if_connected(
    db: AsyncSession, background_tasks: BackgroundTasks, incident: Incident
) -> bool:
    """Start the analysis if the organisation has a log source to read from.

    Returns:
        False if the incident has to wait for a manual log upload.

    Raises:
        BudgetExceededError: If no analysis may start right now.
    """
    log_source = await get_active_log_source(db, incident.organisation_id)
    if log_source is None or log_source.source_type == "manual":
        return False
    await start_analysis(db, background_tasks, incident)
    return True
