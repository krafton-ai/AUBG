"""Realtime client over a session's stream WebSocket (``GET .../stream``).

The realtime setting never waits for you: the game runs on its own tick clock
(one tick per ``rules.step_nominal_s``, 50 ms today), streams video frames as binary messages, and plays each act from the tick
after it arrives. This client keeps the latest frame and tick, answers every
``ping`` at once (the server measures your round trip from it), sends acts and
collects their acks, and reconnects within the session when the socket drops.

It needs the optional ``websockets`` package (the client's ``realtime`` extra). For
h264 video, pass ``video_decoder=aubg.video.VideoDecoder()`` to get decoded pictures.

Everything it receives and sends lands in the run folder (``aubg.store``): the
latest frame as ``frames/latest.jpg``, one ``acts.jsonl`` line per act, ack and
refusal, and the latest ``latency.json``, so ``aubg watch`` works while it runs.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import math
import re
import sys
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit, urlunsplit

import httpx

from aubg import __version__
from aubg.api import (
    _redact,
    _refuse_clear_text,
    _refuse_system_input,
    _validate_api_key,
)
from aubg.extra import install_hint
from aubg.network import (
    BLOCKED,
    PROXY_LOGIN,
    PROXY_LOGIN_HINT,
    SOCKS_HINT,
    blocked_words,
    login_pause,
    stream_proxy,
    tls_context,
)
from aubg.progress import report
from aubg.public_names import public_usage
from aubg.realtime_audio import AudioWindow, PcmBuffer
from aubg.store import AUDIO, RunStore
from aubg.stream_record import StreamRecord
from aubg.video import VideoDecodeError, VideoDecoder
from aubg.wire.models import (
    MediaRules,
    RealtimeRules,
    ReasoningKind,
    StepInput,
    Usage,
)
from aubg.wire.stream import (
    CLOSE_ENDED,
    CLOSE_KEY,
    CLOSE_NOT_FOUND,
    CLOSE_WRONG_SETTING,
    MEDIA_AUDIO,
    MEDIA_VIDEO,
    StreamAct,
    StreamActAck,
    StreamActRefused,
    StreamEnd,
    StreamEnded,
    StreamHello,
    StreamPing,
    StreamPong,
    StreamStats,
    parse_server_message,
    unpack_media,
)
from aubg.wire.version import WIRE_VERSION_HEADER

log = logging.getLogger(__name__)

#: How often the client looks whether the program let it run, and from how much delay
#: it says so: a call that blocks the event loop also stops the reading of the stream.
LOOP_LOOK_S, LOOP_BLOCKED_S = 1.0, 3.0
#: How long :meth:`RealtimeClient.wait_ack` without a limit still waits, once a new
#: stream is there, for an act that was sent on a lost one; how often it looks.
LOST_ACT_WAIT_S, ACK_LOOK_S = 10.0, 1.0

#: Close codes after which reconnecting cannot help.
FATAL_CLOSE_CODES = {
    CLOSE_KEY: "key_invalid",
    CLOSE_NOT_FOUND: "not_found",
    CLOSE_WRONG_SETTING: "wrong_setting",
}
#: Largest message accepted (a 1024x576 key frame fits with room to spare).
MAX_MESSAGE_BYTES = 8 * 1024 * 1024
#: The longest a client goes on without one connection, when the server has not said
#: how long the game may last (``rules.wall_cap_s``, the same number today).
LONGEST_GAME_S = 3600.0
#: The longest pause between two tries.
MAX_PAUSE_S = 10.0
#: How long closing the stream waits for the server's answer. After a stop nobody reads
#: the pictures: once their queue is full, the package reads nothing more from the socket,
#: that answer included, and would wait its own 10 seconds.
CLOSE_TIMEOUT_S = 2.0
#: The longest pause between two looks at a game that is still queued or starting.
START_PAUSE_S = 2.0


class RealtimeUnavailable(ImportError):
    """The optional ``websockets`` package is not installed."""


class StreamNotOurs(RealtimeUnavailable):
    """Before a game: something on the way answered in the server's place."""


class StreamError(RuntimeError):
    """The stream cannot go on. ``code`` is a wire ``ErrorCode`` or a local one.
    ``way_on`` says what to do now; only the error's text carries it."""

    def __init__(
        self,
        code: str,
        detail: str,
        close_code: int | None = None,
        *,
        security_event_id: str | None = None,
        session_id: str | None = None,
        way_on: str = "",
    ) -> None:
        super().__init__(f"{code}: {detail}" + (f". {way_on}" if way_on else ""))
        self.code = code
        self.detail = detail
        self.close_code = close_code
        #: With ``key_revoked`` after a security violation: the event to quote when
        #: reporting a false positive, and the game it was in.
        self.security_event_id = security_event_id
        self.session_id = session_id


class StreamBlocked(StreamError):
    """An answer to the handshake that is not the AUBG server's; *how* names it."""

    def __init__(self, host: str, how: str) -> None:
        super().__init__(BLOCKED, blocked_words(host, how))
        self.how = how


class StreamBusy(ConnectionRefusedError):
    """The handshake was answered, and there is no room now: worth another try.
    ``ours`` is False when the answer (*how*) may be a gateway's on the way."""

    def __init__(self, how: str, ours: bool = True) -> None:
        super().__init__(f"the server is busy or restarting ({how}); retrying")
        self.how, self.ours = how, ours


class Connection(Protocol):
    """The part of a WebSocket connection the client uses."""

    async def send(self, message: str | bytes) -> None: ...

    async def recv(self) -> str | bytes: ...

    async def close(self, code: int = 1000, reason: str = "") -> None: ...


Connector = Callable[[str, dict[str, str]], Awaitable[Connection]]


@dataclass(frozen=True)
class Frame:
    """One streamed video frame."""

    tick: int
    data: bytes
    codec: str
    received_at: float


@dataclass(frozen=True)
class _DecodedFrame(Frame):
    loop: float | None
    decoded: float


@dataclass
class _ModelCall:
    loop: float | None
    decoded: float | None
    request: float
    response: float | None = None
    act_ids: list[str] = dataclasses.field(default_factory=list)


