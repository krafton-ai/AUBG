"""Any OpenAI-compatible ``/chat/completions`` endpoint (self-hosted or a router).

Uses ``httpx`` directly, so no extra SDK is needed::

    aubg play --adapter openai-compat --model <model-id> \
        --compat-base-url http://127.0.0.1:8000/v1

The key, if the endpoint needs one, is read from ``OPENAI_COMPAT_API_KEY``.
"""

from __future__ import annotations

import base64
import ipaddress
import time
from typing import Any

import httpx

from aubg.adapters.base import (
    LIMITED,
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
    call_missed,
    count_images,
    decision_from_answer,
    extract_json_object,
    first_call_refused,
    no_answer_in_time,
    parse_arguments,
    quota_used_up,
    refused_at_first,
    usage_limit,
)
from aubg.api import new_http
from aubg.network import env_setting
from aubg.wire.models import ReasoningKind, Usage


def _own_network(host: str) -> bool:
    """Whether *host* is this machine or one of its own network: a private address, or
    a name without a dot."""
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return "." not in host


class OpenAICompatAdapter:
    name = "openai-compat"
    limits_seen = ("ended", "lost", "delayed")
    #: Sound goes as an ``input_audio`` part; a model without sound input may
    #: be refused by its endpoint (send_audio=False turns it off).
    accepts_audio = True

    def __init__(
        self,
        model: str,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        provider: str = "self_hosted",
        max_tokens: int = 4096,
        http: httpx.Client | None = None,
        self_hosted: bool = True,
        **_: Any,
    ) -> None:
        url = base_url or env_setting("OPENAI_COMPAT_BASE_URL")
        if not url:
            raise AdapterError("set --compat-base-url or OPENAI_COMPAT_BASE_URL")
        self.model = model
        self.provider = provider
        self.base_url = url.rstrip("/")
        try:
            at = httpx.URL(self.base_url)
        except httpx.InvalidURL:
            at = httpx.URL("")
        if at.scheme not in ("http", "https") or not at.host:
            # No whole address in the text: the progress lines leave addresses out.
            raise AdapterError(
                "the address of your model server (--compat-base-url or "
                "OPENAI_COMPAT_BASE_URL) must begin with http or https, then :// and "
                "the server's name"
            )
        self._key = api_key or env_setting("OPENAI_COMPAT_API_KEY")
        self._max_tokens = max_tokens
        self._http = http or new_http(self.base_url)
        self._self_hosted = self_hosted
        self._answered = False  # whether the endpoint answered a model call yet

    @property
    def notice(self) -> str | None:
        """What to tell the player before a game: a server that is not their own usually
        needs a key, and none is sent."""
        try:
            host = httpx.URL(self.base_url).host
        except httpx.InvalidURL:  # the first call says what is wrong with it
            return None
        if self._key or not host or _own_network(host):
            return None
        return (
            "OPENAI_COMPAT_API_KEY is not set, so the calls to your model server carry "
            "no key. If it needs one, set that variable: this adapter reads no other."
        )

    def _refused(self, resp: httpx.Response) -> AdapterError:
        status = resp.status_code
        # No 429 ends the game here: its words do not say whether the limit passes.
        if quota_used_up(status, resp.text, resp, quota_code=False):
            return usage_limit("the model endpoint", f"HTTP {status}")
        text = f"model endpoint answered {status}"
        if not self._answered and first_call_refused(status, resp.text):
            return refused_at_first(
                "the model endpoint",
                self.model,
                f"HTTP {status} (OPENAI_COMPAT_API_KEY)",
            )
        return call_missed(text, limited=status in LIMITED)

    def _messages(self, inp: DecisionInput) -> list[dict[str, Any]]:
        content: list[dict[str, Any]] = [{"type": "text", "text": inp.text}]
        for img in inp.images:
            b64 = base64.b64encode(img.data).decode()
            content.append({"type": "text", "text": img.label})
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{img.mime};base64,{b64}"},
                }
            )
        return [
            {"role": "system", "content": inp.system},
            {"role": "user", "content": content},
        ]

    def decide(self, inp: DecisionInput) -> Decision:
        body = {
            "model": self.model,
            "messages": self._messages(inp),
            "max_tokens": self._max_tokens,
            "response_format": {"type": "json_object"},
        }
        headers = {"Content-Type": "application/json"}
        if self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        t0 = time.monotonic()
        try:
            resp = self._http.post(
                f"{self.base_url}/chat/completions",
                json=body,
                headers=headers,
                timeout=inp.timeout_s,
            )
        except httpx.HTTPError as exc:
            raise call_missed(
                f"model call failed: {exc}", timed_out=no_answer_in_time(exc)
            ) from exc
        wall = time.monotonic() - t0
        if resp.status_code != 200:
            raise self._refused(resp)
        self._answered = True
        data = resp.json()
        try:
            msg = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise AdapterError("unexpected chat completion shape") from exc
        text = msg.get("content") or ""
        # Servers expose raw reasoning under one of these names, when at all.
        thought = msg.get("reasoning_content") or msg.get("reasoning")
        u = data.get("usage") or {}
        usage = Usage(
            provider=self.provider,
            model=self.model,
            calls=1,
            input_tokens=u.get("prompt_tokens"),
            cached_input_tokens=(u.get("prompt_tokens_details") or {}).get(
                "cached_tokens"
            ),
            output_tokens=u.get("completion_tokens"),
            reasoning_tokens=(u.get("completion_tokens_details") or {}).get(
                "reasoning_tokens"
            ),
            image_inputs=len(inp.images),
            model_wall_s=round(wall, 3),
            billing="self_hosted" if self._self_hosted else "api",
        )
        return decision_from_answer(
            extract_json_object(text),
            provider_reasoning=thought if isinstance(thought, str) else None,
            provider_kind=ReasoningKind.raw,
            usage=usage,
            raw_text=text,
        )

    # ------------------------------------------------------- tool conversation

    @staticmethod
    def _audio_parts(wav: bytes | None) -> list[dict[str, Any]]:
        if not wav:
            return []
        data = base64.b64encode(wav).decode()
        return [
            {"type": "text", "text": "Sound of the chunk:"},
            {"type": "input_audio", "input_audio": {"data": data, "format": "wav"}},
        ]

    @staticmethod
    def _image_parts(images: list[ImageInput]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for img in images:
            b64 = base64.b64encode(img.data).decode()
            out.append({"type": "text", "text": img.label})
            out.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{img.mime};base64,{b64}"},
                }
            )
        return out

    def _chat(self, system: str, turns: list[Turn]) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
        for turn in turns:
            if isinstance(turn, AssistantTurn):
                raw = turn.raw or {}
                if raw.get("content") or raw.get("tool_calls"):
                    messages.append(raw)  # the assistant message as it came
            elif isinstance(turn, UserTurn):
                content = [{"type": "text", "text": turn.text}]
                messages.append(
                    {
                        "role": "user",
                        "content": content
                        + self._image_parts(turn.images)
                        + self._audio_parts(turn.audio_wav),
                    }
                )
            else:
                images: list[dict[str, Any]] = []
                for r in turn.results:
                    messages.append(
                        {"role": "tool", "tool_call_id": r.call_id, "content": r.text}
                    )
                    images += self._image_parts(r.images)
                    images += self._audio_parts(r.audio_wav)
                if images:  # tool messages carry text; the frames follow
                    messages.append({"role": "user", "content": images})
        return messages

    def converse(self, inp: ConverseInput) -> ModelTurn:
        body = {
            "model": self.model,
            "messages": self._chat(inp.system, inp.turns),
            "max_tokens": self._max_tokens,
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.input_schema,
                    },
                }
                for t in inp.tools
            ],
            "tool_choice": "auto",
        }
        headers = {"Content-Type": "application/json"}
        if self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        t0 = time.monotonic()
        try:
            resp = self._http.post(
                f"{self.base_url}/chat/completions",
                json=body,
                headers=headers,
                timeout=inp.timeout_s,
            )
        except httpx.HTTPError as exc:
            raise call_missed(
                f"model call failed: {exc}", timed_out=no_answer_in_time(exc)
            ) from exc
        wall = time.monotonic() - t0
        if resp.status_code != 200:
            raise self._refused(resp)
        self._answered = True
        data = resp.json()
        try:
            choice = data["choices"][0]
            msg = choice["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise AdapterError("unexpected chat completion shape") from exc
        if choice.get("finish_reason") == "length":
            raise AdapterError("the model's answer hit max_tokens")
        calls: list[ToolCall] = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            args, error = parse_arguments(fn.get("arguments"))
            calls.append(ToolCall(str(tc.get("id")), str(fn.get("name")), args, error))
        raw = {"role": "assistant", "content": msg.get("content")}
        if msg.get("tool_calls"):
            raw["tool_calls"] = msg["tool_calls"]
        thought = msg.get("reasoning_content") or msg.get("reasoning")
        u = data.get("usage") or {}
        usage = Usage(
            provider=self.provider,
            model=self.model,
            calls=1,
            input_tokens=u.get("prompt_tokens"),
            cached_input_tokens=(u.get("prompt_tokens_details") or {}).get(
                "cached_tokens"
            ),
            output_tokens=u.get("completion_tokens"),
            reasoning_tokens=(u.get("completion_tokens_details") or {}).get(
                "reasoning_tokens"
            ),
            image_inputs=count_images(inp.turns),
            model_wall_s=round(wall, 3),
            billing="self_hosted" if self._self_hosted else "api",
        )
        return ModelTurn(
            assistant=AssistantTurn(msg.get("content") or "", calls, raw),
            reasoning=thought if isinstance(thought, str) and thought.strip() else None,
            reasoning_kind=ReasoningKind.raw,
            usage=usage,
            stop_reason=choice.get("finish_reason"),
        )
