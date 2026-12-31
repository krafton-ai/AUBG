"""Anthropic Messages API adapter (extra ``anthropic``).

Reasoning: adaptive thinking with ``display="summarized"`` returns readable
thinking summaries; they are sent as ``reasoning`` with
``reasoning_kind="summary"``. When none come back, the model's own
``reasoning`` field is used. Server-side model fallbacks are deliberately not
enabled: a benchmark entry must be played by the model it names, so a refusal
is reported as a failed decision instead.

A thinking block is valid only behind the messages it was made after, and newer
models refuse a request with one that is not. The harness takes older pictures out
of the conversation, so the blocks made before such a change are left out from then
on; the model's texts and tool calls stay.
"""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

from aubg.act import whole_text
from aubg.adapters.base import (
    KEY_CHECK_S,
    MAX_PICTURES,
    AdapterError,
    AssistantTurn,
    ConverseInput,
    Decision,
    DecisionInput,
    ImageInput,
    ModelTurn,
    ToolCall,
    ToolResultsTurn,
    Turn,
    UserTurn,
    call_failed,
    call_in_time,
    check_key,
    count_images,
    decision_from_text,
    not_found,
    parse_arguments,
    safeguard_stop,
)
from aubg.extra import install_hint
from aubg.network import env_setting
from aubg.wire.models import ReasoningKind, Usage

#: The efforts of the Messages API, lowest first.
LEVELS = ("low", "medium", "high", "xhigh", "max")


#: The most tokens of one answer in a conversation that is never cut.
WHOLE_MAX_TOKENS = 32_000


