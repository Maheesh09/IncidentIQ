"""Customer webhooks must never reach our own network."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from unittest.mock import AsyncMock

import pytest
import respx

from utils import webhook
from utils.url_security import is_safe_outbound_url, is_safe_outbound_url_async
from utils.webhook import deliver_webhook

HOOK = "https://hooks.acme.test/incidents"


@pytest.fixture
def resolve(monkeypatch: pytest.MonkeyPatch):
    """Let every hostname resolve to the given addresses."""

    def install(*addresses: str) -> None:
        answers = [(None, None, None, "", (address, 0)) for address in addresses]
        monkeypatch.setattr(
            "utils.url_security.socket.getaddrinfo", lambda *_args: answers
        )
        monkeypatch.setattr(
            asyncio.get_running_loop(), "getaddrinfo", AsyncMock(return_value=answers)
        )

    return install


@pytest.mark.parametrize(
    "url",
    [
        "http://hooks.acme.test",
        "ftp://hooks.acme.test",
        "https://",
        "not a url",
        "https://127.0.0.1/x",
        "https://10.0.0.5/x",
        "https://169.254.169.254/computeMetadata/v1/",
        "https://[::1]/x",
        "https://[::ffff:127.0.0.1]/x",
        "https://0.0.0.0/x",
    ],
)
async def test_unsafe_addresses_are_refused(url: str) -> None:
    assert is_safe_outbound_url(url)[0] is False
    assert (await is_safe_outbound_url_async(url))[0] is False


@pytest.mark.parametrize(
    ("addresses", "expected"),
    [
        (["93.184.216.34"], True),
        (["169.254.169.254"], False),
        (["93.184.216.34", "10.0.0.5"], False),
    ],
)
async def test_every_address_of_a_hostname_is_checked(
    resolve, addresses: list[str], expected: bool
) -> None:
    resolve(*addresses)

    assert is_safe_outbound_url(HOOK)[0] is expected
    assert (await is_safe_outbound_url_async(HOOK))[0] is expected


@respx.mock
async def test_report_is_signed_with_the_customers_secret(resolve) -> None:
    resolve("93.184.216.34")
    route = respx.post(HOOK).respond(200)

    assert await deliver_webhook(HOOK, "secret", "INC-1", {"summary": "x"})

    request = route.calls.last.request
    signature = hmac.new(b"secret", request.content, hashlib.sha256).hexdigest()
    assert request.headers["X-IncidentIQ-Signature"] == f"sha256={signature}"
    assert json.loads(request.content)["incident_id"] == "INC-1"


@respx.mock
async def test_delivery_is_repeated_and_redirects_are_not_followed(
    resolve, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolve("93.184.216.34")
    monkeypatch.setattr(webhook, "DELIVERY_RETRY_DELAYS", [0, 0, 0])
    route = respx.post(HOOK).respond(302, headers={"Location": "https://127.0.0.1/"})

    assert await deliver_webhook(HOOK, "secret", "INC-1", {}) is False
    assert route.call_count == 3


@respx.mock
async def test_unsafe_webhook_is_never_called(resolve) -> None:
    resolve("10.0.0.5")
    route = respx.post(HOOK).respond(200)

    assert await deliver_webhook(HOOK, "secret", "INC-1", {}) is False
    assert route.call_count == 0
