# tools/gcp_connection.py
"""Check whether a tenant account can read logs in a customer's project."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from google.api_core import exceptions as google_exceptions
from google.auth.credentials import Credentials
from google.auth.exceptions import GoogleAuthError
from google.cloud.logging_v2.services.logging_service_v2 import LoggingServiceV2Client

from tools.connectors.gcp_logging import grant_command
from utils.gcp_iam import TenantAccountError, get_tenant_credentials

logger = logging.getLogger(__name__)

CHECK_TIMEOUT_SECONDS = 10
LOOKBACK = timedelta(hours=24)


@dataclass(frozen=True)
class ConnectionCheck:
    ok: bool
    sample_count: int | None = None
    code: str | None = None
    message: str | None = None
    fix: str | None = None


def _read_one_entry(
    credentials: Credentials, project_id: str, log_filter: str | None
) -> int:
    """Read at most one recent entry. Blocking, so it must run in a thread."""
    since = (datetime.now(timezone.utc) - LOOKBACK).isoformat()
    window = f'timestamp>="{since}"'

    with LoggingServiceV2Client(credentials=credentials) as client:
        pager = client.list_log_entries(
            request={
                "resource_names": [f"projects/{project_id}"],
                "filter": f"({log_filter}) {window}" if log_filter else window,
                "order_by": "timestamp desc",
                "page_size": 1,
            },
            retry=None,
            timeout=CHECK_TIMEOUT_SECONDS,
        )
        first_page = next(iter(pager.pages))
        return len(first_page.entries)


def _explain(
    exc: Exception, project_id: str, account_email: str
) -> ConnectionCheck | None:
    """Turn a Google error into something the customer can act on."""
    if isinstance(exc, google_exceptions.PermissionDenied):
        if exc.reason == "SERVICE_DISABLED":
            # Can also mean the API is off in our own tenants project.
            logger.error("Logging API disabled: %s", exc)
            return ConnectionCheck(
                ok=False,
                code="api_disabled",
                message=f"The Cloud Logging API is disabled in '{project_id}'.",
                fix=f"gcloud services enable logging.googleapis.com --project {project_id}",
            )
        return ConnectionCheck(
            ok=False,
            code="permission_denied",
            message=(
                f"{account_email} may not read logs in '{project_id}' yet. "
                "A new grant can take a few minutes to work."
            ),
            fix=grant_command(project_id, account_email),
        )
    if isinstance(exc, google_exceptions.NotFound):
        return ConnectionCheck(
            ok=False,
            code="project_not_found",
            message=f"Google Cloud has no project '{project_id}'.",
            fix="Use the project ID, not the project name or number.",
        )
    if isinstance(exc, google_exceptions.InvalidArgument):
        return ConnectionCheck(
            ok=False,
            code="invalid_filter",
            message="Google Cloud Logging did not accept the log filter.",
            fix="Try the same filter in the Logs Explorer first.",
        )
    if isinstance(
        exc,
        (google_exceptions.DeadlineExceeded, google_exceptions.ServiceUnavailable),
    ):
        return ConnectionCheck(
            ok=False,
            code="timeout",
            message="Google Cloud Logging did not answer in time.",
            fix="Try again in a minute, or use a narrower log filter.",
        )
    if isinstance(exc, (TenantAccountError, GoogleAuthError)):
        return ConnectionCheck(
            ok=False,
            code="sa_not_ready",
            message="Your IncidentIQ service account is not ready yet.",
            fix="Wait about a minute and try again.",
        )
    return None


async def check_log_access(
    account_email: str, project_id: str, log_filter: str | None
) -> ConnectionCheck:
    """Try to read one log entry the way an analysis would."""
    try:
        credentials = await get_tenant_credentials(account_email)
        count = await asyncio.to_thread(
            _read_one_entry, credentials, project_id, log_filter
        )
    except Exception as exc:
        result = _explain(exc, project_id, account_email)
        if result is None:
            raise
        logger.info("Log access check on %s: %s", project_id, result.code)
        return result
    return ConnectionCheck(ok=True, sample_count=count)
