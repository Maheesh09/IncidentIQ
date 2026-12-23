# tools/github_app.py
"""Calls to GitHub as the IncidentIQ GitHub App.

GitHub knows three identities here:
    the App itself: proves who we are with a short-lived signed JWT.
    an installation: one customer's account, limited to the repositories they chose.
    a user: the person connecting GitHub, only used to check their access.

docs/github-app.md describes how the App is registered.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx
import jwt

from config import settings
from tools.github_client import GITHUB_API_BASE, github_headers

OAUTH_TOKEN_URL = "https://github.com/login/oauth/access_token"  # nosec B105
REQUEST_TIMEOUT_SECONDS = 15

# GitHub accepts at most 10 minutes. Starting a minute early tolerates a clock
# that runs ahead of GitHub's.
JWT_LIFETIME_SECONDS = 540
CLOCK_SKEW_SECONDS = 60

# Stop reusing a token this long before it expires, so an analysis that just
# started can still finish with it.
TOKEN_RENEWAL_MARGIN = timedelta(minutes=5)

READ_ONLY = {"contents": "read", "metadata": "read"}


class GitHubAppError(Exception):
    """The App is not configured, or GitHub gave an unexpected answer."""


class InvalidCodeError(GitHubAppError):
    """GitHub did not accept the one-time code. Codes expire after 10 minutes."""


class InstallationNotFoundError(GitHubAppError):
    """The customer uninstalled the App."""


class RepositoryNotSelectedError(GitHubAppError):
    """The installation exists, but does not include this repository."""


@dataclass(frozen=True)
class InstallationToken:
    value: str
    expires_at: datetime

    def is_usable(self) -> bool:
        return datetime.now(timezone.utc) < self.expires_at - TOKEN_RENEWAL_MARGIN


@dataclass(frozen=True)
class Installation:
    installation_id: int
    account_login: str
    account_type: str
    repository_selection: str
    suspended_at: datetime | None


def _open_client(token: str | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers=github_headers(token), timeout=REQUEST_TIMEOUT_SECONDS
    )


async def _request(
    method: str, url: str, token: str | None = None, **kwargs: object
) -> httpx.Response:
    try:
        async with _open_client(token) as client:
            return await client.request(method, url, **kwargs)
    except httpx.HTTPError as exc:
        raise GitHubAppError(f"GitHub is not reachable: {exc}") from exc


def _check(response: httpx.Response, action: str) -> dict:
    if not response.is_success:
        raise GitHubAppError(f"Could not {action}: HTTP {response.status_code}")
    return response.json()


def _app_jwt() -> str:
    if not settings.github_app_id or not settings.github_app_private_key:
        raise GitHubAppError("GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY must be set")

    now = int(time.time())
    claims = {
        "iat": now - CLOCK_SKEW_SECONDS,
        "exp": now + JWT_LIFETIME_SECONDS,
        "iss": settings.github_app_id,
    }
    try:
        return jwt.encode(claims, settings.github_app_private_key, algorithm="RS256")
    except (ValueError, jwt.PyJWTError) as exc:
        raise GitHubAppError("GITHUB_APP_PRIVATE_KEY is not a valid key") from exc


async def exchange_code(code: str) -> str:
    """Trade the one-time code from GitHub's redirect for a user token.

    Raises:
        InvalidCodeError: If the code is wrong, used or expired.
        GitHubAppError: For any other failure.
    """
    if not settings.github_app_client_id or not settings.github_app_client_secret:
        raise GitHubAppError(
            "GITHUB_APP_CLIENT_ID and GITHUB_APP_CLIENT_SECRET must be set"
        )

    response = await _request(
        "POST",
        OAUTH_TOKEN_URL,
        headers={"Accept": "application/json"},
        data={
            "client_id": settings.github_app_client_id,
            "client_secret": settings.github_app_client_secret,
            "code": code,
        },
    )
    # GitHub reports a bad code with status 200 and an "error" field
    body = _check(response, "exchange the code")
    if body.get("error") == "bad_verification_code":
        raise InvalidCodeError("GitHub did not accept the code")
    if "access_token" not in body:
        raise GitHubAppError(f"Could not exchange the code: {body.get('error')}")
    return body["access_token"]


async def get_installation(installation_id: int) -> Installation:
    response = await _request(
        "GET", f"{GITHUB_API_BASE}/app/installations/{installation_id}", _app_jwt()
    )
    body = _check(response, "read the installation")
    suspended_at = body.get("suspended_at")
    return Installation(
        installation_id=body["id"],
        account_login=body["account"]["login"],
        account_type=body["account"]["type"],
        repository_selection=body["repository_selection"],
        suspended_at=datetime.fromisoformat(suspended_at) if suspended_at else None,
    )


async def _create_installation_token(
    installation_id: int, repository_name: str | None = None
) -> InstallationToken:
    """Create a token for one customer, limited to one repository if given."""
    body: dict = {"permissions": READ_ONLY}
    if repository_name:
        body["repositories"] = [repository_name]

    response = await _request(
        "POST",
        f"{GITHUB_API_BASE}/app/installations/{installation_id}/access_tokens",
        _app_jwt(),
        json=body,
    )
    if response.status_code == 404:
        raise InstallationNotFoundError(f"Installation {installation_id} is gone")
    if response.status_code == 422:
        raise RepositoryNotSelectedError(f"{repository_name} is not selected")

    created = _check(response, "create an installation token")
    return InstallationToken(
        created["token"], datetime.fromisoformat(created["expires_at"])
    )


_tokens: dict[tuple[int, str], InstallationToken] = {}
_tokens_lock = asyncio.Lock()


async def get_repository_token(installation_id: int, repository_name: str) -> str:
    """Return a read-only token for one repository, reused until it is nearly expired.

    Raises:
        InstallationNotFoundError: If the customer uninstalled the App.
        RepositoryNotSelectedError: If the App may not read this repository.
        GitHubAppError: For any other failure.
    """
    key = (installation_id, repository_name.lower())
    async with _tokens_lock:
        for expired in [key for key, token in _tokens.items() if not token.is_usable()]:
            del _tokens[expired]
        if key not in _tokens:
            _tokens[key] = await _create_installation_token(
                installation_id, repository_name
            )
        return _tokens[key].value


async def user_can_read_all(user_token: str, installation_id: int) -> bool:
    """Whether the user can already read every repository we would get access to.

    Knowing an installation's id proves nothing, and seeing only one of its
    repositories is not enough to connect all of them.
    """
    response = await _request(
        "GET",
        f"{GITHUB_API_BASE}/user/installations/{installation_id}/repositories",
        user_token,
        params={"per_page": 1},
    )
    if response.status_code in (403, 404):
        return False
    visible_to_user = _check(response, "list the user's repositories")["total_count"]

    installation_token = await _create_installation_token(installation_id)
    response = await _request(
        "GET",
        f"{GITHUB_API_BASE}/installation/repositories",
        installation_token.value,
        params={"per_page": 1},
    )
    visible_to_app = _check(response, "list the App's repositories")["total_count"]
    return 0 < visible_to_app <= visible_to_user
