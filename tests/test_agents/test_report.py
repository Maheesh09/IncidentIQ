from __future__ import annotations

import pytest

from agents import report
from agents.report import generate_report_node
from tests.test_agents.conftest import UNUSABLE_ANSWERS, FakeLLM

HYPOTHESES = [
    {
        "rank": 1,
        "confidence": 0.9,
        "root_cause": "Pool too small",
        "evidence": ["commit aaaaaaa"],
        "reasoning": "timing",
    }
]
STATE = {
    "incident_id": "INC-1",
    "description": "Checkout returns 500s",
    "severity": "high",
    "hypotheses": HYPOTHESES,
    "log_findings": {"first_error_timestamp": "2026-01-01T09:45:00"},
    "deploy_findings": {"commits": [], "skipped_reason": "GitHub not connected for acme"},
    "errors": ["log_analysis: slow"],
}
ANSWER = {
    "summary": "The pool was too small",
    "timeline": ["09:45 first error"],
    "immediate_fix": "Raise the pool size",
    "prevention_note": "Alert on pool usage",
    "root_causes": HYPOTHESES,
}


async def test_report_has_the_answer_and_what_was_skipped(fake_llm: FakeLLM) -> None:
    fake_llm(report, ANSWER)

    final_report = (await generate_report_node(STATE))["final_report"]

    assert ANSWER.items() <= final_report.items()
    assert final_report["incident_id"] == "INC-1"
    assert final_report["errors_during_analysis"] == ["log_analysis: slow"]
    assert final_report["notes"] == [
        "Deployments were not checked: GitHub not connected for acme"
    ]


@pytest.mark.parametrize("answer", [*UNUSABLE_ANSWERS, TimeoutError("slow")])
async def test_unusable_answer_still_delivers_the_hypotheses(
    fake_llm: FakeLLM, answer: object
) -> None:
    fake_llm(report, answer)

    final_report = (await generate_report_node(STATE))["final_report"]

    assert final_report["root_causes"] == HYPOTHESES
    assert "Manual review" in final_report["summary"]
    assert final_report["timeline"] == [
        "2026-01-01T09:45:00 — First error detected in logs"
    ]
