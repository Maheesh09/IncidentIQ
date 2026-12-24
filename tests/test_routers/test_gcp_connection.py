"""Connecting a GCP project: connection info, access test and saving."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from google.api_core import exceptions as google_exceptions
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.incident import LogSourceConfig, Organisation
from routers import log_sources
from tests.factories import bearer, create_org, create_user
from tools import gcp_connection
from utils.gcp_iam import TenantAccountError
from utils.rate_limit import RateLimiter

ACCOUNT = "t-acme@tenants.iam.gserviceaccount.com"
KEYLESS = {
    "source_type": "gcp_logging",
    "auth_mode": "impersonation",
    "target_project_id": "acme-prod",
}


@pytest.fixture(autouse=True)
async def tenant_account(
    db: AsyncSession, org: Organisation, monkeypatch: pytest.MonkeyPatch
) -> None:
    org.gcp_service_account_email = ACCOUNT
    await db.commit()
    monkeypatch.setattr(log_sources, "test_limiter", RateLimiter(10, 60))


@pytest.fixture
def read_one_entry(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Replace the Google calls behind the access test."""
    fake = MagicMock(return_value=1)
    monkeypatch.setattr(gcp_connection, "_read_one_entry", fake)
    monkeypatch.setattr(gcp_connection, "get_tenant_credentials", AsyncMock())
    return fake


async def _test_access(client: httpx.AsyncClient, headers: dict) -> httpx.Response:
    return await client.post(
        "/management/log-source/test",
        headers=headers,
        json={"target_project_id": "acme-prod"},
    )


async def test_connection_info_contains_ready_to_run_commands(
    client: httpx.AsyncClient, owner: dict
) -> None:
    response = await client.get("/management/gcp/connection-info", headers=owner)

    body = response.json()
    assert response.status_code == 200
    assert body["service_account_email"] == ACCOUNT
    assert body["role"] == "roles/logging.viewer"
    assert body["gcloud_command"] == (
        "gcloud projects add-iam-policy-binding <PROJECT_ID> "
        f"--member=serviceAccount:{ACCOUNT} --role=roles/logging.viewer"
    )
    assert ACCOUNT in body["terraform_snippet"]


async def test_connection_info_is_503_when_google_iam_fails(
    client: httpx.AsyncClient, owner: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        log_sources,
        "ensure_tenant_service_account",
        AsyncMock(side_effect=TenantAccountError("internal detail")),
    )

    response = await client.get("/management/gcp/connection-info", headers=owner)

    assert response.status_code == 503
    assert "internal detail" not in response.text


async def test_successful_access_test(
    client: httpx.AsyncClient, owner: dict, read_one_entry: MagicMock
) -> None:
    response = await _test_access(client, owner)

    assert response.json() == {"ok": True, "sample_count": 1}


@pytest.mark.parametrize(
    ("error", "code", "fix"),
    [
        (
            google_exceptions.PermissionDenied("no"),
            "permission_denied",
            "gcloud projects add-iam-policy-binding acme-prod "
            f"--member=serviceAccount:{ACCOUNT} --role=roles/logging.viewer",
        ),
        (
            google_exceptions.PermissionDenied(
                "off", error_info=MagicMock(reason="SERVICE_DISABLED")
            ),
            "api_disabled",
            "gcloud services enable logging.googleapis.com --project acme-prod",
        ),
        (google_exceptions.NotFound("?"), "project_not_found", "project ID"),
        (google_exceptions.InvalidArgument("?"), "invalid_filter", "Logs Explorer"),
        (google_exceptions.DeadlineExceeded("?"), "timeout", "Try again"),
        (TenantAccountError("?"), "sa_not_ready", "Wait about a minute"),
    ],
)
async def test_failures_come_with_a_code_and_a_fix(
    client: httpx.AsyncClient,
    owner: dict,
    read_one_entry: MagicMock,
    error: Exception,
    code: str,
    fix: str,
) -> None:
    read_one_entry.side_effect = error

    response = await _test_access(client, owner)

    body = response.json()
    assert response.status_code == 200
    assert body["ok"] is False
    assert body["code"] == code
    assert fix in body["fix"]


