from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from pipeline import graph, retry
from pipeline.graph import build_graph


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retry, "RETRY_DELAY_SECONDS", 0)


async def test_errors_of_parallel_agents_are_all_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def nothing(_state: dict) -> dict:
        return {"severity": "high"}

    async def broken_logs(_state: dict) -> dict:
        return {"log_findings": None, "errors": ["log_analysis: broken"]}

    async def broken_deploys(_state: dict) -> dict:
        return {"deploy_findings": None, "errors": ["deploy_correlation: broken"]}

    monkeypatch.setattr(graph, "triage_node", nothing)
    monkeypatch.setattr(graph, "analyze_logs_node", broken_logs)
    monkeypatch.setattr(graph, "correlate_deploys_node", broken_deploys)
    monkeypatch.setattr(graph, "synthesize_node", nothing)
    monkeypatch.setattr(graph, "generate_report_node", nothing)

    final_state = await build_graph().ainvoke({"incident_id": "INC-1", "errors": []})

    assert sorted(final_state["errors"]) == [
        "deploy_correlation: broken",
        "log_analysis: broken",
    ]


async def test_a_failed_agent_runs_a_second_time() -> None:
    results = [{"errors": ["log_analysis: timeout"]}, {"log_findings": {"ok": True}}]

    async def analyze_logs_node(_state: dict) -> dict:
        return results.pop(0)

    result = await retry.with_retry(analyze_logs_node)({"incident_id": "INC-1"})

    assert result == {"log_findings": {"ok": True}}


async def test_agents_run_in_the_right_order(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    both_started = asyncio.Barrier(2)

    def agent(name: str, *, parallel: bool = False) -> Callable:
        async def node(_state: dict) -> dict:
            events.append(f"{name} starts")
            if parallel:
                # Only passes if the other agent runs at the same time
                await asyncio.wait_for(both_started.wait(), timeout=5)
            events.append(f"{name} ends")
            return {"errors": []}

        return node

    monkeypatch.setattr(graph, "triage_node", agent("triage"))
    monkeypatch.setattr(graph, "analyze_logs_node", agent("logs", parallel=True))
    monkeypatch.setattr(graph, "correlate_deploys_node", agent("deploys", parallel=True))
    monkeypatch.setattr(graph, "synthesize_node", agent("synthesis"))
    monkeypatch.setattr(graph, "generate_report_node", agent("report"))

    await build_graph().ainvoke({"incident_id": "INC-1", "errors": []})

    assert events[:2] == ["triage starts", "triage ends"]
    assert set(events[2:6]) == {
        "logs starts", "logs ends", "deploys starts", "deploys ends"
    }
    assert events[6:] == [
        "synthesis starts", "synthesis ends", "report starts", "report ends"
    ]


async def test_an_agent_that_keeps_raising_becomes_an_error() -> None:
    async def triage_node(_state: dict) -> dict:
        raise ConnectionError("Gemini is down")

    result = await retry.with_retry(triage_node)({"incident_id": "INC-1"})

    assert result == {
        "errors": ["triage_node: all 2 attempts failed — Gemini is down"]
    }
