from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
import respx
from sqlalchemy.ext.asyncio import AsyncSession

from agents import deploy_correlation
from agents.deploy_correlation import correlate_deploys_node
from agents.report import _notes
from models.incident import Organisation
from tests.factories import connect_github
from tests.github_fake import INSTALLATION_ID, FakeGitHub
from tests.test_agents.conftest import UNUSABLE_ANSWERS, FakeLLM, prompt_of

COMMITS = "https://api.github.com/repos/acme/auth-service/commits"
COMMIT = {
    "sha": "a" * 40,
    "commit": {
        "message": "Change pool size",
        "author": {"name": "Dana", "date": "2026-01-01T09:50:00Z"},
    },
}


def _state(org: Organisation, url: str = "https://github.com/acme/auth-service") -> dict:
    return {
        "incident_id": "INC-1",
        "organisation_id": str(org.id),
        "github_repo_url": url,
        "investigation_window": {
            "start": "2026-01-01T09:30:00+00:00",
            "end": "2026-01-01T10:00:00+00:00",
        },
    }


@respx.mock
async def test_connected_repository_is_read_with_its_own_token(
    db: AsyncSession,
    org: Organisation,
    github: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await connect_github(
        db, org, installation_id=INSTALLATION_ID, account_login="acme"
    )
    listing = respx.get(COMMITS).respond(200, json=[COMMIT])
    respx.get(f"{COMMITS}/{COMMIT['sha']}").respond(
        200, json={"files": [{"filename": "config.yaml", "additions": 1}]}
    )
    verdict = {
        "most_likely_commit_sha": "aaaaaaa",
        "correlation_confidence": 0.8,
        "verdict": "likely",
        "reasoning": "timing",
    }
    monkeypatch.setattr(
        deploy_correlation, "_reason_over_deploys", AsyncMock(return_value=verdict)
    )

    result = await correlate_deploys_node(_state(org))

    assert result["deploy_findings"]["commits_found"] == 1
    assert listing.calls.last.request.headers["Authorization"] == (
        "Bearer ghs_installation"
    )


async def test_without_github_the_analysis_goes_on_with_a_note(
    org: Organisation,
) -> None:
    result = await correlate_deploys_node(_state(org))

    assert "errors" not in result
    assert _notes(result["deploy_findings"]) == [
        "Deployments were not checked: GitHub not connected for acme"
    ]


async def test_an_unusable_url_is_skipped(org: Organisation) -> None:
    result = await correlate_deploys_node(_state(org, "https://github.com/acme/.."))

    assert "errors" not in result
    assert result["deploy_findings"]["skipped_reason"]


async def test_commits_are_sent_and_the_confidence_is_kept_in_range(
    fake_llm: FakeLLM,
) -> None:
    commit = {
        "short_sha": "aaaaaaa",
        "author": "Dana",
        "message": "Change pool size",
        "committed_at": "2026-01-01T09:50:00Z",
        "changed_files": ["config.yaml"],
        "risk_signals": ["High-risk file changed: config.yaml"],
    }
    ainvoke = fake_llm(
        deploy_correlation,
        {"most_likely_commit_sha": "aaaaaaa", "correlation_confidence": 3},
    )

    result = await deploy_correlation._reason_over_deploys([commit], None)

    assert result["most_likely_commit_sha"] == "aaaaaaa"
    assert result["correlation_confidence"] == 1.0
    assert "High-risk file changed: config.yaml" in prompt_of(ainvoke)


async def test_no_commits_need_no_model_call(fake_llm: FakeLLM) -> None:
    ainvoke = fake_llm(deploy_correlation, {})

    result = await deploy_correlation._reason_over_deploys([], None)

    assert result["correlation_confidence"] == 0.0
    ainvoke.assert_not_called()


@pytest.mark.parametrize("answer", [*UNUSABLE_ANSWERS, TimeoutError("slow")])
async def test_unusable_answer_blames_no_commit(
    fake_llm: FakeLLM, answer: object
) -> None:
    fake_llm(deploy_correlation, answer)
    commit = {"short_sha": "a", "author": "", "message": "", "committed_at": ""}

    result = await deploy_correlation._reason_over_deploys([commit], None)

    assert result["most_likely_commit_sha"] is None
    assert "manual correlation required" in result["verdict"]