async def test_access_test_uses_the_callers_own_account(
    client: httpx.AsyncClient,
    db: AsyncSession,
    firebase_token,
    read_one_entry: MagicMock,
) -> None:
    other_org = await create_org(db, "Globex")
    other_org.gcp_service_account_email = "t-globex@tenants.iam.gserviceaccount.com"
    await create_user(db, other_org, uid="globex-owner")

    await client.post(
        "/management/log-source/test",
        headers=bearer(firebase_token("globex-owner")),
        json={"target_project_id": "acme-prod", "service_account_email": ACCOUNT},
    )

    gcp_connection.get_tenant_credentials.assert_awaited_once_with(
        "t-globex@tenants.iam.gserviceaccount.com"
    )


async def test_access_test_is_rate_limited(
    client: httpx.AsyncClient, owner: dict, read_one_entry: MagicMock
) -> None:
    statuses = [(await _test_access(client, owner)).status_code for _ in range(11)]

    assert statuses == [200] * 10 + [429]


async def test_saving_a_keyless_source_writes_no_secret(
    client: httpx.AsyncClient, db: AsyncSession, owner: dict, store_secret: AsyncMock
) -> None:
    response = await client.post(
        "/management/log-source",
        headers=owner,
        json={**KEYLESS, "log_filter": "severity>=ERROR"},
    )

    assert response.status_code == 200
    assert response.json()["secret_name"] is None
    store_secret.assert_not_called()
    source = (await db.execute(select(LogSourceConfig))).scalar_one()
    assert (source.source_type, source.auth_mode) == ("gcp", "impersonation")
    assert source.target_project_id == "acme-prod"
    assert source.config_metadata == {"log_filter": "severity>=ERROR"}


@pytest.mark.parametrize(
    "change",
    [
        {"target_project_id": None},
        {"target_project_id": "Bad_Project"},
        {"target_project_id": "acme-prod --role=owner"},
        {"credentials": {"service_account_key": "{}"}},
        {"source_type": "datadog"},
    ],
)
async def test_invalid_keyless_requests_are_rejected(
    client: httpx.AsyncClient, owner: dict, store_secret: AsyncMock, change: dict
) -> None:
    response = await client.post(
        "/management/log-source", headers=owner, json={**KEYLESS, **change}
    )

    assert response.status_code == 422


async def test_key_mode_still_requires_every_credential(
    client: httpx.AsyncClient, owner: dict, store_secret: AsyncMock
) -> None:
    response = await client.post(
        "/management/log-source",
        headers=owner,
        json={"source_type": "datadog", "credentials": {"api_key": "a"}},
    )

    assert response.status_code == 400
    assert "app_key" in response.json()["detail"]


async def test_members_cannot_connect_a_project(
    client: httpx.AsyncClient, db: AsyncSession, org: Organisation, firebase_token
) -> None:
    await create_user(db, org, uid="member", role="member")
    headers = bearer(firebase_token("member"))

    info = await client.get("/management/gcp/connection-info", headers=headers)
    test = await _test_access(client, headers)
    save = await client.post("/management/log-source", headers=headers, json=KEYLESS)

    assert [info.status_code, test.status_code, save.status_code] == [403, 403, 403]


async def test_organisation_details_show_the_connected_project(
    client: httpx.AsyncClient, owner: dict
) -> None:
    await client.post("/management/log-source", headers=owner, json=KEYLESS)

    body = (await client.get("/management/organisations/me", headers=owner)).json()

    assert body["log_source_type"] == "gcp"
    assert body["log_source_auth_mode"] == "impersonation"
    assert body["log_source_target_project_id"] == "acme-prod"
