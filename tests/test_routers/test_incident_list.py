from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from models.incident import AgentRun, Feedback, Incident, Organisation, RCAReport
from tests.factories import bearer, create_incident, create_org
from utils.pagination import Cursor, InvalidCursorError

START = datetime(2026, 1, 31, 23, 0, tzinfo=timezone.utc)


async def _add_incidents(db: AsyncSession, org: Organisation, count: int) -> list[str]:
    """Add incidents, five per timestamp. Return their ids, newest first."""
    rows = [
        {
            "id": f"INC-{org.name}-{number:04}",
            "organisation_id": org.id,
            "description": "Auth service returning 500s",
            "reported_at": START,
            "created_at": START + timedelta(minutes=number // 5),
            "status": "pending",
        }
        for number in range(count)
    ]
    await db.execute(insert(Incident), rows)
    await db.commit()
    return [row["id"] for row in reversed(rows)]


async def _add_report(db: AsyncSession, incident: Incident) -> None:
    hypotheses = [
        {"rank": 2, "confidence": 0.3, "root_cause": "DNS", "evidence": [], "reasoning": ""},
        {"rank": 1, "confidence": 0.9, "root_cause": "Pool", "evidence": [], "reasoning": ""},
    ]
    db.add(
        RCAReport(
            incident_id=incident.id,
            organisation_id=incident.organisation_id,
            summary="Pool exhausted",
            timeline=[],
            hypotheses=hypotheses,
        )
    )
    await db.commit()


async def test_paging_returns_every_incident_once_and_only_the_callers(
    client: httpx.AsyncClient, db: AsyncSession, org: Organisation, api_key: str
) -> None:
    expected = await _add_incidents(db, org, 250)
    await _add_incidents(db, await create_org(db, "Globex"), 10)

    seen: list[str] = []
    params: dict = {"limit": 33}
    while True:
        response = await client.get("/incidents", headers=bearer(api_key), params=params)
        body = response.json()
        seen += [item["id"] for item in body["items"]]
        if body["next_cursor"] is None:
            break
        params["cursor"] = body["next_cursor"]

    assert seen == expected


async def test_last_full_page_has_no_next_cursor(
    client: httpx.AsyncClient, db: AsyncSession, org: Organisation, api_key: str
) -> None:
    await _add_incidents(db, org, 20)

    body = (await client.get("/incidents", headers=bearer(api_key))).json()

    assert len(body["items"]) == 20
    assert body["next_cursor"] is None


async def test_items_show_the_best_hypothesis_and_a_short_description(
    client: httpx.AsyncClient, db: AsyncSession, org: Organisation, api_key: str
) -> None:
    incident = await create_incident(db, org, description="x" * 500, status="completed")
    await _add_report(db, incident)

    item = (await client.get("/incidents", headers=bearer(api_key))).json()["items"][0]

    assert item["top_hypothesis_title"] == "Pool"
    assert item["top_hypothesis_confidence"] == 0.9
    assert item["description"] == "x" * 200


async def test_filters(
    client: httpx.AsyncClient, db: AsyncSession, org: Organisation, api_key: str
) -> None:
    alert = await create_incident(db, org, triggered_by="alert", status="failed")
    await create_incident(db, org, status="failed")
    await create_incident(db, org, triggered_by="alert")

    response = await client.get(
        "/incidents",
        headers=bearer(api_key),
        params={"status": "failed", "triggered_by": "alert"},
    )

    assert [item["id"] for item in response.json()["items"]] == [alert.id]


@pytest.mark.parametrize(
    ("params", "status_code"),
    [
        ({"cursor": "nonsense"}, 400),
        ({"limit": 101}, 422),
        ({"limit": 0}, 422),
        ({"status": "unknown"}, 422),
    ],
)
async def test_invalid_parameters_are_rejected(
    client: httpx.AsyncClient, api_key: str, params: dict, status_code: int
) -> None:
    response = await client.get("/incidents", headers=bearer(api_key), params=params)

    assert response.status_code == status_code


@pytest.mark.parametrize("path", ["/incidents", "/incidents/"])
async def test_both_spellings_answer_without_a_redirect(
    client: httpx.AsyncClient, api_key: str, path: str
) -> None:
    listed = await client.get(path, headers=bearer(api_key))
    created = await client.post(
        path,
        headers=bearer(api_key),
        json={
            "description": "Auth service returning 500s",
            "reported_at": "2026-01-01T10:00:00Z",
        },
    )

    assert (listed.status_code, created.status_code) == (200, 202)


@pytest.mark.parametrize("value", ["", "abc", "é", Cursor(datetime(2026, 1, 1), "a").encode()])
def test_foreign_cursors_are_rejected(value: str) -> None:
    with pytest.raises(InvalidCursorError):
        Cursor.decode(value)


async def test_detail_and_report_have_what_the_page_shows(
    client: httpx.AsyncClient, db: AsyncSession, org: Organisation, api_key: str
) -> None:
    incident = await create_incident(db, org, status="completed")
    await _add_report(db, incident)
    commit = {
        "sha": "a" * 40,
        "message": "Change pool size",
        "author": "Dana",
        "committed_at": "2026-01-01T09:50:00Z",
    }
    db.add(
        AgentRun(
            incident_id=incident.id,
            agent_type="deploy_correlation",
            status="completed",
            findings={"commits": [commit]},
        )
    )
    db.add(Feedback(incident_id=incident.id, hypothesis_rank=1, verdict="confirmed"))
    await db.commit()

    url = f"/incidents/{incident.id}"
    detail = (await client.get(url, headers=bearer(api_key))).json()
    report = (await client.get(f"{url}/report", headers=bearer(api_key))).json()

    assert detail["description"] == incident.description
    assert detail["triggered_by"] == "manual"
    assert detail["github_repo_url"] == incident.github_repo_url
    assert report["commits"] == [
        {
            "sha": "a" * 40,
            "message": "Change pool size",
            "author": "Dana",
            "timestamp": "2026-01-01T09:50:00Z",
            "url": f"https://github.com/acme/auth-service/commit/{'a' * 40}",
        }
    ]
    assert report["feedback"] == {
        "hypothesis_rank": 1,
        "verdict": "confirmed",
        "actual_cause": None,
    }
