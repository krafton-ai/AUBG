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
from dataclasses import dataclass, field, replace
from importlib import import_module
from typing import Any, Protocol

from aubg.network import hide_proxy_passwords
from aubg.wire.models import ReasoningKind, Rules, Usage


class AdapterError(RuntimeError):
    """The model call failed or its answer could not be used."""

    #: Whether a limit of the provider's refused the call: a 429, or a used-up quota.
    limited = False
    #: Whether the model gave no answer in the time it had.
    timed_out = False

    def __init__(self, *args: object) -> None:
        # An agent's own error text is in some of these, and may name its proxy.
        super().__init__(
            *(hide_proxy_passwords(a) if isinstance(a, str) else a for a in args)
        )


class AdapterFatal(AdapterError):
    """The agent cannot play on in this game: its CLI exited with no restart
    left, or its setup cannot play (a failure no later turn recovers from). The
    harness, paused or real-time, ends the game as failed instead of sending
    turns that can only fail; a resumed game stays open while no act of this command
    was accepted."""


#: How the adapters close the words of an :class:`AdapterFatal`. The harness takes them
#: off when it leaves the game open (``SampleHarness._stays_open``).
ENDS_GAME = "; ending the game as failed"


def usage_limit(agent: str, how: str, resets: str = "") -> AdapterFatal:
    """The end of a game whose agent used up its account's limit: every later turn
    would be refused the same way, so the game ends instead of missing decisions
    until its act timeout. Fixed words and the reset time, never the agent's own
    line: no account or token can reach it."""
    # "hit your ... limit", as the agents' own usage-limit errors say; a script
    # around the client may match these exact words.
    when = f"; resets {resets}" if resets else ""
    err = AdapterFatal(
        f"{agent} hit your usage limit ({how}: quota reached{when}); "
        "no turn can play until the quota resets or another sign-in is used" + ENDS_GAME
    )
    err.limited = True
    return err


#: How long the free look at the model key may take before a game is requested.
KEY_CHECK_S = 10.0


#: The providers' words for a key that is itself wrong: OpenAI, Anthropic, Gemini. A
#: 401 or 403 in other words can be a good key that may not list models.
BAD_KEY = re.compile(
    r"invalid_api_key|incorrect api key|invalid x-api-key|invalid bearer token"
    r"|api key not valid|api_key_invalid",
    re.IGNORECASE,
)
#: ... and for a model that is not there, or not for this account.
BAD_MODEL = re.compile(
    r"model_not_found|model is not supported when using"
    r"|issue with the selected model",
    re.IGNORECASE,
)


#: How a provider says that a filter stopped this one input: OpenRouter's fields and
#: types and its guardrail's words, and the words of Mistral's guardrail. A spending
#: limit that OpenRouter also calls a guardrail reads otherwise ("Budget limit exceeded").
FLAGGED = re.compile(
    r"\bflagged_input\b|\bcontent_policy_violation\b"
    r"|\berror_type\W{1,5}refusal\b"
    r"|\brequest blocked: |\bblocked by guardrail\b",
    re.IGNORECASE,
)
#: OpenAI's code for a conversation it stopped; it asks not to send the request again.
CONVERSATION_STOPPED = "misalignment_policy_violation"


def key_refused(exc: Exception) -> bool:
    """Whether an SDK error says that the key itself is wrong."""
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    return status in (400, 401, 403) and BAD_KEY.search(str(exc)) is not None


def input_refused(status: Any, said: str) -> bool:
    """Whether a 403 is about this one input, which a filter flagged, and not about the
    key. The next frame may pass."""
    return status == 403 and FLAGGED.search(said) is not None


def first_call_refused(status: Any, said: str) -> bool:
    """Whether a refusal of a game's first model call would meet every later one: the
    key or the login (401, 403), or the model (404) is refused."""
    if input_refused(status, said):
        return False
    return (
        status in (401, 403, 404)
        or BAD_KEY.search(said) is not None
        or BAD_MODEL.search(said) is not None
    )


def refused_at_first(
    who: str,
    model: str,
    why: str,
    check: str = "the key or login, the model's name and that your account may use it",
) -> AdapterFatal:
    """The end of the game when its first model call is refused for good."""
    why = why.rstrip(". \n")  # the provider's own sentence may end with a stop
    return AdapterFatal(
        f"{who} refused the first call to model {model!r}: {why}. Check {check}"
    )


