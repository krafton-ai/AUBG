"""OpenAI Responses API adapter (extra ``openai``).

Reasoning: the Responses API returns a readable reasoning summary when asked
(``reasoning.summary``); that summary is sent as ``reasoning`` with
``reasoning_kind="summary"``. Encrypted reasoning content is never sent. When
no summary comes back, the model's own ``reasoning`` field is used.
"""

from __future__ import annotations

import base64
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
    Turn,
    UserTurn,
    call_failed,
    call_in_time,
    check_key,
    count_images,
    decision_from_text,
    model_missing,
    parse_arguments,
    safeguard_stop,
)
from aubg.extra import install_hint
from aubg.harness.prompt import decision_schema
from aubg.network import env_setting
from aubg.wire.models import ReasoningKind, Usage


class OpenAIAdapter:
    name = "openai"
    limits_seen = ("ended", "lost", "delayed")
    limit_refusals = 0  # how many calls so far met a limit and were sent again
    provider = "openai"
    max_pictures = MAX_PICTURES
    #: Sound input through the Responses API is not used here.
    accepts_audio = False
    counts_every_call = True

    def __init__(
        self,
        model: str,
        *,
        effort: str | None = "medium",
        summary: str = "auto",
        max_output_tokens: int = 16000,
        api_key: str | None = None,
        client: Any = None,
        **_: Any,
    ) -> None:
        self.model = model
        self._effort = effort
        self._summary = summary
        self._max_out = max_output_tokens
        if client is None:
            try:
                import openai
            except ImportError as exc:
                raise AdapterError(install_hint("openai")) from exc
            try:
                client = openai.OpenAI(
                    api_key=api_key or env_setting("OPENAI_API_KEY") or None,
                    max_retries=0,  # call_in_time sends again
                )
            except openai.OpenAIError as exc:
                raise AdapterError("no model key: set OPENAI_API_KEY") from exc
        self._client = client
        self._answered = False  # whether the provider answered a model call yet
        self._whole: str | None = None  # the key of a conversation that is never cut

    def preflight(self) -> None:
        """Before a game is requested: refuse a key the provider refuses."""
        check_key(
            lambda: self._client.with_options(max_retries=0).models.list(
                timeout=KEY_CHECK_S
            ),
            "OPENAI_API_KEY",
        )

    def model_missing(self) -> bool:
        """Before a game: whether the provider has no model of this name."""
        return model_missing(
            lambda: self._client.with_options(max_retries=0).models.retrieve(
                self.model, timeout=KEY_CHECK_S
            )
        )

    def keep_whole(self, key: str) -> None:
        """Hold a conversation that is never cut (see ``Adapter``)."""
        self._whole = key

    @property
    def effort(self) -> str | None:
        """The reasoning effort sent with every request (None: none is sent); the
        harness declares it as the game's reasoning budget."""
        return self._effort

    def _own_address(self) -> bool:
        """Whether calls go to OpenAI: OPENAI_BASE_URL can name another provider."""
        url = getattr(self._client, "base_url", None)
        host = getattr(url, "host", None) or "api.openai.com"
        return host == "api.openai.com" or host.endswith(".api.openai.com")

    def _failed(self, exc: Exception) -> AdapterError:
        return call_failed(
            exc,
            model=self.model,
            answered=self._answered,
            quota_code=self._own_address(),
        )

    def decide(self, inp: DecisionInput) -> Decision:
        content: list[dict[str, Any]] = [{"type": "input_text", "text": inp.text}]
        for img in inp.images:
            b64 = base64.b64encode(img.data).decode()
            content.append({"type": "input_text", "text": img.label})
            content.append(
                {"type": "input_image", "image_url": f"data:{img.mime};base64,{b64}"}
            )
        kwargs: dict[str, Any] = {
            "model": self.model,
            "instructions": inp.system,
            "input": [{"role": "user", "content": content}],
            "max_output_tokens": self._max_out,
            # verify against the SDK docs: text.format json_schema shape
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "decision",
                    "schema": decision_schema(inp.rules),
                    "strict": False,
                }
            },
        }
        if self._effort:
            # verify against the SDK docs: reasoning.effort / reasoning.summary
            kwargs["reasoning"] = {"effort": self._effort, "summary": self._summary}
        try:
            resp, retries, wall = call_in_time(
                self,
                lambda left: self._client.responses.create(**kwargs, timeout=left),
                inp.timeout_s,
                quota_code=self._own_address(),
            )
        except Exception as exc:  # the SDK raises many error types
            raise self._failed(exc) from exc
        self._answered = True

        summaries: list[str] = []
        for item in getattr(resp, "output", None) or []:
            if getattr(item, "type", None) == "reasoning":
                for part in getattr(item, "summary", None) or []:
                    text = getattr(part, "text", None)
                    if text:
                        summaries.append(text)
        text = getattr(resp, "output_text", "") or ""
        if not text:
            _stopped_by_filter(resp)

        u = getattr(resp, "usage", None)
        in_d = getattr(u, "input_tokens_details", None)
        out_d = getattr(u, "output_tokens_details", None)
        usage = Usage(
            provider=self.provider,
            model=self.model,
            calls=1,
            input_tokens=getattr(u, "input_tokens", None),
            cached_input_tokens=getattr(in_d, "cached_tokens", None),
            cache_write_input_tokens=getattr(in_d, "cache_write_tokens", None),
            output_tokens=getattr(u, "output_tokens", None),
            reasoning_tokens=getattr(out_d, "reasoning_tokens", None),
            image_inputs=len(inp.images),
            model_wall_s=round(wall, 3),
            billing="api",
        )
        return decision_from_text(
            text,
            provider_reasoning="\n\n".join(summaries) or None,
            provider_kind=ReasoningKind.summary,
            usage=usage,
            retries=retries or None,
        )

    # ------------------------------------------------------- tool conversation

    def _image_items(self, images: list[ImageInput]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for img in images:
            b64 = base64.b64encode(img.data).decode()
            if img.label:
                out.append({"type": "input_text", "text": img.label})
            item = {"type": "input_image", "image_url": f"data:{img.mime};base64,{b64}"}
            if self._whole:
                item["detail"] = "original"
            out.append(item)
        return out

    def _input(self, turns: list[Turn]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for turn in turns:
            if isinstance(turn, AssistantTurn):
                items.extend(turn.raw or [])  # the response's own output items
            elif isinstance(turn, UserTurn):
                content = [{"type": "input_text", "text": turn.text}]
                content += self._image_items(turn.images)
                items.append({"role": "user", "content": content})
            else:
                images: list[dict[str, Any]] = []
                for r in turn.results:
                    output: Any = r.text
                    if self._whole:  # the pictures belong to their result
                        output = [{"type": "input_text", "text": r.text}]
                        output += self._image_items(r.images)
                    else:
                        images += self._image_items(r.images)
                    items.append(
                        {
                            "type": "function_call_output",
                            "call_id": r.call_id,
                            "output": output,
                        }
                    )
                if images:  # function outputs carry text; the frames follow
                    items.append({"role": "user", "content": images})
        return items

    def converse(self, inp: ConverseInput) -> ModelTurn:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "instructions": inp.system,
            "input": self._input(inp.turns),
            "tools": [
                {
                    "type": "function",
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.input_schema,
                    "strict": False,
                }
                for t in inp.tools
            ],
            "tool_choice": "none" if inp.no_tools else "auto",
        }
        if self._effort:
            kwargs["reasoning"] = {"effort": self._effort, "summary": self._summary}
        if self._whole:
            kwargs |= {
                "parallel_tool_calls": False,
                "store": False,
                "include": ["reasoning.encrypted_content"],
                "text": {"verbosity": "low"},
                "extra_body": {"prompt_cache_key": self._whole},
            }
            if self._effort:
                kwargs["reasoning"]["context"] = "all_turns"
        else:
            kwargs["max_output_tokens"] = self._max_out
        try:
            resp, retries, wall = call_in_time(
                self,
                lambda left: self._client.responses.create(**kwargs, timeout=left),
                inp.timeout_s,
                quota_code=self._own_address(),
                once=self._whole is not None,
            )
        except Exception as exc:  # the SDK raises many error types
            raise self._failed(exc) from exc
        self._answered = True

        summaries: list[str] = []
        calls: list[ToolCall] = []
        raw: list[dict[str, Any]] = []
        for item in getattr(resp, "output", None) or []:
            raw.append(whole_text(_item_dict(item)))
            kind = getattr(item, "type", None)
            if kind == "reasoning":
                for part in getattr(item, "summary", None) or []:
                    text = getattr(part, "text", None)
                    if text:
                        summaries.append(text)
            elif kind == "function_call":
                args, error = parse_arguments(getattr(item, "arguments", None))
                calls.append(ToolCall(item.call_id, item.name, args, error))
        # A refusal has its own field; the turn then ends without an act, as always.
        text = getattr(resp, "output_text", "") or _refusal(resp)
        status = getattr(resp, "status", None)
        if status == "incomplete":
            _stopped_by_filter(resp)
            raise AdapterError("the model's answer was incomplete")
        return ModelTurn(
            assistant=AssistantTurn(text, calls, raw),
            reasoning="\n\n".join(summaries) or None,
            reasoning_kind=ReasoningKind.summary,
            usage=self._usage(resp, wall, count_images(inp.turns)),
            stop_reason=status,
            retries=retries or None,
        )

    def _usage(self, resp: Any, wall: float, images: int) -> Usage:
        u = getattr(resp, "usage", None)
        in_d = getattr(u, "input_tokens_details", None)
        out_d = getattr(u, "output_tokens_details", None)
        return Usage(
            provider=self.provider,
            model=self.model,
            calls=1,
            input_tokens=getattr(u, "input_tokens", None),
            cached_input_tokens=getattr(in_d, "cached_tokens", None),
            cache_write_input_tokens=getattr(in_d, "cache_write_tokens", None),
            output_tokens=getattr(u, "output_tokens", None),
            reasoning_tokens=getattr(out_d, "reasoning_tokens", None),
            image_inputs=images,
            model_wall_s=round(wall, 3),
            billing="api",
        )


def _refusal(resp: Any) -> str:
    """The model's words when it refused to answer, or ""."""
    for item in getattr(resp, "output", None) or []:
        parts = getattr(item, "content", None)
        for part in parts if isinstance(parts, list) else []:
            if getattr(part, "type", None) == "refusal":
                return str(getattr(part, "refusal", None) or "refusal")
    return ""


def _stopped_by_filter(resp: Any) -> None:
    """Raise when a refusal or OpenAI's content filter is why there is no answer."""
    why = getattr(getattr(resp, "incomplete_details", None), "reason", None)
    if said := _refusal(resp) or (why if why == "content_filter" else ""):
        raise safeguard_stop(said)


def _item_dict(item: Any) -> dict[str, Any]:
    """A response output item as the dict the API takes back as input."""
    if isinstance(item, dict):
        return dict(item)
    dump = getattr(item, "model_dump", None)
    if callable(dump):
        # by_alias: the package's name for the field ``async`` is ``async_``, which
        # OpenAI refuses.
        return dump(exclude_none=True, by_alias=True)
    return {k: v for k, v in vars(item).items() if v is not None}
