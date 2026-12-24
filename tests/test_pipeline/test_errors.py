from __future__ import annotations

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
