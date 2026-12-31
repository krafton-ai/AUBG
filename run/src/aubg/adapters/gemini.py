"""Gemini adapter via the ``google-genai`` SDK (extra ``gemini``).

Reasoning: with ``include_thoughts=True`` the API returns thought summaries as
parts marked ``thought``; they are sent as ``reasoning`` with
``reasoning_kind="summary"``. Otherwise the model's own ``reasoning`` field is
used. Sound goes to the model whenever the harness gives it.
"""

from __future__ import annotations

import math
import os
import re
from typing import Any

from aubg.act import whole_text
from aubg.adapters.base import (
    KEY_CHECK_S,
    MAX_PICTURES,
    NEW_SOUND,
    AdapterError,
    AssistantTurn,
    ConverseInput,
    Decision,
    DecisionInput,
    ImageInput,
    ModelTurn,
    ToolCall,
    ToolResult,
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
from aubg.network import env_setting
from aubg.wire.models import ReasoningKind, Usage

#: Google's package tells the server the time of a call, and the server answers a short
#: one with an error. It is never told less than this; our own wait stays as short as it is.
SERVER_TIME_S = 10


def _vertex_switch() -> str | None:
    """The variable that sends the calls of Google's package to Vertex AI, or None. The
    package takes the first of the two that is set."""
    for name in ("GOOGLE_GENAI_USE_ENTERPRISE", "GOOGLE_GENAI_USE_VERTEXAI"):
        if (value := os.environ.get(name)) is not None:
            return name if value.lower() in ("true", "1") else None
    return None


def _no_google_login(exc: Exception) -> bool:
    """Whether *exc* is google-auth's word that there is no login, or that a new one is
    needed. Its error for a network that fails is none, nor is one it calls passing."""
    names = [(kind.__module__, kind.__name__) for kind in type(exc).__mro__]
    return (
        any(module.startswith("google.auth") for module, _ in names)
        and "TransportError" not in {name for _, name in names}
        and not getattr(exc, "retryable", False)
    )


def _no_vertex(exc: Exception) -> str:
    why = str(exc).rstrip(". ") or type(exc).__name__
    return (
        f"{_vertex_switch()} is set, so the calls go to Vertex AI, and that has "
        f"no Google login to use: {why}. Sign in with `gcloud auth application-default login`, or "
        "unset that variable and set GEMINI_API_KEY"
    )


#: The id this adapter gives a tool call that came without one.
OWN_ID = re.compile(r"call-\d+")


class GeminiAdapter:
    name = "gemini"
    limits_seen = ("ended", "lost", "delayed")
    limit_refusals = 0  # how many calls so far met a limit and were sent again
    provider = "google"
    max_pictures = MAX_PICTURES
    #: Sound is sent whenever the harness gives it.
    accepts_audio = True
    counts_every_call = True
    #: The thinking level of a conversation that is never cut (:meth:`keep_whole`).
    _level: str | None = None

    def __init__(
        self,
        model: str,
        *,
        thinking_budget: int | None = None,
        effort: str | None = None,
        api_key: str | None = None,
        client: Any = None,
        **_: Any,
    ) -> None:
        self.model = model
        self._budget = thinking_budget
        self._asked_effort = effort
        try:
            from google.genai import types
        except ImportError as exc:
            raise AdapterError(install_hint("gemini")) from exc
        self._types = types
        if client is None:
            from google import genai

            try:
                client = genai.Client(
                    api_key=api_key or env_setting("GEMINI_API_KEY") or None
                )
            except ValueError as exc:
                raise AdapterError("no model key: set GEMINI_API_KEY") from exc
            except Exception as exc:  # google-auth's own: no Google login
                if _vertex_switch() is None or not _no_google_login(exc):
                    raise
                raise AdapterError(_no_vertex(exc)) from exc
        self._client = client
        #: Google's package sends the calls to Vertex AI, by a setting of its own.
        self._vertex = bool(getattr(client, "vertexai", False))
        self._answered = False  # whether the provider answered a model call yet

    @property
    def notice(self) -> str | None:
        """What to tell the player before a game: the key is not used as they think."""
        if not (self._vertex and env_setting("GEMINI_API_KEY")):
            return None
        return (
            f"{_vertex_switch()} is set, so the calls go to Vertex AI and not to the "
            "Gemini API, although GEMINI_API_KEY is set. Unset it to play on the "
            "Gemini API with that key."
        )

    def _generate(
        self, contents: list[Any], config: Any, timeout_s: float
    ) -> tuple[Any, float, int]:
        """The answer, the seconds it took and how often the call was sent again."""

        def send(left: float) -> Any:
            server_s = max(SERVER_TIME_S, math.ceil(left))
            config.http_options = self._types.HttpOptions(
                timeout=int(left * 1000), headers={"X-Server-Timeout": str(server_s)}
            )
            return self._client.models.generate_content(
                model=self.model, contents=contents, config=config
            )

        try:
            # In a conversation that is never cut the harness tries again itself.
            once = self._level is not None
            resp, retries, wall = call_in_time(self, send, timeout_s, once=once)
        except Exception as exc:  # the SDK raises many error types
            raise call_failed(exc, model=self.model, answered=self._answered) from exc
        self._answered = True
        return resp, wall, retries

    def keep_whole(self, key: str) -> None:
        """Hold a conversation that is never cut (see ``Adapter``). Only then ``--effort``
        is sent, as Gemini's thinking level. Google's cache needs no ``key``."""
        needed = ("ThinkingLevel", "FunctionResponsePart")
        if not all(hasattr(self._types, name) for name in needed):
            raise AdapterError(
                "this needs google-genai 1.56 or newer: pip install -U google-genai"
            )
        level = self._asked_effort or "medium"
        known = [x.value for x in self._types.ThinkingLevel]
        known = [x.lower() for x in known if x != "THINKING_LEVEL_UNSPECIFIED"]
        if level not in known:
            raise AdapterError(
                f"--effort {level!r} is not one of Gemini's thinking levels "
                f"({', '.join(known)})"
            )
        self._level = self.effort = level  # sent from now on, so also declared

    def preflight(self) -> None:
        """Before a game is requested: refuse a key the provider refuses, and Vertex AI
        without a Google login: no call would get out."""
        no_login: list[Exception] = []

        def list_models() -> None:
            try:
                self._client.models.list(
                    config={
                        "page_size": 1,
                        "http_options": {"timeout": int(KEY_CHECK_S * 1000)},
                    }
                )
            except Exception as exc:
                if _no_google_login(exc):
                    no_login.append(exc)
                raise

        check_key(list_models, "GEMINI_API_KEY")
        if self._vertex and no_login:
            raise AdapterError(_no_vertex(no_login[0])) from no_login[0]

    def model_missing(self) -> bool:
        """For ``aubg doctor``: whether the provider has no model of this name."""
        return model_missing(
            lambda: self._client.models.get(
                model=self.model,
                config={"http_options": {"timeout": int(KEY_CHECK_S * 1000)}},
            )
        )

    def decide(self, inp: DecisionInput) -> Decision:
        t = self._types
        contents: list[Any] = []
        for img in inp.images:
            contents.append(img.label)
            contents.append(t.Part.from_bytes(data=img.data, mime_type=img.mime))
        if inp.audio_wav:
            contents.append(NEW_SOUND)
            contents.append(
                t.Part.from_bytes(data=inp.audio_wav, mime_type="audio/wav")
            )
        contents.append(inp.text)
        thinking: dict[str, Any] = {"include_thoughts": True}
        if self._budget is not None:
            thinking["thinking_budget"] = self._budget
        # verify against the SDK docs: config field names and timeout handling
        config = t.GenerateContentConfig(
            system_instruction=inp.system,
            thinking_config=t.ThinkingConfig(**thinking),
            response_mime_type="application/json",
        )
        resp, wall, retries = self._generate(contents, config, inp.timeout_s)

        thoughts: list[str] = []
        texts: list[str] = []
        for cand in (getattr(resp, "candidates", None) or [])[:1]:
            parts = getattr(getattr(cand, "content", None), "parts", None) or []
            for part in parts:
                text = getattr(part, "text", None)
                if not text:
                    continue
                (thoughts if getattr(part, "thought", False) else texts).append(text)
        text = "".join(texts)
        if not text:
            _stopped_by_filter(resp)

        m = getattr(resp, "usage_metadata", None)
        cand_tokens = getattr(m, "candidates_token_count", None)
        thought_tokens = getattr(m, "thoughts_token_count", None)
        out_tokens = (
            None
            if cand_tokens is None and thought_tokens is None
            else (cand_tokens or 0) + (thought_tokens or 0)
        )
        usage = Usage(
            provider=self.provider,
            model=self.model,
            calls=1,
            input_tokens=getattr(m, "prompt_token_count", None),
            cached_input_tokens=getattr(m, "cached_content_token_count", None),
            output_tokens=out_tokens,
            reasoning_tokens=thought_tokens,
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

    def _image_parts(self, images: list[ImageInput]) -> list[Any]:
        t = self._types
        out: list[Any] = []
        for img in images:
            if img.label:
                out.append(t.Part.from_text(text=img.label))
            out.append(t.Part.from_bytes(data=img.data, mime_type=img.mime))
        return out

    def _whole_contents(self, turns: list[Turn]) -> list[Any]:
        """The contents of a conversation that is never cut: each picture inside its
        tool result, and user messages in a row as one. Tool results and a user message
        stay apart, since Vertex AI refuses a content that mixes them."""
        t = self._types
        contents: list[Any] = []
        before: type[Turn] | None = None
        for turn in turns:
            if isinstance(turn, AssistantTurn):
                if getattr(turn.raw, "parts", None):
                    contents.append(turn.raw)
                    before = AssistantTurn
                continue
            if isinstance(turn, UserTurn):
                parts = [t.Part.from_text(text=turn.text)]
                parts += self._image_parts(turn.images)
                if before is UserTurn:
                    contents[-1].parts.extend(parts)
                    continue
            else:
                parts = [self._result_part(r) for r in turn.results]
            contents.append(t.Content(role="user", parts=parts))
            before = type(turn)
        return contents

    def _result_part(self, r: ToolResult) -> Any:
        t = self._types
        pictures = [
            t.FunctionResponsePart(
                inline_data=t.FunctionResponseBlob(mime_type=img.mime, data=img.data)
            )
            for img in r.images
        ]
        return t.Part(
            function_response=t.FunctionResponse(
                # an id that this adapter made up itself is not Google's to know
                id=None if OWN_ID.fullmatch(r.call_id) else r.call_id,
                name=r.name,
                response={"output": r.text},
                parts=pictures or None,
            )
        )

    def _contents(self, turns: list[Turn]) -> list[Any]:
        if self._level:
            return self._whole_contents(turns)
        t = self._types
        contents: list[Any] = []
        for turn in turns:
            if isinstance(turn, AssistantTurn):
                if turn.raw is not None and getattr(turn.raw, "parts", None):
                    contents.append(turn.raw)  # the model's content, signatures kept
                continue
            if isinstance(turn, UserTurn):
                parts = [t.Part.from_text(text=turn.text)]
                parts += self._image_parts(turn.images)
                if turn.audio_wav:
                    parts.append(
                        t.Part.from_bytes(data=turn.audio_wav, mime_type="audio/wav")
                    )
            else:
                parts = []
                for r in turn.results:
                    key = "error" if r.is_error else "result"
                    parts.append(
                        t.Part(
                            function_response=t.FunctionResponse(
                                id=r.call_id, name=r.name, response={key: r.text}
                            )
                        )
                    )
                for r in turn.results:
                    parts += self._image_parts(r.images)
                    if r.audio_wav:
                        parts.append(t.Part.from_text(text="Sound of the chunk:"))
                        parts.append(
                            t.Part.from_bytes(data=r.audio_wav, mime_type="audio/wav")
                        )
            contents.append(t.Content(role="user", parts=parts))
        return contents

    def converse(self, inp: ConverseInput) -> ModelTurn:
        t = self._types
        thinking: dict[str, Any] = {"include_thoughts": True}
        if self._level:
            thinking["thinking_level"] = self._level.upper()
        elif self._budget is not None:
            thinking["thinking_budget"] = self._budget
        # verify against the SDK docs: parameters_json_schema and tool_config
        offered: dict[str, Any] = {}
        if not inp.no_tools:
            offered["tools"] = [
                t.Tool(
                    function_declarations=[
                        t.FunctionDeclaration(
                            name=spec.name,
                            description=spec.description,
                            parameters_json_schema=spec.input_schema,
                        )
                        for spec in inp.tools
                    ]
                )
            ]
            offered["tool_config"] = t.ToolConfig(
                function_calling_config=t.FunctionCallingConfig(mode="AUTO")
            )
        config = t.GenerateContentConfig(
            system_instruction=inp.system,
            thinking_config=t.ThinkingConfig(**thinking),
            **offered,
        )
        resp, wall, retries = self._generate(
            self._contents(inp.turns), config, inp.timeout_s
        )

        cands = getattr(resp, "candidates", None) or []
        if not cands or getattr(cands[0], "content", None) is None:
            _stopped_by_filter(resp)
            raise AdapterError("the model returned no content")
        content = _whole_content(cands[0].content)
        thoughts: list[str] = []
        texts: list[str] = []
        calls: list[ToolCall] = []
        for i, part in enumerate(getattr(content, "parts", None) or []):
            fc = getattr(part, "function_call", None)
            if fc is not None:
                args, error = parse_arguments(dict(getattr(fc, "args", None) or {}))
                call_id = getattr(fc, "id", None) or f"call-{i}"
                calls.append(ToolCall(call_id, fc.name, args, error))
                continue
            text = getattr(part, "text", None)
            if text:
                (thoughts if getattr(part, "thought", False) else texts).append(text)
        m = getattr(resp, "usage_metadata", None)
        cand_tokens = getattr(m, "candidates_token_count", None)
        thought_tokens = getattr(m, "thoughts_token_count", None)
        out_tokens = (
            None
            if cand_tokens is None and thought_tokens is None
            else (cand_tokens or 0) + (thought_tokens or 0)
        )
        usage = Usage(
            provider=self.provider,
            model=self.model,
            calls=1,
            input_tokens=getattr(m, "prompt_token_count", None),
            cached_input_tokens=getattr(m, "cached_content_token_count", None),
            output_tokens=out_tokens,
            reasoning_tokens=thought_tokens,
            image_inputs=count_images(inp.turns),
            model_wall_s=round(wall, 3),
            billing="api",
        )
        finish = getattr(cands[0], "finish_reason", None)
        return ModelTurn(
            assistant=AssistantTurn("".join(texts), calls, content),
            reasoning="\n\n".join(thoughts) or None,
            reasoning_kind=ReasoningKind.summary,
            usage=usage,
            stop_reason=None if finish is None else str(finish),
            retries=retries or None,
        )


#: Google's finish reasons for an answer that a filter stopped. A blocked input has a
#: ``block_reason`` and no answer at all.
_FILTERED = ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION")


def _stopped_by_filter(resp: Any) -> None:
    """Raise when one of Google's filters is why there is no answer."""

    def word(value: Any) -> str:
        return str(getattr(value, "value", None) or value or "")

    blocked = getattr(getattr(resp, "prompt_feedback", None), "block_reason", None)
    cands = getattr(resp, "candidates", None) or []
    finish = word(getattr(cands[0], "finish_reason", None)) if cands else ""
    if said := word(blocked) or (finish if finish in _FILTERED else ""):
        raise safeguard_stop(said)


def _whole_content(content: Any) -> Any:
    """The model's content, signatures kept, without half an emoji (``whole_text``)."""
    dump = getattr(content, "model_dump", None)
    said = dump(exclude_none=True) if callable(dump) else None
    whole = whole_text(said)
    return content if whole == said else type(content).model_validate(whole)
