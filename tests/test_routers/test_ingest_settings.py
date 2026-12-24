from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.incident import Incident, IngestToken, Organisation
from tests.factories import basic, bearer, create_ingest_token, create_org, create_user
from utils.auth import INGEST_TOKEN_GRACE

ALERT = {"incident": {"incident_id": "a-1", "state": "open"}}
ROTATE = "/management/ingest/token/rotate"


async def _alert_status(client: httpx.AsyncClient, token: str) -> int:
    response = await client.post(
        "/ingest/gcp/alert", headers=basic(token), json=ALERT
    )
    return response.status_code


async def test_settings_before_and_after_the_first_token(
    client: httpx.AsyncClient, owner: dict
) -> None:
    before = (await client.get("/management/ingest", headers=owner)).json()
    created = (await client.post(ROTATE, headers=owner)).json()
    after = (await client.get("/management/ingest", headers=owner)).json()

    assert before["has_token"] is False
    assert before["ingest_url"] == "http://localhost:8080/ingest/gcp/alert"
    assert before["username"] == "incidentiq"
    assert after["has_token"] is True
    assert after["token_prefix"] == created["token_prefix"]
    assert "token" not in after
    assert created["token"] in created["gcloud_command"]


async def test_old_token_works_for_24_hours_after_rotation(
    client: httpx.AsyncClient, db: AsyncSession, owner: dict, ingest_token: str
) -> None:
    new_token = (await client.post(ROTATE, headers=owner)).json()["token"]

    assert await _alert_status(client, ingest_token) == 200
    assert await _alert_status(client, new_token) == 200

    await db.execute(
        update(IngestToken)
        .where(~IngestToken.is_active)
        .values(rotated_at=IngestToken.rotated_at - INGEST_TOKEN_GRACE - timedelta(seconds=1))
    )
    await db.commit()

    assert await _alert_status(client, ingest_token) == 401
    assert await _alert_status(client, new_token) == 200


async def test_leaked_token_can_be_stopped_right_away(
    client: httpx.AsyncClient, owner: dict, ingest_token: str
) -> None:
    second = (await client.post(ROTATE, headers=owner)).json()["token"]

    response = await client.post(ROTATE, headers=owner, json={"revoke_previous": True})

    assert response.json()["previous_token_valid_until"] is None
    assert await _alert_status(client, ingest_token) == 401
    assert await _alert_status(client, second) == 401
    assert await _alert_status(client, response.json()["token"]) == 200


async def test_rotation_leaves_other_organisations_alone(
    client: httpx.AsyncClient, db: AsyncSession, owner: dict
) -> None:
    other_token, _ = await create_ingest_token(db, await create_org(db, "Globex"))

    await client.post(ROTATE, headers=owner, json={"revoke_previous": True})

    assert await _alert_status(client, other_token) == 200


async def test_default_repo_is_used_by_the_next_alert(
    client: httpx.AsyncClient, db: AsyncSession, owner: dict, ingest_token: str
) -> None:
    url = "https://github.com/acme/checkout"

    response = await client.patch(
        "/management/organisation", headers=owner, json={"default_github_repo_url": url}
    )
    await _alert_status(client, ingest_token)

    assert response.json()["default_github_repo_url"] == url
    incident = (await db.execute(select(Incident))).scalar_one()
    assert incident.github_repo_url == url
    details = await client.get("/management/organisations/me", headers=owner)
    assert details.json()["default_github_repo_url"] == url


async def test_fields_that_are_not_sent_stay_unchanged(
    client: httpx.AsyncClient, db: AsyncSession, org: Organisation, owner: dict
) -> None:
    org.default_github_repo_url = "https://github.com/acme/checkout"
    await db.commit()

    kept = await client.patch("/management/organisation", headers=owner, json={})
    cleared = await client.patch(
        "/management/organisation",
        headers=owner,
        json={"default_github_repo_url": None},
    )

    assert kept.json()["default_github_repo_url"] == "https://github.com/acme/checkout"
    assert cleared.json()["default_github_repo_url"] is None


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/acme/checkout",
        "https://github.com/acme",
        "https://github.com.evil.test/acme/checkout",
        "https://evil.test/?u=https://github.com/acme/checkout",
        "https://github.com/acme/checkout/tree/main",
    ],
)
async def test_only_github_repository_urls_are_accepted(
    client: httpx.AsyncClient, owner: dict, url: str
) -> None:
    response = await client.patch(
        "/management/organisation", headers=owner, json={"default_github_repo_url": url}
    )

    assert response.status_code == 422


async def test_members_cannot_rotate_or_change_settings(
    client: httpx.AsyncClient, db: AsyncSession, org: Organisation, firebase_token
) -> None:
    await create_user(db, org, uid="member", role="member")
    headers = bearer(firebase_token("member"))

    rotate = await client.post(ROTATE, headers=headers)
    patch = await client.patch("/management/organisation", headers=headers, json={})

    assert [rotate.status_code, patch.status_code] == [403, 403]


async def test_browsers_may_send_patch_requests(client: httpx.AsyncClient) -> None:
    response = await client.options(
        "/management/organisation",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "PATCH",
        },
    )

    assert response.status_code == 200
