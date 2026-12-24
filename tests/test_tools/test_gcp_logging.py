from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from google.api_core.exceptions import PermissionDenied

from tools.connectors import LogSourceAccessError, gcp_logging, get_connector

ACCOUNT = "t-1@tenants.iam.gserviceaccount.com"
WINDOW = ("2026-01-01T10:00:00+00:00", "2026-01-01T10:30:00+00:00")


def _entry(message: str) -> SimpleNamespace:
    return SimpleNamespace(
        timestamp=datetime(2026, 1, 1, 10, 5, tzinfo=timezone.utc),
        severity="ERROR",
        payload={"message": message},
        resource=SimpleNamespace(labels={"service_name": "auth"}),
    )


@pytest.fixture
def google_client(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Stands in for google.cloud.logging.Client; no token is requested."""
    client = MagicMock(name="Client")
    client.return_value.list_entries.return_value = iter([_entry("boom")])
    monkeypatch.setattr(gcp_logging.gcp_logging, "Client", client)
    monkeypatch.setattr(gcp_logging, "get_tenant_credentials", AsyncMock())
    return client


async def _connector(**overrides: object):
    values = {
        "source_type": "gcp",
        "auth_mode": "impersonation",
        "service_account_email": ACCOUNT,
        "target_project_id": "acme-prod",
        **overrides,
    }
    return await get_connector(**values)


async def test_reads_the_customers_project_as_the_tenant_account(
    google_client: MagicMock,
) -> None:
    connector = await _connector()

    logs = await connector.fetch_logs(None, *WINDOW)

    assert logs == "2026-01-01T10:05:00+00:00 ERROR auth boom"
    gcp_logging.get_tenant_credentials.assert_awaited_once_with(ACCOUNT)
    assert google_client.call_args.kwargs["project"] == "acme-prod"


@pytest.mark.parametrize(
    ("metadata", "service", "expected"),
    [
        (None, "auth", 'resource.labels.service_name="auth"'),
        ({"log_filter": "severity>=WARNING"}, "auth", "(severity>=WARNING)"),
        (None, None, "severity>=ERROR"),
    ],
)
async def test_every_filter_keeps_the_investigation_window(
    google_client: MagicMock, metadata: dict | None, service: str | None, expected: str
) -> None:
    connector = await _connector(config_metadata=metadata)

    await connector.fetch_logs(service, *WINDOW)

    log_filter = google_client.return_value.list_entries.call_args.kwargs["filter_"]
    assert expected in log_filter
    assert f'timestamp>="{WINDOW[0]}" timestamp<="{WINDOW[1]}"' in log_filter


async def test_missing_grant_explains_how_to_fix_it(google_client: MagicMock) -> None:
    google_client.return_value.list_entries.side_effect = PermissionDenied("no")
    connector = await _connector()

    with pytest.raises(LogSourceAccessError) as error:
        await connector.fetch_logs(None, *WINDOW)

    message = str(error.value)
    assert "roles/logging.viewer" in message
    assert ACCOUNT in message
    assert "acme-prod" in message


async def test_log_size_is_capped(
    google_client: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    google_client.return_value.list_entries.return_value = iter(
        [_entry("x" * 100) for _ in range(50)]
    )
    monkeypatch.setattr(gcp_logging.settings, "max_log_size_bytes", 500)
    connector = await _connector()

    logs = await connector.fetch_logs(None, *WINDOW)

    assert 0 < len(logs.encode()) <= 500


async def test_reading_logs_does_not_block_the_event_loop(
    google_client: MagicMock,
) -> None:
    def slow_entries(**_: object) -> Iterator[SimpleNamespace]:
        time.sleep(0.3)
        yield _entry("boom")

    google_client.return_value.list_entries.side_effect = slow_entries
    connector = await _connector()

    fetch = asyncio.create_task(connector.fetch_logs(None, *WINDOW))
    await asyncio.sleep(0.05)

    # A blocked loop would only get here after the fetch had finished
    assert not fetch.done()
    assert "boom" in await fetch


async def test_only_gcp_supports_impersonation() -> None:
    with pytest.raises(ValueError, match="does not support impersonation"):
        await _connector(source_type="datadog")
