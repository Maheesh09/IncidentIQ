from __future__ import annotations

import pytest

from tools.log_parser import parse_log_line, parse_logs


@pytest.mark.parametrize(
    ("line", "timestamp", "level", "severity"),
    [
        ("2026-01-01T10:00:00Z ERROR boom", "2026-01-01T10:00:00", "ERROR", 3),
        ("01/02/2026 10:00:00 fatal boom", "01/02/2026 10:00:00", "FATAL", 5),
        ("Jan  2 10:00:00 host WARN slow", "Jan  2 10:00:00", "WARN", 2),
        ("no level here", None, None, 0),
        ("terrors are not errors", None, None, 0),
    ],
)
def test_fields_of_a_line(
    line: str, timestamp: str | None, level: str | None, severity: int
) -> None:
    parsed = parse_log_line(line, 7)

    assert (parsed["timestamp"], parsed["level"], parsed["severity"]) == (
        timestamp,
        level,
        severity,
    )
    assert parsed["line_number"] == 7


def test_repeated_errors_are_one_pattern_and_warnings_are_none() -> None:
    result = parse_logs("ERROR boom\nERROR boom\nWARN slow\nERROR other")

    assert result["error_patterns"] == ["ERROR boom", "ERROR other"]
    assert len(result["error_lines"]) == 3
    assert result["error_frequency"] is None


def test_stack_traces_are_collected() -> None:
    result = parse_logs(
        "INFO ok\n"
        "Traceback (most recent call last):\n"
        "ConnectionError: refused\n"
        "at Checkout.pay(Checkout.java:42)"
    )

    assert len(result["stack_traces"]) == 3


def test_error_spike_without_earlier_errors() -> None:
    result = parse_logs(
        "2026-01-01T10:00:00 ERROR a\n2026-01-01T10:01:00 ERROR b\nERROR undated",
        window_start="2026-01-01T09:30:00+00:00",
    )

    assert result["error_frequency"] == {
        "before_window": 0,
        "after_window": 2,
        "spike_ratio": 2.0,
    }


def test_huge_input_is_limited() -> None:
    lines = [f"ERROR ConnectionError: number {number}" for number in range(500)]

    result = parse_logs("\n".join(lines))

    assert len(result["error_patterns"]) == 50
    assert len(result["stack_traces"]) == 20


def test_empty_input() -> None:
    result = parse_logs("")

    assert result["total_lines"] == 0
    assert result["first_error_timestamp"] is None
