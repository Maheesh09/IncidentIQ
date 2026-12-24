# utils/log_sources.py
"""Which of an organisation's log sources an analysis uses."""
from __future__ import annotations

import logging
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.incident import LogSourceConfig

logger = logging.getLogger(__name__)


async def get_active_log_source(
    db: AsyncSession, organisation_id: uuid.UUID
) -> LogSourceConfig | None:
    """Return the organisation's most recently saved active log source.

    An organisation can have several. Until customers can choose one per
    incident, the last one they saved wins.
    """
    result = await db.execute(
        select(LogSourceConfig)
        .where(
            LogSourceConfig.organisation_id == organisation_id,
            LogSourceConfig.is_active == 1,
        )
        .order_by(
            func.coalesce(
                LogSourceConfig.updated_at, LogSourceConfig.created_at
            ).desc(),
            LogSourceConfig.id,
        )
        .limit(2)
    )
    sources = result.scalars().all()

    if len(sources) > 1:
        logger.warning(
            "Organisation %s has several active log sources, using %s (%s)",
            organisation_id,
            sources[0].id,
            sources[0].source_type,
        )
    return sources[0] if sources else None
