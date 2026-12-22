"""Realtime client and the realtime sample harness against an in-process
WebSocket server (the client's own fake; it never imports the real server)."""

from __future__ import annotations

import asyncio
import io
import json
import os
import signal
import sys
import threading
from typing import Any

import httpx
import pytest

websockets = pytest.importorskip("websockets")
from websockets.asyncio.server import serve  # noqa: E402

from aubg.adapters.base import AdapterError  # noqa: E402
from aubg.adapters.scripted import ScriptedAdapter  # noqa: E402
from aubg.cli import _signals_stop  # noqa: E402
from aubg.harness import HarnessConfig  # noqa: E402
from aubg.harness.realtime import RealtimeHarness  # noqa: E402
from aubg.progress import PlayProgress  # noqa: E402
from aubg.progress import logger as progress_logger  # noqa: E402
from aubg.realtime import (  # noqa: E402
    RealtimeClient,
    RealtimeUnavailable,
    ReceiptArrival,
    StreamError,
    _require_websockets,
    stream_url,
    websockets_connector,
)
from aubg.store import RunStore  # noqa: E402
from aubg.wire.models import StepInput  # noqa: E402
from aubg.wire.stream import (  # noqa: E402
    CLOSE_ENDED,
    CLOSE_KEY,
    MEDIA_AUDIO,
    MEDIA_VIDEO,
    ErrorCode,
    StreamActAck,
    StreamActRefused,
    pack_media,
)

KEY = "test-participant-key"  # same as conftest
JPEG = b"\xff\xd8\xff\xe0" + b"fake-jpeg-body" + b"\xff\xd9"


def realtime_rules(rules_dict) -> dict[str, Any]:
    return rules_dict(
        setting="realtime",
        realtime={"video_codec": "jpeg", "audio_codec": "none", "ping_interval_s": 5},
    )


class FakeStream:
    """A scripted stream endpoint.

    Per connection: check the key, send ``hello``, a ``ping`` and ``frames``
    video frames (one audio frame too). Each act gets an ack (or a refusal
    when its reasoning says ``refuse``) and one more frame. After ``end_after``
    acts, or on ``end``, it sends ``ended`` and closes with 4000.
    ``drop_first`` closes the first connection abnormally after its hello.

    ``action_end`` plays real-time version 2: an act's chunk starts ``ack_lag``
    ticks late, its ack names ``end_tick`` (unless ``ack_end_tick`` is off, an
    older server), and one frame per tick follows up to that tick; an act
    decided on an earlier frame is refused ``act_in_flight`` (the refusal names
    the chunk's end). After the first of those frames it gives the client
    ``MID_ACTION_PAUSE_S`` to act on it: a client that decides mid-action does,
    and is refused. ``playing_until`` starts the stream with a chunk already
    playing to that tick (a participant that reconnected mid-action).
    """

    MID_ACTION_PAUSE_S = 0.02

    def __init__(
        self,
        *,
        frames: int = 1,
        end_after: int = 3,
        drop_first: bool = False,
        on_end: Any = None,
        action_end: bool = False,
        ack_lag: int = 0,
        ack_end_tick: bool = True,
        playing_until: int = 0,
    ) -> None:
        self.frames = frames
        self.end_after = end_after
        self.drop_first = drop_first
        self.on_end = on_end
        self.action_end = action_end
        self.ack_lag = ack_lag
        self.ack_end_tick = ack_end_tick
        #: The tick the playing chunk ends on (``action_end``).
        self.chunk_end = playing_until
        self.tick = 0
        self.connections = 0
        self.key_close_reason = "bad key"
        self.paths: list[str] = []
        self.pongs: list[int] = []
        #: The client's ``end`` messages, as sent.
        self.ends: list[dict[str, Any]] = []
        self.acts: list[dict[str, Any]] = []
        self.pong_seen = threading.Event()
        self.port = 0

    async def _frame(self, ws: Any) -> None:
        self.tick += 2
        await ws.send(pack_media(MEDIA_VIDEO, self.tick, JPEG + bytes([self.tick])))

    async def _end(self, ws: Any, reason: str) -> None:
        if self.on_end is not None:
            self.on_end(reason)
        await ws.send(json.dumps({"type": "ended", "state": "done", "reason": reason}))
        await ws.close(CLOSE_ENDED, "game ended")

    async def handler(self, ws: Any) -> None:
        self.connections += 1
        self.paths.append(ws.request.path)
        if ws.request.headers.get("Authorization") != f"Bearer {KEY}":
            await ws.close(CLOSE_KEY, self.key_close_reason)
            return
        hello = {
            "type": "hello",
            "session_id": "sess-1",
            "server_time": "2026-11-18T00:00:00Z",
            "start_tick": self.tick,
            "rules": self.rules,
        }
        await ws.send(json.dumps(hello))
        if self.drop_first and self.connections == 1:
            await ws.close(1011, "server restart")
            return
        await ws.send(json.dumps({"type": "ping", "id": 7, "t_server_ms": 1.0}))
        await ws.send(pack_media(MEDIA_AUDIO, self.tick, b"\x00\x00" * 8))
        for _ in range(self.frames):
            await self._frame(ws)
        async for raw in ws:
            msg = json.loads(raw)
            if msg["type"] == "pong":
                self.pongs.append(msg["id"])
                self.pong_seen.set()
            elif msg["type"] == "end":
                # As the gate: only ``agent_timeout`` is read from an end.
                self.ends.append(msg)
                timed_out = msg.get("reason") == "agent_timeout"
                await self._end(ws, "agent_timeout" if timed_out else "participant_end")
                return
            elif msg["type"] == "act":
                self.acts.append(msg)
                await self._answer(ws, msg)
                if len(self.acts) >= self.end_after:
                    await self._end(ws, "died")
                    return
                if not self.action_end:
                    await self._frame(ws)
                first = self.action_end
                while self.action_end and self.tick < self.chunk_end:
                    self.tick += 1
                    frame = JPEG + bytes([self.tick])
                    await ws.send(pack_media(MEDIA_VIDEO, self.tick, frame))
                    if first and self.tick < self.chunk_end:
                        await asyncio.sleep(self.MID_ACTION_PAUSE_S)
                    first = False

    async def _answer(self, ws: Any, msg: dict[str, Any]) -> None:
        if msg["reasoning"] == "refuse":
            await ws.send(
                json.dumps(
                    {
                        "type": "act_refused",
                        "act_id": msg["act_id"],
                        "code": "unknown_key",
                        "detail": "key 'Q' is not in rules.keys",
                    }
                )
            )
            return
        if self.action_end and msg["seen_tick"] < self.chunk_end:
            refusal = {
                "type": "act_refused",
                "act_id": msg["act_id"],
                "code": "act_in_flight",
                "detail": f"the previous act plays until tick {self.chunk_end}",
                "end_tick": self.chunk_end,
            }
            await ws.send(json.dumps(refusal))
            return
        received = self.tick + self.ack_lag
        ack = {
            "type": "act_ack",
            "act_id": msg["act_id"],
            "seen_tick": msg["seen_tick"],
            "received_tick": received,
            "applied_tick": received + 1,
            "delay_ms": (received + 1 - msg["seen_tick"]) * 50.0,
        }
        if self.action_end:
            steps = sum(e.get("repeat", 1) for e in msg["chunk"])
            self.chunk_end = received + 1 + steps
            if self.ack_end_tick:
                ack["end_tick"] = self.chunk_end
        await ws.send(json.dumps(ack))
        stats = {
            "type": "stats",
            "tick": received,
            "latency": {
                "region": "seoul",
                "rtt_ms_p50": 12.5,
                "rtt_ms_p95": 20.0,
                "rtt_samples": len(self.pongs),
                "act_delay_ms_p50": 150.0,
                "act_delay_ms_p95": 150.0,
                "acts": len(self.acts),
            },
        }
        await ws.send(json.dumps(stats))

    async def __aenter__(self) -> FakeStream:
        self._server = await serve(self.handler, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._server.close()
        await self._server.wait_closed()

    def connector(self):
        """Send every stream to this server, whatever host the URL names."""

        async def connect(url: str, headers: dict[str, str]):
            local = str(httpx.URL(url).copy_with(host="127.0.0.1", port=self.port))
            return await websockets_connector(local, headers)

        return connect


async def _no_sleep(_: float) -> None:
    return None


@pytest.fixture
def fake_stream(rules_dict_factory):
    def make(**kw: Any) -> FakeStream:
        fs = FakeStream(**kw)
        fs.rules = realtime_rules(rules_dict_factory)
        if fs.action_end:
            fs.rules["realtime"].update(version=2, act_rule="action_end")
        return fs

    return make


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, timeout=10))


