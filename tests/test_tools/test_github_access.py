"""Which token an analysis uses to read a customer's repository."""
from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.incident import GitHubInstallation, Organisation
from tests.factories import connect_github, create_org
from tests.github_fake import INSTALLATION_ID, FakeGitHub
from tools.github_access import RepositoryAccessError, get_token_for
from tools.github_client import Repository

REPOSITORY = Repository("acme", "auth-service")


@pytest.fixture(autouse=True)
async def connected(db: AsyncSession, org: Organisation) -> None:
    await connect_github(
        db, org, installation_id=INSTALLATION_ID, account_login="Acme"
    )


async def test_token_is_read_only_and_limited_to_the_repository(
    org: Organisation, github: FakeGitHub
) -> None:
    assert await get_token_for(str(org.id), REPOSITORY) == "ghs_installation"

    assert json.loads(github.requests[0].content) == {
        "repositories": ["auth-service"],
        "permissions": {"contents": "read", "metadata": "read"},
    }


async def test_token_is_reused_while_it_is_valid(
    org: Organisation, github: FakeGitHub
) -> None:
    await get_token_for(str(org.id), REPOSITORY)
    await get_token_for(str(org.id), REPOSITORY)

    assert len(github.requests) == 1


async def test_token_close_to_its_end_is_replaced(
    org: Organisation, github: FakeGitHub
) -> None:
    github.token_lifetime = timedelta(minutes=4)

    await get_token_for(str(org.id), REPOSITORY)
    await get_token_for(str(org.id), REPOSITORY)

    assert len(github.requests) == 2


async def test_another_organisations_installation_is_never_used(
    db: AsyncSession, github: FakeGitHub
) -> None:
    other = await create_org(db, "Globex")

    with pytest.raises(RepositoryAccessError, match="not connected for acme"):
        await get_token_for(str(other.id), REPOSITORY)

    assert github.requests == []


async def test_repository_outside_the_selection_is_refused(
    org: Organisation, github: FakeGitHub
) -> None:
    with pytest.raises(RepositoryAccessError, match="no access to acme/secret"):
        await get_token_for(str(org.id), Repository("acme", "secret"))


async def test_uninstalled_app_is_marked_inactive(
    db: AsyncSession, org: Organisation, github: FakeGitHub
) -> None:
    github.installed = False

    with pytest.raises(RepositoryAccessError):
        await get_token_for(str(org.id), REPOSITORY)

    is_active = await db.scalar(select(GitHubInstallation.is_active))
    assert is_active is False
