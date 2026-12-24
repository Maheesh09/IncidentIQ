from __future__ import annotations

import pytest

from agents import log_analysis
from agents.log_analysis import analyze_logs_node
from tests.test_agents.conftest import UNUSABLE_ANSWERS, FakeLLM, prompt_of

STATE = {
    "incident_id": "INC-1",
    "raw_logs": (
        "2026-01-01T09:00:00 ERROR early failure\n"
        "2026-01-01T09:40:00 INFO user secret-customer-name logged in\n"
        "2026-01-01T09:45:00 ERROR pool exhausted\n"
        "2026-01-01T09:46:00 ERROR pool exhausted again\n"
    ),
    "investigation_window": {"start": "2026-01-01T09:30:00+00:00"},
    "affected_services": ["checkout"],
}
ANSWER = {
    "anomalies": ["spike"],
    "log_summary": "The pool is exhausted",
    "likely_component": "db-pool",
    "reasoning": "timing",
}


async def test_combines_parsed_facts_with_the_models_reasoning(
    fake_llm: FakeLLM,
) -> None:
    fake_llm(log_analysis, ANSWER)

    findings = (await analyze_logs_node(STATE))["log_findings"]

    assert findings["total_lines"] == 4
    assert findings["error_count"] == 3
    assert findings["first_error_timestamp"] == "2026-01-01T09:00:00"
    assert findings["error_frequency"] == {
        "before_window": 1,
        "after_window": 2,
        "spike_ratio": 2.0,
    }
    assert ANSWER.items() <= findings.items()


async def test_lines_without_errors_are_not_sent(fake_llm: FakeLLM) -> None:
    ainvoke = fake_llm(log_analysis, ANSWER)

    await analyze_logs_node(STATE)

    assert "pool exhausted" in prompt_of(ainvoke)
    assert "secret-customer-name" not in prompt_of(ainvoke)


async def test_no_logs_is_an_error_without_a_model_call(fake_llm: FakeLLM) -> None:
    ainvoke = fake_llm(log_analysis, ANSWER)

    result = await analyze_logs_node({**STATE, "raw_logs": ""})

    assert result["log_findings"] is None
    assert result["errors"] == ["log_analysis: no raw logs available"]
    ainvoke.assert_not_called()


@pytest.mark.parametrize("answer", [*UNUSABLE_ANSWERS, TimeoutError("slow")])
async def test_unusable_answer_keeps_the_parsed_facts(
    fake_llm: FakeLLM, answer: object
) -> None:
    fake_llm(log_analysis, answer)

    findings = (await analyze_logs_node(STATE))["log_findings"]

    assert findings["error_count"] == 3
    assert findings["log_summary"].startswith("LLM reasoning failed")
