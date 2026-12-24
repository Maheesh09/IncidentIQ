"""Connecting a GitHub App installation to an organisation."""
from __future__ import annotations

from collections.abc import Callable
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from models.incident import GitHubInstallation, Organisation
from tests.factories import bearer, create_org, create_user
from tests.github_fake import GOOD_CODE, INSTALLATION_ID, FakeGitHub

INSTALLATIONS = "/management/github/installations"


async def _start(client: httpx.AsyncClient, headers: dict) -> str:
    """Ask for an install URL and return the state inside it."""
    response = await client.post("/management/github/install-url", headers=headers)
    return parse_qs(urlsplit(response.json()["url"]).query)["state"][0]


async def _finish(
    client: httpx.AsyncClient, headers: dict, state: str, code: str = GOOD_CODE
) -> httpx.Response:
    return await client.post(
        INSTALLATIONS,
        headers=headers,
        json={"installation_id": INSTALLATION_ID, "code": code, "state": state},
    )


async def _saved(db: AsyncSession) -> list[GitHubInstallation]:
    result = await db.execute(
        select(GitHubInstallation).execution_options(populate_existing=True)
    )
    return list(result.scalars())


@pytest.fixture
async def other_owner(db: AsyncSession, firebase_token: Callable[..., str]) -> dict:
    other = await create_org(db, "Globex")
    await create_user(db, other, uid="other-owner")
    return bearer(firebase_token("other-owner"))


async def test_owner_connects_an_installation(
    client: httpx.AsyncClient,
    db: AsyncSession,
    org: Organisation,
    owner: dict,
    github: FakeGitHub,
) -> None:
    response = await _finish(client, owner, await _start(client, owner))
    listed = await client.get("/management/github", headers=owner)

    assert response.status_code == 201
    assert response.json()["account_login"] == "acme"
    assert response.json()["manage_url"] == (
        "https://github.com/organizations/acme/settings/installations/4242"
    )
    assert listed.json()["installations"] == [response.json()]
    assert [row.organisation_id for row in await _saved(db)] == [org.id]


async def test_connecting_again_updates_the_same_row(
    client: httpx.AsyncClient, db: AsyncSession, owner: dict, github: FakeGitHub
) -> None:
    await _finish(client, owner, await _start(client, owner))
    github.account = {"login": "acme-renamed", "type": "Organization"}

    response = await _finish(client, owner, await _start(client, owner))

    assert response.status_code == 201
    assert [row.account_login for row in await _saved(db)] == ["acme-renamed"]


async def test_someone_elses_state_is_refused(
    client: httpx.AsyncClient,
    db: AsyncSession,
    owner: dict,
    other_owner: dict,
    github: FakeGitHub,
) -> None:
    state = await _start(client, other_owner)

    response = await _finish(client, owner, state)

    assert response.status_code == 403
    assert await _saved(db) == []
    assert github.requests == []


async def test_tampered_state_is_refused(
    client: httpx.AsyncClient, db: AsyncSession, owner: dict, github: FakeGitHub
) -> None:
    response = await _finish(client, owner, "x" + await _start(client, owner))

    assert response.status_code == 400
    assert await _saved(db) == []


async def test_wrong_code_is_refused(
    client: httpx.AsyncClient, db: AsyncSession, owner: dict, github: FakeGitHub
) -> None:
    state = await _start(client, owner)

    response = await _finish(client, owner, state, code="used-code")

    assert response.status_code == 400
    assert await _saved(db) == []


@pytest.mark.parametrize(
    ("user_repositories", "app_repositories"), [(None, 3), (1, 3), (0, 0)]
)
async def test_user_without_access_to_every_repository_is_refused(
    client: httpx.AsyncClient,
    db: AsyncSession,
    owner: dict,
    github: FakeGitHub,
    user_repositories: int | None,
    app_repositories: int,
) -> None:
    github.user_repositories = user_repositories
    github.app_repositories = app_repositories

    response = await _finish(client, owner, await _start(client, owner))

    assert response.status_code == 403
    assert await _saved(db) == []


async def test_installation_serves_one_organisation_at_a_time(
    client: httpx.AsyncClient,
    db: AsyncSession,
    owner: dict,
    other_owner: dict,
    github: FakeGitHub,
) -> None:
    await _finish(client, owner, await _start(client, owner))
    taken = await _finish(client, other_owner, await _start(client, other_owner))
    released = await client.delete(f"{INSTALLATIONS}/{INSTALLATION_ID}", headers=owner)
    moved = await _finish(client, other_owner, await _start(client, other_owner))

    assert taken.status_code == 409
    assert "settings/installations/4242" in released.json()["manage_url"]
    assert moved.status_code == 201
    assert len(await _saved(db)) == 1


async def test_only_the_own_installation_can_be_disconnected(
    client: httpx.AsyncClient,
    db: AsyncSession,
    owner: dict,
    other_owner: dict,
    github: FakeGitHub,
) -> None:
    await _finish(client, owner, await _start(client, owner))

    response = await client.delete(
        f"{INSTALLATIONS}/{INSTALLATION_ID}", headers=other_owner
    )
    others = await client.get("/management/github", headers=other_owner)

    assert response.status_code == 404
    assert others.json() == {"installations": []}
    assert [row.is_active for row in await _saved(db)] == [True]


async def test_members_cannot_connect_or_disconnect(
    client: httpx.AsyncClient,
    db: AsyncSession,
    org: Organisation,
    firebase_token: Callable[..., str],
) -> None:
    await create_user(db, org, uid="member", role="member")
    member = bearer(firebase_token("member"))

    responses = [
        await client.post("/management/github/install-url", headers=member),
        await _finish(client, member, "state"),
        await client.delete(f"{INSTALLATIONS}/{INSTALLATION_ID}", headers=member),
    ]

    assert [response.status_code for response in responses] == [403, 403, 403]


async def test_install_url_needs_a_configured_app(
    client: httpx.AsyncClient, owner: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "github_state_secret", None)

    response = await client.post("/management/github/install-url", headers=owner)

    assert response.status_code == 503


async def test_callback_passes_the_values_on_without_saving(
    client: httpx.AsyncClient, db: AsyncSession, owner: dict, github: FakeGitHub
) -> None:
    state = await _start(client, owner)

    response = await client.get(
        "/github/callback",
        params={"code": GOOD_CODE, "installation_id": INSTALLATION_ID, "state": state},
    )
    target = urlsplit(response.headers["Location"])

    assert response.status_code == 302
    assert target.netloc == "localhost:3000"
    assert target.path == "/integrations"
    assert target.query == "github=confirm"
    assert parse_qs(target.fragment) == {
        "code": [GOOD_CODE],
        "installation_id": [str(INSTALLATION_ID)],
        "state": [state],
    }
    assert await _saved(db) == []


@pytest.mark.parametrize(
    ("params", "reason"),
    [
        ({"error": "access_denied"}, "cancelled"),
        ({"setup_action": "request", "code": "c"}, "approval_required"),
        ({"installation_id": "1"}, "failed"),
        ({"code": "c", "installation_id": "abc"}, "failed"),
        ({"code": "c", "installation_id": "1", "state": "forged"}, "invalid_state"),
    ],
)
async def test_callback_reports_problems_to_the_frontend(
    client: httpx.AsyncClient, owner: dict, params: dict, reason: str
) -> None:
    state = await _start(client, owner)

    response = await client.get("/github/callback", params={"state": state} | params)

    assert response.headers["Location"] == (
        f"http://localhost:3000/integrations?github=error&reason={reason}"
    )