# ----------------------------------------------------------------- client only


def test_a_busy_server_is_retried_and_a_bad_key_is_not():
    from http import HTTPStatus

    async def main() -> list[Any]:
        answers = iter(
            [
                (HTTPStatus.TOO_MANY_REQUESTS, "busy\n"),
                (HTTPStatus.UNAUTHORIZED, '{"code": "key_expired", "detail": "x"}'),
                (
                    HTTPStatus.UNAUTHORIZED,
                    '{"code": "key_revoked", "detail": "revoked in game s-7", '
                    '"security_event_id": "sec-20261121T055640Z-ea0f42"}',
                ),
            ]
        )

        def refuse(connection: Any, request: Any) -> Any:
            status, body = next(answers)
            return connection.respond(status, body)

        async def handler(ws: Any) -> None:  # pragma: no cover - never reached
            await ws.close()

        async with serve(handler, "127.0.0.1", 0, process_request=refuse) as server:
            port = server.sockets[0].getsockname()[1]
            url = f"ws://127.0.0.1:{port}/v0/sessions/s1/stream"
            got: list[Any] = []
            for _ in range(3):
                try:
                    await websockets_connector(url, {})
                except Exception as exc:  # noqa: BLE001 - the types are the test
                    got.append(exc)
            return got

    busy, bad_key, revoked = run(main())
    assert isinstance(busy, OSError), "429: the stream's backoff retries it"
    # The ErrorBody names the key's trouble.
    assert isinstance(bad_key, StreamError) and bad_key.code == "key_expired"
    assert bad_key.detail == "the server refused the stream (401)"
    # A revoked key's words reach the participant.
    assert isinstance(revoked, StreamError) and revoked.code == "key_revoked"
    assert revoked.detail.endswith(": revoked in game s-7")


def test_stream_url():
    assert (
        stream_url("http://h.example/v0", "s1")
        == "ws://h.example/v0/sessions/s1/stream"
    )
    assert stream_url("https://h.example/v0/", "s1", "/live/") == (
        "wss://h.example/v0/sessions/s1/live"
    )
    with pytest.raises(ValueError):
        stream_url("ftp://h.example", "s1")


def test_stream_url_uses_the_wire_host():
    """The stream goes to the host httpx sends HTTP requests to: IDNA 2008
    (``xn--fa-hia``), not Python's IDNA 2003 codec (``fass``)."""
    assert stream_url("https://faß.example/v0", "s1") == (
        "wss://xn--fa-hia.example/v0/sessions/s1/stream"
    )
    assert stream_url("https://AUBG.example:8443/v0", "s1") == (
        "wss://aubg.example:8443/v0/sessions/s1/stream"
    )
    assert stream_url("http://[2001:db8::1]:8080/v0", "s1") == (
        "ws://[2001:db8::1]:8080/v0/sessions/s1/stream"
    )
    # userinfo never reaches the stream URL
    assert stream_url("https://u:p@aubg.example/v0", "s1") == (
        "wss://aubg.example/v0/sessions/s1/stream"
    )


@pytest.mark.parametrize(
    "base",
    ["https://aubg.example:0/v0", "http://[2001:db8::1%25eth0]/v0", "https:///v0"],
)
def test_stream_url_refuses_port_zero_scoped_ipv6_and_no_host(base):
    with pytest.raises(ValueError):
        stream_url(base, "s1")


@pytest.mark.parametrize(
    "version",
    [
        "16.0",
        "13.1",
        "16.9.9",
        "17.0.dev1",
        "17.0rc1",
        "17.0a2",
        "17.0b1",
        "17.0.0rc1",
        "17-dev",
        "not-a-version",
    ],
)
def test_an_older_websockets_is_refused_before_connecting(monkeypatch, version):
    """An installed websockets older than 17 would carry the key through a
    cross-origin redirect: it is refused at the point of use."""
    import websockets.version as wv

    monkeypatch.setattr(wv, "version", version)
    with pytest.raises(RealtimeUnavailable, match="websockets>=17"):
        _require_websockets()


@pytest.mark.parametrize(
    "version",
    [
        "17.0",
        "17",
        "17.0.0",
        "17.0.post1",
        "17.1rc1",
        "17.4",
        "18.0.dev1",
        "17.0+local",
    ],
)
def test_websockets_17_is_accepted(monkeypatch, version):
    import websockets.version as wv

    monkeypatch.setattr(wv, "version", version)
    assert callable(_require_websockets())


@pytest.mark.parametrize(
    "moved",
    [
        "wss://media.other.example/v0/sessions/s1/stream",
        "ws://aubg.example/v0/sessions/s1/stream",
        "wss://aubg.example:8443/v0/sessions/s1/stream",
        "not a url [",
    ],
)
def test_stream_refuses_a_changed_origin_before_the_first_handshake(moved):
    from aubg.api import ForeignOriginError

    calls: list[str] = []

    async def connect(url, headers):
        calls.append(url)
        raise OSError("unreachable")

    rtc = RealtimeClient(
        "https://aubg.example/v0", "test-key", "s1", connect=connect, sleep=_no_sleep
    )
    rtc.url = moved
    with pytest.raises(ForeignOriginError):
        asyncio.run(rtc.run())
    assert calls == []


