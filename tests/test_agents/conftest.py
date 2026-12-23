from __future__ import annotations

import json
from collections.abc import Callable
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest

# What a model sometimes returns instead of the JSON it was asked for
UNUSABLE_ANSWERS = ["", "I cannot help with that.", '{"severity": ', "```json\n```"]

FakeLLM = Callable[[ModuleType, object], AsyncMock]


@pytest.fixture
def fake_llm(monkeypatch: pytest.MonkeyPatch) -> FakeLLM:
    """Replace an agent's Gemini client. The answer may be text, data or an error."""

    def install(agent: ModuleType, answer: object) -> AsyncMock:
        ainvoke = AsyncMock(name="ainvoke")
        if isinstance(answer, Exception):
            ainvoke.side_effect = answer
        else:
            content = answer if isinstance(answer, str) else json.dumps(answer)
            ainvoke.return_value = SimpleNamespace(content=content)
        monkeypatch.setattr(agent, "llm", SimpleNamespace(ainvoke=ainvoke))
        return ainvoke

    return install


def prompt_of(ainvoke: AsyncMock) -> str:
    """The text that was sent to the model."""
    (message,) = ainvoke.await_args.args[0]
    return message.content
