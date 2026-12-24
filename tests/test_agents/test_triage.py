from __future__ import annotations

import pytest

from agents import triage
from agents.triage import triage_node
from tests.test_agents.conftest import UNUSABLE_ANSWERS, FakeLLM, prompt_of

STATE = {
    "incident_id": "INC-1",
    "description": "Checkout returns 500s",
    "raw_logs": "\n".join(f"line-{number}" for number in range(1, 301)),
    "reported_at": "2026-01-01T10:00:00Z",
    "affected_services": None,
}
ANSWER = {
    "severity": "high",
    "incident_type": "deployment",
    "affected_services": ["checkout"],
}


async def test_classifies_and_sets_the_window(fake_llm: FakeLLM) -> None:
    fake_llm(triage, ANSWER)

    result = await triage_node(STATE)

    assert result == {
        **ANSWER,
        "investigation_window": {
            "start": "2026-01-01T09:30:00+00:00",
            "end": "2026-01-01T10:00:00+00:00",
        },
    }


async def test_only_the_first_200_log_lines_are_sent(fake_llm: FakeLLM) -> None:
    ainvoke = fake_llm(triage, ANSWER)

    await triage_node(STATE)

    assert "line-200" in prompt_of(ainvoke)
    assert "line-201" not in prompt_of(ainvoke)


async def test_services_named_by_an_alert_win(fake_llm: FakeLLM) -> None:
    fake_llm(triage, ANSWER)

    result = await triage_node({**STATE, "affected_services": ["from-alert"]})

    assert result["affected_services"] == ["from-alert"]


async def test_values_outside_the_allowed_ones_become_unknown(fake_llm: FakeLLM) -> None:
    fake_llm(
        triage,
        {"severity": "huge", "incident_type": "alien", "affected_services": "checkout"},
    )

    result = await triage_node(STATE)

    assert result["severity"] == "unknown"
    assert result["incident_type"] == "unknown"
    assert result["affected_services"] == []


async def test_json_inside_a_markdown_block_is_understood(fake_llm: FakeLLM) -> None:
    fake_llm(triage, '```json\n{"severity": "low"}\n```')

    assert (await triage_node(STATE))["severity"] == "low"


@pytest.mark.parametrize("answer", [*UNUSABLE_ANSWERS, TimeoutError("slow")])
async def test_unusable_answer_keeps_the_window(
    fake_llm: FakeLLM, answer: object
) -> None:
    fake_llm(triage, answer)

    result = await triage_node(STATE)

    assert result["severity"] == "unknown"
    assert result["investigation_window"]["end"] == "2026-01-01T10:00:00+00:00"