def test_stream_refuses_a_changed_origin_before_a_reconnect():
    from aubg.api import ForeignOriginError

    calls: list[str] = []
    rtc: RealtimeClient

    async def connect(url, headers):
        calls.append(url)
        rtc.url = "wss://media.other.example/v0/sessions/s1/stream"
        raise OSError("dropped")

    rtc = RealtimeClient(
        "https://aubg.example/v0", "test-key", "s1", connect=connect, sleep=_no_sleep
    )
    with pytest.raises(ForeignOriginError):
        asyncio.run(rtc.run())
    assert calls == ["wss://aubg.example/v0/sessions/s1/stream"]


def test_stream_accepts_the_same_origin_spelled_differently():
    calls: list[str] = []

    async def connect(url, headers):
        calls.append(url)
        raise StreamError("key_invalid", "stop here")

    rtc = RealtimeClient(
        "https://aubg.example/v0", "test-key", "s1", connect=connect, sleep=_no_sleep
    )
    rtc.url = "WSS://AUBG.example:443/v0/sessions/s1/stream"
    with pytest.raises(StreamError):
        asyncio.run(rtc.run())
    assert calls == [rtc.url]


def test_websockets_floor_strips_the_key_on_cross_origin_redirects():
    """websockets drops Authorization on a cross-origin redirect from 17.0 on
    (``asyncio/client.py`` ``connect.process_redirect``); 13.1 to 16.x follow
    the redirect with the same headers. Every requirement allows only 17+."""
    import re
    import tomllib
    from pathlib import Path

    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    lists = [project["project"]["dependencies"]]
    lists += project["project"]["optional-dependencies"].values()
    lists += project["dependency-groups"].values()
    specs = [r for reqs in lists for r in reqs if r.startswith("websockets")]
    assert specs
    for spec in specs:
        floor = re.fullmatch(r"websockets>=(\d+)(\.\d+)*(,.*)?", spec)
        assert floor and int(floor.group(1)) >= 17, spec


def test_connector_redacts_the_key_from_handshake_logs(monkeypatch, caplog):
    """websockets logs each handshake header at DEBUG; the connector hands it
    a logger that leaves the key out."""
    import logging

    from aubg import realtime as rt

    got: dict[str, Any] = {}

    async def fake_connect(url, **kwargs):
        got.update(kwargs)
        log = kwargs["logger"]
        for key, value in kwargs["additional_headers"].items():
            log.debug("> %s: %s", key, value)
        return object()

    monkeypatch.setattr(rt, "_require_websockets", lambda: fake_connect)
    caplog.set_level(logging.DEBUG, logger="websockets.client")
    headers = {"Authorization": "Bearer test-key", "User-Agent": "aubg/x"}
    asyncio.run(websockets_connector("wss://aubg.example/v0/s", headers))
    assert got["additional_headers"]["Authorization"] == "Bearer test-key"
    assert "test-key" not in caplog.text
    assert "> Authorization: [key omitted]" in caplog.text
    assert "> User-Agent: aubg/x" in caplog.text
    assert {r.name for r in caplog.records} == {"websockets.client"}


def test_connector_redacts_reflected_headers_and_preserves_logging_extra(
    monkeypatch, caplog
):
    import logging

    from aubg import realtime as rt

    websocket = object()

    async def fake_connect(url, **kwargs):
        log = kwargs["logger"]
        log.debug(
            "< %s: %s",
            "X-Diagnostic",
            "Bearer test-key",
            extra={"websocket": websocket},
        )
        try:
            raise ValueError("reflected test-key")
        except ValueError:
            log.exception("handshake test-key", extra={"websocket": websocket})
        return websocket

    monkeypatch.setattr(rt, "_require_websockets", lambda: fake_connect)
    caplog.set_level(logging.DEBUG, logger="websockets.client")
    asyncio.run(
        websockets_connector(
            "wss://aubg.example/v0/s", {"Authorization": "Bearer test-key"}
        )
    )
    assert "test-key" not in caplog.text
    assert "X-Diagnostic: Bearer [key omitted]" in caplog.text
    formatter = logging.Formatter("%(websocket)s %(message)s")
    assert len(caplog.records) == 2
    for record in caplog.records:
        assert record.websocket is websocket
        assert "test-key" not in formatter.format(record)


@pytest.mark.parametrize("code", ["key_revoked", "key_test-key"])
def test_connector_scrubs_reflected_handshake_error(monkeypatch, code):
    import traceback

    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    from aubg import realtime as rt

    async def fake_connect(url, **kwargs):
        raise InvalidStatus(
            Response(
                401,
                "test-key",
                Headers(),
                body=json.dumps(
                    {
                        "code": code,
                        "detail": "Bearer test-key",
                        "security_event_id": "event-test-key",
                        "session_id": "test-key",
                    }
                ).encode(),
            )
        )

    monkeypatch.setattr(rt, "_require_websockets", lambda: fake_connect)
    with pytest.raises(StreamError) as caught:
        asyncio.run(
            websockets_connector(
                "wss://aubg.example/v0/s", {"Authorization": "Bearer test-key"}
            )
        )
    err = caught.value
    assert "test-key" not in repr(vars(err))
    assert "test-key" not in "".join(traceback.format_exception(err))
    assert err.__cause__ is None


@pytest.mark.parametrize(
    "suffix", [" ", "\n", "\r", "\t", "\x00", "\x7f", "\u00e9", None]
)
def test_realtime_rejects_invalid_key_before_connector(monkeypatch, suffix):
    from aubg import realtime as rt

    def transport_unreachable():
        pytest.fail("invalid key reached the transport")

    monkeypatch.setattr(rt, "_require_websockets", transport_unreachable)
    key = "test-key" + suffix if suffix is not None else ""
    with pytest.raises(ValueError) as caught:
        RealtimeClient("https://aubg.example/v0", key, "s1")
    assert "test-key" not in str(caught.value)
    with pytest.raises(ValueError) as caught:
        asyncio.run(
            websockets_connector(
                "wss://aubg.example/v0/s", {"Authorization": "Bearer " + key}
            )
        )
    assert "test-key" not in str(caught.value)


def test_realtime_connection_error_is_safe_for_harness_summary():
    import traceback

    async def connect(url, headers):
        raise OSError("Bearer test-key")

    rtc = RealtimeClient(
        "https://aubg.example/v0", "test-key", "s1", connect=connect, max_reconnects=0
    )
    with pytest.raises(StreamError) as caught:
        asyncio.run(rtc.run())
    assert "test-key" not in f"{caught.value.code}: {caught.value.detail}"
    assert "test-key" not in "".join(traceback.format_exception(caught.value))


