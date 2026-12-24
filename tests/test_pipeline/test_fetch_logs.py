"""How the pipeline gets its logs, and what the customer sees if it cannot."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from models.incident import Incident, LogSourceConfig, Organisation
from pipeline import runner
from tests.factories import create_incident
from tools.connectors import LogSourceAccessError


@pytest.fixture
async def incident(db: AsyncSession, org: Organisation) -> Incident:
    org.gcp_service_account_email = "t-1@tenants.iam.gserviceaccount.com"
    db.add(
        LogSourceConfig(
            organisation_id=org.id,
            source_type="gcp",
            auth_mode="impersonation",
            target_project_id="acme-prod",
        )
    )
    await db.commit()
    return await create_incident(db, org, status="processing")


@pytest.fixture
def connector(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    fake = AsyncMock(name="connector")
    monkeypatch.setattr(runner, "get_connector", AsyncMock(return_value=fake))
    return fake


async def _run(incident: Incident) -> None:
    await runner.run_pipeline(
        incident_id=incident.id,
        description=incident.description,
        raw_logs="",
        github_repo_url=incident.github_repo_url,
        reported_at=incident.reported_at.isoformat(),
        organisation_id=str(incident.organisation_id),
    )


async def test_access_error_becomes_the_incidents_error_message(
    db: AsyncSession, incident: Incident, connector: AsyncMock
) -> None:
    connector.fetch_logs.side_effect = LogSourceAccessError("Grant the role to t-1")

    await _run(incident)

    await db.refresh(incident)
    assert incident.status == "failed"
    assert incident.error_message == "Grant the role to t-1"


async def test_uploaded_logs_are_used_when_the_source_fails(
    incident: Incident, connector: AsyncMock
) -> None:
    connector.fetch_logs.side_effect = LogSourceAccessError("denied")

    logs = await runner._fetch_logs_for_incident(
        organisation_id=str(incident.organisation_id),
        raw_logs="uploaded",
        reported_at=incident.reported_at.isoformat(),
    )

    assert logs == "uploaded"


async def test_impersonation_never_reads_secret_manager(
    incident: Incident, connector: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    retrieve_secret = AsyncMock()
    monkeypatch.setattr(runner, "retrieve_secret", retrieve_secret)
    connector.fetch_logs.return_value = "ERROR boom"

    logs = await runner._fetch_logs_for_incident(
        organisation_id=str(incident.organisation_id),
        raw_logs="",
        reported_at=incident.reported_at.isoformat(),
    )

    assert logs == "ERROR boom"
    retrieve_secret.assert_not_called()
    options = runner.get_connector.await_args.kwargs
    assert options["target_project_id"] == "acme-prod"
    assert options["service_account_email"].startswith("t-1@")
