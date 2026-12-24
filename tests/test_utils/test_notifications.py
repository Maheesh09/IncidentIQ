from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
import respx

from utils import pagerduty, slack

WEBHOOK = "https://hooks.slack.com/services/T/B/x"


@pytest.fixture(autouse=True)
def secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = AsyncMock(return_value={"webhook_url": WEBHOOK, "routing_key": "key"})
    monkeypatch.setattr(slack, "retrieve_secret", secret)
    monkeypatch.setattr(pagerduty, "retrieve_secret", secret)
    monkeypatch.setattr(
        slack, "is_safe_outbound_url_async", AsyncMock(return_value=(True, "ok"))
    )


@respx.mock
async def test_slack_text_is_posted_to_the_configured_channel() -> None:
    route = respx.post(WEBHOOK).respond(200, text="ok")

    assert await slack.send_slack_text("secret", "hello", {"channel": "#ops"})

    body = json.loads(route.calls.last.request.content)
    assert body["channel"] == "#ops"
    assert body["blocks"][0]["text"]["text"] == "hello"


@respx.mock
async def test_slack_report_failure_returns_false() -> None:
    respx.post(WEBHOOK).respond(404, text="no_service")

    assert not await slack.send_slack_notification("secret", "INC-1", {"summary": "s"})


@respx.mock
async def test_pagerduty_warning_and_report_are_accepted() -> None:
    route = respx.post(pagerduty.PAGERDUTY_EVENTS_URL).respond(202)

    assert await pagerduty.send_pagerduty_warning("secret", "limit", "dedup-1")
    assert json.loads(route.calls.last.request.content)["dedup_key"] == "dedup-1"

    assert await pagerduty.send_pagerduty_notification("secret", "INC-1", {})
    assert json.loads(route.calls.last.request.content)["routing_key"] == "key"