def test_realtime_close_event_does_not_reflect_key():
    import traceback

    class Closed(OSError):
        code = CLOSE_KEY
        reason = "key_revoked test-key"

    class FakeConnection:
        async def recv(self):
            raise Closed("Bearer test-key")

        async def close(self):
            pass

    async def connect(url, headers):
        return FakeConnection()

    rtc = RealtimeClient("https://aubg.example/v0", "test-key", "s1", connect=connect)
    with pytest.raises(StreamError) as caught:
        asyncio.run(rtc.run())
    assert caught.value.code == "key_revoked"
    assert "test-key" not in repr(vars(caught.value))
    assert "test-key" not in "".join(traceback.format_exception(caught.value))


def test_missing_websockets_is_a_clear_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "websockets.asyncio.client", None)
    with pytest.raises(RealtimeUnavailable, match=r"run\[realtime\]"):
        _require_websockets()


def test_client_round_trip(fake_stream, tmp_path):
    fs = fake_stream(frames=2, end_after=1)

    async def main():
        async with fs:
            store = RunStore("sess-1", tmp_path)
            rtc = RealtimeClient(
                "http://testserver/v0",
                KEY,
                "sess-1",
                store=store,
                connect=fs.connector(),
                frame_save_interval_s=0.0,
            )
            task = asyncio.create_task(rtc.run())
            frame = await rtc.wait_frame(after_tick=3, timeout_s=5)
            assert frame is not None and frame.tick == 4 and frame.codec == "jpeg"
            assert rtc.hello is not None and rtc.rules.video_codec == "jpeg"
            act = await rtc.send_act([StepInput(keys=["w"], repeat=10)], "walk")
            ack = await rtc.wait_ack(act.act_id, timeout_s=5)
            ended = await task
            return rtc, act, ack, ended

    rtc, act, ack, ended = run(main())
    assert fs.paths == ["/v0/sessions/sess-1/stream"]
    assert fs.pongs == [7] and rtc.pings_answered == 1
    assert act.seen_tick == 4 and fs.acts[0]["seen_tick"] == 4
    assert ack.applied_tick == ack.received_tick + 1
    assert ended is not None and ended.reason == "died"
    assert rtc.audio is not None and rtc.frames_received == 2
    run_dir = tmp_path / "sess-1"
    assert (run_dir / "frames" / "latest.jpg").read_bytes().startswith(JPEG)
    meta = json.loads((run_dir / "frames" / "latest.json").read_text())
    assert meta["tick"] == 4 and meta["codec"] == "jpeg"
    lines = [json.loads(x) for x in (run_dir / "acts.jsonl").read_text().splitlines()]
    assert [x["type"] for x in lines] == ["act", "ack"]
    assert lines[0]["reasoning"] == "walk" and lines[1]["act_id"] == act.act_id
    # Both rows carry wall times on one clock: act sent -> answer received.
    assert lines[1]["received_at"] >= lines[0]["sent_at"]
    assert json.loads((run_dir / "latency.json").read_text())["rtt_ms_p50"] == 12.5


def test_reconnects_within_the_session(fake_stream, tmp_path):
    fs = fake_stream(drop_first=True, end_after=2)
    sleeps: list[float] = []

    async def record(s: float) -> None:
        sleeps.append(s)

    async def main():
        async with fs:
            rtc = RealtimeClient(
                "http://testserver/v0",
                KEY,
                "sess-1",
                connect=fs.connector(),
                sleep=record,
            )
            task = asyncio.create_task(rtc.run())
            frame = await rtc.wait_frame(timeout_s=5)
            act = await rtc.send_act([StepInput(repeat=5)], "refuse")
            ack = await rtc.wait_ack(act.act_id, timeout_s=5)
            await rtc.send_act([StepInput(repeat=5)], "idle")
            await task
            return rtc, frame, ack

    rtc, frame, ack = run(main())
    assert fs.connections == 2 and rtc.reconnects == 1 and sleeps == [0.5]
    assert frame is not None
    assert ack.code == "unknown_key"


def test_bad_key_is_fatal(fake_stream):
    fs = fake_stream()

    async def main():
        async with fs:
            rtc = RealtimeClient(
                "http://testserver/v0",
                "wrong-key",
                "sess-1",
                connect=fs.connector(),
                sleep=_no_sleep,
            )
            with pytest.raises(StreamError) as info:
                await rtc.run()
            return info.value, rtc

    err, rtc = run(main())
    assert err.code == "key_invalid" and err.close_code == CLOSE_KEY
    assert fs.connections == 1 and rtc.done
    assert err.security_event_id is None


@pytest.mark.parametrize(
    "reason, code, event_id",
    [
        (
            "key_revoked sec-20261121T055640Z-ea0f42",
            "key_revoked",
            "sec-20261121T055640Z-ea0f42",
        ),
        ("key_revoked", "key_revoked", None),
        ("key_expired", "key_expired", None),
    ],
)
def test_a_key_closed_stream_says_why(fake_stream, reason, code, event_id):
    """The server's 4401 close names a revoked key and its security event."""
    fs = fake_stream()
    fs.key_close_reason = reason

    async def main():
        async with fs:
            rtc = RealtimeClient(
                "http://testserver/v0",
                "wrong-key",
                "sess-1",
                connect=fs.connector(),
                sleep=_no_sleep,
            )
            with pytest.raises(StreamError) as info:
                await rtc.run()
            return info.value

    err = run(main())
    assert err.code == code and err.close_code == CLOSE_KEY
    assert err.security_event_id == event_id
    assert err.session_id == ("sess-1" if event_id else None)
    if event_id:
        assert event_id in err.detail


def test_send_without_connection_raises():
    async def main():
        rtc = RealtimeClient("http://testserver/v0", KEY, "sess-1")
        with pytest.raises(StreamError, match="not_connected"):
            await rtc.send_act([StepInput(repeat=5)], "x")

    run(main())


# ----------------------------------------------------------------- the harness


class RealtimeHttp:
    """Turns the conftest HTTP fake into a realtime one."""

    def __init__(self, server, rules: dict[str, Any]) -> None:
        self.server = server
        server.rules = rules
        self._view = server.view

        def view(sid: str) -> dict[str, Any]:
            s = server.sessions[sid]
            if s["state"] == "queued" and s.setdefault("views", 0) >= 1:
                s["state"] = "playing"
            s["views"] = s.get("views", 0) + 1
            return {**self._view(sid), "setting": "realtime", "region": "seoul"}

        server.view = view

    def end(self, reason: str) -> None:
        for s in self.server.sessions.values():
            s["state"], s["reason"] = "done", reason


def _harness_run(make_client, server_factory, fake_stream, tmp_path, script, **cfg):
    sleep = cfg.pop("sleep", _no_sleep)
    server = server_factory()
    fs = fake_stream(**cfg.pop("stream", {}))
    http = RealtimeHttp(server, fs.rules)
    fs.on_end = http.end
    client = make_client(server)
    adapter = ScriptedAdapter(script)
    config = HarnessConfig(
        label="scripted + sample",
        runs_root=tmp_path,
        setting="realtime",
        realtime_start_poll_s=0.0,
        **cfg,
    )

    async def main():
        async with fs:
            h = RealtimeHarness(
                client, adapter, config, sleep=sleep, connect=fs.connector()
            )
            return await h.run_async()

    return run(main()), server, fs, adapter


