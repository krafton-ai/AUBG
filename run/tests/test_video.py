"""Real encoded H.264 pictures, including dependent P frames."""

from __future__ import annotations

import asyncio
import io
import json
from fractions import Fraction

import pytest

from aubg.adapters.scripted import ScriptedAdapter
from aubg.api import AubgError
from aubg.harness.loop import HarnessConfig
from aubg.harness.realtime import RealtimeHarness
from aubg.realtime import RealtimeClient, RealtimeUnavailable, StreamError
from aubg.video import VideoDecoder
from aubg.wire.models import RealtimeRules
from aubg.wire.stream import MEDIA_VIDEO, pack_media


@pytest.fixture
def access_units():
    av = pytest.importorskip("av")
    image = pytest.importorskip("PIL.Image")
    encoder = av.CodecContext.create("libx264", "w")
    encoder.width, encoder.height = 32, 24
    encoder.pix_fmt = "yuv420p"
    encoder.time_base = Fraction(1, 20)
    encoder.options = {"preset": "ultrafast", "tune": "zerolatency", "g": "30"}
    packets = []
    for tick in range(4):
        frame = av.VideoFrame.from_image(
            image.new("RGB", (32, 24), (20 + tick * 30, 40, 60))
        )
        frame.pts = tick
        packets.extend(encoder.encode(frame))
    packets.extend(encoder.encode(None))
    assert len(packets) == 4
    assert packets[0].is_keyframe
    assert all(not packet.is_keyframe for packet in packets[1:])
    return [bytes(packet) for packet in packets]


def test_every_access_unit_is_decoded_before_latest_frame_is_read(access_units):
    image = pytest.importorskip("PIL.Image")
    rtc = RealtimeClient(
        "http://testserver/v0",
        "test-key",
        "sess-1",
        rules=RealtimeRules(video_codec="h264"),
        video_decoder=VideoDecoder(),
    )
    # No consumer reads between these frames: the dependent chain must still
    # reach the decoder, even when the model takes longer than a video frame.
    for tick, unit in enumerate(access_units):
        rtc._on_media(pack_media(MEDIA_VIDEO, tick, unit))
    frame = rtc.frame
    assert frame is not None and frame.codec == "jpeg" and frame.tick == 3
    with image.open(io.BytesIO(frame.data)) as picture:
        assert picture.size == (32, 24)
        assert abs(picture.getpixel((16, 12))[0] - 110) < 8
    assert rtc.frames_received == 4


def test_capture_keeps_decoded_frames_only_during_the_act(access_units):
    image = pytest.importorskip("PIL.Image")
    rtc = RealtimeClient(
        "http://testserver/v0",
        "test-key",
        "sess-1",
        rules=RealtimeRules(video_codec="h264"),
        video_decoder=VideoDecoder(),
    )
    with rtc.capture_frames(2) as frames:
        for tick, unit in enumerate(access_units[:3]):
            rtc._on_media(pack_media(MEDIA_VIDEO, tick, unit))
    rtc._on_media(pack_media(MEDIA_VIDEO, 3, access_units[3]))
    assert [f.tick for f in frames] == [1, 2]
    for frame in frames:
        assert frame.codec == "jpeg"
        with image.open(io.BytesIO(frame.data)) as picture:
            assert abs(picture.getpixel((16, 12))[0] - (20 + 30 * frame.tick)) < 8


def test_jpeg_is_unchanged_and_raw_client_still_exposes_h264(access_units):
    jpeg = b"\xff\xd8\xff\xe0test"
    decoder = VideoDecoder()
    assert decoder.decode(jpeg, "jpeg", 9) == (9, jpeg)
    raw = RealtimeClient(
        "http://testserver/v0",
        "test-key",
        "sess-1",
        rules=RealtimeRules(video_codec="h264"),
    )
    raw._on_media(pack_media(MEDIA_VIDEO, 8, access_units[0]))
    assert raw.frame is not None
    assert raw.frame.data == access_units[0] and raw.frame.codec == "h264"


def test_malformed_video_discards_previous_picture(access_units):
    rtc = RealtimeClient(
        "http://testserver/v0",
        "test-key",
        "sess-1",
        rules=RealtimeRules(video_codec="h264"),
        video_decoder=VideoDecoder(),
    )
    rtc._on_media(pack_media(MEDIA_VIDEO, 1, access_units[0]))
    assert rtc.frame is not None
    with pytest.raises(StreamError, match="video_decode_failed"):
        rtc._on_media(pack_media(MEDIA_VIDEO, 2, b"not an access unit"))
    assert rtc.frame is None