@dataclass
class _StreamTiming:
    """Optional in-memory observations, in seconds on the stream clock."""

    # Per decoder epoch. None marks an ambiguous or already consumed tick.
    packets: dict[int, float | None] = dataclasses.field(default_factory=dict)
    calls: list[_ModelCall] = dataclasses.field(default_factory=list)
    sends: list[tuple[str, float]] = dataclasses.field(default_factory=list)
    receipts: list[tuple[str, float, bool]] = dataclasses.field(default_factory=list)


@dataclass(frozen=True)
class ReceiptArrival:
    """One act receipt and the connection that delivered it.

    ``connection`` is the index of the socket the receipt was read from: 0 for the
    first socket the client installed, one more for each later one (see
    :attr:`RealtimeClient.connection_index`). ``receipt`` is a copy, detached
    from :attr:`RealtimeClient.acks`."""

    act_id: str
    #: ``"ack"`` (:class:`StreamActAck`) or ``"refused"`` (:class:`StreamActRefused`).
    kind: Literal["ack", "refused"]
    #: ``None`` only for a receipt not read from a socket.
    connection: int | None
    receipt: StreamActAck | StreamActRefused


def stream_url(base_url: str, session_id: str, stream_path: str = "stream") -> str:
    """``http(s)://host/base`` -> ``ws(s)://host/base/sessions/{id}/{stream_path}``.

    The host is the ASCII name httpx sends the API's HTTP requests to (IDNA 2008),
    so the stream, which carries the key, goes to the same host; any userinfo in
    the base is dropped. Plain http (or ws) is accepted only to this machine."""
    parts = urlsplit(base_url.rstrip("/"))
    scheme = {"http": "ws", "https": "wss"}.get(parts.scheme, parts.scheme)
    if scheme not in ("ws", "wss"):
        raise ValueError(f"base URL must be http(s) or ws(s), got {base_url!r}")
    try:
        url = httpx.URL(base_url)
        host = url.raw_host.decode("ascii").lower()
    except (httpx.InvalidURL, ValueError):
        raise ValueError(f"base URL is not a valid URL: {base_url!r}") from None
    if not host or "%" in host or url.port == 0:
        raise ValueError(
            f"base URL needs a host (no IPv6 zone) and a nonzero port: {base_url!r}"
        )
    _refuse_clear_text(scheme, host)
    netloc = f"[{host}]" if ":" in host else host
    if url.port is not None:
        netloc += f":{url.port}"
    path = f"{parts.path}/sessions/{session_id}/{stream_path.strip('/')}"
    return urlunsplit((scheme, netloc, path, "", ""))


#: The first websockets whose client drops Authorization on a cross-origin redirect
#: (``websockets.asyncio.client.connect.process_redirect``).
MIN_WEBSOCKETS_MAJOR = 17

_VERSION = re.compile(r"v?(\d+(?:\.\d+)*)(.*)", re.IGNORECASE)
_PRE_OR_DEV = re.compile(r"[-_.]?(a|b|c|rc|alpha|beta|pre|preview|dev)", re.IGNORECASE)


def _at_least_17(version: str) -> bool:
    """*version* >= 17.0 under PEP 440: a pre-release or development release of
    17.0 (``17.0rc1``, ``17.0.dev1``) is below it; a post-release or a local
    label is not. An unreadable version is below it."""
    m = _VERSION.fullmatch(version.strip())
    if m is None:
        return False
    release = [int(p) for p in m.group(1).split(".")]
    release += [0] * (3 - len(release))
    floor = [MIN_WEBSOCKETS_MAJOR, 0, 0]
    if release != floor:
        return release > floor
    suffix = m.group(2).split("+", 1)[0]
    if not suffix:
        return True
    if _PRE_OR_DEV.match(suffix):
        return False
    return (
        re.fullmatch(r"[-_.]?(post|rev|r)?\d*([-_.]?dev\d*)?", suffix, re.I) is not None
    )


def _require_websockets() -> Any:
    try:
        from websockets.asyncio.client import connect
    except ImportError as exc:
        raise RealtimeUnavailable(
            "the realtime setting needs the websockets package: "
            + install_hint("realtime")
        ) from exc
    from websockets.version import version

    if not _at_least_17(version):
        # Before 17 a handshake redirected to another origin keeps the key.
        raise RealtimeUnavailable(
            f"the realtime setting needs websockets>={MIN_WEBSOCKETS_MAJOR} "
            f"(found {version}); older versions send the key on a cross-origin "
            "redirect: " + install_hint("realtime")
        )
    return connect


def _ws_origin(url: str) -> tuple[str, str, int | None]:
    """Scheme, ASCII wire host and effective port of a ws(s) URL."""
    u = httpx.URL(url)
    if u.scheme not in ("ws", "wss"):
        raise ValueError(f"not a ws(s) URL: {url!r}")
    port = u.port if u.port is not None else {"ws": 80, "wss": 443}[u.scheme]
    return u.scheme, u.raw_host.decode("ascii").lower(), port


def _origin_text(origin: tuple[str, str, int | None]) -> str:
    scheme, host, port = origin
    host = f"[{host}]" if ":" in host else host
    return f"{scheme}://{host}:{port}"


class _KeyOmittingLogger(logging.LoggerAdapter):
    """Keep credentials out of handshake headers, reflected text and exceptions."""

    def __init__(self, logger: logging.Logger, api_key: str) -> None:
        super().__init__(logger, {})
        self._secrets = (api_key,) if api_key else ()

    def process(self, msg: Any, kwargs: Any) -> tuple[Any, Any]:
        # Python 3.11's default replaces the caller's extra, losing websocket.
        if "extra" in kwargs:
            kwargs["extra"] = _redact(kwargs["extra"], self._secrets)
        return msg, kwargs

    def log(self, level: int, msg: object, *args: Any, **kwargs: Any) -> None:
        if not self.isEnabledFor(level):
            return
        if (
            len(args) == 2
            and isinstance(args[0], str)
            and args[0].lower() in ("authorization", "proxy-authorization")
        ):
            args = (args[0], "[key omitted]")
        text = str(msg) % args if args else str(msg)
        exc_info = kwargs.pop("exc_info", None)
        if exc_info:
            if isinstance(exc_info, BaseException):
                exc_info = (type(exc_info), exc_info, exc_info.__traceback__)
            elif not isinstance(exc_info, tuple):
                exc_info = sys.exc_info()
            text += "\n" + logging.Formatter().formatException(exc_info)
        super().log(level, _redact(text, self._secrets), **kwargs)


