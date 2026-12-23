from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import respx
from google.api_core.exceptions import AlreadyExists, NotFound

from config import settings
from utils import secret_manager
from utils.secret_manager import SecretStoreError, retrieve_secret, store_secret


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Replace the Secret Manager client."""
    fake = AsyncMock(name="SecretManagerServiceAsyncClient")
    monkeypatch.setattr(secret_manager, "_client", lambda: fake)
    monkeypatch.setattr(settings, "gcp_project_id", "acme")
    return fake


async def test_new_secret_is_created_with_a_version(google: AsyncMock) -> None:
    assert await store_secret("s", {"key": "value"}) == "s"

    request = google.add_secret_version.await_args.kwargs["request"]
    assert request == {
        "parent": "projects/acme/secrets/s",
        "payload": {"data": b'{"key": "value"}'},
    }


async def test_existing_secret_gets_another_version(google: AsyncMock) -> None:
    google.create_secret.side_effect = AlreadyExists("exists")

    await store_secret("s", {})

    google.add_secret_version.assert_awaited_once()


async def test_secret_is_read_as_json(google: AsyncMock) -> None:
    google.access_secret_version.return_value = SimpleNamespace(
        payload=SimpleNamespace(data=b'{"key": "value"}')
    )

    assert await retrieve_secret("s") == {"key": "value"}


async def test_google_errors_are_translated(google: AsyncMock) -> None:
    google.access_secret_version.side_effect = NotFound("missing")

    with pytest.raises(SecretStoreError):
        await retrieve_secret("s")


@respx.mock
async def test_project_is_asked_from_the_metadata_server_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "gcp_project_id", None)
    monkeypatch.setattr(secret_manager, "_metadata_project_id", None)
    route = respx.get(secret_manager.METADATA_PROJECT_URL).respond(text="from-metadata")

    projects = [await secret_manager._project_id() for _ in range(2)]

    assert projects == ["from-metadata", "from-metadata"]
    assert route.call_count == 1


@respx.mock
async def test_no_project_is_a_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "gcp_project_id", None)
    monkeypatch.setattr(secret_manager, "_metadata_project_id", None)
    respx.get(secret_manager.METADATA_PROJECT_URL).respond(404)

    with pytest.raises(SecretStoreError, match="GCP_PROJECT_ID"):
        await store_secret("s", {})
