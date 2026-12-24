# routers/log_sources.py
"""Connect an organisation's logs: connection info, access test and saving."""
from __future__ import annotations

import logging
import uuid
from dataclasses import asdict
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.incident import LogSourceConfig, Organisation
from models.management_schemas import (
    GcpConnectionInfoResponse,
    LogSourceRequest,
    LogSourceResponse,
    LogSourceTestRequest,
    LogSourceTestResponse,
)
from routers.deps import OWNER_ONLY_RESPONSES, DbSession, OwnerId
from tools.connectors.gcp_logging import LOG_VIEWER_ROLE, grant_command
from tools.gcp_connection import check_log_access
from utils.gcp_iam import TenantAccountError, ensure_tenant_service_account
from utils.rate_limit import RateLimiter
from utils.secret_manager import store_secret

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/management", tags=["log sources"])

MANUAL_SOURCE_SENTINEL = "manual-no-credentials"  # nosec B105

REQUIRED_CREDENTIALS = {
    "gcp": {"project_id", "service_account_key"},
    "aws": {"access_key_id", "secret_access_key", "region"},
    "datadog": {"api_key", "app_key"},
    "manual": set(),
}

SERVICE_ACCOUNT_RESPONSES = {
    503: {"description": "The service account could not be created, try again"}
}

test_limiter = RateLimiter(max_calls=10, period_seconds=60)


async def _tenant_account(db: AsyncSession, organisation_id: uuid.UUID) -> str:
    """Return the organisation's service account email, creating it if needed."""
    organisation = await db.get_one(Organisation, organisation_id)
    try:
        return await ensure_tenant_service_account(organisation)
    except TenantAccountError as exc:
        logger.exception("No service account for organisation %s", organisation_id)
        raise HTTPException(
            status_code=503,
            detail="Your service account could not be prepared. Try again in a minute.",
        ) from exc


def _terraform_snippet(account_email: str) -> str:
    return (
        'resource "google_project_iam_member" "incidentiq_log_viewer" {\n'
        '  project = "<PROJECT_ID>"\n'
        f'  role    = "{LOG_VIEWER_ROLE}"\n'
        f'  member  = "serviceAccount:{account_email}"\n'
        "}\n"
    )


@router.get(
    "/gcp/connection-info",
    status_code=200,
    responses={**OWNER_ONLY_RESPONSES, **SERVICE_ACCOUNT_RESPONSES},
)
async def get_gcp_connection_info(
    request: Request, db: DbSession, _user_id: OwnerId
) -> GcpConnectionInfoResponse:
    """Return the account to grant access to, and ready-made ways to do it."""
    email = await _tenant_account(db, uuid.UUID(request.state.organisation_id))
    return GcpConnectionInfoResponse(
        service_account_email=email,
        role=LOG_VIEWER_ROLE,
        gcloud_command=grant_command("<PROJECT_ID>", email),
        terraform_snippet=_terraform_snippet(email),
    )


@router.post(
    "/log-source/test",
    status_code=200,
    response_model_exclude_none=True,
    responses={
        **OWNER_ONLY_RESPONSES,
        **SERVICE_ACCOUNT_RESPONSES,
        429: {"description": "Too many tests, wait a minute"},
    },
)
async def check_log_source(
    request: Request, body: LogSourceTestRequest, db: DbSession, _user_id: OwnerId
) -> LogSourceTestResponse:
    """Try to read one log entry from the project.

    The account always comes from the caller's own organisation, never from
    the request, so a tenant cannot test with somebody else's access.
    """
    organisation_id = request.state.organisation_id
    if not test_limiter.allow(organisation_id):
        raise HTTPException(
            status_code=429,
            detail="Too many connection tests. Wait a minute and try again.",
            headers={"Retry-After": "60"},
        )

    email = await _tenant_account(db, uuid.UUID(organisation_id))
    result = await check_log_access(email, body.target_project_id, body.log_filter)
    return LogSourceTestResponse(**asdict(result))


def _check_credentials(body: LogSourceRequest) -> None:
    missing = REQUIRED_CREDENTIALS[body.source_type] - set(body.credentials or {})
    if missing:
        raise HTTPException(
            status_code=400,
            detail=(
                f"{body.source_type} credentials are missing: "
                f"{', '.join(sorted(missing))}"
            ),
        )


async def _find_or_add_source(
    db: AsyncSession, organisation_id: uuid.UUID, body: LogSourceRequest
) -> LogSourceConfig:
    """Return the row this request saves to.

    Saving the same type (and project, for impersonation) again replaces it.
    """
    result = await db.execute(
        select(LogSourceConfig)
        .where(
            LogSourceConfig.organisation_id == organisation_id,
            LogSourceConfig.source_type == body.source_type,
            LogSourceConfig.auth_mode == body.auth_mode,
            LogSourceConfig.target_project_id.is_not_distinct_from(
                body.target_project_id
            ),
        )
        .limit(1)
    )
    source = result.scalar_one_or_none()
    now = datetime.now(timezone.utc).isoformat()

    if source is not None:
        source.updated_at = now
        return source

    source = LogSourceConfig(
        organisation_id=organisation_id,
        source_type=body.source_type,
        auth_mode=body.auth_mode,
        target_project_id=body.target_project_id,
        created_at=now,
    )
    db.add(source)
    return source


def _secret_name(source: LogSourceConfig) -> str | None:
    """Where the source keeps its credentials.

    The source type is part of the name, so two sources never overwrite each
    other. Older rows keep the name they already have.
    """
    if source.auth_mode == "impersonation":
        return None
    if source.source_type == "manual":
        return MANUAL_SOURCE_SENTINEL
    return (
        source.secret_name
        or f"org-{source.organisation_id}-log-source-{source.source_type}"
    )


@router.post(
    "/log-source",
    status_code=200,
    responses={
        **OWNER_ONLY_RESPONSES,
        **SERVICE_ACCOUNT_RESPONSES,
        400: {"description": "Credentials are missing required fields"},
    },
)
async def configure_log_source(
    request: Request, body: LogSourceRequest, db: DbSession, _user_id: OwnerId
) -> LogSourceResponse:
    """Save where the organisation's logs come from.

    Impersonation stores no credentials at all. In key mode they go to Secret
    Manager and only the secret's name is stored in the database.
    """
    organisation_id = uuid.UUID(request.state.organisation_id)
    keyless = body.auth_mode == "impersonation"

    if keyless:
        await _tenant_account(db, organisation_id)
    else:
        _check_credentials(body)

    metadata = dict(body.config_metadata or {})
    if body.log_filter:
        metadata["log_filter"] = body.log_filter

    source = await _find_or_add_source(db, organisation_id, body)
    source.secret_name = _secret_name(source)
    source.config_metadata = metadata or None
    source.is_active = 1

    # The secret cannot be rolled back, so database errors must surface first.
    await db.flush()
    if not keyless and body.source_type != "manual":
        await store_secret(
            secret_name=source.secret_name, secret_value=body.credentials
        )

    logger.info(
        "Log source saved for organisation %s: %s (%s)",
        organisation_id, source.source_type, source.auth_mode,
    )
    return LogSourceResponse(
        organisation_id=str(organisation_id),
        source_type=source.source_type,
        auth_mode=source.auth_mode,
        deprecated=source.source_type == "gcp" and not keyless,
        target_project_id=source.target_project_id,
        secret_name=source.secret_name,
        message=f"Log source '{source.source_type}' configured successfully",
    )
