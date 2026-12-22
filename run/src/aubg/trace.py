"""The local aubg-trace/1 row contract and the common privacy boundary."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

from aubg.adapters.agent_trace import MAX_TEXT, screen
from aubg.trace_mask import mask_secrets
from aubg.wire.models import ObsId, StepInput
from aubg.wire.stream import ActId

SCHEMA = "aubg-trace/1"
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Text = Annotated[str, Field(max_length=MAX_TEXT)]
Count = Annotated[int, Field(ge=0)]
Token = Literal[
    "input_tokens", "output_tokens", "cached_input_tokens", "reasoning_tokens"
]


class Timing(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    obs_received_s: float | None = None
    model_request_s: float | None = None
    model_end_s: float | None = None
    act_sent_s: float | None = None
    reply_s: float | None = None
    model_s: float | None = Field(default=None, ge=0)
    first_token_s: float | None = Field(default=None, ge=0)
    retries: Count | None = None
    model_failed: bool | None = None


class TraceRow(BaseModel):
    """Validate decoded JSON with TraceRow.model_validate(row)."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    version: Literal["aubg-trace/1"] = Field(alias="schema")
    session_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    track_id: Literal["track1", "track2", "track3"]
    seq: int = Field(ge=1)
    t_utc: str
    t_mono_ms: Count
    stream: Literal["model_input", "model_output", "harness", "operator"]
    kind: Literal[
        "start",
        "observation",
        "prompt",
        "act",
        "ack",
        "refusal",
        "no_act",
        "failed_call",
        "tool_call",
        "message",
        "usage",
        "end",
    ]
    obs_ref: ObsId | None = None
    frame_tick: Count | None = None
    act_id: ActId | None = None
    image_sha256: Digest | None = None
    audio_sha256: Digest | None = None
    bytes: Count | None = None
    text: Text | None = None
    tool: Text | None = None
    arguments: dict[Text, JsonValue] | Text | None = None
    chunk: list[StepInput] | None = Field(default=None, min_length=1)
    timing: Timing | None = None
    tokens: dict[Token, Count] | None = None
    dropped: list[Annotated[Text, Field(min_length=1)]] | None = None

    @field_validator("arguments")
    @classmethod
    def bounded_arguments(cls, value: Any) -> Any:
        def check(item: Any) -> None:
            if isinstance(item, str) and len(item) > MAX_TEXT:
                raise ValueError("argument string exceeds trace limit")
            if isinstance(item, dict):
                for key, child in item.items():
                    check(key)
                    check(child)
            if isinstance(item, list):
                for child in item:
                    check(child)

        check(value)
        return value

    @field_validator("t_utc")
    @classmethod
    def utc(cls, value: str) -> str:
        if "T" not in value or datetime.fromisoformat(value).utcoffset() != timedelta():
            raise ValueError("expected a UTC timestamp")
        return value

    @model_validator(mode="after")
    def check_event(self) -> Self:
        if self.track_id == "track2":
            if self.obs_ref is not None:
                raise ValueError("a stream uses ticks")
        elif self.frame_tick is not None:
            raise ValueError("a paused observation has no stream tick")
        hashes = (self.image_sha256 is not None) + (self.audio_sha256 is not None)
        if hashes != int(self.bytes is not None) or hashes != int(
            self.kind == "observation"
        ):
            raise ValueError("one media hash and byte count per observation")
        if self.kind == "act" and not self.chunk:
            raise ValueError("an act needs its steps")
        if self.stream != "operator":
            expected = {
                "prompt": "model_input",
                "observation": "model_input",
                "message": "model_output",
                "tool_call": "model_output",
                "act": "model_output",
            }.get(self.kind, "harness")
            if self.stream != expected:
                raise ValueError("wrong stream for kind")
        return self


def redact_trace(
    row: dict[str, Any],
    known: frozenset[str] = frozenset(),
    mask: Callable[[str], str] = mask_secrets,
) -> dict[str, Any]:
    """Return a new row. Screen the full field before masking and cutting each string."""

    def clean(value: Any) -> Any:
        if isinstance(value, str):
            return mask(value)[:MAX_TEXT]
        if isinstance(value, dict):
            return {clean(k): clean(v) for k, v in value.items()}
        if isinstance(value, list):
            return [clean(v) for v in value]
        return value

    out = row.copy()
    dropped = list(row.get("dropped") or ())
    for key in ("text", "tool", "arguments"):
        if key in out:
            value = screen(out[key], key, dropped, known, cut=False)
            if value is None:
                del out[key]
            else:
                out[key] = clean(value)
    if dropped:
        out["dropped"] = clean(dropped)
    return out
