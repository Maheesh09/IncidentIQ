# routers/internal.py
"""Endpoints of the worker service, called by Cloud Tasks and Cloud Scheduler.

Only mounted when APP_ROLE=worker. That service is private: Cloud Run checks
the caller's identity before a request gets here (docs/analysis-worker.md).
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Response
from pydantic import BaseModel, Field

from config import settings
from pipeline.jobs import RetryAnalysisError, fail_stuck_incidents, run_analysis

router = APIRouter(prefix="/internal/tasks", tags=["internal"])


class RunAnalysisRequest(BaseModel):
    incident_id: str = Field(..., pattern=r"^INC-[0-9]{8}-[0-9A-F]{8}$")
    logs_object: str | None = None


class FailStuckResponse(BaseModel):
    failed: int


@router.post(
    "/run-analysis",
    status_code=204,
    responses={503: {"description": "The analysis failed, Cloud Tasks tries again"}},
)
async def run_queued_analysis(
    body: RunAnalysisRequest,
    retry_count: Annotated[int, Header(alias="X-CloudTasks-TaskRetryCount")] = 0,
) -> Response:
    """Run the analysis and answer when it is done.

    Cloud Tasks repeats the request for every answer that is not 2xx, so an
    incident that cannot be analysed is still answered with success.
    """
    try:
        await run_analysis(
            body.incident_id,
            logs_object=body.logs_object,
            is_last_attempt=retry_count + 1 >= settings.tasks_max_attempts,
        )
    except RetryAnalysisError as exc:
        raise HTTPException(status_code=503, detail="Try again") from exc
    return Response(status_code=204)


@router.post("/fail-stuck", status_code=200)
async def fail_stuck() -> FailStuckResponse:
    return FailStuckResponse(failed=await fail_stuck_incidents())
