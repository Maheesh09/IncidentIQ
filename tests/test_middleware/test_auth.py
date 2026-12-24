"""Which credential opens which part of the API."""
from __future__ import annotations

import time
from collections.abc import Callable
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy.ext.asyncio import AsyncSession

from models.incident import APIKey, Organisation
from tests.factories import basic, bearer, create_api_key, create_org, create_user
from utils.auth import hash_api_key, hash_api_key_legacy_sha256

ALERT = "/ingest/gcp/alert"
API_KEYS = "/management/api-keys"
ISSUER = "https://securetoken.google.com"


async def _status(client: httpx.AsyncClient, path: str, headers: dict) -> int:
    method = "POST" if path == ALERT else "GET"
    return (await client.request(method, path, headers=headers)).status_code


@pytest.fixture
async def credentials(api_key: str, ingest_token: str, owner: dict) -> dict[str, dict]:
    """One valid credential of every kind, all for the same organisation."""
    return {
        "none": {},
        "api_key": bearer(api_key),
        "firebase": owner,
        "ingest": basic(ingest_token),
        "ingest_as_bearer": bearer(ingest_token),
    }


@pytest.mark.parametrize(
    ("path", "accepted"),
    [
        ("/incidents", {"api_key", "firebase"}),
        (API_KEYS, {"firebase"}),
        ("/me", {"firebase"}),
        ("/metrics", {"api_key"}),
        ("/health", {"none", "api_key", "firebase", "ingest", "ingest_as_bearer"}),
        (ALERT, {"ingest"}),
    ],
)
async def test_each_route_accepts_only_its_own_credentials(
    client: httpx.AsyncClient, credentials: dict, path: str, accepted: set[str]
) -> None:
    statuses = {
        name: await _status(client, path, headers)
        for name, headers in credentials.items()
    }

    # An empty alert is answered with 400, which means that the token was accepted
    welcome = 400 if path == ALERT else 200
    assert statuses == {
        name: welcome if name in accepted else 401 for name in credentials
    }


@pytest.mark.parametrize(
    "header",
    ["", "Bearer", "Bearer ", "Token abc", "Basic abc", "Bearer iqk_live_unknown"],
)
async def test_unusable_headers_are_401(client: httpx.AsyncClient, header: str) -> None:
    assert await _status(client, "/incidents", {"Authorization": header}) == 401


async def test_unknown_routes_are_closed(
    client: httpx.AsyncClient, credentials: dict
) -> None:
    statuses = {
        await _status(client, "/not-in-the-policy", headers)
        for headers in credentials.values()
    }

    assert statuses == {403}


async def test_revoked_key_is_401(
    client: httpx.AsyncClient, db: AsyncSession, org: Organisation
) -> None:
    raw_key, _ = await create_api_key(db, org, is_active=0)

    assert await _status(client, "/incidents", bearer(raw_key)) == 401


async def test_inactive_organisation_is_403(
    client: httpx.AsyncClient, db: AsyncSession, firebase_token: Callable[..., str]
) -> None:
    inactive = await create_org(db, "Closed", is_active=False)
    raw_key, _ = await create_api_key(db, inactive)
    await create_user(db, inactive, uid="former-owner")

    assert await _status(client, "/incidents", bearer(raw_key)) == 403
    assert await _status(client, "/me", bearer(firebase_token("former-owner"))) == 403


async def test_legacy_key_works_and_is_upgraded(
    client: httpx.AsyncClient, db: AsyncSession, org: Organisation
) -> None:
    raw_key = "iqk_live_from-before-the-pepper"
    _, stored = await create_api_key(
        db, org, key_hash=hash_api_key_legacy_sha256(raw_key), hash_version=1
    )

    statuses = [await _status(client, "/incidents", bearer(raw_key)) for _ in range(2)]

    upgraded = await db.get_one(APIKey, stored.id, populate_existing=True)
    assert statuses == [200, 200]
    assert upgraded.hash_version == 2
    assert upgraded.key_hash == hash_api_key(raw_key)


@pytest.mark.parametrize(
    "claims",
    [
        {"exp": int(time.time()) - 3600},
        {"aud": "another-project"},
        {"iss": f"{ISSUER}/another-project"},
        {"auth_time": int(time.time()) + 3600},
        {"sub": ""},
    ],
    ids=["expired", "audience", "issuer", "future", "no-user"],
)
async def test_firebase_token_with_a_wrong_claim_is_401(
    client: httpx.AsyncClient,
    owner: dict,
    firebase_token: Callable[..., str],
    claims: dict,
) -> None:
    token = firebase_token("owner", **claims)

    assert await _status(client, "/me", bearer(token)) == 401


async def test_token_signed_by_someone_else_refreshes_the_keys_once(
    client: httpx.AsyncClient,
    owner: dict,
    firebase_token: Callable[..., str],
    fetch_certs: AsyncMock,
) -> None:
    stranger = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = firebase_token("owner", signing_key=stranger)

    assert await _status(client, "/me", bearer(token)) == 401
    fetch_certs.assert_awaited_once()


async def test_user_without_an_organisation_can_only_see_their_profile(
    client: httpx.AsyncClient, db: AsyncSession, firebase_token: Callable[..., str]
) -> None:
    await create_user(db, None, uid="newcomer")
    newcomer = bearer(firebase_token("newcomer"))

    assert await _status(client, "/me", newcomer) == 200
    assert await _status(client, "/incidents", newcomer) == 403
    assert await _status(client, API_KEYS, newcomer) == 403


@pytest.mark.parametrize("path", ["/incidents", API_KEYS, "/me"])
async def test_browser_preflight_needs_no_credentials(
    client: httpx.AsyncClient, path: str
) -> None:
    response = await client.options(
        path,
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "Authorization",
        },
    )

    assert response.status_code == 200
    assert response.headers["Access-Control-Allow-Origin"] == "http://localhost:3000"
