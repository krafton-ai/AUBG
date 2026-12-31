"""Any OpenAI-compatible ``/chat/completions`` endpoint (self-hosted or a router).

Uses ``httpx`` directly, so no extra SDK is needed::

    aubg play --adapter openai-compat --model <model-id> \
        --compat-base-url http://127.0.0.1:8000/v1

The key, if the endpoint needs one, is read from ``OPENAI_COMPAT_API_KEY``.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import time
from dataclasses import replace
from typing import Any

import httpx

from aubg.act import truncate_utf8, whole_text
from aubg.adapters.base import (
    LIMITED,
    NEW_SOUND,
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
    call_in_time,
    call_missed,
    count_images,
    decision_from_text,
    first_call_refused,
    no_answer_in_time,
    parse_arguments,
    quota_used_up,
    refused_at_first,
    safeguard_stop,
    usage_limit,
)
from aubg.api import new_http
from aubg.network import env_setting
from aubg.trace_mask import mask_secrets
from aubg.wire.models import ReasoningKind, Usage

#: Where servers put a model's own thinking, when they show it.
_THINKING = ("reasoning_content", "reasoning")
#: What of an answer goes back in the next request, as it came: a server may refuse
#: its own answer without the thinking (DeepSeek does when the request has tools).
_SENT_BACK = (*_THINKING, "reasoning_details")
#: How much of a server's own words on a refusal is shown.
_REASON_BYTES = 400
#: Instead of a page's source, when a refusal is a web page.
_WEB_PAGE = (
    "a web page, not the answer of a model server (a proxy or gateway on the way may "
    "have sent it, or the address is not the model server's)"
)


def _joined(chunks: Any, kind: str) -> str:
    """The text of the chunks of one kind. Mistral's reasoning models answer with a
    list: ``text`` chunks, and ``thinking`` chunks that hold text chunks again."""
    if isinstance(chunks, str):
        return chunks if kind == "text" else ""
    out = ""
    for chunk in chunks if isinstance(chunks, list) else []:
        if isinstance(chunk, dict) and chunk.get("type") == kind:
            held = chunk.get(kind)
            out += held if isinstance(held, str) else _joined(held, "text")
    return out


def _stopped_by_filter(choice: dict[str, Any]) -> None:
    """Raise when a refusal or the provider's filter is why there is no answer."""
    refusal, finish = choice["message"].get("refusal"), choice.get("finish_reason")
    if refusal or finish in ("content_filter", "refusal"):
        raise safeguard_stop(str(refusal or finish))


def _thinking(msg: dict[str, Any]) -> str | None:
    """The model's own thinking in an answer, or None when the server shows none."""
    named = (msg.get(name) for name in _THINKING)
    found = next((t for t in named if isinstance(t, str) and t.strip()), None)
    return found or _joined(msg.get("content"), "thinking").strip() or None


def _readable(call: dict[str, Any]) -> dict[str, Any]:
    """A tool call as it goes back. Arguments that are no JSON object go back as an
    empty one: some servers read old calls again and would refuse every later request.
    The call's result tells the model what was wrong with them."""
    fn = call.get("function") or {}
    raw = fn.get("arguments")
    blank = isinstance(raw, str) and not raw.strip()
    if not blank and parse_arguments(raw)[1] is None:
        return call
    return {**call, "function": {**fn, "arguments": "{}"}}


def _is_web_page(resp: httpx.Response) -> bool:
    kind = resp.headers.get("content-type", "").partition(";")[0].strip().lower()
    start = resp.text[:200].lstrip().lower()
    return kind == "text/html" or start.startswith(("<!doctype html", "<html"))


