"""What the player reads when turns pass without an act: the agent's own answer."""

from __future__ import annotations

from typing import Any

import pytest

from aubg.adapters.base import AssistantTurn, ModelTurn, ToolCall
from aubg.harness import loop


@pytest.fixture
def said(monkeypatch):
    lines: list[str] = []
    monkeypatch.setattr(loop, "report", lambda text, *a, **_: lines.append(text % a))
    return lines


class Bare:
    _no_act_turns = 0


def answer(harness: Any, text: str, *tools: str) -> None:
    calls = [ToolCall(str(i), name, {}) for i, name in enumerate(tools)]
    turn = ModelTurn(assistant=AssistantTurn(text, calls, raw=None))
    loop.SampleHarness._turn_answered(harness, turn)


def test_turns_without_an_act_show_what_the_agent_answered(said):
    game = Bare()
    for n in range(1, 10):
        answer(game, f"I cannot play this. {n}")
    assert said == [
        f"{n} turns in a row without an act. The agent answered: I cannot play this. {n}"
        for n in (2, 4, 8)
    ]


def test_an_act_starts_the_count_again_and_another_tool_does_not(said):
    game = Bare()
    answer(game, "thinking")
    answer(game, "", "act")
    answer(game, "thinking")
    assert said == []
    answer(game, "", "frames")
    answer(game, "  ")
    assert said == ["2 turns in a row without an act. The agent answered without text."]


def test_a_long_answer_is_cut(said):
    game = Bare()
    for _ in range(2):
        answer(game, "x" * 5000)
    assert len(said[0]) < loop.MAX_ERROR_TEXT_BYTES + 100