def test_a_terminate_signal_does_not_wait_for_the_model_call(
    make_client, server_factory, fake_stream, tmp_path
):
    release, answered = threading.Event(), threading.Event()

    def script(inp, i):
        os.kill(os.getpid(), signal.SIGTERM)
        release.wait(8)  # a slow model
        answered.set()
        return {"reasoning": "late", "chunk": [{"keys": ["w"], "repeat": 2}]}

    try:
        with pytest.raises(SystemExit) as stopped, _signals_stop():
            _harness_run(make_client, server_factory, fake_stream, tmp_path, script)
        assert stopped.value.code == 128 + signal.SIGTERM
        assert not answered.is_set()
    finally:
        release.set()


def test_harness_plays_and_answers_pings_while_thinking(
    make_client, server_factory, fake_stream, tmp_path
):
    holder: dict[str, FakeStream] = {}

    def script(inp, i):
        if i == 0:
            # A slow model: the stream must answer the ping meanwhile.
            assert holder["fs"].pong_seen.wait(5), "ping not answered while thinking"
        return {"reasoning": f"act {i}", "chunk": [{"keys": ["w"], "repeat": 2}]}

    server = server_factory()
    fs = fake_stream(frames=1, end_after=3)
    holder["fs"] = fs
    http = RealtimeHttp(server, fs.rules)
    fs.on_end = http.end
    client = make_client(server)
    adapter = ScriptedAdapter(script)
    config = HarnessConfig(
        label="scripted + sample",
        runs_root=tmp_path,
        setting="realtime",
        realtime_start_poll_s=0.0,
    )

    async def main():
        async with fs:
            h = RealtimeHarness(
                client, adapter, config, sleep=_no_sleep, connect=fs.connector()
            )
            return await h.run_async()

    summary = run(main())
    assert summary.acts == 3 and summary.errors == [] and summary.fallbacks == 0
    assert summary.setting == "realtime"
    assert summary.result is not None and summary.result.reason == "died"
    assert summary.latency is not None and summary.latency.region == "seoul"
    # Each act names the frame it was decided on; each waits for a newer one.
    assert [a["seen_tick"] for a in fs.acts] == [2, 4, 6]
    # Padded to the minimum steps; the model saw a JPEG frame and realtime rules.
    assert sum(e.get("repeat", 1) for e in fs.acts[0]["chunk"]) == 5
    assert adapter.calls[0].images[0].mime == "image/jpeg"
    assert "does NOT wait" in adapter.calls[0].system
    created = server.sessions[summary.session_id]["body"]
    assert created["setting"] == "realtime"
    store = RunStore(summary.session_id, tmp_path)
    kinds = [r["type"] for r in store.read_jsonl("acts.jsonl")]
    assert kinds.count("act") == 3 and kinds.count("ack") == 3
    assert (tmp_path / summary.session_id / "result.json").exists()
    # Local timing per act on the session clock; never sent to the server.
    assert (tmp_path / summary.session_id / "timing.json").exists()
    for row in store.read_jsonl("acts.jsonl"):
        if row["type"] != "act":
            continue
        t = row["timing"]
        stamps = [t[k] for k in ("obs_received_s", "model_request_s", "model_end_s")]
        stamps.append(t["act_sent_s"])
        assert stamps == sorted(stamps)
        assert "reply_s" not in t  # realtime: the ack row carries the answer time
    assert all("timing" not in a for a in fs.acts)


@pytest.mark.parametrize(
    ("stream", "cfg"),
    [
        ({}, {}),
        # An older server's ack has no end_tick: the applied tick plus the steps.
        ({"ack_end_tick": False}, {}),
        # The chunk started late and its ack missed the wait: the first guess is
        # too early, and the ack corrects it before a decision is spent.
        ({"ack_lag": 3}, {"realtime_ack_wait_s": 0.0}),
    ],
)
def test_harness_action_end_decides_on_the_frame_each_action_ends_on(
    make_client, server_factory, fake_stream, tmp_path, stream, cfg
):
    script = [{"reasoning": "walk", "chunk": [{"keys": ["w"], "repeat": 5}]}]
    summary, _, fs, adapter = _harness_run(
        make_client,
        server_factory,
        fake_stream,
        tmp_path,
        script,
        max_acts=3,
        stream={"action_end": True, "end_after": 99, **stream},
        **cfg,
    )
    assert summary.acts == 3 and summary.errors == [] and summary.refusals == 0
    assert len(adapter.calls) == 3, "no decision was spent on a mid-action frame"
    lag = stream.get("ack_lag", 0)
    # Frame 2 is the first; each chunk is 5 steps from the tick after it arrived,
    # and the next decision is on the frame of the tick that chunk ended on.
    ends = [2 + lag + 1 + 5]
    ends.append(ends[0] + lag + 1 + 5)
    assert [a["seen_tick"] for a in fs.acts] == [2, *ends]
    assert "always plays to its end" in adapter.calls[0].system
    assert "replaces the rest" not in adapter.calls[0].system
    store = RunStore(summary.session_id, tmp_path)
    acks = [r for r in store.read_jsonl("acts.jsonl") if r["type"] == "ack"]
    if stream.get("ack_end_tick", True):
        assert [r["end_tick"] for r in acks[:2]] == ends


def test_harness_action_end_a_refusal_names_the_frame_to_wait_for(
    make_client, server_factory, fake_stream, tmp_path
):
    """The harness reconnected while an action it does not know of was playing:
    its first act is refused, and the refusal says which frame to wait for, so
    no further decision is spent on a mid-action frame."""
    script = [{"reasoning": "walk", "chunk": [{"keys": ["w"], "repeat": 5}]}]
    summary, _, fs, adapter = _harness_run(
        make_client,
        server_factory,
        fake_stream,
        tmp_path,
        script,
        max_acts=3,
        stream={"action_end": True, "end_after": 99, "playing_until": 8},
    )
    assert [a["seen_tick"] for a in fs.acts] == [2, 8, 14]
    assert summary.refusals == 1 and len(adapter.calls) == 3
    store = RunStore(summary.session_id, tmp_path)
    refused = [r for r in store.read_jsonl("acts.jsonl") if r["type"] == "refused"]
    assert [r.get("end_tick") for r in refused] == [8]