async def websockets_connector(url: str, headers: dict[str, str]) -> Connection:
    """Open a connection with the ``websockets`` package (imported lazily).

    websockets 17+ (the ``realtime`` extra's floor) drops Authorization when a
    handshake is redirected to another origin. A ``wss`` stream trusts the same
    certificates as the API's HTTP requests (httpx's), not the system store that
    websockets reads by default: some Python installs have an empty one, and the
    game was then asked for and never seen. It takes the proxy those requests take
    (:mod:`aubg.network`).

    An answer that says nothing about the game or the key is an :class:`OSError`,
    which :meth:`RealtimeClient.run` tries again: 429, any 5xx (a restart, a gateway
    in front of the server, a server that is busy) and a connection dropped during
    the handshake. Any other refusal is a :class:`StreamError`. The server's own is
    final. One from the way there (``websocket_blocked``, ``proxy_...``,
    ``handshake_failed``) is final before the game's stream was open; after that
    :meth:`RealtimeClient.run` tries it again."""
    api_key = next(
        (
            value.removeprefix("Bearer ")
            for name, value in headers.items()
            if name.lower() == "authorization"
        ),
        None,
    )
    if api_key is not None:
        _validate_api_key(api_key)
    secrets = (api_key,) if api_key else ()
    connect = _require_websockets()
    # The proxy's two came with websockets 15; the realtime extra asks for 17 or later.
    from websockets.exceptions import (
        InvalidHandshake,
        InvalidMessage,
        InvalidProxyMessage,
        InvalidProxyStatus,
        InvalidStatus,
        InvalidURI,
        ProxyError,
    )

    host = urlsplit(url).hostname or ""
    try:
        proxy = stream_proxy(url)
        tls = {"ssl": tls_context()} if urlsplit(url).scheme == "wss" else {}
    except ValueError as exc:
        raise RealtimeUnavailable(str(exc)) from None
    try:
        return await connect(
            url,
            additional_headers=headers,
            logger=_KeyOmittingLogger(
                logging.getLogger("websockets.client"), api_key or ""
            ),
            max_size=MAX_MESSAGE_BYTES,
            compression=None,  # media is compressed already
            open_timeout=20,
            close_timeout=CLOSE_TIMEOUT_S,
            proxy=proxy,
            # The server's own ping/pong carries the RTT; keep the library's
            # keepalive too, it costs nothing.
            **tls,
        )
    except InvalidStatus as exc:
        status = exc.response.status_code
        # The server's ErrorBody names why: key_missing, key_expired, ...
        try:
            body = json.loads(getattr(exc.response, "body", None) or b"")
        except ValueError:
            body = None
        body = _redact(body, secrets) if isinstance(body, dict) else {}
        ours = _from_aubg(exc.response, body)
        if status == 429 or status >= 500:
            raise StreamBusy(f"HTTP {status}", ours) from None
        if not ours:
            raise StreamBlocked(host, f"HTTP {status}") from None
        code = {401: "key_invalid", 404: "not_found", 409: "wrong_setting"}.get(
            status, f"http_{status}"
        )
        detail = f"the server refused the stream ({status})"
        ids: dict[str, str] = {}
        if status == 401:
            named = body.get("code")
            if isinstance(named, str) and named.startswith("key_"):
                code = named
            # A revoked key's words name the cause and the security event.
            if code == "key_revoked":
                if isinstance(body.get("detail"), str):
                    detail = f"{detail}: {body['detail']}"
                ids = {
                    k: body[k]
                    for k in ("security_event_id", "session_id")
                    if isinstance(body.get(k), str) and body[k]
                }
        raise StreamError(code, detail, **ids) from None
    except InvalidURI:  # sent on to a page, such as a network's sign-in
        raise StreamBlocked(host, "it sent the connection to another page") from None
    except ImportError:  # a SOCKS proxy without its package
        raise RealtimeUnavailable(SOCKS_HINT) from None
    except (InvalidMessage, InvalidProxyMessage) as exc:
        # Accepted and then dropped, or cut in the middle of the answer.
        raise ConnectionResetError(
            f"the connection was dropped during the handshake ({type(exc).__name__})"
        ) from None
    except InvalidProxyStatus as exc:
        status = exc.response.status_code
        said = f"your proxy did not open the connection ({status})"
        if status == 407:
            said += f"; {PROXY_LOGIN_HINT}"
        if status == 429 or status >= 500:
            raise ConnectionRefusedError(f"{said}; retrying") from None
        raise StreamError(f"proxy_{status}", said) from None
    except ProxyError as exc:  # a SOCKS proxy: the reason is in the error's cause
        if "authentication failure" in str(exc.__cause__):  # python_socks' words
            raise StreamError(
                PROXY_LOGIN,
                f"your proxy refused its user and password; {PROXY_LOGIN_HINT}",
            ) from None
        raise ConnectionRefusedError(
            f"your proxy did not open the connection ({exc.__cause__ or exc}); retrying"
        ) from None
    except InvalidHandshake as exc:  # an answer that no later try makes a stream
        raise StreamError(
            "handshake_failed", f"the answer is not a stream's: {exc}"
        ) from None


def _on_the_way(err: StreamError) -> bool:
    """Whether a handshake ended at the user's proxy or network, not at the server."""
    return err.code in (BLOCKED, "handshake_failed") or err.code.startswith("proxy_")


def _from_aubg(response: Any, body: dict[str, Any]) -> bool:
    """Whether a refused handshake's answer is the AUBG server's to a WebSocket. A 404
    or 200 without its error code is not, whatever header it carries: something on the
    way took the upgrade out and the server saw an ordinary request."""
    if isinstance(body.get("code"), str):
        return True
    return response.status_code not in (200, 404) and (
        WIRE_VERSION_HEADER in response.headers
    )


def _close_reason(exc: BaseException) -> str:
    rcvd = getattr(exc, "rcvd", None)
    reason = getattr(rcvd if rcvd is not None else exc, "reason", "")
    return reason if isinstance(reason, str) else ""


