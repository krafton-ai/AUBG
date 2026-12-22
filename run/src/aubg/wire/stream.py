"""Messages on a realtime session's WebSocket, ``GET /sessions/{id}/stream``.

Text frames carry one JSON object with a ``type`` field; binary
frames carry media. The server never waits for the participant: the game runs on
its own tick clock (one tick per ``rules.step_nominal_s``, 50 ms today), an act applies from the tick after it arrives, and when
a chunk runs out every input is released (``RealtimeRules.idle_input``).

Binary media frame: a 5-byte header ``!BI`` (kind, tick) then the payload. Video
payloads are one JPEG image or one H.264 Annex-B access unit, as
``RealtimeRules.video_codec`` says; audio payloads are NEW variable-size PCM chunks labelled by their frame envelope; the tick is not an acoustic timestamp.
"""

from __future__ import annotations

import struct
from typing import Annotated, Any, Literal

from pydantic import Field, StrictInt

from aubg.wire.models import (
    EndReason,
    ErrorCode,
    LatencyStats,
    ReasoningKind,
    Rules,
    SessionState,
    StepInput,
    Usage,
    _Request,
    _Response,
)

MEDIA_VIDEO = 1
MEDIA_AUDIO = 2
_MEDIA_HEADER = struct.Struct("!BI")
MEDIA_HEADER_BYTES = _MEDIA_HEADER.size

#: WebSocket close codes the server uses (4000 + the HTTP status it stands for).
CLOSE_KEY = 4401
CLOSE_NOT_FOUND = 4404
CLOSE_WRONG_SETTING = 4409
CLOSE_ENDED = 4000

ActId = Annotated[str, Field(pattern=r"^[A-Za-z0-9._:-]{1,64}$")]


def pack_media(kind: int, tick: int, payload: bytes) -> bytes:
    """One binary frame: header (kind, tick) + payload."""
    if kind not in (MEDIA_VIDEO, MEDIA_AUDIO):
        raise ValueError(f"unknown media kind {kind}")
    return _MEDIA_HEADER.pack(kind, tick) + payload


def unpack_media(frame: bytes) -> tuple[int, int, bytes]:
    """``(kind, tick, payload)`` of one binary frame."""
    if len(frame) < MEDIA_HEADER_BYTES:
        raise ValueError("media frame shorter than its header")
    kind, tick = _MEDIA_HEADER.unpack_from(frame)
    if kind not in (MEDIA_VIDEO, MEDIA_AUDIO):
        raise ValueError(f"unknown media kind {kind}")
    return kind, tick, frame[MEDIA_HEADER_BYTES:]


# ------------------------------------------------------------ server -> client


class StreamHello(_Response):
    type: Literal["hello"] = "hello"
    session_id: str
    server_time: str
    #: The tick the stream starts on; ticks count from the game's start.
    start_tick: int
    rules: Rules


class StreamPing(_Response):
    type: Literal["ping"] = "ping"
    id: int
    t_server_ms: float


class StreamActAck(_Response):
    type: Literal["act_ack"] = "act_ack"
    act_id: str
    seen_tick: int
    received_tick: int
    #: First tick the chunk plays on: ``received_tick + 1``.
    applied_tick: int
    #: ``(applied_tick - seen_tick) * tick_ms``: frame seen to input applied.
    delay_ms: float
    #: The first tick after the chunk: ``applied_tick`` plus its steps. Under
    #: ``RealtimeRules.act_rule == "action_end"`` the next act must be decided on
    #: a frame of this tick or later. ``None`` from a server before the field.
    end_tick: int | None = None


class StreamActRefused(_Response):
    type: Literal["act_refused"] = "act_refused"
    act_id: str
    code: ErrorCode
    detail: str
    #: With ``act_in_flight``: the tick the playing chunk ends on. Decide the
    #: next act on a frame of this tick or later. ``None`` otherwise.
    end_tick: int | None = None


class StreamStats(_Response):
    type: Literal["stats"] = "stats"
    tick: int
    latency: LatencyStats


class StreamEnded(_Response):
    type: Literal["ended"] = "ended"
    state: SessionState
    reason: EndReason | None = None


ServerMessage = (
    StreamHello
    | StreamPing
    | StreamActAck
    | StreamActRefused
    | StreamStats
    | StreamEnded
)

_SERVER: dict[str, type[_Response]] = {
    "hello": StreamHello,
    "ping": StreamPing,
    "act_ack": StreamActAck,
    "act_refused": StreamActRefused,
    "stats": StreamStats,
    "ended": StreamEnded,
}


def parse_server_message(data: Any) -> ServerMessage:
    """Validate one server text frame (already JSON-decoded)."""
    if not isinstance(data, dict) or data.get("type") not in _SERVER:
        raise ValueError("unrecognised stream message from the server")
    return _SERVER[data["type"]].model_validate(data)  # type: ignore[return-value]


# ------------------------------------------------------------ client -> server


class StreamPong(_Request):
    type: Literal["pong"] = "pong"
    id: int


class StreamAct(_Request):
    type: Literal["act"] = "act"
    act_id: ActId
    #: The tick of the latest frame the agent saw before deciding.
    seen_tick: StrictInt = Field(ge=0)
    reasoning: str
    chunk: list[StepInput] = Field(min_length=1, max_length=200)
    reasoning_kind: ReasoningKind | None = None
    reasoning_compacted: str | None = None
    usage: Usage | None = None


class StreamEnd(_Request):
    type: Literal["end"] = "end"
    #: ``agent_timeout``: the harness ends the game after more than
    #: ``rules.max_misses_in_row`` missed decisions in a row (an Asynchronous
    #: server sees acts, not decisions). Any other value is ignored there.
    reason: str | None = None


ClientMessage = StreamPong | StreamAct | StreamEnd

_CLIENT: dict[str, type[_Request]] = {
    "pong": StreamPong,
    "act": StreamAct,
    "end": StreamEnd,
}


def parse_client_message(data: Any) -> ClientMessage:
    """Validate one client text frame (already JSON-decoded). Raises ``ValueError``."""
    if not isinstance(data, dict) or data.get("type") not in _CLIENT:
        raise ValueError("unrecognised stream message from the client")
    return _CLIENT[data["type"]].model_validate(data)  # type: ignore[return-value]


STREAM_MODELS: tuple[type[Any], ...] = (
    StreamHello,
    StreamPing,
    StreamActAck,
    StreamActRefused,
    StreamStats,
    StreamEnded,
    StreamPong,
    StreamAct,
    StreamEnd,
)
