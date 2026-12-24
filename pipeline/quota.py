# pipeline/quota.py
"""Limits on how many analyses may start, to protect the Gemini budget."""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from models.incident import Incident, Organisation

logger = logging.getLogger(__name__)


class BudgetLimit(Enum):
    """The limit that stopped an analysis. The value is shown to customers."""

    MONTHLY = "Monthly analysis limit reached"
    GLOBAL = "IncidentIQ is busy, try again later"


@dataclass(frozen=True)
class BudgetDecision:
    exceeded: BudgetLimit | None = None

    @property
    def allowed(self) -> bool:
        return self.exceeded is None


class BudgetExceededError(Exception):
    def __init__(self, limit: BudgetLimit) -> None:
        super().__init__(limit.value)
        self.limit = limit


def month_start() -> datetime:
    """First moment of the current calendar month in UTC."""
    return datetime.now(timezone.utc).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )


async def _count_started_since(
    db: AsyncSession, since: datetime, organisation_id: uuid.UUID | None = None
) -> int:
    query = select(func.count()).where(Incident.started_at >= since.isoformat())
    if organisation_id is not None:
        query = query.where(Incident.organisation_id == organisation_id)
    return await db.scalar(query)


async def check_analysis_budget(
    db: AsyncSession, organisation_id: uuid.UUID
) -> BudgetDecision:
    """Decide whether one more analysis may start for this organisation.

    Locks the organisation row until the caller's transaction ends, so
    parallel requests of one organisation are counted one after the other.
    The global count is not locked: a few analyses may start above it.
    """
    # NO KEY UPDATE (key_share=True). A plain FOR UPDATE would deadlock with
    # another transaction that has just inserted an incident for this row.
    monthly_limit = await db.scalar(
        select(Organisation.monthly_analysis_limit)
        .where(Organisation.id == organisation_id)
        .with_for_update(key_share=True)
    )

    used = await _count_started_since(db, month_start(), organisation_id)
    if used >= monthly_limit:
        logger.warning(
            "Organisation %s used %d of %d analyses this month",
            organisation_id, used, monthly_limit,
        )
        return BudgetDecision(exceeded=BudgetLimit.MONTHLY)

    last_hour = datetime.now(timezone.utc) - timedelta(hours=1)
    if await _count_started_since(db, last_hour) >= settings.global_max_analyses_per_hour:
        # A log-based alert matches on GLOBAL_ANALYSIS_LIMIT (docs/alert-ingest.md)
        logger.error(
            "GLOBAL_ANALYSIS_LIMIT reached, analysis skipped for organisation %s",
            organisation_id,
        )
        return BudgetDecision(exceeded=BudgetLimit.GLOBAL)

    return BudgetDecision()


async def is_first_skip_this_month(
    db: AsyncSession, organisation_id: uuid.UUID
) -> bool:
    """True if no alert was skipped for the monthly limit yet this month.

    Call it after check_analysis_budget, whose lock keeps the answer exact.
    """
    skipped = await db.scalar(
        select(func.count()).where(
            Incident.organisation_id == organisation_id,
            Incident.status == "skipped",
            Incident.error_message == BudgetLimit.MONTHLY.value,
            Incident.created_at >= month_start().isoformat(),
        )
    )
    return skipped == 0