def _key_closed(exc: BaseException, session_id: str) -> StreamError:
    """A 4401 close: ``key_revoked [<event id>]`` or ``key_expired`` as the server
    names it, else ``key_invalid``."""
    words = _close_reason(exc).split()
    named = words[0] if words else ""
    code = named if named in ("key_revoked", "key_expired") else "key_invalid"
    detail = f"the server closed the stream ({CLOSE_KEY})"
    event_id = words[1] if code == "key_revoked" and len(words) > 1 else None
    if code == "key_revoked":
        detail += ": the participant key was revoked"
        if event_id:
            detail += f" after a security violation (security event {event_id})"
    return StreamError(
        code,
        detail,
        CLOSE_KEY,
        security_event_id=event_id,
        session_id=session_id if event_id else None,
    )


def _close_code(exc: BaseException) -> int | None:
    rcvd = getattr(exc, "rcvd", None)
    if rcvd is not None:
        return getattr(rcvd, "code", None)
    return getattr(exc, "code", None)


def _is_closed(exc: BaseException) -> bool:
    try:
        from websockets.exceptions import ConnectionClosed
    except ImportError:  # pragma: no cover - only with a custom connector
        return False
    return isinstance(exc, ConnectionClosed)


class RealtimeClient:
    """One realtime session's stream.

    Run :meth:`run` as a task; from other coroutines call :meth:`wait_frame`,
    :meth:`send_act`, :meth:`wait_ack` and :meth:`end`. ``connect`` and ``sleep``
    are injectable for tests.

    A lost stream is opened again until the server says that the game is over or
    refuses the key: the match goes on without its agent, so there is no number of
    tries after which stopping is right. ``max_reconnects`` sets one, counted from
    the last connection that delivered the stream. :attr:`record` says what the
    agent missed (:mod:`aubg.stream_record`).

    The client reads the stream on your event loop, so never block it: run a blocking
    model call in a thread (``await asyncio.to_thread(call, ...)``). While the loop is
    blocked nothing is read, the server may drop the stream, and an act sent on it is
    lost. The client warns about both on the logger ``aubg.realtime`` (on stderr when
    logging is not set up); :attr:`times_blocked` counts the first.
    """

    _timing: _StreamTiming | None = None
    #: :meth:`run` was started.
    _began = False

    def _begin_call(self, frame: Frame) -> _ModelCall | None:
        if self._timing is None:
            return None
        if isinstance(frame, _DecodedFrame):
            call = _ModelCall(frame.loop, frame.decoded, self._clock())
        else:
            call = _ModelCall(None, None, self._clock())
        self._timing.calls.append(call)
        return call

    def __init__(
        self,
        base_url: str,
        api_key: str,
        session_id: str,
        *,
        rules: RealtimeRules | None = None,
        media: MediaRules | None = None,
        store: RunStore | None = None,
        connect: Connector | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        max_reconnects: float = math.inf,
        reconnect_backoff_s: float = 0.5,
        frame_save_interval_s: float = 0.25,
        video_decoder: VideoDecoder | None = None,
    ) -> None:
        _validate_api_key(api_key)
        self._secrets = (api_key,) if api_key else ()
        self.session_id = session_id
        self.url = stream_url(
            base_url, session_id, rules.stream_path if rules else "stream"
        )
        #: The stream's origin, pinned: every handshake carries the key, so each
        #: one (the first and every reconnect) must go to this origin.
        self._origin = _ws_origin(self.url)
        self._headers = {
            "Authorization": f"Bearer {api_key}",
            "User-Agent": f"aubg/{__version__}",
        }
        self.rules = rules
        self._pcm = (
            PcmBuffer(media.audio_sample_rate, media.audio_channels) if media else None
        )
        self.store = store
        self._connect = connect or websockets_connector
        self._clock = clock
        self._sleep = sleep
        self.max_reconnects = max_reconnects
        self.reconnect_backoff_s = reconnect_backoff_s
        self.frame_save_interval_s = frame_save_interval_s
        self._video_decoder = video_decoder

        self.hello: StreamHello | None = None
        self.frame: Frame | None = None
        #: The tick of the frame :meth:`wait_frame` last returned.
        self._handed_tick: int | None = None
        #: The last act's ``seen_tick`` when it was that default, and "warned" said.
        self._defaulted_tick: int | None = None
        self._warned_old_tick = False
        self._capture: deque[Frame] | None = None
        self.audio: tuple[int, bytes] | None = None
        self.stats: StreamStats | None = None
        self.ended: StreamEnded | None = None
        #: The games this process asked to end (:meth:`AubgClient.stream` shares its own).
        self.ends_sent: set[str] = set()
        self.acks: dict[str, StreamActAck | StreamActRefused] = {}
        self._arrivals: dict[str, list[ReceiptArrival]] = {}
        #: Sockets installed so far, and the index of the one now bound to ``_ws``.
        self._sockets = 0
        self._ws_index: int | None = None
        self.pings_answered = 0
        self.frames_received = 0
        self.reconnects = 0
        self.record = StreamRecord(session_id, store, clock=clock)
        #: When the stream was last there (at first, when :meth:`run` began).
        self._last_there = 0.0
        #: Tries in a row that brought no stream.
        self._failures = 0
        self.ignored_messages = 0

        self._ws: Connection | None = None
        self._send_lock = asyncio.Lock()
        self._connected = asyncio.Event()
        self._frame_event = asyncio.Event()
        self._ack_events: dict[str, asyncio.Event] = {}
        #: Acts without an answer yet, with the index of the socket each was sent on.
        self._unanswered: dict[str, int | None] = {}
        #: Those whose socket was lost, with the time a new stream was there (None: not
        #: yet).
        self._lost_acts: dict[str, float | None] = {}
        #: How often the program blocked the event loop, so that nothing was read.
        self.times_blocked = 0
        self._done = asyncio.Event()
        self._closing = False
        #: How often in a row the proxy refused the user and password (login_pause).
        self._login_refusals = 0
        self._last_save = -1e18

    # ------------------------------------------------------------------ state

    @property
    def tick(self) -> int | None:
        """The tick of the latest frame (or of the stream start)."""
        if self.frame is not None:
            return self.frame.tick
        return self.hello.start_tick if self.hello is not None else None

    @property
    def codec(self) -> str:
        return self.rules.video_codec if self.rules is not None else "jpeg"

    @property
    def done(self) -> bool:
        return self._done.is_set()

    # -------------------------------------------------------------- connection

    async def run(self) -> StreamEnded | None:
        """Read the stream until the game ends; reconnect when it drops. While the
        game is still queued or starting, look again until it plays.

        Returns the ``ended`` message (None when closed locally: a client that was
        closed does not connect again, so make a new one). Raises
        :class:`StreamError` on an unrecoverable close (bad key, unknown
        session, not a realtime session), or when the server gave no answer for as
        long as a game can last. The queue has no limit in time.
        """
        if self._closing and self.ended is None:
            log.warning(
                "This client was closed and does not connect again: make a new "
                "RealtimeClient."
            )
        self._began = True
        self._failures = 0
        self._last_there = self._clock()
        looks = 0
        self.record.begin()
        state, code = "failed", "crashed"
        self._login_refusals = 0
        watch = asyncio.create_task(self._watch_loop())
        try:
            while not self._closing and self.ended is None:
                began = self.record.now()
                try:
                    ws = await self.handshake()
                except (StreamError, OSError, asyncio.TimeoutError) as exc:
                    if isinstance(exc, StreamError) and exc.code == PROXY_LOGIN:
                        self._login_refusals += 1
                    else:
                        self._login_refusals = 0
                    if isinstance(exc, StreamError):
                        if self.hello is None or not _on_the_way(exc):
                            raise
                        # The way was open in this game, so this can pass: a sign-in
                        # to the network that ran out, for example.
                        said = exc.detail
                        if isinstance(exc, StreamBlocked):
                            said = (
                                "something in your network answered in the server's "
                                f"place ({exc.how})"
                            )
                        exc = ConnectionRefusedError(f"{said}; retrying")
                    self.record.failed_try(self._why(exc), since=began)
                    self._failures = await self._backoff(self._failures, exc)
                    continue
                self._login_refusals = 0  # the proxy let this one through
                self._ws = ws
                self._ws_index = self._sockets
                self._sockets += 1
                try:
                    await self._read(ws)
                except StreamError:
                    raise
                except Exception as exc:  # classified below; others propagate
                    if not (_is_closed(exc) or isinstance(exc, OSError)):
                        raise
                    self._connected.clear()  # before any pause below
                    closed = _close_code(exc)
                    if closed == CLOSE_ENDED or self.ended is not None:
                        state = "ended"
                        break
                    if closed == CLOSE_KEY:
                        raise _key_closed(exc, self.session_id) from exc
                    if (
                        closed == CLOSE_WRONG_SETTING
                        and _close_reason(exc) == "not_playing"
                    ):
                        if self.hello is not None:  # it played: the game is over
                            state = "ended"
                            break
                        # Before the first frame: queued or starting, for as long
                        # as the queue takes; a game that is over closes 4000. The
                        # server answers, so this is no failure and no loss.
                        if looks == 0:
                            report("The game is not playing yet; waiting for it.")
                        pause = self.reconnect_backoff_s * 2 ** min(looks, 16)
                        looks += 1
                        self._failures = 0
                        await self._sleep(min(pause, START_PAUSE_S))
                        self._last_there = self._clock()
                        continue
                    if closed in FATAL_CLOSE_CODES:
                        raise StreamError(
                            FATAL_CLOSE_CODES[closed],
                            f"the server closed the stream ({closed})",
                            closed,
                        ) from exc
                    if self._closing:
                        break
                    self._say_lost_acts()
                    if self._failures == 0:  # it had delivered the stream
                        self._last_there = self._clock()
                    self.record.lost(self._why(exc))
                    self._failures = await self._backoff(self._failures, exc)
                finally:
                    await _quiet_close(ws)
                    self._connected.clear()
                    self._ws = None
                    self._ws_index = None
            if self.ended is not None:
                state = "ended"
            elif state != "ended":
                state = "closed"
            code = None
            return self.ended
        except asyncio.CancelledError:
            state, code = "closed", None
            raise
        except StreamError as exc:
            code = _redact(exc.code, self._secrets)
            raise StreamError(
                _redact(exc.code, self._secrets),
                _redact(exc.detail, self._secrets),
                exc.close_code,
                security_event_id=_redact(exc.security_event_id, self._secrets),
                session_id=_redact(exc.session_id, self._secrets),
            ) from None
        finally:
            watch.cancel()
            self._done.set()
            self._frame_event.set()
            for ev in self._ack_events.values():
                ev.set()
            self.record.finish(state, code)

    async def handshake(self) -> Connection:
        """Open one connection and hand it to the caller: no retry, nothing read."""
        self._check_origin()  # before the key goes into a handshake
        return await self._connect(self.url, dict(self._headers))

    def _check_origin(self) -> None:
        """Raise :class:`aubg.api.ForeignOriginError` unless :attr:`url` still has
        the origin it was built with."""
        from aubg.api import ForeignOriginError

        try:
            now = _ws_origin(self.url)
        except (httpx.InvalidURL, ValueError):
            raise ForeignOriginError(
                "an invalid URL", _origin_text(self._origin)
            ) from None
        if now != self._origin:
            raise ForeignOriginError(_origin_text(now), _origin_text(self._origin))

    def _why(self, exc: BaseException) -> str:
        return _redact(str(exc) or type(exc).__name__, self._secrets)

    async def _backoff(self, failures: int, exc: BaseException) -> int:
        """Pause before the next try, longer each time; raise when to stop. The harness
        ports override this method, so its arguments stay as they are.

        The limit in time is the longest a game can last
        (``rules.wall_cap_s``): with no connection for that long, the game that
        this client had is over, whatever the server would say."""
        failures += 1
        limited = self.max_reconnects < math.inf
        of = f" of {self.max_reconnects + 1:.0f}" if limited else ""
        report(
            "The game's stream is not connected (try %d%s): %s",
            failures,
            of,
            self._why(exc),
        )
        away = self._clock() - self._last_there
        longest = self.hello.rules.wall_cap_s if self.hello else LONGEST_GAME_S
        if failures > self.max_reconnects or away >= longest:
            raise StreamError(
                "connection_error",
                f"stream lost {failures} times in a row, for {away:.0f} s: {exc}",
            ) from exc
        self.reconnects += 1
        if self._pcm is not None:
            self._pcm.mark_discontinuity()
        # The power is bounded: 2.0 ** 1024 is an OverflowError.
        pause = self.reconnect_backoff_s * 2 ** min(failures - 1, 16)
        await self._sleep(
            login_pause(self._login_refusals)
            if self._login_refusals
            else min(pause, MAX_PAUSE_S)
        )
        return failures

    async def _watch_loop(self) -> None:
        """Say when the program kept the event loop, and so this client, from running."""
        now = asyncio.get_running_loop().time
        while True:
            began = now()
            await asyncio.sleep(LOOP_LOOK_S)
            late = now() - began - LOOP_LOOK_S
            if late < LOOP_BLOCKED_S:
                continue
            self.times_blocked += 1
            if self.times_blocked == 1:
                log.warning(
                    "Nothing read the stream for %.0f s: something in this program "
                    "blocked the event loop, or the computer slept. The server drops a "
                    "stream that is not read, and an act sent on it is lost. Run a "
                    "blocking model call in a thread: await asyncio.to_thread(call, ...)",
                    late,
                )

    def _say_lost_acts(self) -> None:
        """The socket was lost: name the acts sent on it that have no answer."""
        lost = [a for a, index in self._unanswered.items() if index == self._ws_index]
        for act_id in lost:
            del self._unanswered[act_id]
            self._lost_acts[act_id] = None
        if lost:
            log.warning(
                "The stream was lost. %d act%s sent on it had no answer and may not "
                "have played (%s).",
                len(lost),
                "" if len(lost) == 1 else "s",
                ", ".join(lost),
            )

    async def _read(self, ws: Connection) -> bool:
        """Handle messages until the connection closes or the game ends."""
        got_hello = False
        while True:
            msg = await ws.recv()
            self.record.heard()
            arrived = self._clock() if self._timing is not None else None
            if isinstance(msg, bytes | bytearray | memoryview):
                if arrived is None:
                    self._on_media(bytes(msg))
                else:
                    self._on_media(bytes(msg), arrived=arrived)
                continue
            try:
                parsed = parse_server_message(json.loads(msg))
            except ValueError:
                self.ignored_messages += 1  # newer server, unknown message
                continue
            if isinstance(parsed, StreamPing):
                # The answer first: the server measures the time to it.
                try:
                    await self._send_text(StreamPong(id=parsed.id).model_dump_json())
                except StreamError:
                    # The connection closed behind this ping. Read on: what came
                    # before the close is still here (the game's end, perhaps), and
                    # then the close itself, which says whether to connect again.
                    pass
                else:
                    self.pings_answered += 1
                self.record.ping(parsed.t_server_ms)
            elif isinstance(parsed, StreamHello):
                got_hello = True
                # It works again: a later loss is counted from here.
                self._failures = 0
                self._connected.set()
                self.record.connected()
                for act_id, since in self._lost_acts.items():
                    if since is None:
                        self._lost_acts[act_id] = self._clock()
                if self._video_decoder is not None:
                    self._video_decoder.reset()
                    if self._timing is not None:
                        self._timing.packets.clear()
                    self.frame = None
                self.hello = parsed
                if parsed.rules.realtime is not None:
                    self.rules = parsed.rules.realtime
            elif isinstance(parsed, StreamActAck | StreamActRefused):
                if self._timing is not None and arrived is not None:
                    self._timing.receipts.append(
                        (parsed.act_id, arrived, isinstance(parsed, StreamActAck))
                    )
                self._on_ack(parsed)
            elif isinstance(parsed, StreamStats):
                self.stats = parsed
                if self.store is not None:
                    self.store.write_json(
                        "latency.json",
                        {"tick": parsed.tick, **parsed.latency.model_dump(mode="json")},
                    )
            elif isinstance(parsed, StreamEnded):
                self.ended = parsed
                if self.store is not None:
                    self.store.write_json("stream_end.json", parsed.model_dump())
                self._frame_event.set()
                return got_hello

    def _on_media(self, data: bytes, *, arrived: float | None = None) -> None:
        try:
            kind, tick, payload = unpack_media(data)
        except ValueError:
            self.ignored_messages += 1
            return
        if kind == MEDIA_AUDIO:
            self.audio = (tick, payload)
            if (
                self._pcm is not None
                and self.rules is not None
                and self.rules.audio_codec == "pcm_s16le"
            ):
                self._pcm.append(tick, payload)
                if (
                    self.store is not None
                    and (offset := self.store.append_bytes(AUDIO, payload)) is not None
                ):
                    self.store.append_jsonl(
                        "audio/chunks.jsonl",
                        {
                            "envelope_tick": tick,
                            "offset_bytes": offset,
                            "bytes": len(payload),
                            "sample_rate": self._pcm.sample_rate,
                            "channels": self._pcm.channels,
                            "reconnects": self.reconnects,
                            "received_monotonic_s": self._clock(),
                        },
                    )
            return
        if kind != MEDIA_VIDEO:  # pragma: no cover - unpack_media checks kinds
            return
        now = self._clock()
        self.record.picture()
        self.frames_received += 1
        codec = self.codec
        if self._video_decoder is not None:
            if self._timing is not None:
                packets = self._timing.packets
                received = now if arrived is None else arrived
                packets[tick] = None if tick in packets else received
            try:
                decoded = self._video_decoder.decode(payload, codec, tick)
            except VideoDecodeError as exc:
                self.frame = None
                raise StreamError("video_decode_failed", str(exc)) from exc
            if decoded is None:
                return
            tick, payload = decoded
            codec = "jpeg"
        if self._timing is not None and self._video_decoder is not None:
            # A delayed picture belongs to its input packet. Keep the public
            # frame clock unchanged even when this output is for an older tick.
            completed = self._clock()
            loop = self._timing.packets.get(tick)
            self._timing.packets[tick] = None
            self.frame = _DecodedFrame(tick, payload, codec, now, loop, completed)
        else:
            self.frame = Frame(tick, payload, codec, now)
        if self._capture is not None:
            self._capture.append(self.frame)
        self._frame_event.set()
        if (
            self.store is not None
            and now - self._last_save >= self.frame_save_interval_s
        ):
            self._last_save = now
            self.store.save_latest_frame(payload, codec, tick)

    def _on_ack(self, msg: StreamActAck | StreamActRefused) -> None:
        kind: Literal["ack", "refused"] = (
            "ack" if isinstance(msg, StreamActAck) else "refused"
        )
        self._arrivals.setdefault(msg.act_id, []).append(
            # ``_read`` only reads the socket bound to ``_ws``: tag it with its index.
            ReceiptArrival(msg.act_id, kind, self._ws_index, msg.model_copy(deep=True))
        )
        self.acks[msg.act_id] = msg
        self._unanswered.pop(msg.act_id, None)
        self._lost_acts.pop(msg.act_id, None)
        if self.store is not None:
            if isinstance(msg, StreamActAck):
                rec: dict[str, Any] = {
                    "type": "ack",
                    **msg.model_dump(exclude={"type"}),
                }
            else:
                rec = {
                    "type": "refused",
                    **msg.model_dump(mode="json", exclude={"type"}),
                }
            # The act row's ``sent_at`` clock: act sent -> answer received.
            rec["received_at"] = time.time()
            self.store.log_act(rec)
        ev = self._ack_events.get(msg.act_id)
        if ev is not None:
            ev.set()

    async def _send_text(self, text: str, *, act_id: str | None = None) -> None:
        ws = self._ws
        if ws is None:
            raise StreamError(
                "not_connected", "the stream is not connected", way_on=self._way_on()
            )
        async with self._send_lock:
            try:
                if self._timing is not None and act_id is not None:
                    self._timing.sends.append((act_id, self._clock()))
                await ws.send(text)
            except Exception as exc:
                if _is_closed(exc) or isinstance(exc, OSError):
                    raise StreamError(
                        "not_connected",
                        "the stream closed",
                        _close_code(exc),
                        way_on=self._way_on(),
                    ) from None
                raise

    def _way_on(self) -> str:
        """What a caller whose message was not sent does now."""
        if self.ended is not None:
            return "Stop: the game is over"
        if self.done:
            return "Stop: run() has stopped, and what it returned or raised says why"
        if not self._began:
            return (
                "Start run() in a task of its own first, then `await wait_connected()`"
            )
        return (
            "The game goes on without you: `await wait_connected()`, then decide on a "
            "new frame. When `wait_connected()` gives False, stop"
        )

    # ------------------------------------------------------------------- calls

    async def wait_connected(self, timeout_s: float | None = None) -> bool:
        """True once the game's stream is there; False when the game ended, the
        stream stopped for good or ``timeout_s`` passed first."""
        await asyncio.sleep(0)  # as in :meth:`wait_frame`
        loop = asyncio.get_running_loop()
        until = None if timeout_s is None else loop.time() + timeout_s
        # Again when a stream that had just come is gone before this task runs: False
        # tells the caller to stop, and the game may still be on.
        while not self._connected.is_set() and not self.done:
            left = None if until is None else until - loop.time()
            if left is not None and left <= 0:
                break
            waits = [
                asyncio.ensure_future(event.wait())
                for event in (self._connected, self._done)
            ]
            try:
                await asyncio.wait(
                    waits, timeout=left, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                for wait in waits:
                    wait.cancel()
        return self._connected.is_set() and self.ended is None

    def audio_window(self, *, after_tick: int = -1, through_tick: int) -> AudioWindow:
        """NEW PCM through the observed tick; no inferred silence or stretching.

        Pass the session's ``media`` at construction to use this API. A caller
        must disclose ``truncated``; it is not a complete sound observation.
        """
        if (
            self._pcm is None
            or self.rules is None
            or self.rules.audio_codec != "pcm_s16le"
        ):
            raise ValueError("audio_window requires negotiated PCM and session media")
        window = self._pcm.window(after_tick=after_tick, through_tick=through_tick)
        if self.store is not None:
            self.store.log_act(
                {
                    "type": "audio_window",
                    "first_tick": window.first_tick,
                    "last_tick": window.last_tick,
                    "sample_frames": window.frames,
                    "truncated": window.truncated,
                }
            )
        return window

    @contextmanager
    def capture_frames(self, limit: int) -> Iterator[deque[Frame]]:
        """Keep a bounded window of video while a tool waits for an act.

        Start before sending because video can arrive ahead of the ack.
        """
        frames: deque[Frame] = deque(maxlen=limit)
        self._capture = frames if limit else None
        try:
            yield frames
        finally:
            self._capture = None

    async def wait_frame(
        self, after_tick: int | None = None, timeout_s: float | None = None
    ) -> Frame | None:
        """The latest frame newer than ``after_tick``; None when the game ended,
        the stream stopped or ``timeout_s`` passed first."""
        # An answer that is there at once must not hold the event loop: a caller that
        # asks again until ``done`` would keep ``run`` from ever finishing.
        await asyncio.sleep(0)
        while True:
            f = self.frame
            if f is not None and (after_tick is None or f.tick > after_tick):
                self._handed_tick = f.tick
                return f
            if self.ended is not None or self.done:
                return None
            self._frame_event.clear()
            try:
                await asyncio.wait_for(self._frame_event.wait(), timeout_s)
            except asyncio.TimeoutError:
                return None

    async def send_act(
        self,
        chunk: list[StepInput],
        reasoning: str,
        *,
        seen_tick: int | None = None,
        reasoning_kind: ReasoningKind | None = None,
        reasoning_compacted: str | None = None,
        usage: Usage | None = None,
        act_id: str | None = None,
        log_extra: dict[str, Any] | None = None,
    ) -> StreamAct:
        """Send one act. ``seen_tick`` is the tick of the frame you decided on; your
        act delay is counted from it. It defaults to the frame :meth:`wait_frame`
        last returned, or to the newest frame if you never called that. If you read
        :attr:`frame` yourself or decide on an older frame, pass ``seen_tick``.

        ``log_extra`` adds fields to this act's local ``acts.jsonl`` row only
        (for example the harness's ``timing``); it is never sent.

        While the line is away and after the game this raises :class:`StreamError`
        ``not_connected``. When :attr:`ended` is set, stop; else wait with
        :meth:`wait_connected` and decide on a new frame.

        An act with a system key or shortcut is not sent: this raises
        :class:`aubg.api.AubgError` 422 ``system_input``, as ``AubgClient.act``."""
        tick = seen_tick
        if tick is None:
            tick = getattr(self, "_handed_tick", None)
            if tick is None:
                tick = self.tick
            else:
                newer = (self.tick or 0) > tick
                if newer and tick == self._defaulted_tick and not self._warned_old_tick:
                    self._warned_old_tick = True
                    log.warning(
                        "Several acts name frame %s as the one they were decided on, "
                        "though newer frames came. If you read `frame` yourself, "
                        "pass seen_tick: your act delay is counted from it.",
                        tick,
                    )
                self._defaulted_tick = tick
        act = StreamAct(
            act_id=act_id or uuid.uuid4().hex[:16],
            seen_tick=max(0, tick or 0),
            reasoning=reasoning,
            chunk=chunk,
            reasoning_kind=reasoning_kind,
            reasoning_compacted=reasoning_compacted,
            usage=public_usage(usage),
        )
        _refuse_system_input(act.chunk)
        # A refused act may be sent again under its id: the old refusal is no answer to
        # this one.
        refused = self.acks.get(act.act_id)
        if isinstance(refused, StreamActRefused):
            del self.acks[act.act_id]
            self._ack_events[act.act_id] = asyncio.Event()
        self._ack_events.setdefault(act.act_id, asyncio.Event())
        # What is known of an earlier act with this id stays until this one got out: the
        # next stream's hello may come first and start the time of a lost one.
        before = self._unanswered.get(act.act_id)
        self._unanswered[act.act_id] = self._ws_index
        text = act.model_dump_json(exclude_none=True)
        try:
            if getattr(self, "_timing", None) is None:
                await self._send_text(text)
            else:
                await self._send_text(text, act_id=act.act_id)
        except StreamError:  # not sent: only an earlier act may still get an answer
            waits = self._unanswered.pop(act.act_id, None) is not None
            if waits and before is not None:
                self._unanswered[act.act_id] = before
            if isinstance(refused, StreamActRefused):
                self.acks.setdefault(act.act_id, refused)
                self._ack_events[act.act_id].set()
            raise
        if act.act_id in self._unanswered:  # not lost again meanwhile
            self._lost_acts.pop(act.act_id, None)
        if self.store is not None:
            self.store.log_act(
                {
                    "type": "act",
                    "act_id": act.act_id,
                    "seen_tick": act.seen_tick,
                    "reasoning": act.reasoning,
                    "reasoning_kind": act.reasoning_kind,
                    "chunk": [e.model_dump(exclude_defaults=True) for e in act.chunk],
                    "sent_at": time.time(),
                    **(log_extra or {}),
                }
            )
        return act

    @property
    def connection_index(self) -> int | None:
        """The index of the socket :meth:`send_act` writes to now: 0 for the first
        socket the client installed, one more for each later one; ``None`` while
        no socket is bound. A socket keeps its index until it is closed, also
        while the client waits to reconnect after it failed.

        Read it on the client's event loop just before :meth:`send_act`, with no
        ``await`` in between, to note the socket an act was written to; then
        compare it with :meth:`receipts_for`. A receipt with that index was read
        from that socket. A receipt with another index came in on another socket,
        so it does not show which socket the act reached the server on."""
        return self._ws_index

    def receipts_for(self, act_id: str) -> tuple[ReceiptArrival, ...]:
        """Every receipt that arrived for ``act_id``, oldest first, each with the
        socket it was read from. :attr:`acks` keeps only the latest one. Each call
        returns fresh copies, so changing one changes neither the log nor
        :attr:`acks`."""
        return tuple(
            dataclasses.replace(a, receipt=a.receipt.model_copy(deep=True))
            for a in self._arrivals.get(act_id, ())
        )

    async def wait_ack(
        self, act_id: str, timeout_s: float | None = None
    ) -> StreamActAck | StreamActRefused | None:
        """The server's answer to an act; None when there is none.

        None does not say that the game is over (:attr:`done` does). It comes after
        ``timeout_s``, or when the client stops. Without ``timeout_s`` it also comes
        for an act whose stream was lost, 10 seconds after the next one is there: the
        act may not have played, and its answer is not expected any more."""
        await asyncio.sleep(0)  # as in :meth:`wait_frame`
        if act_id in self.acks:
            return self.acks[act_id]
        ev = self._ack_events.setdefault(act_id, asyncio.Event())
        while timeout_s is None and not (ev.is_set() or self.done):
            since = self._lost_acts.get(act_id)
            if since is not None and self._clock() - since >= LOST_ACT_WAIT_S:
                log.warning("No answer came to act %s, sent on a lost stream.", act_id)
                return None
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(ev.wait(), ACK_LOOK_S)
        if timeout_s is None:
            return self.acks.get(act_id)
        try:
            await asyncio.wait_for(ev.wait(), timeout_s)
        except asyncio.TimeoutError:
            return None
        return self.acks.get(act_id)

    async def end(self, reason: str | None = None) -> None:
        """Ask the server to end the game (``participant_end``); ``reason``
        ``agent_timeout`` ends it so (too many missed decisions in a row)."""
        self.ends_sent.add(self.session_id)
        await self._send_text(
            StreamEnd(reason=reason).model_dump_json(exclude_none=True)
        )

    async def wait_done(self, timeout_s: float | None = None) -> bool:
        try:
            await asyncio.wait_for(self._done.wait(), timeout_s)
        except asyncio.TimeoutError:
            return False
        return True

    async def close(self) -> None:
        """Stop reading without ending the game (it keeps running server-side)."""
        self._closing = True
        ws = self._ws
        if ws is not None:
            await ws.close()


async def _quiet_close(ws: Connection) -> None:
    try:
        await ws.close()
    except Exception:  # the socket may already be gone
        pass
