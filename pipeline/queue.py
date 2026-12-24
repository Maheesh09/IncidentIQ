# pipeline/queue.py
"""Hand an analysis over to whatever runs it.

With TASKS_QUEUE set, Cloud Tasks calls the worker service, which survives
deploys and is retried. Without it, for example on a laptop, the analysis runs
in this process after the response.
"""
from __future__ import annotations

import base64
import json

from fastapi import BackgroundTasks

from config import settings
from pipeline.jobs import run_analysis
from utils.google_api import GoogleApiError, call_google
from utils.log_uploads import save_logs

TASKS_API = "https://cloudtasks.googleapis.com/v2"

# How long Cloud Tasks waits for the worker's answer. 30 minutes is the maximum.
DISPATCH_DEADLINE = "1800s"


class QueueUnavailableError(Exception):
    """The analysis could not be queued."""


async def _create_task(incident_id: str, logs_object: str | None) -> None:
    worker_url = settings.worker_url.rstrip("/")
    body = json.dumps({"incident_id": incident_id, "logs_object": logs_object})
    await call_google(
        "POST",
        f"{TASKS_API}/{settings.tasks_queue}/tasks",
        json={
            "task": {
                "dispatchDeadline": DISPATCH_DEADLINE,
                "httpRequest": {
                    "httpMethod": "POST",
                    "url": f"{worker_url}/internal/tasks/run-analysis",
                    "headers": {"Content-Type": "application/json"},
                    "body": base64.b64encode(body.encode()).decode(),
                    "oidcToken": {
                        "serviceAccountEmail": settings.tasks_invoker_sa,
                        "audience": worker_url,
                    },
                },
            }
        },
    )


async def enqueue_analysis(
    background_tasks: BackgroundTasks,
    organisation_id: str,
    incident_id: str,
    raw_logs: str = "",
) -> None:
    """Queue the analysis of an incident that is already committed.

    Commit first: the worker can start before this function returns, and it
    reads the incident from the database.

    Raises:
        QueueUnavailableError: If the logs or the task could not be stored.
    """
    if not settings.tasks_queue:
        background_tasks.add_task(run_analysis, incident_id, raw_logs=raw_logs)
        return

    try:
        logs_object = (
            await save_logs(organisation_id, incident_id, raw_logs) if raw_logs else None
        )
        await _create_task(incident_id, logs_object)
    except GoogleApiError as exc:
        raise QueueUnavailableError(str(exc)) from exc
