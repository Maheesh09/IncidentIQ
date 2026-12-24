# tools/github_access.py
"""Decide whether an organisation may read a repository, and with which token."""
from __future__ import annotations

import logging
import uuid

from sqlalchemy import func, select, update

from database import AsyncSessionLocal
from models.incident import GitHubInstallation
from tools.github_app import (
    InstallationNotFoundError,
    RepositoryNotSelectedError,
    get_repository_token,
)
from tools.github_client import Repository

logger = logging.getLogger(__name__)


class RepositoryAccessError(Exception):
    """The organisation has not given us access. The message is for the customer."""


async def _find_installation(organisation_id: uuid.UUID, owner: str) -> int | None:
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(GitHubInstallation.installation_id)
            .where(
                GitHubInstallation.organisation_id == organisation_id,
                GitHubInstallation.is_active,
                func.lower(GitHubInstallation.account_login) == owner.lower(),
            )
            .order_by(GitHubInstallation.created_at.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()


async def _deactivate(organisation_id: uuid.UUID, installation_id: int) -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(
            update(GitHubInstallation)
            .where(
                GitHubInstallation.installation_id == installation_id,
                GitHubInstallation.organisation_id == organisation_id,
            )
            .values(is_active=False)
        )
        await db.commit()


async def get_token_for(organisation_id: str | None, repository: Repository) -> str:
    """Return a token that can only read this repository.

    Only the organisation's own installations are considered, so nobody can
    analyse another customer's repository by entering its URL.

    Raises:
        RepositoryAccessError: If the customer has to connect GitHub first.
        GitHubAppError: If GitHub could not issue a token.
    """
    not_connected = RepositoryAccessError(f"GitHub not connected for {repository.owner}")
    if not organisation_id:
        raise not_connected

    owner_id = uuid.UUID(organisation_id)
    installation_id = await _find_installation(owner_id, repository.owner)
    if installation_id is None:
        raise not_connected

    try:
        return await get_repository_token(installation_id, repository.name)
    except InstallationNotFoundError as exc:
        logger.warning("GitHub installation %s was uninstalled", installation_id)
        await _deactivate(owner_id, installation_id)
        raise not_connected from exc
    except RepositoryNotSelectedError as exc:
        raise RepositoryAccessError(
            f"the GitHub App has no access to {repository}"
        ) from exc
