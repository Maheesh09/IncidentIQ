"""One analysis from the queue to the saved report, with only Gemini replaced."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agents import log_analysis, report, synthesis, triage
from models.incident import AgentRun, Incident, Organisation, RCAReport
from pipeline import jobs, runner
from pipeline.jobs import RetryAnalysisError, run_analysis
from tests.factories import create_incident
from tests.test_agents.conftest import FakeLLM, fake_llm  # noqa: F401

LOGS = "2026-01-01T09:45:00 ERROR pool exhausted"
HYPOTHESIS = {
    "rank": 1,
    "confidence": 0.9,
    "root_cause": "Pool too small",
    "evidence": [],
    "reasoning": "",
}


@pytest.fixture
def real_pipeline(monkeypatch: pytest.MonkeyPatch, run_pipeline: AsyncMock) -> None:
    """Undo the automatic replacement of run_pipeline."""
    monkeypatch.setattr(jobs, "run_pipeline", runner.run_pipeline)


@pytest.fixture
def gemini(fake_llm: FakeLLM) -> None:  # noqa: F811
    fake_llm(triage, {"severity": "high", "incident_type": "config"})
    fake_llm(log_analysis, {"log_summary": "The pool is exhausted"})
    fake_llm(synthesis, {"hypotheses": [HYPOTHESIS]})
    fake_llm(report, {"summary": "Pool too small", "root_causes": [HYPOTHESIS]})


@pytest.fixture
async def queued(db: AsyncSession, org: Organisation) -> Incident:
    return await create_incident(db, org, status="queued")


async def _agent_runs(db: AsyncSession) -> dict[str, str]:
    runs = (await db.execute(select(AgentRun))).scalars().all()
    assert len(runs) == len({run.agent_type for run in runs})
    return {run.agent_type: run.status for run in runs}


async def test_a_queued_incident_ends_with_a_report(
    db: AsyncSession, queued: Incident, real_pipeline: None, gemini: None
) -> None:
    await run_analysis(queued.id, raw_logs=LOGS)

    await db.refresh(queued)
    saved = (await db.execute(select(RCAReport))).scalar_one()
    assert (queued.status, queued.severity) == ("completed", "high")
    assert queued.analysis_duration_seconds is not None
    assert saved.summary == "Pool too small"
    assert saved.organisation_id == queued.organisation_id
    assert saved.raw_report["notes"] == [
        "Deployments were not checked: GitHub not connected for acme"
    ]
    assert set((await _agent_runs(db)).values()) == {"completed"}


async def test_a_failed_delivery_does_not_change_the_result(
    db: AsyncSession,
    queued: Incident,
    real_pipeline: None,
    gemini: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broken = AsyncMock(side_effect=ConnectionError("webhook is down"))
    monkeypatch.setattr(runner, "_deliver_webhook_for_org", broken)

    await run_analysis(queued.id, raw_logs=LOGS)

    await db.refresh(queued)
    broken.assert_awaited_once()
    assert queued.status == "completed"


async def test_a_second_attempt_replaces_the_records_of_the_first(
    db: AsyncSession,
    queued: Incident,
    real_pipeline: None,
    gemini: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with monkeypatch.context() as first_attempt:
        first_attempt.setattr(
            runner, "_persist_results", AsyncMock(side_effect=ConnectionError("db"))
        )
        with pytest.raises(RetryAnalysisError):
            await run_analysis(queued.id, raw_logs=LOGS, is_last_attempt=False)

    await run_analysis(queued.id, raw_logs=LOGS)

    await db.refresh(queued)
    assert queued.status == "completed"
    assert len(await _agent_runs(db)) == 5


async def test_without_logs_the_incident_fails_with_a_reason(
    db: AsyncSession, queued: Incident, real_pipeline: None
) -> None:
    await run_analysis(queued.id)

    await db.refresh(queued)
    assert queued.status == "failed"
    assert queued.error_message.startswith("No logs available")