def test_missing_decoder_fails_before_creating_or_attaching(
    client, server, monkeypatch
):
    def missing(name):
        raise ImportError(name)

    monkeypatch.setattr("aubg.video.import_module", missing)
    harness = RealtimeHarness(
        client,
        ScriptedAdapter(),
        HarnessConfig(label="video check", setting="realtime"),
    )
    with pytest.raises(RealtimeUnavailable, match=r"run\[realtime\]"):
        asyncio.run(harness.run_async())
    assert server.sessions == {}
    assert server.requests == []


def test_reconnect_never_reuses_previous_connection_picture(access_units, rules):
    rtc = RealtimeClient(
        "http://testserver/v0",
        "test-key",
        "sess-1",
        rules=RealtimeRules(video_codec="h264"),
        video_decoder=VideoDecoder(),
    )
    rtc._on_media(pack_media(MEDIA_VIDEO, 1, access_units[0]))
    assert rtc.frame is not None
    messages = iter(
        [
            json.dumps(
                {
                    "type": "hello",
                    "session_id": "sess-1",
                    "server_time": "2026-11-19T00:00:00Z",
                    "start_tick": 20,
                    "rules": rules.model_dump(mode="json"),
                }
            ),
            json.dumps({"type": "ended", "state": "done", "reason": "died"}),
        ]
    )

    class Socket:
        async def recv(self):
            return next(messages)

    asyncio.run(rtc._read(Socket()))
    assert rtc.frame is None and rtc.tick == 20


@pytest.mark.parametrize("broken", [False, True])
def test_harness_sees_pictures_and_ends_on_decode_failure(
    access_units, client, server, tmp_path, broken
):
    image = pytest.importorskip("PIL.Image")
    server.rules["realtime"] = {"video_codec": "h264"}
    server.rules["setting"] = "realtime"
    original_view = server.view

    def view(sid):
        if server.sessions[sid]["state"] == "queued":
            server.sessions[sid]["state"] = "playing"
        return {**original_view(sid), "setting": "realtime"}

    server.view = view

    class Socket:
        def __init__(self):
            self.incoming = asyncio.Queue()
            self.acts = []
            self.closed = False
            self.incoming.put_nowait(
                json.dumps(
                    {
                        "type": "hello",
                        "session_id": "sess-1",
                        "server_time": "2026-11-19T00:00:00Z",
                        "start_tick": 0,
                        "rules": server.rules,
                    }
                )
            )
            # The first model turn sees the newest picture after three
            # received frames, proving P frames are not lost between turns.
            for tick, unit in enumerate(access_units[:3]):
                self.incoming.put_nowait(pack_media(MEDIA_VIDEO, tick, unit))

        async def recv(self):
            return await self.incoming.get()

        async def send(self, data):
            act = json.loads(data)
            if act["type"] != "act":
                return
            self.acts.append(act)
            if len(self.acts) == 1:
                self.incoming.put_nowait(
                    pack_media(
                        MEDIA_VIDEO, 3, b"bad video" if broken else access_units[3]
                    )
                )
            else:
                for session in server.sessions.values():
                    session.update(state="done", reason="died")
                self.incoming.put_nowait(
                    json.dumps({"type": "ended", "state": "done", "reason": "died"})
                )

        async def close(self, code=1000, reason=""):
            self.closed = True

    adapter = ScriptedAdapter()

    async def play():
        socket = Socket()

        async def connect(url, headers):
            return socket

        harness = RealtimeHarness(
            client,
            adapter,
            HarnessConfig(label="video test", setting="realtime", runs_root=tmp_path),
            connect=connect,
        )
        if broken:
            with pytest.raises(AubgError, match="video_decode_failed"):
                await harness.run_async()
            assert len(socket.acts) == 1
            assert all(s["state"] == "done" for s in server.sessions.values())
        else:
            summary = await harness.run_async()
            assert summary.acts == 2 and not summary.errors
            assert [act["seen_tick"] for act in socket.acts] == [2, 3]
        assert socket.closed

    asyncio.run(play())
    assert len(adapter.calls) == (1 if broken else 2)
    for call in adapter.calls:
        assert len(call.images) == 1 and call.images[0].mime == "image/jpeg"
        with image.open(io.BytesIO(call.images[0].data)) as picture:
            assert picture.size == (32, 24)