class _RefusedCall(Exception):
    """An answer other than 200, for :func:`call_in_time`."""

    def __init__(self, resp: httpx.Response) -> None:
        super().__init__(resp.text)
        self.status_code = resp.status_code
        self.response = resp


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
    limit_refusals = 0  # how many calls so far met a limit and were sent again
    #: Sound goes as an ``input_audio`` part, only when the player asks for it: a
    #: server whose model takes no sound refuses the whole request.
    accepts_audio = True
    counts_every_call = True
    audio_by_default = False

    #: Shown once when the first answer of a game has no tool call: a server without a
    #: parser for its model gives the call as plain text.
    no_tool_call_hint = (
        "The model answered without a tool call, so nothing was played. If its text "
        "holds the call, start your server with the tool-call parser of this model "
        "(vLLM: --enable-auto-tool-choice --tool-call-parser; SGLang: "
        "--tool-call-parser), or play with --harness-style json."
    )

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
        self.self_hosted = self_hosted
        self._answered = False  # whether the endpoint answered a model call yet
        self._json_mode = True  # until the endpoint refuses ``response_format``
        self._thinking_back = True  # until the endpoint refuses its own thinking

    def _post(
        self, body: dict[str, Any], timeout_s: float
    ) -> tuple[httpx.Response, int, float]:
        """The endpoint's answer, a refusal too, how often the call was sent again and
        the seconds the model took."""
        headers = {"Content-Type": "application/json"}
        if self._key:
            headers["Authorization"] = f"Bearer {self._key}"

        def send(left: float) -> httpx.Response:
            resp = self._http.post(
                f"{self.base_url}/chat/completions",
                json=body,
                headers=headers,
                timeout=left,
            )
            if resp.status_code != 200:
                raise _RefusedCall(resp)
            return resp

        try:
            return call_in_time(self, send, timeout_s)
        except _RefusedCall as exc:
            return exc.response, 0, 0.0
        except httpx.HTTPError as exc:
            raise call_missed(
                f"model call failed: {exc}", timed_out=no_answer_in_time(exc)
            ) from exc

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
        text = f"model endpoint answered {status}{self._reason(resp)}"
        if not self._answered and first_call_refused(status, resp.text):
            if status == 404:  # an address or a model that is not there, not a key
                return refused_at_first(
                    "the model endpoint",
                    self.model,
                    f"HTTP {status}{self._reason(resp)}",
                    "--compat-base-url (most servers want it to end in /v1), the "
                    "model's name and that the model takes pictures",
                )
            return refused_at_first(
                "the model endpoint",
                self.model,
                f"HTTP {status} (OPENAI_COMPAT_API_KEY){self._reason(resp)}",
            )
        return call_missed(text, limited=status in LIMITED)

    def _data(self, resp: httpx.Response) -> Any:
        """The JSON of an answer with status 200. Something else, such as the sign-in
        page of a network, ends the game when it is the first answer, before any act;
        later it costs one decision, never the whole game."""
        try:
            data = whole_text(resp.json())
        except ValueError:
            said = f"HTTP {resp.status_code}{self._reason(resp) or ': no JSON'}"
            if self._answered:
                raise call_missed(f"model endpoint answered {said}") from None
            raise refused_at_first(
                "the model endpoint",
                self.model,
                said,
                "--compat-base-url (most servers want it to end in /v1) and any proxy "
                "or gateway on the way",
            ) from None
        self._answered = True
        return data

    def _reason(self, resp: httpx.Response) -> str:
        """The server's own words on a refusal, short and without the key."""
        said: Any = resp.text
        try:
            body = resp.json()
        except ValueError:
            body = None
            if _is_web_page(resp):
                return f": {_WEB_PAGE}"
        if isinstance(body, dict):
            error = body.get("error")
            inner = error.get("message") if isinstance(error, dict) else error
            said = inner or body.get("message") or body.get("detail") or said
        if not isinstance(said, str):
            said = json.dumps(said)
        if self._key:
            said = said.replace(self._key, "[key]")
        said = truncate_utf8(mask_secrets(" ".join(said.split())), _REASON_BYTES)
        return f": {said}" if said else ""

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
        content += self._audio_parts(inp.audio_wav, NEW_SOUND)
        return [
            {"role": "system", "content": inp.system},
            {"role": "user", "content": content},
        ]

    def decide(self, inp: DecisionInput) -> Decision:
        body = {
            "model": self.model,
            "messages": self._messages(inp),
            "max_tokens": self._max_tokens,
        }
        if self._json_mode:
            body["response_format"] = {"type": "json_object"}
        t0 = time.monotonic()
        resp, retries, wall = self._post(body, inp.timeout_s)
        if (
            self._json_mode
            and resp.status_code in (400, 422)
            and "response_format" in resp.text
        ):  # LM Studio takes only "text" and "json_schema"; the prompt asks for JSON
            self._json_mode = False
            left = max(1.0, inp.timeout_s - (time.monotonic() - t0))
            return self.decide(replace(inp, timeout_s=left))
        if resp.status_code != 200:
            raise self._refused(resp)
        data = self._data(resp)
        try:
            choice = data["choices"][0]
            msg = choice["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise AdapterError("unexpected chat completion shape") from exc
        text = _joined(msg.get("content"), "text")
        if not text:
            _stopped_by_filter(choice)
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
            billing="self_hosted" if self.self_hosted else "api",
        )
        return decision_from_text(
            text,
            provider_reasoning=_thinking(msg),
            provider_kind=ReasoningKind.raw,
            usage=usage,
            retries=retries or None,
        )

    # ------------------------------------------------------- tool conversation

    @staticmethod
    def _audio_parts(
        wav: bytes | None, label: str = "Sound of the chunk:"
    ) -> list[dict[str, Any]]:
        if not wav:
            return []
        data = base64.b64encode(wav).decode()
        return [
            {"type": "text", "text": label},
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
                if not self._thinking_back:
                    raw = {k: v for k, v in raw.items() if k not in _SENT_BACK}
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

    def _without_thinking(
        self, body: dict[str, Any], refused: httpx.Response, left: float
    ) -> tuple[httpx.Response, int, float] | None:
        """One more try without the model's old thinking, when the refusal names it:
        some servers give the field in an answer and refuse it in a request. Only an
        answer makes that the rule for the game. None when the refusal stands."""
        if refused.status_code not in (400, 422) or "reasoning" not in refused.text:
            return None
        messages = [
            {k: v for k, v in m.items() if k not in _SENT_BACK}
            for m in body["messages"]
        ]
        if messages == body["messages"]:
            return None
        again = self._post({**body, "messages": messages}, left)
        if again[0].status_code != 200:
            return None
        self._thinking_back = False
        return again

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
        t0 = time.monotonic()
        resp, retries, wall = self._post(body, inp.timeout_s)
        if resp.status_code != 200:
            left = max(1.0, inp.timeout_s - (time.monotonic() - t0))
            again = self._without_thinking(body, resp, left)
            if again is None:
                raise self._refused(resp)
            resp, retries, wall = again
        data = self._data(resp)
        try:
            choice = data["choices"][0]
            msg = choice["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise AdapterError("unexpected chat completion shape") from exc
        if choice.get("finish_reason") == "length":
            raise AdapterError(
                f"the model's answer hit max_tokens ({self._max_tokens}); "
                "--compat-max-tokens sets another limit"
            )
        calls: list[ToolCall] = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            args, error = parse_arguments(fn.get("arguments"))
            calls.append(ToolCall(str(tc.get("id")), str(fn.get("name")), args, error))
        raw = {"role": "assistant", "content": msg.get("content")}
        raw |= {name: msg[name] for name in _SENT_BACK if msg.get(name) is not None}
        if msg.get("tool_calls"):
            raw["tool_calls"] = [_readable(tc) for tc in msg["tool_calls"]]
        # A refusal has its own field; the turn then ends without an act, as always.
        text = _joined(msg.get("content"), "text") or str(msg.get("refusal") or "")
        if not (calls or text):
            _stopped_by_filter(choice)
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
            billing="self_hosted" if self.self_hosted else "api",
        )
        return ModelTurn(
            assistant=AssistantTurn(text, calls, raw),
            reasoning=_thinking(msg),
            reasoning_kind=ReasoningKind.raw,
            usage=usage,
            stop_reason=choice.get("finish_reason"),
            retries=retries or None,
        )