def check_key(list_models: Callable[[], Any], variable: str) -> None:
    """Ask the provider for its model list, a free call, and raise ``AdapterError``
    when it says that the key is wrong. Any other failure passes, since a good key may
    be one that cannot list models: the first model call decides."""
    try:
        list_models()
    except Exception as exc:  # the SDKs raise many error types
        if key_refused(exc):
            raise AdapterError(
                f"the model provider refused your key ({variable}): {exc}"
            ) from exc


def model_missing(get_model: Callable[[], Any]) -> bool:
    """Whether the provider, asked for one model by its name (a free call), answers
    that it has none (404). Any other failure is no answer to that."""
    try:
        get_model()
    except Exception as exc:  # the SDKs raise many error types
        return not_found(exc)
    return False


def not_found(exc: Exception) -> bool:
    """Whether a provider's error is its 404."""
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    return status == 404


#: Anthropic's words for an account with nothing left: no credit, or its own spend
#: limit reached. It answers both with a plain 400.
NOTHING_LEFT = re.compile(
    r"credit balance is too low|reached your specified (?:\w+ )?API usage limits",
    re.IGNORECASE,
)


#: OpenAI's codes for the same, all in a 429: no credit, or a limit that somebody set. A
#: rate limit has other codes (``rate_limit_exceeded``, ``slow_down``).
QUOTA_CODE = re.compile(
    r"insufficient_quota|credit_balance_exhausted|organization_usage_limit_exceeded"
    r"|(?:organization|project|api_key)_spend_limit_exceeded"
)


#: Anthropic's code for the month's limit of the account's tier, in a 429 as well.
TIER_LIMIT = "enforced_spend_limit_reached"


def passes_by_itself(refusal: Any) -> bool:
    """Whether a 402 (``refusal``: the response) is over in a moment. OpenRouter holds
    back an account's requests while the cost of the last ones is still being settled.
    That is a 402 as well, but it names this limit, and it says when to try again."""
    if (getattr(refusal, "headers", None) or {}).get("Retry-After"):
        return True
    try:
        metadata = refusal.json()["error"]["metadata"]
        return (
            metadata.get("limit_source") == "openrouter_in_flight_budget"
            or metadata.get("reason") == "in_flight_budget_exhausted"
        )
    except (AttributeError, KeyError, RuntimeError, TypeError, ValueError):
        return False  # no response, or an answer in another form


def quota_used_up(
    status: Any, said: str, refusal: Any = None, *, quota_code: bool = False
) -> bool:
    """Whether a provider's API says that the account has nothing left: a 402 that does
    not pass by itself, a 429 with one of OpenAI's codes for it (``insufficient_quota``,
    ``credit_balance_exhausted``, ``organization_usage_limit_exceeded`` and
    ``organization_``, ``project_`` or ``api_key_spend_limit_exceeded``) or Anthropic's
    (``enforced_spend_limit_reached``), or a 400 in Anthropic's words. ``quota_code``: whether that 429 can be believed. Alibaba (Qwen)
    gives ``insufficient_quota`` and OpenAI's words for the tokens of one minute, so an
    address that is not OpenAI's own says nothing by it. Any other 429 is a rate limit,
    which passes. Gemini says a used-up day in the same words as a used-up minute, so
    there it is a missed call."""
    return (
        (status == 402 and not passes_by_itself(refusal))
        or (status == 429 and quota_code and QUOTA_CODE.search(said) is not None)
        or (status == 429 and TIER_LIMIT in said)
        or (status == 400 and NOTHING_LEFT.search(said) is not None)
    )


def _said(exc: Exception) -> str:
    # The newer openai libraries keep the provider's code and type out of the text.
    return f"{exc} {getattr(exc, 'code', '')} {getattr(exc, 'type', '')}"


#: A refusal with one of these that does not end the game is a limit that passes.
LIMITED = (402, 429)


