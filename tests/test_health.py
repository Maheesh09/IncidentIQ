from __future__ import annotations

import httpx

from models.incident import Organisation
from tests.factories import bearer, create_user


async def test_health_is_public(client: httpx.AsyncClient) -> None:
    response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_api_key_fixture_authenticates(
    client: httpx.AsyncClient, api_key: str
) -> None:
    response = await client.get("/incidents/INC-unknown", headers=bearer(api_key))

    assert response.status_code == 404


async def test_firebase_token_fixture_authenticates(
    client: httpx.AsyncClient, db, org: Organisation, firebase_token
) -> None:
    await create_user(db, org, uid="user-1")

    response = await client.get("/me", headers=bearer(firebase_token("user-1")))

    assert response.status_code == 200
    assert response.json()["organisation"]["id"] == str(org.id)
