"""Tenant service accounts, against a small in-memory stand-in for Google IAM."""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from models.incident import Organisation
from tests.factories import bearer
from utils import gcp_iam

RUNTIME = "runtime@prod.iam.gserviceaccount.com"


def _response(status_code: int, body: dict | None = None) -> MagicMock:
    response = MagicMock(status_code=status_code, ok=status_code < 400, text="")
    response.json.return_value = body or {}
    return response


class FakeIam:
    """Keeps accounts and policies the way the IAM API does."""

    def __init__(self) -> None:
        self.accounts: list[str] = []
        self.policies: dict[str, dict] = {}
        self.set_policy_conflicts = 0

    def __enter__(self) -> FakeIam:
        return self

    def __exit__(self, *_: object) -> None:
        """Nothing to close."""

    def post(self, url: str, json: dict | None = None, **_: object) -> MagicMock:
        if url.endswith(":getIamPolicy"):
            return _response(200, dict(self.policies.get(url.split(":get")[0], {})))
        if url.endswith(":setIamPolicy"):
            if self.set_policy_conflicts:
                self.set_policy_conflicts -= 1
                return _response(409)
            self.policies[url.split(":set")[0]] = json["policy"]
            return _response(200)

        email = f"{json['accountId']}@test-tenants.iam.gserviceaccount.com"
        if email in self.accounts:
            return _response(409)
        self.accounts.append(email)
        return _response(200, {"email": email})


@pytest.fixture
def iam(monkeypatch: pytest.MonkeyPatch) -> FakeIam:
    fake = FakeIam()
    monkeypatch.setattr(gcp_iam, "_open_session", lambda: (fake, RUNTIME))
    monkeypatch.setattr(gcp_iam.time, "sleep", lambda _: None)
    return fake


def test_account_id_follows_googles_naming_rules() -> None:
    account_id = gcp_iam._account_id(uuid.uuid4())

    assert re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", account_id)


async def test_creates_the_account_and_allows_only_the_runtime(iam: FakeIam) -> None:
    org = Organisation(id=uuid.uuid4(), name="Acme")

    email = await gcp_iam.ensure_tenant_service_account(org)

    assert org.gcp_service_account_email == email
    assert iam.accounts == [email]
    (policy,) = iam.policies.values()
    assert policy["bindings"] == [
        {
            "role": "roles/iam.serviceAccountTokenCreator",
            "members": [f"serviceAccount:{RUNTIME}"],
        }
    ]


async def test_second_call_does_nothing(iam: FakeIam) -> None:
    org = Organisation(id=uuid.uuid4(), name="Acme")
    first = await gcp_iam.ensure_tenant_service_account(org)
    iam.policies.clear()

    assert await gcp_iam.ensure_tenant_service_account(org) == first
    assert iam.policies == {}


async def test_an_account_created_but_never_saved_is_reused(iam: FakeIam) -> None:
    org_id = uuid.uuid4()
    first = await gcp_iam.ensure_tenant_service_account(
        Organisation(id=org_id, name="Acme")
    )

    again = await gcp_iam.ensure_tenant_service_account(
        Organisation(id=org_id, name="Acme")
    )

    assert again == first
    assert len(iam.accounts) == 1


async def test_policy_conflicts_are_retried(iam: FakeIam) -> None:
    iam.set_policy_conflicts = 2

    await gcp_iam.ensure_tenant_service_account(Organisation(id=uuid.uuid4(), name="A"))

    assert len(iam.policies) == 1


async def test_gives_up_when_conflicts_never_end(iam: FakeIam) -> None:
    iam.set_policy_conflicts = 100
    org = Organisation(id=uuid.uuid4(), name="Acme")

    with pytest.raises(gcp_iam.TenantAccountError):
        await gcp_iam.ensure_tenant_service_account(org)

    assert org.gcp_service_account_email is None


async def test_background_provisioning_saves_the_email(
    db: AsyncSession, org: Organisation, iam: FakeIam
) -> None:
    await gcp_iam.provision_tenant_account(org.id)

    await db.refresh(org)
    assert org.gcp_service_account_email == iam.accounts[0]


async def test_background_provisioning_never_raises(
    org: Organisation, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gcp_iam.settings, "tenant_sa_project_id", None)

    await gcp_iam.provision_tenant_account(org.id)


async def test_tenant_credentials_are_read_only_and_short_lived(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        gcp_iam.google.auth, "default", lambda scopes: (MagicMock(), "prod")
    )

    def fake_refresh(credentials: object, _request: object) -> None:
        credentials.expiry = datetime.now(timezone.utc) + timedelta(
            seconds=credentials._lifetime
        )

    monkeypatch.setattr(
        gcp_iam.impersonated_credentials.Credentials, "refresh", fake_refresh
    )

    credentials = await gcp_iam.get_tenant_credentials("t-1@x.iam.gserviceaccount.com")

    assert credentials._target_scopes == [gcp_iam.LOGGING_READ_SCOPE]
    assert credentials.expiry <= datetime.now(timezone.utc) + timedelta(hours=1)


async def test_creating_an_organisation_schedules_provisioning(
    client: httpx.AsyncClient, firebase_token, provision_tenant_account: AsyncMock
) -> None:
    response = await client.post(
        "/me/organisation", headers=bearer(firebase_token()), json={"name": "Acme"}
    )

    assert response.status_code == 201
    organisation_id = uuid.UUID(response.json()["organisation"]["id"])
    provision_tenant_account.assert_awaited_once_with(organisation_id)