def test_harness_version_1_still_decides_on_the_next_frame(
    make_client, server_factory, fake_stream, tmp_path
):
    script = [{"reasoning": "walk", "chunk": [{"keys": ["w"], "repeat": 5}]}]
    summary, _, fs, adapter = _harness_run(
        make_client,
        server_factory,
        fake_stream,
        tmp_path,
        script,
        max_acts=3,
        stream={"end_after": 99},
    )
    # One new frame (two ticks on) after each act: decided mid-action.
    assert [a["seen_tick"] for a in fs.acts] == [2, 4, 6]
    assert "replaces the rest" in adapter.calls[0].system


def test_harness_ends_a_session_that_came_back_paused(
    make_client, server_factory, tmp_path
):
    """A server that ignores ``setting`` starts a paused game: the harness ends it
    instead of leaving it open on the key with nobody playing."""
    server = server_factory()
    client = make_client(server)
    config = HarnessConfig(
        label="scripted + sample",
        runs_root=tmp_path,
        setting="realtime",
        realtime_start_poll_s=0.0,
    )
    view = server.view

    def playing(sid: str) -> dict[str, Any]:
        if server.sessions[sid]["state"] == "queued":
            server.sessions[sid]["state"] = "playing"
        return view(sid)  # a paused view: no ``setting: realtime``

    server.view = playing

    async def main():
        h = RealtimeHarness(
            client, ScriptedAdapter(lambda inp, i: {}), config, sleep=_no_sleep
        )
        return await h.run_async()

    summary = run(main())
    assert summary.acts == 0
    assert summary.errors == ["this session is not realtime; it was ended"]
    session = server.sessions[summary.session_id]
    assert (session["state"], session["reason"]) == ("done", "participant_end")


def test_harness_max_acts_ends_over_the_stream(
    make_client, server_factory, fake_stream, tmp_path
):
    script = [{"reasoning": "walk", "chunk": [{"keys": ["w"], "repeat": 5}]}]
    summary, server, fs, _ = _harness_run(
        make_client,
        server_factory,
        fake_stream,
        tmp_path,
        script,
        max_acts=2,
        stream={"end_after": 99},
    )
    assert summary.acts == 2 and len(fs.acts) == 2
    assert summary.result is not None and summary.result.reason == "participant_end"


def test_realtime_progress_distinguishes_frames_and_sent_acts(
    make_client, server_factory, fake_stream, tmp_path
):
    sink = io.StringIO()
    handler = PlayProgress(stream=sink)
    progress_logger.addHandler(handler)
    try:
        _harness_run(
            make_client,
            server_factory,
            fake_stream,
            tmp_path,
            [{"reasoning": "walk", "chunk": [{"repeat": 5}]}],
            max_acts=2,
            stream={"end_after": 99},
        )
    finally:
        progress_logger.removeHandler(handler)
    text = sink.getvalue()
    assert "Waiting for the first frame. Server state: playing." in text
    assert text.count("First frame received.") == 1
    assert text.index("Server state: playing") < text.index("First frame received")
    assert "Act 2 sent." in text and "completed" not in text
    assert "Waiting for the result." in text


def test_harness_bad_answers_send_nothing_and_refusals_feed_back(
    make_client, server_factory, fake_stream, tmp_path
):
    script = [
        {"reasoning": "bad key", "chunk": [{"keys": ["Q"], "repeat": 5}]},
        {"reasoning": "refuse", "chunk": [{"keys": ["w"], "repeat": 5}]},
        {"reasoning": "ok", "chunk": [{"keys": ["w"], "repeat": 5}]},
    ]
    summary, server, fs, adapter = _harness_run(
        make_client,
        server_factory,
        fake_stream,
        tmp_path,
        script,
        max_acts=2,
        stream={"frames": 1, "end_after": 99},
    )
    # The local check caught the unknown key: nothing was sent for it.
    assert summary.fallbacks == 1 and summary.acts == 2
    assert [a["reasoning"] for a in fs.acts] == ["refuse", "ok"]
    assert "not in rules.keys" in adapter.calls[1].text
    assert summary.refusals == 1


def test_the_decide_harness_traces_each_failed_call_and_refusal_once(
    make_client, server_factory, fake_stream, tmp_path, trace_dir
):
    script = [
        AdapterError("down"),
        {"reasoning": "bad key", "chunk": [{"keys": ["Q"], "repeat": 5}]},
        {"reasoning": "ok", "chunk": [{"keys": ["w"], "repeat": 5}]},
    ]

    def answer(inp, i):
        if isinstance(script[i], Exception):
            raise script[i]
        return script[i]

    summary, *_ = _harness_run(
        make_client,
        server_factory,
        fake_stream,
        tmp_path,
        answer,
        max_acts=1,
        stream={"frames": 1, "end_after": 99},
    )
    assert summary.fallbacks == 2 and summary.acts == 1
    (path,) = trace_dir.glob("*.jsonl")
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    kinds = [r["kind"] for r in rows]
    # The failed call and the local refusal are traced where they happen, and
    # this harness writes no act row for either: one event each. Nothing was
    # sent for them, and no decision of this harness is missed (it decides
    # again on the newest frame), so there is no no_act.
    assert {k: kinds.count(k) for k in ("failed_call", "refusal", "no_act")} == {
        "failed_call": 1,
        "refusal": 1,
        "no_act": 0,
    }
    assert kinds.count("act") == kinds.count("ack") == 1
    assert not any(
        "refused" in r or r.get("type") == "no_act"
        for r in (
            json.loads(line)
            for line in next(tmp_path.rglob("acts.jsonl")).read_text().splitlines()
        )
    )


def _failing_script(errors: list[str | None]):
    """Raise ``AdapterError(text)`` for each text in order; None plays an act."""

    def script(inp, i):
        text = errors[i] if i < len(errors) else None
        if text is not None:
            raise AdapterError(text)
        return {"reasoning": "ok", "chunk": [{"keys": ["w"], "repeat": 5}]}

    return script


def _waits(make_client, server_factory, fake_stream, tmp_path, errors, **cfg):
    sleeps: list[float] = []

    async def record(s: float) -> None:
        sleeps.append(s)

    summary, _, fs, adapter = _harness_run(
        make_client,
        server_factory,
        fake_stream,
        tmp_path,
        _failing_script(errors),
        sleep=record,
        stream={"frames": 1, "end_after": 99},
        **cfg,
    )
    # The start poll waits 0 s here; only the waits after failed calls count.
    return summary, fs, adapter, [s for s in sleeps if s > 0]


def test_a_failed_model_call_waits_doubling_up_to_5_s(
    make_client, server_factory, fake_stream, tmp_path
):
    summary, fs, adapter, waits = _waits(
        make_client, server_factory, fake_stream, tmp_path, ["down"] * 6, max_acts=1
    )
    # Each wait is the backoff less the (tiny) time the failed call took.
    assert waits == pytest.approx([0.5, 1.0, 2.0, 4.0, 5.0, 5.0], abs=0.05)
    assert summary.fallbacks == 6 and summary.acts == 1
    assert len(adapter.calls) == 7


