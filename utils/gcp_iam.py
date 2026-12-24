# utils/gcp_iam.py
"""One Google service account per organisation, and short-lived access to it.

Customers grant their tenant account read access in their own project. We never
hold a key for it: the runtime account asks Google for a token that expires.
docs/infra.md lists the permissions the runtime account needs.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid

import google.auth
from google.auth import impersonated_credentials
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession, Request
from requests import RequestException, Response

from config import settings
from database import AsyncSessionLocal
from models.incident import Organisation

logger = logging.getLogger(__name__)

IAM_API = "https://iam.googleapis.com/v1"
CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
LOGGING_READ_SCOPE = "https://www.googleapis.com/auth/logging.read"
TOKEN_CREATOR_ROLE = "roles/iam.serviceAccountTokenCreator"

TOKEN_LIFETIME_SECONDS = 3600
REQUEST_TIMEOUT_SECONDS = 10
MAX_POLICY_ATTEMPTS = 5

# 404: a new account is not visible everywhere yet.
# 409: someone else changed the policy since we read it.
RETRYABLE_POLICY_STATUSES = {404, 409}


class TenantAccountError(Exception):
    """A tenant service account could not be created or used."""


def _account_id(organisation_id: uuid.UUID) -> str:
    """Build the account ID. Google allows 6 to 30 characters, a UUID has 36."""
    return f"t-{organisation_id.hex[:28]}"


def _open_session() -> tuple[AuthorizedSession, str]:
    """Return an authorised session and the runtime account's email."""
    credentials, _ = google.auth.default(scopes=[CLOUD_PLATFORM_SCOPE])
    # On Cloud Run the email reads "default" until the first refresh.
    credentials.refresh(Request())
    email = getattr(credentials, "service_account_email", None)
    if not email or email == "default":
        raise TenantAccountError(
            "The application must run as a service account to manage tenant accounts"
        )
    return AuthorizedSession(credentials), email


def _check(response: Response, action: str) -> dict:
    if not response.ok:
        raise TenantAccountError(
            f"Could not {action}: HTTP {response.status_code} {response.text}"
        )
    return response.json()


def _create_account(
    session: AuthorizedSession, project_id: str, organisation_id: uuid.UUID
) -> str:
    """Create the tenant account, or find it if it already exists."""
    account_id = _account_id(organisation_id)
    response = session.post(
        f"{IAM_API}/projects/{project_id}/serviceAccounts",
        json={
            "accountId": account_id,
            "serviceAccount": {
                "displayName": "IncidentIQ tenant",
                "description": f"IncidentIQ organisation {organisation_id}",
            },
        },
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    if response.status_code == 409:
        return f"{account_id}@{project_id}.iam.gserviceaccount.com"
    return _check(response, "create the tenant service account")["email"]


def _add_member(policy: dict, role: str, member: str) -> bool:
    """Add member to role in place. Return False if it was already there."""
    bindings = policy.setdefault("bindings", [])
    for binding in bindings:
        if binding["role"] == role and "condition" not in binding:
            if member in binding["members"]:
                return False
            binding["members"].append(member)
            return True
    bindings.append({"role": role, "members": [member]})
    return True


def _allow_impersonation(
    session: AuthorizedSession, account_email: str, runtime_email: str
) -> None:
    """Let the runtime account mint tokens for this one tenant account.

    The policy carries an etag, so Google rejects our write if the policy
    changed since we read it. We then read it again and retry.
    """
    resource = f"{IAM_API}/projects/-/serviceAccounts/{account_email}"
    member = f"serviceAccount:{runtime_email}"

    for attempt in range(MAX_POLICY_ATTEMPTS):
        if attempt > 0:
            time.sleep(2 ** (attempt - 1))

        response = session.post(
            f"{resource}:getIamPolicy",
            params={"options.requestedPolicyVersion": 3},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        if response.status_code in RETRYABLE_POLICY_STATUSES:
            continue
        policy = _check(response, "read the tenant account policy")

        if not _add_member(policy, TOKEN_CREATOR_ROLE, member):
            return

        response = session.post(
            f"{resource}:setIamPolicy",
            json={"policy": policy},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        if response.status_code in RETRYABLE_POLICY_STATUSES:
            continue
        _check(response, "update the tenant account policy")
        return

    raise TenantAccountError("The tenant account policy could not be updated in time")


def _provision(project_id: str, organisation_id: uuid.UUID) -> str:
    try:
        session, runtime_email = _open_session()
        with session:
            account_email = _create_account(session, project_id, organisation_id)
            _allow_impersonation(session, account_email, runtime_email)
    except (GoogleAuthError, RequestException) as exc:
        raise TenantAccountError(f"Google IAM is not reachable: {exc}") from exc
    return account_email


async def ensure_tenant_service_account(organisation: Organisation) -> str:
    """Return the organisation's service account email, creating it if needed.

    Safe to call repeatedly. Sets the email on the organisation; the caller
    commits. Customers may have to wait about a minute before Google lets them
    grant roles to a new account.

    Raises:
        TenantAccountError: If the account cannot be created.
    """
    if organisation.gcp_service_account_email:
        return organisation.gcp_service_account_email

    project_id = settings.tenant_sa_project_id
    if not project_id:
        raise TenantAccountError("TENANT_SA_PROJECT_ID is not set")

    email = await asyncio.to_thread(_provision, project_id, organisation.id)
    organisation.gcp_service_account_email = email
    logger.info("Tenant service account ready for organisation %s", organisation.id)
    return email


async def provision_tenant_account(organisation_id: uuid.UUID) -> None:
    """Background task: create the account ahead of time, best effort.

    A failure is only logged, because the account is created on demand when
    the customer opens the connection page.
    """
    try:
        async with AsyncSessionLocal() as db:
            organisation = await db.get(Organisation, organisation_id)
            if organisation is None:
                return
            await ensure_tenant_service_account(organisation)
            await db.commit()
    except Exception:
        logger.exception(
            "Tenant service account not ready for organisation %s", organisation_id
        )


def _impersonate(account_email: str) -> impersonated_credentials.Credentials:
    try:
        source, _ = google.auth.default(scopes=[CLOUD_PLATFORM_SCOPE])
        credentials = impersonated_credentials.Credentials(
            source_credentials=source,
            target_principal=account_email,
            target_scopes=[LOGGING_READ_SCOPE],
            lifetime=TOKEN_LIFETIME_SECONDS,
        )
        credentials.refresh(Request())
    except GoogleAuthError as exc:
        raise TenantAccountError(f"Could not act as {account_email}: {exc}") from exc
    return credentials


async def get_tenant_credentials(
    account_email: str,
) -> impersonated_credentials.Credentials:
    """Return credentials that can only read logs, valid for up to an hour.

    Raises:
        TenantAccountError: If Google refuses to issue a token.
    """
    return await asyncio.to_thread(_impersonate, account_email)