class AnthropicAdapter:
    name = "anthropic"
    limits_seen = ("ended", "lost", "delayed")
    limit_refusals = 0  # how many calls so far met a limit and were sent again
    provider = "anthropic"
    max_pictures = MAX_PICTURES
    #: The Messages API takes no sound input.
    accepts_audio = False
    counts_every_call = True

    def __init__(
        self,
        model: str,
        *,
        effort: str | None = "medium",
        max_tokens: int = 16000,
        api_key: str | None = None,
        client: Any = None,
        **_: Any,
    ) -> None:
        self.model = model
        self._effort = effort
        #: ``aubg doctor`` without ``--effort``: any effort of the model will do.
        self.any_effort = False
        self._max_tokens = max_tokens
        #: What stood before each thinking block that is still sent back (a digest),
        #: and before the answer to the newest request.
        self._made_after: dict[str, str] = {}
        self._sent = ""
        if client is None:
            try:
                import anthropic
            except ImportError as exc:
                raise AdapterError(install_hint("anthropic")) from exc
            client = anthropic.Anthropic(
                api_key=api_key or env_setting("ANTHROPIC_API_KEY") or None,
                max_retries=0,  # call_in_time sends again
            )
            # The SDK builds a client without any credential and fails at each call.
            if not any(
                getattr(client, name, None)
                for name in ("api_key", "auth_token", "credentials")
            ):
                raise AdapterError("no model key: set ANTHROPIC_API_KEY")
        self._client = client
        self._whole = False  # a conversation that is never cut
        self._answered = False  # whether the provider answered a model call yet
        self._no_model = False  # whether it said that it has no model of this name

    def preflight(self) -> None:
        """Before a game is requested: refuse a key the provider refuses."""
        check_key(
            lambda: self._client.with_options(max_retries=0).models.list(
                limit=1, timeout=KEY_CHECK_S
            ),
            "ANTHROPIC_API_KEY",
        )
        self._check_model()

    def _check_model(self) -> None:
        """Before a game is requested: refuse a model or an effort that this adapter's
        calls would be refused for, by what the provider says the model can do. No
        answer, or an endpoint that says nothing about it, stops nothing."""
        if self.model == self.name:
            return  # ``aubg doctor`` without ``--model``
        try:
            info = self._client.with_options(max_retries=0).models.retrieve(
                self.model, timeout=KEY_CHECK_S
            )
            can = info.model_dump()["capabilities"]
            adaptive = can["thinking"]["types"]["adaptive"]["supported"]
            levels = {
                name: level["supported"]
                for name, level in can["effort"].items()
                if isinstance(level, dict)
            }
        except Exception as exc:  # the SDK raises many error types
            self._no_model = not_found(exc)
            return
        if adaptive is False:
            raise AdapterError(
                f"model {self.model!r} has no adaptive thinking, which this adapter "
                "asks for in every call. Pick a newer model"
            )
        if levels.get(self._effort or "") is False and not self.any_effort:
            has = ", ".join(name for name in LEVELS if levels.get(name)) or "none"
            raise AdapterError(
                f"model {self.model!r} has no effort {self._effort!r}. It has: {has}"
            )

    def model_missing(self) -> bool:
        """Before a game: whether the provider has no model of this name, by its
        answer to :meth:`preflight`."""
        return self._no_model

    def keep_whole(self, key: str) -> None:
        """Hold a conversation that is never cut (see ``Adapter``). The cache here goes
        by the messages themselves, so it needs no ``key``."""
        self._whole = True
        self._max_tokens = max(self._max_tokens, WHOLE_MAX_TOKENS)

    @property
    def effort(self) -> str | None:
        """The reasoning effort sent with every request (None: none is sent); the
        harness declares it as the game's reasoning budget."""
        return self._effort

    def decide(self, inp: DecisionInput) -> Decision:
        content: list[dict[str, Any]] = []
        for img in inp.images:
            content.append({"type": "text", "text": img.label})
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": img.mime,
                        "data": base64.standard_b64encode(img.data).decode(),
                    },
                }
            )
        content.append({"type": "text", "text": inp.text})
        kwargs: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self._max_tokens,
            "system": inp.system,
            "messages": [{"role": "user", "content": content}],
            "thinking": {"type": "adaptive", "display": "summarized"},
        }
        if self._effort:
            kwargs["output_config"] = {"effort": self._effort}
        try:
            resp, retries, wall = call_in_time(
                self,
                lambda left: self._client.messages.create(**kwargs, timeout=left),
                inp.timeout_s,
            )
        except Exception as exc:  # the SDK raises many error types
            raise call_failed(exc, model=self.model, answered=self._answered) from exc
        self._answered = True
        if getattr(resp, "stop_reason", None) == "refusal":
            raise safeguard_stop(getattr(resp, "stop_details", None))

        thoughts: list[str] = []
        texts: list[str] = []
        for block in getattr(resp, "content", None) or []:
            kind = getattr(block, "type", None)
            if kind == "thinking" and getattr(block, "thinking", ""):
                thoughts.append(block.thinking)
            elif kind == "text":
                texts.append(block.text)
        text = "\n".join(texts)

        u = getattr(resp, "usage", None)
        uncached = getattr(u, "input_tokens", None)
        read = getattr(u, "cache_read_input_tokens", None) or 0
        written = getattr(u, "cache_creation_input_tokens", None) or 0
        usage = Usage(
            provider=self.provider,
            model=self.model,
            calls=1,
            # Usage.input_tokens counts every input token, cached ones included.
            input_tokens=None if uncached is None else uncached + read + written,
            cached_input_tokens=read,
            cache_write_input_tokens=written,
            output_tokens=getattr(u, "output_tokens", None),
            image_inputs=len(inp.images),
            model_wall_s=round(wall, 3),
            billing="api",
        )
        return decision_from_text(
            text,
            provider_reasoning="\n\n".join(thoughts) or None,
            provider_kind=ReasoningKind.summary,
            usage=usage,
            retries=retries or None,
        )

    # ------------------------------------------------------- tool conversation

    @staticmethod
    def _image(img: ImageInput) -> dict[str, Any]:
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": img.mime,
                "data": base64.standard_b64encode(img.data).decode(),
            },
        }

    def _images(self, images: list[ImageInput]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for img in images:
            if img.label:
                out.append({"type": "text", "text": img.label})
            out.append(self._image(img))
        return out

    def _messages(self, system: str, turns: list[Turn]) -> list[dict[str, Any]]:
        self._leave_out_stale_thinking(system, turns)
        messages: list[dict[str, Any]] = []
        settled: list[dict[str, Any]] = []
        for turn in turns:
            if isinstance(turn, AssistantTurn):
                content = [b for b in turn.raw or [] if self._sent_back(b)]
                if content:  # an empty assistant message is refused; skip it
                    messages.append({"role": "assistant", "content": content})
                continue
            content = self._user_content(turn)
            if turn.settled:
                settled.append(content[-1])
            if messages and messages[-1]["role"] == "user":
                messages[-1]["content"].extend(content)  # one user turn
            else:
                messages.append({"role": "user", "content": content})
        if messages and messages[-1]["role"] == "user":
            # A cache breakpoint on the newest block: each call reads what is
            # unchanged since the previous one from the cache. Two more where the last
            # two cuts ended: the call after a cut reads up to the older one, which is
            # too far behind the newest block to be found from there (20 blocks).
            for block in (messages[-1]["content"][-1], *settled[-2:]):
                block["cache_control"] = {"type": "ephemeral"}
        return messages

    def _user_content(self, turn: UserTurn | ToolResultsTurn) -> list[dict[str, Any]]:
        if isinstance(turn, UserTurn):
            text = {"type": "text", "text": turn.text}
            return [text, *self._images(turn.images)]
        content: list[dict[str, Any]] = []
        for r in turn.results:
            block: dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": r.call_id,
                "content": [{"type": "text", "text": r.text}, *self._images(r.images)],
            }
            if r.is_error:
                block["is_error"] = True
            content.append(block)
        return content

    def _sent_back(self, block: dict[str, Any]) -> bool:
        return not _is_thinking(block) or _key(block) in self._made_after

    def _leave_out_stale_thinking(self, system: str, turns: list[Turn]) -> None:
        """Forget every thinking block up to the last one whose earlier messages
        changed since it was made. Only a leading run may go, never a block between
        two that stay, and one that is out stays out."""
        seen = hashlib.sha256(system.encode())
        thinking: list[str] = []
        stale = 0
        for turn in turns:
            if isinstance(turn, AssistantTurn):
                blocks = turn.raw or []
                before = seen.hexdigest()
                for block in filter(_is_thinking, blocks):
                    thinking.append(_key(block))
                    if self._made_after.get(thinking[-1]) != before:
                        stale = len(thinking)
                content = [b for b in blocks if not _is_thinking(b)]
            else:
                content = self._user_content(turn)
            seen.update(_key([type(turn).__name__, content]).encode())
        for key in thinking[:stale]:
            self._made_after.pop(key, None)
        self._sent = seen.hexdigest()

    def converse(self, inp: ConverseInput) -> ModelTurn:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self._max_tokens,
            "system": inp.system,
            "messages": self._messages(inp.system, inp.turns),
            "tools": [
                {
                    "name": t.name,
                    "description": t.description,
                    "input_schema": t.input_schema,
                }
                for t in inp.tools
            ],
            "tool_choice": {"type": "none" if inp.no_tools else "auto"},
            "thinking": {"type": "adaptive", "display": "summarized"},
        }
        if self._effort:
            kwargs["output_config"] = {"effort": self._effort}
        if self._whole:
            # A second cache mark, for the part that is the same in the whole game.
            mark = {"cache_control": {"type": "ephemeral"}}
            kwargs["system"] = [{"type": "text", "text": inp.system, **mark}]
            if not inp.no_tools:
                kwargs["tool_choice"]["disable_parallel_tool_use"] = True
        try:
            resp, retries, wall = call_in_time(
                self,
                lambda left: self._client.messages.create(**kwargs, timeout=left),
                inp.timeout_s,
                once=self._whole,
            )
        except Exception as exc:  # the SDK raises many error types
            raise call_failed(exc, model=self.model, answered=self._answered) from exc
        self._answered = True
        stop = getattr(resp, "stop_reason", None)
        if stop == "refusal":
            raise safeguard_stop(getattr(resp, "stop_details", None))
        if stop == "max_tokens":
            # A tool call cut off at the token limit holds a partial input.
            raise AdapterError("the model's answer hit max_tokens")
        if stop == "model_context_window_exceeded":  # cut off as well
            raise AdapterError(f"the model's answer was cut: {stop}")

        thoughts: list[str] = []
        texts: list[str] = []
        calls: list[ToolCall] = []
        raw: list[dict[str, Any]] = []
        for block in getattr(resp, "content", None) or []:
            raw.append(whole_text(_block_dict(block)))
            if _is_thinking(raw[-1]):
                self._made_after[_key(raw[-1])] = self._sent
            kind = getattr(block, "type", None)
            if kind == "thinking" and getattr(block, "thinking", ""):
                thoughts.append(block.thinking)
            elif kind == "text":
                texts.append(block.text)
            elif kind == "tool_use":
                args, error = parse_arguments(getattr(block, "input", None))
                calls.append(ToolCall(block.id, block.name, args, error))
        return ModelTurn(
            assistant=AssistantTurn("\n".join(texts), calls, raw),
            reasoning="\n\n".join(thoughts) or None,
            reasoning_kind=ReasoningKind.summary,
            usage=self._usage(resp, wall, count_images(inp.turns)),
            stop_reason=stop,
            retries=retries or None,
        )

    def _usage(self, resp: Any, wall: float, images: int) -> Usage:
        u = getattr(resp, "usage", None)
        uncached = getattr(u, "input_tokens", None)
        read = getattr(u, "cache_read_input_tokens", None) or 0
        written = getattr(u, "cache_creation_input_tokens", None) or 0
        return Usage(
            provider=self.provider,
            model=self.model,
            calls=1,
            input_tokens=None if uncached is None else uncached + read + written,
            cached_input_tokens=read,
            cache_write_input_tokens=written,
            output_tokens=getattr(u, "output_tokens", None),
            image_inputs=images,
            model_wall_s=round(wall, 3),
            billing="api",
        )


def _is_thinking(block: dict[str, Any]) -> bool:
    return block.get("type") in ("thinking", "redacted_thinking")


def _key(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


def _block_dict(block: Any) -> dict[str, Any]:
    """A response content block as the dict the API takes back."""
    if isinstance(block, dict):
        return dict(block)
    dump = getattr(block, "model_dump", None)
    if callable(dump):
        return dump(exclude_none=True)
    return {k: v for k, v in vars(block).items() if v is not None}
