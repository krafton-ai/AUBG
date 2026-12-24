"""Gemini adapter via the ``google-genai`` SDK (extra ``gemini``).

Reasoning: with ``include_thoughts=True`` the API returns thought summaries as
parts marked ``thought``; they are sent as ``reasoning`` with
``reasoning_kind="summary"``. Otherwise the model's own ``reasoning`` field is
used. Sound can be passed to the model with ``send_audio=True``.
"""

from __future__ import annotations

import os
import time
from typing import Any

from aubg.adapters.base import (
    KEY_CHECK_S,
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
    check_key,
    count_images,
    decision_from_answer,
    extract_json_object,
    parse_arguments,
)
from aubg.extra import install_hint
from aubg.wire.models import ReasoningKind, Usage


class GeminiAdapter:
    name = "gemini"
    limits_seen = ("ended", "lost")  # the SDK retries a short 429 unsaid
    provider = "google"
    #: In the tool conversation sound is sent whenever the harness gives it.
    accepts_audio = True

    def __init__(
        self,
        model: str,
        *,
        thinking_budget: int | None = None,
        send_audio: bool = False,
        api_key: str | None = None,
        client: Any = None,
        **_: Any,
    ) -> None:
        self.model = model
        self._budget = thinking_budget
        self._send_audio = send_audio
        try:
            from google.genai import types
        except ImportError as exc:
            raise AdapterError(install_hint("gemini")) from exc
        self._types = types
        if client is None:
            from google import genai

            try:
                client = genai.Client(
                    api_key=api_key or os.environ.get("GEMINI_API_KEY")
                )
            except ValueError as exc:
                raise AdapterError("no model key: set GEMINI_API_KEY") from exc
        self._client = client
        self._answered = False  # whether the provider answered a model call yet

    def preflight(self) -> None:
        """Before a game is requested: refuse a key the provider refuses."""
        check_key(
            lambda: self._client.models.list(
                config={
                    "page_size": 1,
                    "http_options": {"timeout": int(KEY_CHECK_S * 1000)},
                }
            ),
            "GEMINI_API_KEY",
        )

    def decide(self, inp: DecisionInput) -> Decision:
        t = self._types
        contents: list[Any] = []
        for img in inp.images:
            contents.append(img.label)
            contents.append(t.Part.from_bytes(data=img.data, mime_type=img.mime))
        if self._send_audio and inp.audio_wav:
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
            http_options=t.HttpOptions(timeout=int(inp.timeout_s * 1000)),
        )
        t0 = time.monotonic()
        try:
            resp = self._client.models.generate_content(
                model=self.model, contents=contents, config=config
            )
        except Exception as exc:  # the SDK raises many error types
            raise call_failed(exc, model=self.model, answered=self._answered) from exc
        wall = time.monotonic() - t0
        self._answered = True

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
        return decision_from_answer(
            extract_json_object(text),
            provider_reasoning="\n\n".join(thoughts) or None,
            provider_kind=ReasoningKind.summary,
            usage=usage,
            raw_text=text,
        )

    # ------------------------------------------------------- tool conversation

    def _image_parts(self, images: list[ImageInput]) -> list[Any]:
        t = self._types
        out: list[Any] = []
        for img in images:
            out.append(t.Part.from_text(text=img.label))
            out.append(t.Part.from_bytes(data=img.data, mime_type=img.mime))
        return out

    def _contents(self, turns: list[Turn]) -> list[Any]:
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
        if self._budget is not None:
            thinking["thinking_budget"] = self._budget
        # verify against the SDK docs: parameters_json_schema and tool_config
        config = t.GenerateContentConfig(
            system_instruction=inp.system,
            thinking_config=t.ThinkingConfig(**thinking),
            tools=[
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
            ],
            tool_config=t.ToolConfig(
                function_calling_config=t.FunctionCallingConfig(mode="AUTO")
            ),
            http_options=t.HttpOptions(timeout=int(inp.timeout_s * 1000)),
        )
        t0 = time.monotonic()
        try:
            resp = self._client.models.generate_content(
                model=self.model, contents=self._contents(inp.turns), config=config
            )
        except Exception as exc:  # the SDK raises many error types
            raise call_failed(exc, model=self.model, answered=self._answered) from exc
        wall = time.monotonic() - t0
        self._answered = True

        cands = getattr(resp, "candidates", None) or []
        if not cands or getattr(cands[0], "content", None) is None:
            raise AdapterError("the model returned no content")
        content = cands[0].content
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
        )
