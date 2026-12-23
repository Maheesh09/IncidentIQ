from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from models.incident import Feedback, Organisation
from pipeline.calibration import MAX_FEEDBACK_EXAMPLES, fetch_calibration_context
from tests.factories import create_incident


async def _add_feedback(
    db: AsyncSession, org: Organisation, cause: str, verdict: str, day: int = 1
) -> None:
    incident = await create_incident(db, org, status="completed", severity="high")
    db.add(
        Feedback(
            incident_id=incident.id,
            hypothesis_rank=1,
            verdict=verdict,
            actual_cause=cause,
            submitted_at=datetime(2026, 1, day, tzinfo=timezone.utc),
        )
    )
    await db.commit()


async def test_no_organisation_or_no_feedback_gives_no_context(
    db: AsyncSession, org: Organisation
) -> None:
    assert await fetch_calibration_context(db, None, None, None) == ""
    assert await fetch_calibration_context(db, str(org.id), None, None) == ""


async def test_only_rejected_hypotheses_are_used(
    db: AsyncSession, org: Organisation
) -> None:
    await _add_feedback(db, org, "expired certificate", "rejected")
    await _add_feedback(db, org, "was right anyway", "confirmed")

    context = await fetch_calibration_context(db, str(org.id), None, None)

    assert "Actual root cause: expired certificate" in context
    assert "severity: high" in context
    assert "was right anyway" not in context


async def test_only_the_newest_examples_are_used(
    db: AsyncSession, org: Organisation
) -> None:
    for day in range(1, MAX_FEEDBACK_EXAMPLES + 2):
        await _add_feedback(db, org, f"cause-{day}", "rejected", day)

    context = await fetch_calibration_context(db, str(org.id), None, None)

    assert context.count("Actual root cause") == MAX_FEEDBACK_EXAMPLES
    assert "cause-1\n" not in context
