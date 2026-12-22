"""Adapter interface between the sample harness and a model.

Two calls, one per harness style:

* ``converse`` (zero-shot style, the default): one step of a tool-calling
  conversation. It takes the whole conversation as provider-neutral turns
  (:class:`ConverseInput`) and returns the model's turn (:class:`ModelTurn`):
  its tool calls, its text and its readable reasoning.
* ``decide`` (json style): one :class:`DecisionInput` (prompt text, images,
  optional sound, the notes file) in, one :class:`Decision` out: the model's
  reasoning, its ``chunk`` and an optional new notes text.

Which text goes into ``reasoning``:

* the provider's own reasoning text when it returns one (a summary for most
  hosted models, ``reasoning_kind="summary"``; raw text from self-hosted open
  models, ``"raw"``);
* otherwise the ``reasoning`` field the model wrote in its JSON answer
  (``"self_report"``).

Encrypted or opaque reasoning items are never sent.

An adapter that streams or retries may also fill ``first_token_s`` and
``retries`` (see :mod:`aubg.timing`); the harness records them locally.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib import import_module
from typing import Any, Protocol

from aubg.wire.models import ReasoningKind, Rules, Usage


class AdapterError(RuntimeError):
    """The model call failed or its answer could not be used."""


class AdapterFatal(AdapterError):
    """The agent cannot play on in this game: its CLI exited with no restart
    left, or its setup cannot play (a failure no later turn recovers from). The
    harness, paused or real-time, ends the game as failed instead of sending
    turns that can only fail."""


@dataclass(frozen=True)
class ImageInput:
    data: bytes
    mime: str
    label: str


@dataclass
class DecisionInput:
    system: str
    text: str
    images: list[ImageInput]
    rules: Rules
    notes: str = ""
    audio_wav: bytes | None = None
    timeout_s: float = 90.0


@dataclass
class Decision:
    reasoning: str
    chunk: list[dict[str, Any]]
    reasoning_kind: ReasoningKind | None = ReasoningKind.self_report
    reasoning_compacted: str | None = None
    notes: str | None = None
    usage: Usage | None = None
    raw_text: str = ""
    extra: dict[str, Any] = field(default_factory=dict)
    # Optional timing only the adapter can see (local ``acts.jsonl`` record):
    # seconds from request sent to the first response byte or token, and how
    # many times the call was retried. Leave None when unknown.
    first_token_s: float | None = None
    retries: int | None = None


class Adapter(Protocol):
    """Optional attributes the harnesses read with ``getattr``: ``accepts_audio``
    (the provider takes sound input) and ``workdir`` (a folder the agent reads
    files in; the zero-shot harness then puts each act's sound there as a WAV
    file when the provider takes no sound) and ``effort`` (the reasoning effort
    the adapter sends the model; the game start declares it as the reasoning
    budget when it is one of the wire's budgets). An adapter that sends no effort
    has no ``effort``."""

    name: str
    provider: str
    model: str

    def decide(self, inp: DecisionInput) -> Decision: ...


# ------------------------------------------------- tool-calling conversations
#
# The zero-shot harness (``aubg.harness.tool_loop``) keeps one conversation per
# match and lets the model call tools. These provider-neutral turns are what
# it holds; each adapter's ``converse`` turns them into its own message format.
# An assistant turn keeps the provider's own content (``raw``) and is sent back
# unchanged, so provider state such as thinking signatures survives.


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    #: Set when the provider's arguments could not be read as a JSON object.
    error: str | None = None


@dataclass
class ToolResult:
    call_id: str
    name: str
    text: str
    images: list[ImageInput] = field(default_factory=list)
    is_error: bool = False
    #: WAV sound, for adapters that take sound (``accepts_audio``).
    audio_wav: bytes | None = None


@dataclass
class UserTurn:
    text: str
    images: list[ImageInput] = field(default_factory=list)
    audio_wav: bytes | None = None


@dataclass
class ToolResultsTurn:
    """The results of every tool call of the assistant turn before it."""

    results: list[ToolResult]


@dataclass
class AssistantTurn:
    text: str
    tool_calls: list[ToolCall]
    #: The provider's own content for this turn, sent back as it came.
    raw: Any = None


Turn = UserTurn | ToolResultsTurn | AssistantTurn


@dataclass
class ConverseInput:
    system: str
    tools: list[ToolSpec]
    turns: list[Turn]
    timeout_s: float = 90.0


@dataclass
class ModelTurn:
    assistant: AssistantTurn
    #: The provider's readable reasoning for this turn (a summary for most
    #: hosted models), or None.
    reasoning: str | None = None
    reasoning_kind: ReasoningKind = ReasoningKind.summary
    usage: Usage | None = None
    stop_reason: str | None = None
    first_token_s: float | None = None
    retries: int | None = None


class ToolAdapter(Adapter, Protocol):
    def converse(self, inp: ConverseInput) -> ModelTurn: ...


def parse_arguments(raw: Any) -> tuple[dict[str, Any], str | None]:
    """A tool call's arguments as a dict, or ``({}, error)``."""
    if isinstance(raw, dict):
        return raw, None
    if isinstance(raw, str):
        try:
            obj = json.loads(raw) if raw.strip() else {}
        except ValueError as exc:
            return {}, f"the arguments are not JSON: {exc}"
        if isinstance(obj, dict):
            return obj, None
    return {}, "the arguments must be a JSON object"


def count_images(turns: list[Turn]) -> int:
    n = 0
    for t in turns:
        if isinstance(t, UserTurn):
            n += len(t.images)
        elif isinstance(t, ToolResultsTurn):
            n += sum(len(r.images) for r in t.results)
    return n


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


def extract_json_object(text: str) -> dict[str, Any]:
    """The first JSON object in a model's text answer (code fences allowed)."""
    stripped = _FENCE.sub("", text.strip())
    try:
        obj = json.loads(stripped)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    dec = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            obj, _ = dec.raw_decode(text[i:])
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    raise AdapterError("the model's answer holds no JSON object")


def decision_from_answer(
    answer: dict[str, Any],
    *,
    provider_reasoning: str | None = None,
    provider_kind: ReasoningKind = ReasoningKind.summary,
    usage: Usage | None = None,
    raw_text: str = "",
) -> Decision:
    """Build a :class:`Decision` from the model's JSON answer."""
    chunk = answer.get("chunk")
    if not isinstance(chunk, list) or not all(isinstance(e, dict) for e in chunk):
        raise AdapterError("the answer's chunk must be a list of objects")
    own = answer.get("reasoning")
    own_text = own.strip() if isinstance(own, str) else ""
    notes = answer.get("notes")
    if provider_reasoning and provider_reasoning.strip():
        reasoning, kind = provider_reasoning.strip(), provider_kind
    elif own_text:
        reasoning, kind = own_text, ReasoningKind.self_report
    else:
        # No reasoning from the provider or the model: the act is sent with
        # none. The server takes it (env 3); it is not scored either way.
        reasoning, kind = "", None
    return Decision(
        reasoning=reasoning,
        chunk=chunk,
        reasoning_kind=kind,
        notes=notes if isinstance(notes, str) else None,
        usage=usage,
        raw_text=raw_text,
    )


# --------------------------------------------------------------------- registry

_REGISTRY: dict[str, str] = {
    "scripted": "aubg.adapters.scripted:ScriptedAdapter",
    "openai": "aubg.adapters.openai:OpenAIAdapter",
    "anthropic": "aubg.adapters.anthropic:AnthropicAdapter",
    "gemini": "aubg.adapters.gemini:GeminiAdapter",
    "openai-compat": "aubg.adapters.openai_compat:OpenAICompatAdapter",
    "codex": "aubg.adapters.codex:CodexAdapter",
    "codex-lean": "aubg.adapters.codex:CodexLeanAdapter",
    "claude-code": "aubg.adapters.claude_code:ClaudeCodeAdapter",
    "antigravity": "aubg.adapters.antigravity:AntigravityAdapter",
}

ADAPTER_NAMES: tuple[str, ...] = tuple(_REGISTRY)
PUBLIC_ADAPTER_NAMES = tuple(name for name in ADAPTER_NAMES if name != "scripted")


def get_adapter(name: str, **kwargs: Any) -> Adapter:
    """Create an adapter by name; provider SDKs are imported only here."""
    target = _REGISTRY.get(name)
    if target is None:
        raise AdapterError(
            f"unknown adapter {name!r}; choose from {PUBLIC_ADAPTER_NAMES}"
        )
    mod_name, cls_name = target.split(":")
    factory: Callable[..., Adapter] = getattr(import_module(mod_name), cls_name)
    return factory(**kwargs)
