# pipeline/limit_notice.py
from __future__ import annotations

import asyncio
import logging
import uuid

from sqlalchemy import select

from database import AsyncSessionLocal
from models.incident import NotificationConfig, Organisation
from pipeline.quota import month_start
from utils.pagerduty import send_pagerduty_warning
from utils.slack import send_slack_text

logger = logging.getLogger(__name__)


async def notify_monthly_limit(organisation_id: uuid.UUID) -> None:
    """Background task: tell the customer that alerts are no longer analysed.

    Uses the channels that already receive their RCA reports. Never raises.
    """
    try:
        async with AsyncSessionLocal() as db:
            organisation = await db.get_one(Organisation, organisation_id)
            result = await db.execute(
                select(NotificationConfig).where(
                    NotificationConfig.organisation_id == organisation_id,
                    NotificationConfig.is_active == 1,
                )
            )
            configs = result.scalars().all()

        text = (
            f"IncidentIQ: {organisation.name} has used all "
            f"{organisation.monthly_analysis_limit} analyses for this month. "
            "New alerts are recorded but not analysed until next month."
        )
        dedup_key = f"incidentiq-limit-{organisation_id}-{month_start():%Y-%m}"

        sends = [
            send_slack_text(config.secret_name, text, config.config_metadata)
            if config.notification_type == "slack"
            else send_pagerduty_warning(config.secret_name, text, dedup_key)
            for config in configs
        ]
        await asyncio.gather(*sends)
    except Exception:
        logger.exception("Limit notice failed for organisation %s", organisation_id)
