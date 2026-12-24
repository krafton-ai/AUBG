"""A fixed-script adapter for this package's own tests."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from aubg.adapters.base import (
    AssistantTurn,
    ConverseInput,
    Decision,
    DecisionInput,
    ModelTurn,
    ToolCall,
)
from aubg.wire.models import ReasoningKind, Usage

DEFAULT_SCRIPT: tuple[dict[str, Any], ...] = (
    {
        "reasoning": "scripted: walk forward",
        "chunk": [{"keys": ["w"], "repeat": 20}],
    },
    {
        "reasoning": "scripted: sprint forward and turn a little right",
        "chunk": [{"keys": ["w", "LeftShift"], "repeat": 15}, {"dx": 40, "repeat": 5}],
    },
)


class ScriptedAdapter:
    """Cycles through ``script`` entries ``{"reasoning", "chunk", "notes"?}``.

    ``script`` may also be a callable ``(input, call_index) -> dict``, where the
    input is a :class:`DecisionInput` (``decide``) or a :class:`ConverseInput`
    (``converse``).

    In a tool conversation (``converse``) an entry is played as one ``act``
    call with its ``chunk`` and ``reasoning``. ``{"end_turn": True}`` ends the
    turn without a tool call, and ``{"tool_calls": [{"name", "arguments"}]}``
    makes exactly those calls.
    """

    name = "scripted"
    limits_seen = ("ended", "lost", "delayed")  # it asks no model
    provider = "scripted"
    accepts_audio = True

    def __init__(
        self,
        script: Sequence[dict[str, Any]]
        | Callable[[DecisionInput, int], dict[str, Any]]
        | None = None,
        model: str = "scripted",
        **_: Any,
    ) -> None:
        self.model = model
        self._script = script if script is not None else DEFAULT_SCRIPT
        self.calls: list[DecisionInput] = []
        self.converse_calls: list[ConverseInput] = []

    def decide(self, inp: DecisionInput) -> Decision:
        i = len(self.calls)
        self.calls.append(inp)
        if callable(self._script):
            entry = self._script(inp, i)
        else:
            entry = self._script[i % len(self._script)]
        return Decision(
            reasoning=str(entry["reasoning"]),
            chunk=[dict(e) for e in entry["chunk"]],
            reasoning_kind=ReasoningKind.self_report,
            notes=entry.get("notes"),
            # No model is called, so the reported model cost is $0. A game
            # on the server still uses 1 of the key's games.
            usage=Usage(
                provider="scripted", model=self.model, calls=0, usd_estimate=0.0
            ),
        )

    def converse(self, inp: ConverseInput) -> ModelTurn:
        i = len(self.converse_calls)
        # The harness grows one turn list; keep this call's view of it.
        inp = ConverseInput(inp.system, inp.tools, list(inp.turns), inp.timeout_s)
        self.converse_calls.append(inp)
        if callable(self._script):
            entry = self._script(inp, i)
        else:
            entry = self._script[i % len(self._script)]
        if entry.get("end_turn"):
            calls: list[ToolCall] = []
        elif "tool_calls" in entry:
            calls = [
                ToolCall(f"call-{i}-{n}", c["name"], dict(c.get("arguments") or {}))
                for n, c in enumerate(entry["tool_calls"])
            ]
        else:
            args = {"chunk": [dict(e) for e in entry["chunk"]]}
            if entry.get("reasoning"):
                args["reasoning"] = str(entry["reasoning"])
            calls = [ToolCall(f"call-{i}", "act", args)]
        return ModelTurn(
            assistant=AssistantTurn(str(entry.get("text", "")), calls, raw=entry),
            reasoning=entry.get("thinking"),
            reasoning_kind=ReasoningKind.summary,
            usage=Usage(
                provider="scripted", model=self.model, calls=0, usd_estimate=0.0
            ),
        )
