from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from agents import synthesis
from agents.synthesis import synthesize_node
from models.incident import Feedback, Organisation
from tests.factories import create_incident
from tests.test_agents.conftest import UNUSABLE_ANSWERS, FakeLLM, prompt_of


def _state(org: Organisation) -> dict:
    return {
        "incident_id": "INC-1",
        "organisation_id": str(org.id),
        "description": "Checkout returns 500s",
        "log_findings": {"log_summary": "The pool is exhausted"},
        "deploy_findings": None,
        "errors": ["deploy_correlation: GitHub rate limit exceeded"],
    }


def _hypothesis(cause: str, confidence: object) -> dict:
    return {"rank": 1, "confidence": confidence, "root_cause": cause}


async def test_hypotheses_are_ranked_limited_and_cleaned(
    org: Organisation, fake_llm: FakeLLM
) -> None:
    answer = [
        _hypothesis("weak", 0.2),
        _hypothesis("too sure", 1.7),
        _hypothesis("text number", "0.5"),
        _hypothesis("fourth", 0.9),
    ]
    fake_llm(synthesis, {"hypotheses": answer})

    hypotheses = (await synthesize_node(_state(org)))["hypotheses"]

    assert [(h["rank"], h["root_cause"], h["confidence"]) for h in hypotheses] == [
        (1, "too sure", 1.0),
        (2, "text number", 0.5),
        (3, "weak", 0.2),
    ]
    assert hypotheses[0]["evidence"] == []


async def test_prompt_has_the_findings_errors_and_past_feedback(
    db: AsyncSession, org: Organisation, fake_llm: FakeLLM
) -> None:
    past = await create_incident(db, org, status="completed")
    db.add(
        Feedback(
            incident_id=past.id,
            hypothesis_rank=1,
            verdict="rejected",
            actual_cause="expired certificate",
        )
    )
    await db.commit()
    ainvoke = fake_llm(synthesis, {"hypotheses": []})

    await synthesize_node(_state(org))

    prompt = prompt_of(ainvoke)
    assert "The pool is exhausted" in prompt
    assert "GitHub rate limit exceeded" in prompt
    assert "expired certificate" in prompt


@pytest.mark.parametrize("answer", [*UNUSABLE_ANSWERS, TimeoutError("slow")])
async def test_unusable_answer_gives_one_hypothesis_without_confidence(
    org: Organisation, fake_llm: FakeLLM, answer: object
) -> None:
    fake_llm(synthesis, answer)

    (hypothesis,) = (await synthesize_node(_state(org)))["hypotheses"]

    assert hypothesis["confidence"] == 0.0
    assert "manual analysis required" in hypothesis["root_cause"]
