"""Anthropic Messages API adapter (extra ``anthropic``).

Reasoning: adaptive thinking with ``display="summarized"`` returns readable
thinking summaries; they are sent as ``reasoning`` with
``reasoning_kind="summary"``. When none come back, the model's own
``reasoning`` field is used. Server-side model fallbacks are deliberately not
enabled: a benchmark entry must be played by the model it names, so a refusal
is reported as a failed decision instead.
"""

from __future__ import annotations

import base64
import os
import time
from typing import Any

from aubg.adapters.base import (
    AdapterError,
    AssistantTurn,
    ConverseInput,
    Decision,
    DecisionInput,
    ImageInput,
    ModelTurn,
    ToolCall,
    Turn,
    UserTurn,
    count_images,
    decision_from_answer,
    extract_json_object,
    parse_arguments,
)
from aubg.extra import install_hint
from aubg.wire.models import ReasoningKind, Usage


class AnthropicAdapter:
    name = "anthropic"
    provider = "anthropic"
    #: The Messages API takes no sound input.
    accepts_audio = False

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
        self._max_tokens = max_tokens
        if client is None:
            try:
                import anthropic
            except ImportError as exc:
                raise AdapterError(install_hint("anthropic")) from exc
            client = anthropic.Anthropic(
                api_key=api_key or os.environ.get("ANTHROPIC_API_KEY")
            )
        self._client = client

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
            "timeout": inp.timeout_s,
        }
        if self._effort:
            kwargs["output_config"] = {"effort": self._effort}
        t0 = time.monotonic()
        try:
            resp = self._client.messages.create(**kwargs)
        except Exception as exc:  # the SDK raises many error types
            raise AdapterError(f"model call failed: {exc}") from exc
        wall = time.monotonic() - t0
        if getattr(resp, "stop_reason", None) == "refusal":
            raise AdapterError("the model declined this request")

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
        return decision_from_answer(
            extract_json_object(text),
            provider_reasoning="\n\n".join(thoughts) or None,
            provider_kind=ReasoningKind.summary,
            usage=usage,
            raw_text=text,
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
            out.append({"type": "text", "text": img.label})
            out.append(self._image(img))
        return out

    def _messages(self, turns: list[Turn]) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        for turn in turns:
            if isinstance(turn, AssistantTurn):
                if turn.raw:  # an empty assistant message is refused; skip it
                    messages.append({"role": "assistant", "content": turn.raw})
                continue
            if isinstance(turn, UserTurn):
                content = [{"type": "text", "text": turn.text}]
                content += self._images(turn.images)
            else:
                content = []
                for r in turn.results:
                    block: dict[str, Any] = {
                        "type": "tool_result",
                        "tool_use_id": r.call_id,
                        "content": [{"type": "text", "text": r.text}]
                        + self._images(r.images),
                    }
                    if r.is_error:
                        block["is_error"] = True
                    content.append(block)
            if messages and messages[-1]["role"] == "user":
                messages[-1]["content"].extend(content)  # one user turn
            else:
                messages.append({"role": "user", "content": content})
        if messages and messages[-1]["role"] == "user":
            # One cache breakpoint on the newest block: the conversation only
            # grows, so each call reads the previous one's prefix from cache.
            last = dict(messages[-1]["content"][-1])
            last["cache_control"] = {"type": "ephemeral"}
            messages[-1]["content"][-1] = last
        return messages

    def converse(self, inp: ConverseInput) -> ModelTurn:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self._max_tokens,
            "system": inp.system,
            "messages": self._messages(inp.turns),
            "tools": [
                {
                    "name": t.name,
                    "description": t.description,
                    "input_schema": t.input_schema,
                }
                for t in inp.tools
            ],
            "tool_choice": {"type": "auto"},
            "thinking": {"type": "adaptive", "display": "summarized"},
            "timeout": inp.timeout_s,
        }
        if self._effort:
            kwargs["output_config"] = {"effort": self._effort}
        t0 = time.monotonic()
        try:
            resp = self._client.messages.create(**kwargs)
        except Exception as exc:  # the SDK raises many error types
            raise AdapterError(f"model call failed: {exc}") from exc
        wall = time.monotonic() - t0
        stop = getattr(resp, "stop_reason", None)
        if stop == "refusal":
            raise AdapterError("the model declined this request")
        if stop == "max_tokens":
            # A tool call cut off at the token limit holds a partial input.
            raise AdapterError("the model's answer hit max_tokens")

        thoughts: list[str] = []
        texts: list[str] = []
        calls: list[ToolCall] = []
        raw: list[dict[str, Any]] = []
        for block in getattr(resp, "content", None) or []:
            raw.append(_block_dict(block))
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


def _block_dict(block: Any) -> dict[str, Any]:
    """A response content block as the dict the API takes back."""
    if isinstance(block, dict):
        return dict(block)
    dump = getattr(block, "model_dump", None)
    if callable(dump):
        return dump(exclude_none=True)
    return {k: v for k, v in vars(block).items() if v is not None}
