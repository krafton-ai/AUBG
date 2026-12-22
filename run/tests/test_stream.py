"""The realtime stream messages and binary media framing."""

from __future__ import annotations

import json

import pytest

from aubg.wire import Region, SessionCreate, Setting
from aubg.wire.stream import (
    MEDIA_AUDIO,
    MEDIA_HEADER_BYTES,
    MEDIA_VIDEO,
    StreamAct,
    StreamActAck,
    StreamEnd,
    StreamPong,
    pack_media,
    parse_client_message,
    parse_server_message,
    unpack_media,
)


def test_media_frame_round_trips():
    frame = pack_media(MEDIA_VIDEO, 1234, b"\xff\xd8jpeg")
    assert len(frame) == MEDIA_HEADER_BYTES + 6
    assert unpack_media(frame) == (MEDIA_VIDEO, 1234, b"\xff\xd8jpeg")
    assert unpack_media(pack_media(MEDIA_AUDIO, 0, b""))[0] == MEDIA_AUDIO


@pytest.mark.parametrize("bad", [b"", b"\x01\x00", b"\x07\x00\x00\x00\x01x"])
def test_media_frame_rejects_short_or_unknown(bad):
    with pytest.raises(ValueError):
        unpack_media(bad)


def test_client_messages_parse_by_type():
    act = parse_client_message(
        {
            "type": "act",
            "act_id": "a-1",
            "seen_tick": 40,
            "reasoning": "go north",
            "chunk": [{"keys": ["W"], "repeat": 4}],
        }
    )
    assert isinstance(act, StreamAct) and act.chunk[0].repeat == 4
    assert isinstance(parse_client_message({"type": "pong", "id": 3}), StreamPong)
    assert isinstance(parse_client_message({"type": "end"}), StreamEnd)
    # The missed-decision end names its reason; a plain end names none.
    timed_out = parse_client_message({"type": "end", "reason": "agent_timeout"})
    assert isinstance(timed_out, StreamEnd) and timed_out.reason == "agent_timeout"
    assert json.loads(StreamEnd().model_dump_json(exclude_none=True)) == {"type": "end"}


@pytest.mark.parametrize(
    "bad",
    [
        {"type": "act", "act_id": "a", "seen_tick": -1, "reasoning": "", "chunk": [{}]},
        {"type": "act", "act_id": "a", "seen_tick": 1, "reasoning": "", "chunk": []},
        {"type": "pong", "id": 1, "extra": True},
        {"type": "nope"},
        ["not", "an", "object"],
    ],
)
def test_client_messages_refuse_bad_bodies(bad):
    with pytest.raises(ValueError):
        parse_client_message(bad)


def test_server_messages_ignore_new_fields():
    ack = parse_server_message(
        {
            "type": "act_ack",
            "act_id": "a-1",
            "seen_tick": 40,
            "received_tick": 58,
            "applied_tick": 59,
            "delay_ms": 950.0,
            "later_field": 1,
        }
    )
    assert isinstance(ack, StreamActAck) and ack.applied_tick == ack.received_tick + 1
    with pytest.raises(ValueError):
        parse_server_message({"type": "act"})


def test_session_create_defaults_to_paused_and_auto_region():
    req = SessionCreate(label="m + h", client_token="tok-12345678")
    assert req.setting is Setting.standard and req.region == "auto"
    rt = SessionCreate(
        label="m + h",
        client_token="tok-12345678",
        setting="realtime",
        region="oregon",
        rtt_hint_ms={"seoul": 155.0, "oregon": 52.0},
    )
    assert rt.setting is Setting.realtime and rt.rtt_hint_ms[Region.oregon] == 52.0