def test_the_wait_starts_again_after_a_decision(
    make_client, server_factory, fake_stream, tmp_path
):
    _, _, _, waits = _waits(
        make_client,
        server_factory,
        fake_stream,
        tmp_path,
        ["down", "down", None, "down", None],
        max_acts=2,
    )
    assert waits == pytest.approx([0.5, 1.0, 0.5], abs=0.05)


def test_each_distinct_model_error_is_reported_once(
    make_client, server_factory, fake_stream, tmp_path
):
    sink = io.StringIO()
    handler = PlayProgress(stream=sink)
    progress_logger.addHandler(handler)
    try:
        _waits(
            make_client,
            server_factory,
            fake_stream,
            tmp_path,
            ["login expired", "login expired", "rate limited", "login expired"],
            max_acts=1,
        )
    finally:
        progress_logger.removeHandler(handler)
    text = sink.getvalue()
    assert text.count("Model call failed: login expired") == 1
    assert text.count("Model call failed: rate limited") == 1


def test_a_slow_failed_call_is_not_followed_by_a_wait(
    make_client, server_factory, fake_stream, tmp_path
):
    """A call that failed after the backoff time (a timeout) waits no more."""
    sleeps: list[float] = []
    now = [0.0]

    async def record(s: float) -> None:
        sleeps.append(s)

    def script(inp, i):
        if i == 0:
            now[0] += 10.0  # the failed call took 10 s
            raise AdapterError("timed out")
        return {"reasoning": "ok", "chunk": [{"keys": ["w"], "repeat": 5}]}

    server = server_factory()
    fs = fake_stream(frames=1, end_after=99)
    http = RealtimeHttp(server, fs.rules)
    fs.on_end = http.end
    client = make_client(server)
    config = HarnessConfig(
        label="scripted + sample",
        runs_root=tmp_path,
        setting="realtime",
        realtime_start_poll_s=0.0,
        max_acts=1,
    )

    async def main():
        async with fs:
            h = RealtimeHarness(
                client,
                ScriptedAdapter(script),
                config,
                clock=lambda: now[0],
                sleep=record,
                connect=fs.connector(),
            )
            return await h.run_async()

    summary = run(main())
    assert summary.acts == 1 and summary.fallbacks == 1
    assert [s for s in sleeps if s > 0] == []


# ------------------------------------------------- receipt arrival log


def _receipt_client(**kw: Any) -> RealtimeClient:
    return RealtimeClient("http://testserver/v0", KEY, "sess-1", sleep=_no_sleep, **kw)


def _ack(act_id: str = "a1", end_tick: int = 7) -> StreamActAck:
    return StreamActAck(
        act_id=act_id,
        seen_tick=4,
        received_tick=5,
        applied_tick=6,
        delay_ms=66.7,
        end_tick=end_tick,
    )


def _refused(act_id: str = "a1") -> StreamActRefused:
    return StreamActRefused(act_id=act_id, code=ErrorCode.invalid_act, detail="no")


class MemorySocket:
    """An in-memory stream socket: ``recv`` hands out queued items (an exception
    is raised), ``send`` records text, or raises ``send_error`` when set."""

    def __init__(self) -> None:
        self.inbox: asyncio.Queue[Any] = asyncio.Queue()
        self.sent: list[str] = []
        self.send_error: BaseException | None = None

    def push(self, *items: Any) -> None:
        for item in items:
            self.inbox.put_nowait(item)

    async def recv(self) -> Any:
        item = await self.inbox.get()
        if isinstance(item, BaseException):
            raise item
        return item

    async def send(self, text: str) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(text)

    async def close(self) -> None:
        return None


def _hello(rules: dict[str, Any]) -> str:
    return json.dumps(
        {
            "type": "hello",
            "session_id": "sess-1",
            "server_time": "2026-11-18T00:00:00Z",
            "start_tick": 0,
            "rules": rules,
        }
    )


def _ended() -> str:
    return json.dumps({"type": "ended", "state": "done", "reason": "died"})


def _two_sockets(*, connect_failures: int = 0):
    """A connector that fails ``connect_failures`` times, then hands out two
    sockets, and a reconnect sleep the test holds open until it releases it."""
    sockets = [MemorySocket(), MemorySocket()]
    attempts = {"n": 0}
    in_backoff, resume = asyncio.Event(), asyncio.Event()

    async def connect(url: str, headers: dict[str, str]) -> MemorySocket:
        attempts["n"] += 1
        if attempts["n"] <= connect_failures:
            raise OSError("refused")
        return sockets[attempts["n"] - connect_failures - 1]

    async def sleep(_: float) -> None:
        in_backoff.set()
        await resume.wait()
        in_backoff.clear()
        resume.clear()

    return sockets, connect, sleep, in_backoff, resume


def _ack_json(act_id: str, end_tick: int = 7) -> str:
    return _ack(act_id, end_tick).model_dump_json()


@pytest.mark.parametrize("old_send_fails", [False, True])
def test_an_act_written_during_backoff_is_noted_on_the_old_socket(
    fake_stream, old_send_fails
):
    """The client waits to reconnect with the failed socket still bound: an act
    written then goes to that socket, so it is noted with the old index, and an
    answer only the replacement socket delivers carries the new one."""
    rules = fake_stream().rules
    sockets, connect, sleep, in_backoff, resume = _two_sockets()
    sockets[0].push(_hello(rules), OSError("drop"))

    async def main():
        rtc = _receipt_client(connect=connect)
        rtc._sleep = sleep
        task = asyncio.create_task(rtc.run())
        await asyncio.wait_for(in_backoff.wait(), 5)
        assert await rtc.wait_connected(0.01)
        noted = rtc.connection_index
        if old_send_fails:
            sockets[0].send_error = OSError("broken pipe")
            with pytest.raises(StreamError):
                await rtc.send_act([StepInput(repeat=5)], "idle", act_id="a1")
        else:
            await rtc.send_act([StepInput(repeat=5)], "idle", act_id="a1")
        sockets[1].push(_hello(rules), _ack_json("a1"), _ended())
        resume.set()
        await task
        return rtc, noted

    rtc, noted = run(main())
    assert noted == 0 and rtc.reconnects == 1
    assert len(sockets[0].sent) == (0 if old_send_fails else 1)
    assert sockets[1].sent == []
    (got,) = rtc.receipts_for("a1")
    assert (got.kind, got.connection) == ("ack", 1) and got.connection != noted


def test_failed_connects_do_not_take_an_index(fake_stream):
    rules = fake_stream().rules
    sockets, connect, sleep, in_backoff, resume = _two_sockets(connect_failures=1)
    sockets[0].push(_hello(rules))

    async def main():
        rtc = _receipt_client(connect=connect)
        rtc._sleep = sleep
        task = asyncio.create_task(rtc.run())
        await asyncio.wait_for(in_backoff.wait(), 5)
        before = rtc.connection_index
        resume.set()
        assert await rtc.wait_connected(5)
        noted = rtc.connection_index
        act = await rtc.send_act([StepInput(repeat=5)], "idle")
        sockets[0].push(_ack_json(act.act_id), _ended())
        await task
        return rtc, before, noted, act

    rtc, before, noted, act = run(main())
    assert before is None and noted == 0 and rtc.reconnects == 1
    (got,) = rtc.receipts_for(act.act_id)
    assert got.connection == noted == 0


