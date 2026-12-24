# routers/ingest_settings.py
"""View and rotate the token that lets Cloud Monitoring send us alerts."""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Request
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from models.incident import IngestToken, Organisation
from models.management_schemas import (
    IngestSettingsResponse,
    RotateIngestTokenRequest,
    RotateIngestTokenResponse,
)
from routers.deps import OWNER_ONLY_RESPONSES, DbSession, OwnerId
from utils.auth import INGEST_TOKEN_GRACE, generate_ingest_token

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/management/ingest", tags=["ingest settings"])

INGEST_USERNAME = "incidentiq"


def _ingest_url() -> str:
    return f"{settings.public_base_url.rstrip('/')}/ingest/gcp/alert"


def _channel_command(raw_token: str) -> str:
    """The command that creates the customer's notification channel."""
    return (
        "gcloud beta monitoring channels create "
        '--display-name="IncidentIQ" '
        "--type=webhook_basicauth "
        f"--channel-labels=url={_ingest_url()},"
        f"username={INGEST_USERNAME},password={raw_token}"
    )


async def _active_token(
    db: AsyncSession, organisation_id: uuid.UUID
) -> IngestToken | None:
    result = await db.execute(
        select(IngestToken).where(
            IngestToken.organisation_id == organisation_id, IngestToken.is_active
        )
    )
    return result.scalar_one_or_none()


@router.get("", status_code=200)
async def get_ingest_settings(request: Request, db: DbSession) -> IngestSettingsResponse:
    """Where to send alerts, and which token is in use. Never the token itself."""
    token = await _active_token(db, uuid.UUID(request.state.organisation_id))
    return IngestSettingsResponse(
        ingest_url=_ingest_url(),
        username=INGEST_USERNAME,
        has_token=token is not None,
        token_prefix=token.token_prefix if token else None,
        created_at=token.created_at if token else None,
        last_used_at=token.last_used_at if token else None,
    )


@router.post("/token/rotate", status_code=201, responses=OWNER_ONLY_RESPONSES)
async def rotate_ingest_token(
    request: Request,
    db: DbSession,
    user_id: OwnerId,
    body: RotateIngestTokenRequest | None = None,
) -> RotateIngestTokenResponse:
    """Create a new token. It is returned once and never stored.

    The previous token keeps working for 24 hours, unless revoke_previous is
    set because it leaked.
    """
    organisation_id = uuid.UUID(request.state.organisation_id)
    revoke_previous = body is not None and body.revoke_previous

    # Two rotations at once would both try to add the one active token
    await db.execute(
        select(Organisation.id)
        .where(Organisation.id == organisation_id)
        .with_for_update(key_share=True)
    )

    now = datetime.now(timezone.utc)
    await db.execute(
        update(IngestToken)
        .where(IngestToken.organisation_id == organisation_id, IngestToken.is_active)
        .values(is_active=False, rotated_at=now)
    )
    if revoke_previous:
        # Also ends the grace period of tokens from earlier rotations
        await db.execute(
            update(IngestToken)
            .where(IngestToken.organisation_id == organisation_id)
            .values(rotated_at=now - INGEST_TOKEN_GRACE)
        )

    raw_token, token_hash, token_prefix = generate_ingest_token()
    token = IngestToken(
        organisation_id=organisation_id,
        token_hash=token_hash,
        token_prefix=token_prefix,
        created_at=now,
    )
    db.add(token)
    await db.flush()

    logger.info("User %s rotated the ingest token of %s", user_id, organisation_id)
    return RotateIngestTokenResponse(
        token=raw_token,
        token_prefix=token_prefix,
        created_at=now,
        previous_token_valid_until=None if revoke_previous else now + INGEST_TOKEN_GRACE,
        ingest_url=_ingest_url(),
        username=INGEST_USERNAME,
        gcloud_command=_channel_command(raw_token),
    )