def call_failed(
    exc: Exception, *, model: str, answered: bool, quota_code: bool = False
) -> AdapterError:
    """The error for a failed model call. A key or a model the provider refuses before
    it ``answered`` any call will not start to work, so the game ends; later the same
    status may pass, and the call is only missed. ``quota_code``: see
    :func:`quota_used_up`."""
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    said = _said(exc)
    refusal = getattr(exc, "response", None)
    if quota_used_up(status, said, refusal, quota_code=quota_code):
        return usage_limit("the model provider", f"HTTP {status}")
    if not answered and first_call_refused(status, said):
        if CONVERSATION_STOPPED in said:
            return refused_at_first(
                "the model provider",
                model,
                str(exc),
                "the provider's page about this code; the key is not the cause",
            )
        return refused_at_first("the model provider", model, str(exc))
    return call_missed(
        f"model call failed: {exc}",
        limited=status in LIMITED,
        timed_out=no_answer_in_time(exc),
    )


def no_answer_in_time(exc: BaseException) -> bool:
    """Whether a call failed because the model did not answer in the time it had. The
    providers' packages name it ``APITimeoutError`` or ``ReadTimeout``; a connection that
    could not be made in time says nothing about the model."""
    if getattr(exc, "status", None) == "DEADLINE_EXCEEDED":  # Google's own words
        return True
    named = {type(e).__name__ for e in (exc, exc.__cause__) if e is not None}
    return not named & {"ConnectTimeout", "PoolTimeout"} and not named.isdisjoint(
        {"APITimeoutError", "ReadTimeout", "TimeoutError"}
    )


def answered_late() -> AdapterError:
    """The error for a decision whose time ran out before the model's answer."""
    return call_missed("the model did not answer in time", timed_out=True)


def call_missed(
    text: str, *, limited: bool = False, timed_out: bool = False
) -> AdapterError:
    """The error for a call that may pass later; ``limited``: a rate limit refused it;
    ``timed_out``: the model gave no answer in the time it had."""
    err = AdapterError(text)
    err.limited = limited
    err.timed_out = timed_out
    return err


#: How the error of an answer that a safeguard stopped begins (``aubg.still`` reads it).
SAFEGUARDS = "the model's own safeguards stopped its answer"


def safeguard_stop(details: Any = None) -> AdapterError:
    """The error for an answer that the model's own safeguards, or its provider's
    filter, stopped (the stop reason ``refusal``); *details*: the provider's words, or
    its ``stop_details``."""
    if not isinstance(details, str):
        details = getattr(details, "category", None)
    said = " ".join((details or "").removeprefix("API Error:").split())
    if len(said) > 300:  # whole sentences
        said = said[:300].rpartition(". ")[0] or said[:300]
    said = said.removesuffix(".")
    return AdapterError(
        f"{SAFEGUARDS} (not the game server)" + (f": {said}" if said else "")
    )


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
    #: The ``reasoning`` the model wrote in its answer, also when ``reasoning``
    #: holds the provider's text.
    own_reasoning: str = ""

    def without_provider_reasoning(self) -> Decision:
        """This decision with the model's own ``reasoning`` text only."""
        if self.reasoning_kind in (None, ReasoningKind.self_report):
            return replace(self, reasoning_compacted=None)
        own = self.own_reasoning
        return replace(
            self,
            reasoning=own,
            reasoning_kind=ReasoningKind.self_report if own else None,
            reasoning_compacted=None,
        )


class Adapter(Protocol):
    """Optional attributes the harnesses read with ``getattr``: ``accepts_audio``
    (the provider takes sound input) and ``workdir`` (a folder the agent reads
    files in; the zero-shot harness then puts each act's sound there as a WAV
    file when the provider takes no sound) and ``effort`` (the reasoning effort
    the adapter sends the model; the game start declares it as the reasoning
    budget when it is one of the wire's budgets). An adapter that sends no effort
    has no ``effort``. ``limits_seen`` names the outcomes of a provider limit
    the adapter can see (:mod:`aubg.harness.limits`); the others are recorded
    as not known. ``counts_every_call`` is true while the adapter's answers carry the
    token counts of every model call it made, so the harness can say at the game's end
    that no call is missing; leave it out when a call may go uncounted, such as one the
    provider's library sent again by itself.

    ``keep_whole(key)`` is there when ``converse`` can hold a conversation that is never
    cut (AUBG Harness, :mod:`aubg.harness.aubg_harness`). From then on it sends pictures
    inside the tool results they belong to, asks for one tool call at a time where the
    provider can, tries a failed call once only (the harness waits and tries again), and
    lets the provider cache the conversation (``key`` names it)."""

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
    #: The answer is to be words only, although the tools stay named.
    no_tools: bool = False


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
        own_reasoning=own_text,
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