def test_an_act_sent_on_the_replacement_is_answered_on_it(fake_stream):
    rules = fake_stream().rules
    sockets, connect, sleep, in_backoff, resume = _two_sockets()
    sockets[0].push(_hello(rules), OSError("drop"))
    sockets[1].push(_hello(rules))

    async def main():
        rtc = _receipt_client(connect=connect)
        rtc._sleep = sleep
        task = asyncio.create_task(rtc.run())
        await asyncio.wait_for(in_backoff.wait(), 5)
        resume.set()
        while rtc.connection_index != 1:
            await asyncio.sleep(0)
        noted = rtc.connection_index
        act = await rtc.send_act([StepInput(repeat=5)], "idle")
        sockets[1].push(_ack_json(act.act_id), _ended())
        await task
        return rtc, noted, act

    rtc, noted, act = run(main())
    assert noted == 1 and len(sockets[1].sent) == 1 and sockets[0].sent == []
    (got,) = rtc.receipts_for(act.act_id)
    assert got.connection == noted


def test_an_original_ack_then_a_replacement_refusal_are_both_kept_in_order(
    fake_stream,
):
    rules = fake_stream().rules
    sockets, connect, sleep, in_backoff, resume = _two_sockets()
    sockets[0].push(_hello(rules), _ack_json("a1"), OSError("drop"))
    sockets[1].push(_hello(rules), _refused("a1").model_dump_json(), _ended())

    async def main():
        rtc = _receipt_client(connect=connect)
        rtc._sleep = sleep
        task = asyncio.create_task(rtc.run())
        await asyncio.wait_for(in_backoff.wait(), 5)
        resume.set()
        await task
        return rtc

    rtc = run(main())
    got = rtc.receipts_for("a1")
    assert [(a.kind, a.connection) for a in got] == [("ack", 0), ("refused", 1)]
    assert got[0].receipt == _ack("a1") and got[1].receipt == _refused("a1")
    # The existing view is unchanged: the latest receipt wins.
    assert isinstance(rtc.acks["a1"], StreamActRefused)
    assert asyncio.run(rtc.wait_ack("a1", timeout_s=0)) is rtc.acks["a1"]


def test_the_log_is_detached_from_acks_both_ways():
    rtc = _receipt_client()
    rtc._ws_index = 0  # as while the first socket is read
    rtc._on_ack(_ack("a1", end_tick=7))
    rtc._ws_index = None
    got = rtc.receipts_for("a1")
    assert isinstance(got, tuple) and got == (ReceiptArrival("a1", "ack", 0, _ack()),)
    with pytest.raises(AttributeError):
        got[0].connection = 3  # type: ignore[misc]
    got[0].receipt.end_tick = 400
    assert rtc.receipts_for("a1")[0].receipt.end_tick == 7
    assert rtc.acks["a1"].end_tick == 7
    rtc.acks["a1"].end_tick = 500
    assert rtc.receipts_for("a1")[0].receipt.end_tick == 7
    assert rtc.connection_index is None


def test_a_live_round_trip_logs_the_ack_and_sends_the_same_bytes(fake_stream):
    fs = fake_stream(frames=2, end_after=1)

    async def main():
        async with fs:
            rtc = RealtimeClient(
                "http://testserver/v0", KEY, "sess-1", connect=fs.connector()
            )
            task = asyncio.create_task(rtc.run())
            await rtc.wait_frame(after_tick=3, timeout_s=5)
            sent_on = rtc.connection_index
            act = await rtc.send_act([StepInput(keys=["w"], repeat=10)], "walk")
            ack = await rtc.wait_ack(act.act_id, timeout_s=5)
            await task
            return rtc, sent_on, act, ack

    rtc, sent_on, act, ack = run(main())
    assert sent_on == 0 and rtc.connection_index is None
    assert rtc.receipts_for(act.act_id) == (ReceiptArrival(act.act_id, "ack", 0, ack),)
    assert fs.acts == [json.loads(act.model_dump_json(exclude_none=True))]


def test_an_act_sent_after_a_reconnect_is_answered_on_that_connection(fake_stream):
    fs = fake_stream(drop_first=True, end_after=2)

    async def main():
        async with fs:
            rtc = RealtimeClient(
                "http://testserver/v0",
                KEY,
                "sess-1",
                connect=fs.connector(),
                sleep=_no_sleep,
            )
            task = asyncio.create_task(rtc.run())
            await rtc.wait_frame(timeout_s=5)
            sent_on = rtc.connection_index
            act = await rtc.send_act([StepInput(repeat=5)], "idle")
            await rtc.wait_ack(act.act_id, timeout_s=5)
            await rtc.send_act([StepInput(repeat=5)], "idle")
            await task
            return rtc, sent_on, act

    rtc, sent_on, act = run(main())
    assert rtc.reconnects == 1 and sent_on == 1
    (got,) = rtc.receipts_for(act.act_id)
    assert got.connection == sent_on


@pytest.mark.parametrize("scheme", ["wss", "ws"])
def test_a_wss_stream_trusts_what_the_http_requests_trust(monkeypatch, scheme):
    """A Python with an empty certificate store reached the API and never the
    stream: the game was asked for, counted and never seen."""
    from aubg import realtime as rt

    got: dict[str, Any] = {}
    context = object()

    async def fake_connect(url, **kwargs):
        got.update(kwargs)
        return object()

    monkeypatch.setattr(rt, "_require_websockets", lambda: fake_connect)
    monkeypatch.setattr(rt.httpx, "create_ssl_context", lambda: context)
    asyncio.run(websockets_connector(f"{scheme}://aubg.example/v0/s", {}))
    assert got.get("ssl") is (context if scheme == "wss" else None)
    assert ("ssl" in got) == (scheme == "wss")  # ws:// refuses the argument


def test_each_failed_connection_is_said_with_its_reason(monkeypatch):
    from aubg import realtime as rt

    said: list[str] = []
    monkeypatch.setattr(rt, "report", lambda text, *a, **_: said.append(text % a))

    async def connect(url: str, headers: dict[str, str]):
        raise OSError("certificate verify failed for key test-key")

    async def main():
        rtc = RealtimeClient(
            "http://127.0.0.1:1/v0", "test-key", "s", connect=connect, max_reconnects=2
        )
        rtc._sleep = _no_sleep
        with pytest.raises(StreamError):
            await rtc.run()

    asyncio.run(main())
    assert len(said) == 3
    assert "(try 1 of 3): certificate verify failed" in said[0]
    assert "test-key" not in " ".join(said)
