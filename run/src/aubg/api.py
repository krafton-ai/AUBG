"""Typed HTTP client for the AUBG participant API.

Retry rules (wire 0.1):

* connection errors, 500/502/503/504 and 429 are retried with backoff, at most
  ``max_retries`` tries in all;
* a start answered 503 with ``waking: true`` (the participant's own game machine is
  coming up) is retried for up to :data:`START_WAKE_BUDGET_S` from the first such
  answer instead, and those tries do not count toward ``max_retries``; a start with
  ``waking_wait_s`` (an agent's tool call) asks to be held that long at most and
  raises that 503 at once, for the caller to send the same start again;
* while a session is still queued (the last state the client saw for it was
  ``queued``: no game machine yet, nothing played), a 429, a 502, a 504, a 503 that is
  neither ``maintenance`` nor ``waking``, or a connection error on its ``GET``s
  (observe, the session view) is retried for up to :data:`QUEUED_OUTAGE_BUDGET_S` from the first failure, and
  those tries do not count toward ``max_retries``: a server restart must not end a
  session that has not started. The same goes for the ``observe`` calls of a game
  that starts, until its first frame: some networks cut a call that stays silent for
  half a minute. A session that has started keeps the ``max_retries`` budget, and so
  does a session after :meth:`AubgClient.leave_queue_wait` (a crash end's own
  requests);
* the calls of a game named with :meth:`AubgClient.wait_out_losses` (the harness names
  the Synchronous game it plays) are retried on the same failures for as long as the
  server still holds the game, not ``max_retries`` times: a lost network must not end
  a game that waits. An act is sent again with the same bytes. A 429, 502, 503 or 504
  is waited out as long, also when the session view answers: the game's machine may not
  be ready for a while, and the game goes on waiting. If the view still answers when
  that time is over, the failure is raised as the server's own, not as a lost network.
  An answer from elsewhere (:func:`_foreign`) to this call alone, while the view
  answers, is raised after ``max_retries`` tries and one more. A 403 without the
  API's ``code`` is such an answer; an act that gets one goes out without its
  reasoning, whose text may be the cause (:meth:`AubgClient.send_act`);
* a 202 to an act is answered by resending the byte-identical body; the server
  applies an act once per (obs_id, body), so this never acts twice;
* any other 400, 401, 403, 404, 409 or 422 is never retried: it raises :class:`AubgError`
  with the server's ``code`` and ``detail`` (show ``detail`` to the model as is);
* a 503 ``maintenance`` is not retried either: the server opens no new game until
  its maintenance ends, which ``detail`` names and ``AubgError.retry_after`` gives
  in seconds (``GET /me`` ``maintenance`` names the next window ahead of time).

The participant key goes only to the API's own origin (the scheme, host and port of
``base_url``). A request to any other origin, such as a file reference that names
another host, is refused with :class:`ForeignOriginError` before anything is sent.
Redirects are never followed with the key (a 3xx is an error, even when the caller's
``httpx.Client`` follows redirects), and the key is left out of error text.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import logging
import re
import time
import uuid
from collections.abc import Callable, Iterator
from functools import cached_property
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin

import httpx
from pydantic import BaseModel

from aubg import __version__
from aubg.act import ActValidationError, check_system_input
from aubg.network import (
    SOCKS_HINT,
    certificate_hint,
    check_proxies,
    direct_mounts,
    is_loopback_host,
    login_pause,
    login_refused,
    tls_context,
)
from aubg.progress import report
from aubg.public_names import public_agent, public_usage
from aubg.wire.models import (
    TERMINAL_STATES,
    ActPending,
    ActReply,
    ActRequest,
    AgentInfo,
    ClientInfo,
    CrashReport,
    EndReply,
    EndRequest,
    Me,
    Observation,
    ObservationEnded,
    ObservationNone,
    Region,
    RegionChoice,
    Result,
    SessionCreate,
    SessionCreated,
    SessionMedia,
    SessionState,
    SessionView,
    Setting,
    StepFramesChoice,
    StepInput,
    Track,
    Usage,
    parse_observation,
)
from aubg.wire.version import WIRE_VERSION, WIRE_VERSION_HEADER, at_least

if TYPE_CHECKING:
    from aubg.realtime import RealtimeClient

#: A game's page on the public site.
GAME_PAGE = "https://aubg.krafton.ai/game/?id={}"

#: A call refused before it was read, only for now: never a reason to end a game.
TOO_MANY = 429
RETRY_STATUSES = frozenset({TOO_MANY, 500, 502, 503, 504})
#: How long one try of ``GET /me`` waits for its answer.
ME_TIMEOUT_S = 20.0
#: The 503 that is never retried: the server is in maintenance (``Me.maintenance``).
MAINTENANCE = "maintenance"
#: How long a start keeps trying while the server answers that the participant's game
#: machine is starting (``waking``): a cold start (about 8 min), a stop the machine
#: may have to finish first, and the server's own limit on a wake (12 min from its
#: start). A count of tries alone allowed about 12.5 min, too short for a start
#: made while the machine was still stopping.
START_WAKE_BUDGET_S = 20 * 60.0
#: How long a queued session's requests keep trying while the server does not answer
#: (502, 503 other than ``maintenance``, 504, a connection error). A server restart
#: stops every answer for a few minutes, and a longer planned restart can take
#: several times that. 30 min covers such a stop many times over and costs nothing
#: while the session waits its turn; after it the error is raised as before, named
#: as a queue-wait timeout.
QUEUED_OUTAGE_BUDGET_S = 30 * 60.0
#: The longest wait the harness asks for in one call before the first frame. The
#: server is silent until it answers, a start takes minutes, and some networks cut a
#: connection that is silent for 30 to 60 s.
FIRST_FRAME_WAIT_S = 25.0
#: A connection that breaks this long after the request was cut while the server was
#: silent; one that breaks sooner failed for another reason.
SILENT_CUT_S = 10.0
#: The least time :meth:`AubgClient.observe` takes over an empty answer, unless the
#: caller asked for a shorter wait. The server holds an observation until there is
#: something to say, so a wait loop asks again as soon as it answers; one that is
#: answered at once with nothing would otherwise send request after request, up to
#: the key's rate limit.
EMPTY_OBSERVE_S = 2.0
#: The answers a queued session waits out (with connection errors): the gateway or
#: the server behind it is not answering. A running game waits out :data:`TOO_MANY` too.
GATEWAY_STATUSES = frozenset({502, 503, 504})
#: The longest pause between two tries of a running game's call: the decision that
#: waits for it has a time limit.
LOSS_RETRY_S = 10.0
#: Tries of a call at the end of an Asynchronous game when the proxy refuses the login.
END_LOGIN_TRIES = 3
#: The shortest pause between two tries while a game waits, also after an answer with
#: ``Retry-After: 0``: those tries go on for up to half an hour.
WAIT_RETRY_MIN_S = 1.0
#: How long an act of a running game asks the server to hold its call, and how much
#: longer than asked any call of that game waits for an answer.
SILENT_ANSWER_S = 30.0
logger = logging.getLogger(__name__)

#: A 403 without a ``code`` is not the API's own answer: a firewall or a proxy in
#: between refused the request, and the API never saw it.
REFUSED_ON_THE_WAY = "refused_on_the_way"

_FALLBACK_CODES = {
    400: "bad_request",
    401: "key_invalid",
    403: REFUSED_ON_THE_WAY,
    404: "not_found",
    409: "conflict",
    422: "invalid_act",
    429: "rate_limited",
    500: "internal",
    502: "unavailable",
    503: "unavailable",
    504: "unavailable",
}

#: Printed with a ``key_invalid`` answer. A key is known only to the
#: address that issued it, so a key sent to another address reads as not valid, the
#: same words as a wrong or revoked key.
KEY_INVALID_HINT = (
    "A key works only at the API address it was issued for. If your key came with "
    "another address (another region's), set AUBG_BASE_URL to that address, or give "
    "it before the command: aubg --base-url <address> me."
)

#: A game's id begins with its region's mark.
GAME_REGIONS = {"s-se-": ("seoul", "Seoul (KR)"), "s-or-": ("oregon", "Oregon (US)")}

#: Printed with a 404 when the base URL lacks the API's path.
BASE_URL_HINT = (
    'The base URL in use does not end in "/v0". Set AUBG_BASE_URL to the whole address '
    "that came with your key, path included: https://<host>/api/bench/v0."
)


def new_http(url: str | None = None, **kw: Any) -> httpx.Client:
    """An ``httpx.Client`` for requests to *url*, which use no proxy when it is on
    this machine. A SOCKS proxy without its package, a proxy address or a
    certificate file that cannot be used is a ``ValueError`` that says what to change,
    not an error from inside httpx, which may repeat a proxy's password."""
    if kw.get("transport") is None:
        check_proxies()
        kw.setdefault("verify", tls_context())
        kw.setdefault("mounts", direct_mounts(url))
    try:
        return httpx.Client(**kw)
    except ImportError:
        raise ValueError(SOCKS_HINT) from None


class AubgError(Exception):
    """An error answer from the API, or a transport failure after retries.

    ``status`` is the HTTP status (0 for a transport failure, and for an answer to a
    waiting game's call that the server did not write), ``code`` the wire
    ``ErrorCode`` (or a fallback derived from the status), ``detail`` the server's
    public wording, ``body`` the parsed error body and ``retry_after`` the
    ``Retry-After`` header in seconds (None without one).
    ``queue_wait_timeout`` is True when a queued session's request gave up after
    :data:`QUEUED_OUTAGE_BUDGET_S` without an answer. ``network_lost`` is True when
    the last try got no answer at all, or when a running game's call gave up after its
    whole wait (:meth:`AubgClient.wait_out_losses`): it says nothing about the game.
    """

    queue_wait_timeout: bool = False
    network_lost: bool = False
    #: True for an answer that the server did not write (:func:`_foreign`).
    foreign: bool = False
    #: True when a firewall answered the act before it went out without its reasoning, and
    #: this 409 is the server's answer to the second form: it may have played the first.
    maybe_played: bool = False
    #: True when no try of the request got as far as the server, so nothing began there,
    #: and for a start that ended at the ``GET /me`` before it.
    never_sent: bool = False
    #: True when the server refused a request of which an earlier try may have arrived: its
    #: answer was lost, so the refusal says nothing of that try.
    sent_before: bool = False
    #: True when an earlier try of this start may have arrived and its answer was lost:
    #: this refusal is of a later try, and a game may be open all the same.
    start_lost: bool = False
    #: True when a proxy refused this computer's user and password.
    proxy_login: bool = False
    #: One sentence on what to do next, printed with the error.
    hint: str | None = None

    def __init__(
        self,
        status: int,
        code: str,
        detail: str,
        body: dict[str, Any] | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(f"{status} {code}: {detail}")
        self.status = status
        self.code = code
        self.detail = detail
        self.body = body or {}
        self.retry_after = retry_after

    def adding(self, said: str) -> AubgError:
        """The same error with one more sentence in its detail."""
        detail = f"{self.detail}. {said}"
        err = AubgError(self.status, self.code, detail, self.body, self.retry_after)
        err.foreign, err.network_lost = self.foreign, self.network_lost
        return err

    @classmethod
    def from_response(cls, resp: httpx.Response) -> AubgError:
        body: dict[str, Any] = {}
        try:
            parsed = resp.json()
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            body = dict(parsed)
            # A framework may wrap the error object under "detail".
            inner = body.get("detail")
            if isinstance(inner, dict):
                body = {**body, **inner}
        detail = body.get("detail")
        if not isinstance(detail, str):
            detail = resp.reason_phrase or "error"
        code = body.get("code")
        if not isinstance(code, str) or not code:
            code = _FALLBACK_CODES.get(resp.status_code, f"http_{resp.status_code}")
            if code == REFUSED_ON_THE_WAY:
                detail = (
                    "the request was refused on the way: this answer did not come from "
                    "the AUBG API. The cause may be a text in the request, too many "
                    "calls with your key within a few minutes, or a proxy or firewall "
                    "of your network"
                )
        retry_after: float | None = None
        try:
            retry_after = float(resp.headers.get("Retry-After", ""))
        except ValueError:
            retry_after = None
        err = cls(resp.status_code, code, detail, body, retry_after)
        err.foreign = code == REFUSED_ON_THE_WAY
        return err

    @property
    def state(self) -> SessionState | None:
        """The session's state an error names (``ErrorBody.state``), such as the
        state of a session a 409 ``not_queued`` found out of the queue; None
        without one."""
        value = self.body.get("state")
        try:
            return SessionState(value) if isinstance(value, str) else None
        except ValueError:
            return None

    @property
    def security_event_id(self) -> str | None:
        """With 401 ``key_revoked`` after a security violation: the event id to quote
        when reporting a false positive (None otherwise)."""
        value = self.body.get("security_event_id")
        return value if isinstance(value, str) and value else None

    def public(self) -> dict[str, Any]:
        """The error as the CLI and the MCP tools print it: ``ok``, ``status``,
        ``code``, ``detail``, and for a key a security violation revoked, its
        ``security_event_id`` and the ``session_id`` it happened in."""
        out: dict[str, Any] = {
            "ok": False,
            "status": self.status,
            "code": self.code,
            "detail": self.detail,
        }
        if self.code == "key_invalid":
            out["hint"] = KEY_INVALID_HINT
        if self.status == 0 and "CERTIFICATE_VERIFY_FAILED" in self.detail:
            out["hint"] = certificate_hint(self.detail)
        if self.hint:
            out["hint"] = self.hint
        if self.security_event_id:
            out["security_event_id"] = self.security_event_id
            session_id = self.body.get("session_id")
            if isinstance(session_id, str) and session_id:
                out["session_id"] = session_id
        return out


class ForeignOriginError(AubgError):
    """A request to a URL outside the API's origin, refused before it is sent so
    the participant key never leaves the API's host (``status`` 0, ``code``
    ``foreign_origin``). The server sends file references on its own origin, so
    this means a reference the client must not follow."""

    def __init__(self, url_origin: str, api_origin: str) -> None:
        super().__init__(
            0,
            "foreign_origin",
            f"refused a request to {url_origin}: the participant key is sent only "
            f"to the API's origin {api_origin}",
        )
        self.url_origin = url_origin
        self.api_origin = api_origin


def _origin(url: str) -> tuple[str, str, int | None]:
    """Scheme, wire host and port (the scheme's default when none is written),
    parsed the way httpx parses the URL it sends: the host is the ASCII name httpx
    connects to, an IPv6 address in its canonical spelling. Raises ValueError or
    ``httpx.InvalidURL`` for a URL that cannot be parsed, and for a scoped IPv6
    address (``%zone``): its zone names a local interface and is not compared."""
    u = httpx.URL(url)
    host = u.raw_host.decode("ascii").lower()
    if "%" in host:
        raise ValueError("a scoped IPv6 address is not accepted")
    if ":" in host:
        host = str(ipaddress.IPv6Address(host))
    port = u.port if u.port is not None else {"http": 80, "https": 443}.get(u.scheme)
    return u.scheme, host, port


def _refuse_clear_text(scheme: str, host: str) -> None:
    """Raise ValueError for a base URL that would send the key over a network in
    clear text: plain ``http`` or ``ws`` to a host that is not this machine."""
    if scheme in ("http", "ws") and not is_loopback_host(host):
        raise ValueError(
            "base_url must use https unless its host is this machine "
            "(localhost, 127.0.0.0/8 or ::1): use https://<host>/v0 "
            "(set AUBG_BASE_URL)"
        )


def _origin_text(origin: tuple[str, str, int | None]) -> str:
    scheme, host, port = origin
    host = f"[{host}]" if ":" in host else host
    return f"{scheme}://{host}" + (f":{port}" if port is not None else "")


#: What stands in for the participant key in error text.
KEY_OMITTED = "[key omitted]"


def _redact(value: Any, secrets: tuple[str, ...]) -> Any:
    """*value* (text, or JSON made of dicts and lists) with every secret replaced."""
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, KEY_OMITTED)
        return value
    if isinstance(value, dict):
        return {_redact(k, secrets): _redact(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v, secrets) for v in value]
    return value


def _validate_api_key(api_key: str) -> None:
    """Reject unsafe header values before transport validation can log them."""
    if (
        not api_key
        or not api_key.isascii()
        or any(ord(c) <= 32 or ord(c) == 127 for c in api_key)
    ):
        raise ValueError(
            "the participant key must be nonempty ASCII without spaces or control characters"
        )


def _parse_response(
    data: dict[str, Any], parser: Callable[[Any], Any], status: int
) -> Any:
    """Keep malformed server input out of validation errors and tracebacks."""
    try:
        return parser(data)
    except ValueError:
        raise AubgError(
            status,
            "bad_response",
            "the server's answer does not match the expected schema",
        ) from None


def is_waking(err: AubgError) -> bool:
    """A start answered "your game machine is starting": send the same start again."""
    return err.status == 503 and err.body.get("waking") is True


def may_have_started(err: AubgError) -> bool:
    """A failed start whose answer may be what was lost, so a game may be open. A
    refusal that the server names, such as ``maintenance``, opened none, and so did a
    start that never got there; an earlier try whose answer was lost may have."""
    if err.start_lost:
        return True
    if (
        err.never_sent
        or is_waking(err)
        or err.code in (MAINTENANCE, "region_unavailable")
    ):
        return False
    return err.foreign or err.status == 0 or err.status >= 500


def _is_gateway_error(exc: Exception | None) -> bool:
    """No answer from the server: a connection error, or a 502/503/504 that is not
    ``maintenance`` (raised before this is asked) or ``waking``."""
    if isinstance(exc, httpx.TransportError):
        return True
    return isinstance(exc, AubgError) and (
        exc.foreign or (exc.status in GATEWAY_STATUSES and not is_waking(exc))
    )


def _foreign(resp: httpx.Response) -> bool:
    """Whether *resp* is not the API's: a page of a company proxy or of a sign-in, a
    redirect, a firewall's 403. The API answers every call but a file's with a JSON
    object, and never with a web page. A 401 stays a refusal, and so does a 403 with
    the API's own ``code``."""
    if resp.status_code == 401:
        return False
    if resp.status_code == 403:
        return AubgError.from_response(resp).foreign
    if "text/html" in resp.headers.get("Content-Type", "").lower():
        return True
    if resp.status_code == 200 and "/files/" in resp.request.url.path:
        return False
    try:
        return not isinstance(resp.json(), dict)
    except ValueError:
        return True


def _foreign_error(status: int) -> AubgError:
    """The error for an answer that is not the server's. Its *status* goes into the
    words alone: a 400 or 409 of a proxy is no refusal of the server's."""
    err = AubgError(
        0,
        "bad_response",
        f"HTTP {status}: this is not an answer the server gives: something on the "
        "way, such as a company proxy, may have written it",
    )
    err.foreign = True
    return err


def _unread_error() -> AubgError:
    """The error for an answer that httpx raises for instead of returning it: it reads
    a 3xx's Location even when it does not follow it. Its text is not copied: it may
    quote what was sent."""
    return AubgError(
        0,
        "bad_response",
        "the request or the server's answer could not be read: an invalid redirect "
        "Location or header; something on the way, such as a company proxy, may have "
        "written it",
    )


def _never_sent(exc: Exception | None) -> bool:
    """Whether a try ended before its request left: no connection, or a proxy's no."""
    return isinstance(
        exc,
        (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.ProxyError),
    )


def _failure_words(exc: Exception | None) -> str:
    if isinstance(exc, AubgError) and exc.code == REFUSED_ON_THE_WAY:
        return "HTTP 403 from a firewall or the network, not from the game server"
    if login_refused(exc):
        return "your proxy refuses its user and password"
    if isinstance(exc, AubgError) and exc.foreign:
        number = re.match(r"HTTP \d+", exc.detail)
        return f"{number[0] if number else 'an answer'}, not from the server"
    if isinstance(exc, AubgError):
        return f"HTTP {exc.status}"
    if isinstance(exc, httpx.ReadTimeout):
        return "no answer in time"
    return "connection failed"


#: Path parts a retry log line may name; any other part (a session id, a file
#: name) is written ``{id}``.
_PATH_WORDS = frozenset(
    {"me", "sessions", "observation", "act", "end", "receipt", "files"}
)


def _path_shape(url: str, base_url: str) -> str:
    """*url*'s path under the API base with every part but the API's own words as
    ``{id}``: a log line that names the call and never a session, game or file."""
    path = url[len(base_url) :] if url.startswith(base_url) else httpx.URL(url).path
    parts = path.split("?", 1)[0].strip("/").split("/")
    return "/" + "/".join(p if p in _PATH_WORDS else "{id}" for p in parts)


def _cut_words(exc: Exception | None, held_s: float) -> str:
    """What to say about a call that was cut after a long wait, or "". An answer cut
    in the middle was not silent, so it gets no such words."""
    if held_s < SILENT_CUT_S or not isinstance(
        exc, (httpx.ReadError, httpx.RemoteProtocolError)
    ):
        return ""
    if "complete message body" in str(exc):
        return ""
    return (
        f"the connection was cut after {held_s:.0f} s; some networks (company "
        "proxies, routers) cut silent connections"
    )


def _queue_wait_timeout(
    exc: Exception | None, budget_s: float, queued: bool, cut: str
) -> AubgError:
    """The error the request of a session that has not started ends with once its
    outage budget runs out: the last answer, named as a queue-wait timeout."""
    where = "waited in the queue" if queued else "was starting"
    note = (
        f"{'queue' if queued else 'start'}-wait timeout: the server did not answer "
        f"for {budget_s / 60:g} min while the game {where}"
    ) + (f" ({cut})" if cut else "")
    if isinstance(exc, AubgError):
        err = AubgError(
            exc.status, exc.code, f"{exc.detail} ({note})", exc.body, exc.retry_after
        )
    else:
        err = AubgError(0, "connection_error", f"{exc or 'request failed'} ({note})")
    err.queue_wait_timeout = True
    return err


def _refuse_system_input(chunk: list[StepInput]) -> None:
    """Raise what the server would answer to an act with a system key or shortcut,
    so that a caller that handles the server's refusal handles this one too."""
    try:
        check_system_input(chunk)
    except ActValidationError as err:
        raise AubgError(422, err.code.value, err.detail) from None


def encode_act(req: ActRequest) -> bytes:
    """The exact bytes sent for an act; deterministic for one request."""
    if (usage := public_usage(req.usage)) is not req.usage:
        req = req.model_copy(update={"usage": usage})
    payload = req.model_dump(mode="json", exclude_none=True)
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()


def _act_fields(content: bytes) -> dict[str, Any]:
    """An act's fields; none for bytes that are no act, which the server refuses."""
    try:
        act = json.loads(content)
    except ValueError:
        return {}
    return act if isinstance(act, dict) else {}


def without_reasoning(content: bytes) -> bytes | None:
    """The same act with no reasoning text; None when it has none."""
    act = _act_fields(content)
    if not (act.get("reasoning") or act.get("reasoning_compacted")):
        return None
    for name in ("reasoning_kind", "reasoning_compacted"):
        act.pop(name, None)
    act["reasoning"] = ""
    return json.dumps(act, separators=(",", ":"), ensure_ascii=False).encode()


def bare_crash(crash: CrashReport) -> CrashReport:
    """The report without its text, but with the server answer the message starts
    with (``503 unavailable``): a game is given back for that answer."""
    answer = re.match(r"\d{3} \w+", crash.message)
    return crash.model_copy(update={"message": answer[0] if answer else ""})


#: What a firewall may refuse in a name: a path upwards, an address or a tag.
_SUSPECT = re.compile(r"\.\.[\\/]|://|\b\d{1,3}(?:\.\d{1,3}){3}\b|[<>]")


def suspect_names(req: SessionCreate) -> list[str]:
    """The free-text fields of a start that a firewall may have refused."""
    names = {"label": req.label}
    if (agent := req.agent) is not None:
        names |= {
            "agent.model": agent.model,
            "agent.provider": agent.provider,
            "agent.harness": agent.harness,
            "agent.harness_version": agent.harness_version,
        }
    return [name for name, text in names.items() if text and _SUSPECT.search(text)]


def new_client_token() -> str:
    return f"aubg-{uuid.uuid4().hex}"


class AubgClient:
    """Client for one participant key.

    ``http`` lets callers pass their own ``httpx.Client`` (for example a test
    client); otherwise one is created. ``sleep`` is the backoff sleep, injectable
    for tests.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        http: httpx.Client | None = None,
        timeout_s: float = 150.0,
        max_retries: int = 5,
        sleep: Callable[[float], None] = time.sleep,
        backoff_s: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        queued_outage_s: float = QUEUED_OUTAGE_BUDGET_S,
    ) -> None:
        if not base_url:
            raise ValueError("base_url is required (set AUBG_BASE_URL)")
        self.base_url = base_url.rstrip("/")
        try:
            self._api_origin = _origin(self.base_url)
        except (httpx.InvalidURL, ValueError):
            self._api_origin = ("", "", None)
        scheme, host, port = self._api_origin
        if scheme not in ("http", "https") or not host or port == 0:
            raise ValueError(
                "base_url must be an http(s) URL with a host (no IPv6 zone) and "
                "a nonzero port, such as https://<host>/v0 (set AUBG_BASE_URL)"
            )
        _refuse_clear_text(scheme, host)
        _validate_api_key(api_key)
        self._api_key = api_key
        self._owns_http = http is None
        self._http = http if http is not None else new_http(self.base_url)
        self.timeout_s = timeout_s
        self.max_retries = max(1, max_retries)
        # By session: the act that a firewall refused and that goes out without its
        # reasoning. The session's next act takes it out.
        self._lean_acts: dict[str, bytes] = {}
        # By session: the act that the server has with its reasoning and still plays
        # (a 202), so it goes out in no other form.
        self._taken_acts: dict[str, bytes] = {}
        # By session: the act that may have arrived, though no answer came back.
        self._maybe_acts: dict[str, bytes] = {}
        self._sleep = sleep
        self._backoff_s = backoff_s
        self._clock = clock
        self.queued_outage_s = max(0.0, queued_outage_s)
        #: Sessions whose last state seen here is ``queued`` (module docstring).
        self._queued: set[str] = set()
        #: Sessions seen starting here whose first frame has not come yet.
        self._starting: set[str] = set()
        # Sessions that never wait out an outage again (leave_queue_wait).
        self._queue_wait_left: set[str] = set()
        # The Asynchronous game whose result is being read (reading_the_end).
        self._end_read: str | None = None
        #: The game whose calls wait out a lost network, and for how many seconds.
        self._held: tuple[str, float] | None = None
        self._held_over = False
        #: When the first of the calls without an answer was sent; None: answered.
        self._away_since: float | None = None
        self.server_wire_version: str | None = None
        #: Requests sent again after a connection error or a retried status,
        #: starts included; it only grows, so a caller reads its change over a
        #: call. ``last_retry`` says what the newest one was: the status (0 for a
        #: connection error), the attempt about to be sent (2 is the first retry)
        #: and the delay, never ids or bodies.
        self.retries = 0
        self.last_retry: dict[str, Any] | None = None
        self._me_wire_version: str | None = None
        self._me_checked = False

    # ------------------------------------------------------------------ plumbing

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> AubgClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _headers(self, *, json_body: bool = False) -> dict[str, str]:
        h = {
            "Authorization": f"Bearer {self._api_key}",
            "User-Agent": f"aubg/{__version__}",
            "Accept": "application/json",
        }
        if json_body:
            h["Content-Type"] = "application/json"
        return h

    def url(self, path: str) -> str:
        return f"{self.base_url}/{path.lstrip('/')}"

    def resolve(self, ref: str) -> str:
        """Resolve a file reference (absolute URL, absolute path or relative).

        Only a result on the API's own origin is fetched (:meth:`check_origin`)."""
        return urljoin(self.base_url + "/", ref)

    def check_origin(self, url: str) -> None:
        """Raise :class:`ForeignOriginError` unless *url* has the API's origin
        (scheme, host and port of ``base_url``): the only place the participant
        key may be sent."""
        api = _origin_text(self._api_origin)
        try:
            got = _origin(url)
        except (httpx.InvalidURL, ValueError):
            raise ForeignOriginError("an invalid URL", api) from None
        if got != self._api_origin:
            raise ForeignOriginError(_origin_text(got), api)

    def _scrub(self, err: AubgError) -> AubgError:
        """*err* with the participant key left out of its text and body (a server
        or a transport error may quote the header it was sent)."""
        secrets = tuple({s for s in (self._api_key, self._api_key.strip()) if s})
        if secrets:
            err.code = _redact(err.code, secrets)
            err.detail = _redact(err.detail, secrets)
            err.args = tuple(_redact(a, secrets) for a in err.args)
            err.body = _redact(err.body, secrets)
        return err

    def _retry_delay(self, attempt: int, resp: httpx.Response | None) -> float:
        # The exponent is capped too: a float has no room for 2**1024.
        delay = min(self._backoff_s * 2 ** min(attempt, 10), 30.0)
        if resp is not None:
            ra = resp.headers.get("Retry-After")
            if ra:
                try:
                    delay = min(max(0.0, float(ra)), 60.0)  # NaN: 0
                except ValueError:
                    pass
        return delay

    def _note_retry(
        self,
        method: str,
        url: str,
        exc: Exception | None,
        attempt: int,
        delay: float,
        starting: bool,
    ) -> None:
        """Count a request about to be sent again (:attr:`retries`) and, for any
        call but a start (whose tries are reported already), log it at WARNING:
        so a retried act or observation leaves a timed line in the caller's log."""
        status = exc.status if isinstance(exc, AubgError) else 0
        self.retries += 1
        # attempt: the one about to be sent (2 is the first retry), as logged.
        self.last_retry = {"status": status, "attempt": attempt + 1, "delay_s": delay}
        if not starting:
            logger.warning(
                "%s %s failed (%s); sending it again (attempt %d) in %g s.",
                method,
                _path_shape(url, self.base_url),
                _failure_words(exc),
                attempt + 1,
                delay,
            )

    def _send(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        content: bytes | None = None,
        timeout_s: float | None = None,
        accept: tuple[int, ...] = (200,),
        wake_budget_s: float = START_WAKE_BUDGET_S,
        outage_budget_s: float = 0.0,
        queued: bool = True,
        text_refused: bool = False,
        sent_before: bool = False,
        in_game: bool = False,
    ) -> httpx.Response:
        """Send with transport retries. Returns a response whose status is in
        ``accept``; raises :class:`AubgError` otherwise, with the key left out of
        its text. A start answered ``waking`` is sent again for up to
        *wake_budget_s* (0: not at all); a gateway error or a 429 is sent again for up to
        *outage_budget_s* (0: within ``max_retries`` only). *text_refused*: a
        firewall's 403 is raised at once, since the caller has the same call without
        the text that may be its cause; but not when an earlier try, or an earlier call
        with the same content (*sent_before*), may have arrived. *in_game*: a game is on, so one refusal of the
        proxy's user and password does not end the call."""
        try:
            return self._send_checked(
                method,
                url,
                params=params,
                content=content,
                timeout_s=timeout_s,
                accept=accept,
                wake_budget_s=wake_budget_s,
                outage_budget_s=outage_budget_s,
                queued=queued,
                text_refused=text_refused,
                sent_before=sent_before,
                in_game=in_game,
            )
        except AubgError as err:
            raise self._scrub(err) from err.__cause__

    def _send_checked(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None,
        content: bytes | None,
        timeout_s: float | None,
        accept: tuple[int, ...],
        wake_budget_s: float,
        outage_budget_s: float = 0.0,
        queued: bool = True,
        text_refused: bool = False,
        sent_before: bool = False,
        in_game: bool = False,
    ) -> httpx.Response:
        self.check_origin(url)  # before the key goes into any header
        timeout = timeout_s if timeout_s is not None else self.timeout_s
        last_exc: Exception | None = None
        starting = method == "POST" and url == self.url("sessions")
        tries = counted = 0
        waking_since: float | None = None
        outage_since: float | None = None
        queue_timeout = False
        held = self._held
        if outage_budget_s > 0 or (
            held is not None and held[0] not in httpx.URL(url).path.split("/")
        ):
            held = None
        held_s = held[1] if held is not None else 0.0
        ends = self._end_read in httpx.URL(url).path.split("/")
        # A game waits at the server: an answer from elsewhere is no answer.
        waits = held is not None or outage_budget_s > 0
        if held is not None:
            # A connection that died says nothing: notice it within the decision.
            asked_s = float((params or {}).get("wait", SILENT_ANSWER_S))
            timeout = min(timeout, asked_s + SILENT_ANSWER_S)
        lost_since: float | None = None
        said_at: float | None = None
        gave_up = open_seen = False
        failures = 0  # foreign answers in a row, but for a gateway's 429/502/503/504
        refusals = 0  # of the proxy's user and password, in a row
        never_sent = not sent_before
        start_lost = False  # an earlier try of a start may have opened a game
        cut = ""  # set when the network cut the last try
        while True:
            tries += 1
            sent = self._clock()
            if starting:
                if waking_since is None:
                    report(
                        "Requesting a game (attempt %s/%s); waiting for the start "
                        "response.",
                        counted + 1,
                        self.max_retries,
                        phase="Waiting for the start response.",
                    )
                else:
                    report(
                        "Requesting a game again (attempt %s) while the game machine "
                        "starts; waiting for the start response.",
                        tries,
                        phase="Waiting for the start response.",
                    )
            resp: httpx.Response | None = None
            busy = unread = False
            try:
                resp = self._http.request(
                    method,
                    url,
                    params=params,
                    content=content,
                    headers=self._headers(json_body=content is not None),
                    timeout=timeout,
                    # Never with the key: a caller's client may follow redirects,
                    # and httpx keeps Authorization on an http -> https upgrade.
                    follow_redirects=False,
                )
            except httpx.TransportError as exc:
                last_exc = exc
            except (httpx.InvalidURL, UnicodeError):
                # A Location it cannot parse, or a header it cannot encode.
                bad = _unread_error()
                if not waits:
                    raise bad from None
                bad.foreign = unread = True
                last_exc = bad
            else:
                wv = resp.headers.get(WIRE_VERSION_HEADER)
                if wv:
                    self.server_wire_version = wv
                # After a try that may have arrived, the server may have the act as it
                # was, and would refuse another form of it: a 403 is waited out first.
                maybe_there = text_refused and not never_sent
                foreign = (waits or maybe_there) and _foreign(resp)
                if foreign and text_refused and never_sent and resp.status_code == 403:
                    raise AubgError.from_response(resp)
                busy = waits and resp.status_code == TOO_MANY
                if not (foreign or busy or resp.status_code in GATEWAY_STATUSES):
                    self._away_since = None
                if resp.status_code in accept and not foreign:
                    return resp
                if resp.status_code not in RETRY_STATUSES and not foreign:
                    refused = AubgError.from_response(resp)
                    if refused.status == 404 and not self.base_url.endswith("/v0"):
                        refused.hint = BASE_URL_HINT
                    refused.sent_before = not never_sent
                    raise refused
                last_exc = (
                    _foreign_error(resp.status_code)
                    if foreign and resp.status_code not in GATEWAY_STATUSES | {403}
                    else AubgError.from_response(resp)
                )
                if last_exc.code == MAINTENANCE:
                    last_exc.start_lost = start_lost
                    raise last_exc  # no game until it ends: tries would only wait
            never_sent = never_sent and _never_sent(last_exc)
            if starting and not start_lost:
                start_lost = (
                    may_have_started(last_exc)
                    if isinstance(last_exc, AubgError)
                    else not _never_sent(last_exc)
                )
            refusals = refusals + 1 if login_refused(last_exc) else 0
            if refusals and not (waits or in_game):
                if refusals >= (END_LOGIN_TRIES if ends else 1):
                    break
            cut = _cut_words(last_exc, self._clock() - sent)
            waking = (
                starting and isinstance(last_exc, AubgError) and is_waking(last_exc)
            )
            no_answer = busy or _is_gateway_error(last_exc)
            if no_answer and self._away_since is None:
                self._away_since = sent
            outage = outage_budget_s > 0 and no_answer
            lost = held_s > 0 and no_answer
            if waking:
                now = self._clock()
                if waking_since is None:
                    waking_since = now
                waited = now - waking_since
                if waited >= wake_budget_s:
                    break
            elif outage:
                now = self._clock()
                if outage_since is None:
                    outage_since = now
                if now - outage_since >= outage_budget_s:
                    queue_timeout = True
                    break
            elif lost and held is not None:
                now = self._clock()
                if lost_since is None:
                    lost_since = now
                if now - lost_since >= held_s:
                    # A server that is there gets the caller's report of its failure.
                    silent = resp is None and not unread
                    gave_up = silent or not self._session_answers(held[0])
                    break
                if unread:
                    failures += 1
                elif resp is None:
                    failures = 0
                elif not (busy or resp.status_code in GATEWAY_STATUSES):
                    failures += 1
                if failures >= self.max_retries:
                    if self._session_answers(held[0]):
                        if open_seen:
                            break  # the server is there: only this call is cut
                        open_seen = True  # it may have come back just now
                    else:
                        failures, open_seen = 0, False
            else:
                counted += 1
                if counted >= self.max_retries:
                    break
            # A cut call waited already: ask again soon, or the first frame waits.
            delay = self._retry_delay(
                0 if (outage or lost) and cut else tries - 1, resp
            )
            if outage or lost:
                delay = max(WAIT_RETRY_MIN_S, delay)
            if lost:
                if resp is None or "Retry-After" not in resp.headers:
                    delay = min(delay, LOSS_RETRY_S)
                if refusals and lost_since is not None:
                    left = held_s - (self._clock() - lost_since)
                    delay = max(WAIT_RETRY_MIN_S, min(login_pause(refusals), left))
                # Each try is logged below: this says once a minute what it means.
                if said_at is None or self._clock() - said_at >= 60.0:
                    said_at = self._clock()
                    report(
                        "The server is not answering (%s). Your game is over and its "
                        "result is kept there; this keeps trying to read it for "
                        "about %d min more."
                        if self._held_over
                        else "The server is not answering (%s). The game goes on "
                        "waiting for you there, about %d min more; this keeps trying.",
                        cut or _failure_words(last_exc),
                        max(0.0, held_s - (said_at - lost_since)) // 60
                        if self._held_over and lost_since is not None
                        else max(0.0, held_s - self.away_s) // 60,
                        phase="Waiting for the server to answer.",
                    )
            if refusals and not waits:
                delay = login_pause(refusals)
            if outage and outage_since is not None:
                if refusals:
                    delay = login_pause(refusals)
                report(
                    "The server is not answering (%s) while the game %s "
                    "(%d of %d min); retrying in %g s.",
                    cut or _failure_words(last_exc),
                    "waits in the queue" if queued else "starts",
                    (self._clock() - outage_since) // 60,
                    outage_budget_s // 60,
                    delay,
                    phase="Waiting in the queue."
                    if queued
                    else "Waiting for the first frame.",
                )
            if starting:
                detail = (
                    f"HTTP {last_exc.status}: {last_exc.detail}"
                    if isinstance(last_exc, AubgError)
                    else "connection failed"
                )
                if self._api_key:
                    detail = detail.replace(self._api_key, "[key omitted]")
                if waking:
                    report(
                        "Start attempt %s failed: %s. The game machine is starting "
                        "(%d of %d min waited); retrying in %g s.",
                        tries,
                        detail,
                        waited // 60,
                        wake_budget_s // 60,
                        delay,
                        phase="Waiting for the game machine to start.",
                    )
                else:
                    report(
                        "Start attempt %s/%s failed: %s. Retrying in %g s.",
                        counted,
                        self.max_retries,
                        detail,
                        delay,
                        phase="Waiting to retry the game start.",
                    )
            self._note_retry(method, url, last_exc, tries, delay, starting)
            self._sleep(delay)
        if queue_timeout:
            raise _queue_wait_timeout(last_exc, outage_budget_s, queued, cut)
        if gave_up:
            self._held = None  # the caller's next calls do not wait as long again
            cut = f"the server did not answer for {held_s / 60:g} min" + (
                f"; {cut}" if cut else ""
            )
        if isinstance(last_exc, AubgError):
            if gave_up:
                foreign = last_exc.foreign
                last_exc = AubgError(
                    last_exc.status,
                    last_exc.code,
                    f"{last_exc.detail} ({cut})",
                    last_exc.body,
                    last_exc.retry_after,
                )
                last_exc.foreign = foreign
                last_exc.network_lost = True
            raise last_exc
        detail = str(last_exc or "request failed")
        err = AubgError(0, "connection_error", f"{detail} ({cut})" if cut else detail)
        err.proxy_login = refusals > 0
        err.network_lost = True
        err.never_sent = never_sent
        raise err

    def wait_out_losses(
        self, session_id: str, seconds: float, *, over: bool = False
    ) -> None:
        """From now on the calls about *session_id*, a Synchronous game that this client
        plays, keep trying for *seconds* while the server does not answer (module
        docstring): the time the server holds the game for a silent player. One game
        at a time. It ends with :meth:`leave_queue_wait`, or once a call has waited
        that long. *over*: the game is over and only its result is still to be read."""
        self._held = (session_id, max(0.0, seconds))
        self._held_over = over

    @contextlib.contextmanager
    def reading_the_end(self, session_id: str) -> Iterator[None]:
        """The calls about *session_id*, an Asynchronous game that is over for its
        player, are asked up to ``END_LOGIN_TRIES`` times when the proxy refuses the
        user and password: one refusal must not leave the game without its result."""
        self._end_read = session_id
        try:
            yield
        finally:
            self._end_read = None

    @property
    def away_s(self) -> float:
        """How long the server has not answered this client; 0 when it does."""
        return 0.0 if self._away_since is None else self._clock() - self._away_since

    def _session_answers(self, session_id: str) -> bool:
        """Whether the server answers a look at the running game. A maintenance answer
        is raised, as any call's."""
        try:
            self.peek(session_id)
        except AubgError as err:
            if err.code == MAINTENANCE:
                raise
            return err.status != TOO_MANY and not _is_gateway_error(err)
        except httpx.TransportError:
            return False
        return True

    def _note_state(self, session_id: str, state: SessionState | None) -> None:
        """Remember whether *session_id* is still queued or starting (module
        docstring). A game may say ``playing`` before its first frame: only a frame
        (*state* None) or the game's end takes it out of the starting ones."""
        left = session_id in self._queue_wait_left
        if state == SessionState.queued and not left:
            self._queued.add(session_id)
        else:
            self._queued.discard(session_id)
        if state in (SessionState.queued, SessionState.starting) and not left:
            self._starting.add(session_id)
        elif state != SessionState.playing:
            self._starting.discard(session_id)

    def leave_queue_wait(self, session_id: str) -> None:
        """Stop waiting out outages for *session_id* for good, also while it is
        queued, starting or named with :meth:`wait_out_losses`: its later requests keep
        the ordinary ``max_retries`` budget, and a later ``queued`` answer does not
        bring the wait back. A crash end calls
        this first, so a run that already failed never waits for the server."""
        if self._held is not None and self._held[0] == session_id:
            self._held = None
        self._queue_wait_left.add(session_id)
        self._queued.discard(session_id)
        self._starting.discard(session_id)

    def _queued_get(
        self, session_id: str, path: str, *, frame: bool = False, **kw: Any
    ) -> httpx.Response:
        """A ``GET`` about *session_id*: with the queued outage budget while it is
        queued and, for a call that waits for a *frame*, until the first one. After
        a queue-wait timeout the session is no longer treated so, and the crash
        path's own requests keep the ordinary budget."""
        queued = session_id in self._queued
        starting = session_id in self._starting
        waits = queued or (frame and starting)
        budget = self.queued_outage_s if waits else 0.0
        try:
            return self._send(
                "GET",
                self.url(path),
                outage_budget_s=budget,
                queued=queued,
                in_game=starting,
                **kw,
            )
        except AubgError as err:
            if err.queue_wait_timeout:
                self._queued.discard(session_id)
                self._starting.discard(session_id)
            raise

    @staticmethod
    def _json(resp: httpx.Response) -> dict[str, Any]:
        try:
            data = resp.json()
        except ValueError:
            raise AubgError(
                resp.status_code, "bad_response", "body is not JSON"
            ) from None
        if not isinstance(data, dict):
            raise AubgError(resp.status_code, "bad_response", "body is not an object")
        return data

    def _get_model(self, path: str, model: type[BaseModel], **kw: Any) -> Any:
        resp = self._send("GET", self.url(path), **kw)
        return _parse_response(self._json(resp), model.model_validate, resp.status_code)

    # ---------------------------------------------------------------- endpoints

    @cached_property
    def ends_sent(self) -> set[str]:
        """The games this process asked to end, by a call or over a stream."""
        return set()

    @property
    def is_local(self) -> bool:
        return self._api_origin[1] in {"localhost", "127.0.0.1", "::1"}

    def game_page(self, session_id: str) -> str | None:
        """The address of a game's page on the public site; None for a server on this
        computer. Whether the page is there, the API does not say."""
        return None if self.is_local else GAME_PAGE.format(session_id)

    def me(self) -> Me:
        # A short read: a server that takes the connection and never answers must not
        # hold ``aubg doctor`` and ``aubg me`` silent for the patience of an act.
        me = self._get_model("me", Me, timeout_s=min(self.timeout_s, ME_TIMEOUT_S))
        self._me_wire_version = me.wire_version
        self._me_checked = True
        return me

    def _server_is_current(self) -> bool:
        if not self._me_checked:
            self.me()
        return at_least(self._me_wire_version, WIRE_VERSION)

    def start(
        self,
        label: str,
        *,
        client_token: str | None = None,
        track: Track = Track.t1,
        agent: AgentInfo | None = None,
        setting: Setting = Setting.standard,
        region: RegionChoice = "auto",
        rtt_hint_ms: dict[Region, float] | None = None,
        attach_existing: bool = True,
        waking_wait_s: float | None = None,
        step_frames: StepFramesChoice | None = "all",
    ) -> SessionCreated:
        """Create a session (202), or get the one this token already made (200).

        ``setting`` picks paused (``standard``, the default) or ``realtime``;
        ``region`` is ``auto`` (the region of your key) or that region's name;
        ``rtt_hint_ms`` is accepted and does not move the game.
        Both settings ask for every frame an act played by default
        (``step_frames="all"``; ``None`` uses the same default). Choose
        ``"sheet_last"`` to omit intermediate frames. A 409
        ``session_open`` (another session of this key is open) returns that open
        session instead of raising, unless ``attach_existing=False``. That
        local option never changes the request body or same-token 200 replies.

        While the key's game machine is starting, the start is sent again for up
        to :data:`START_WAKE_BUDGET_S`. With ``waking_wait_s`` it asks the server
        to hold it that long at most (``wait``) and raises the ``waking`` 503
        (:func:`is_waking`) at once instead: for a tool call that must answer
        within its own time limit. Send the same start, with the same
        ``client_token``, again to keep waiting for that machine.
        """
        token = client_token or new_client_token()
        req = SessionCreate(
            label=label,
            client_token=token,
            track=track,
            agent=public_agent(agent),
            setting=setting,
            region=region,
            rtt_hint_ms=rtt_hint_ms or None,
            media=SessionMedia(
                step_frames="all" if step_frames is None else step_frames
            ),
        )
        try:
            current = self._server_is_current()
        except AubgError as err:
            err.never_sent = True
            raise
        if current:
            req.client = ClientInfo(name="aubg", version=__version__)
            body = req.model_dump(mode="json", exclude_none=True)
            # Paused requests with no placement wish stay byte-identical to the
            # bodies older 0.1 servers already accept.
            if req.setting == Setting.standard:
                body.pop("setting", None)
            if req.region == "auto":
                body.pop("region", None)
        else:
            if setting != Setting.standard:
                raise AubgError(
                    0,
                    "setting_not_permitted",
                    "this server is older than the realtime setting",
                )
            # Older servers refuse fields they do not know.
            body = req.model_dump(mode="json", include={"map", "label", "client_token"})
        content = json.dumps(body, separators=(",", ":")).encode()
        short = waking_wait_s is not None
        try:
            resp = self._send(
                "POST",
                self.url("sessions"),
                params={"wait": _fmt_wait(waking_wait_s)}
                if waking_wait_s is not None
                else None,
                content=content,
                accept=(200, 202),
                wake_budget_s=0.0 if short else START_WAKE_BUDGET_S,
            )
        except AubgError as err:
            if err.status == 409 and err.body.get("session_id"):
                if not attach_existing:
                    raise
                created = _parse_response(
                    err.body, SessionCreated.model_validate, err.status
                )
                self._note_state(created.session_id, created.state)
                logger.warning(
                    "Attached to your open game %s. If another aubg play is running "
                    "for this key, stop one client; an act already in flight can "
                    "make observation requests return 'not ready: observe again'.",
                    created.session_id,
                )
                return created
            if err.code == REFUSED_ON_THE_WAY and (names := suspect_names(req)):
                fields = " and ".join(f"`{name}`" for name in names)
                raise err.adding(
                    f"The text in {fields} may be the cause: use a plain name"
                ) from None
            raise
        created = _parse_response(
            self._json(resp), SessionCreated.model_validate, resp.status_code
        )
        self._note_state(created.session_id, created.state)
        return created

    def session(self, session_id: str) -> SessionView:
        resp = self._queued_get(session_id, f"sessions/{session_id}")
        view: SessionView = _parse_response(
            self._json(resp), SessionView.model_validate, resp.status_code
        )
        self._note_state(session_id, view.state)
        return view

    def peek(self, session_id: str, *, timeout_s: float = 3.0) -> SessionView:
        """:meth:`session` in one short try, for a caller that is on its way out."""
        view: SessionView = self._one_try(
            f"sessions/{session_id}", SessionView, timeout_s
        )
        return view

    def _one_try(self, path: str, model: type[Any], timeout_s: float) -> Any:
        """One read without a second try; a connection fault leaves as httpx's own."""
        url = self.url(path)
        self.check_origin(url)
        try:
            resp = self._http.request(
                "GET",
                url,
                headers=self._headers(),
                timeout=timeout_s,
                follow_redirects=False,
            )
        except (httpx.InvalidURL, UnicodeError):
            bad = _unread_error()
            bad.foreign = True
            raise bad from None
        if resp.status_code != 200:
            err = self._scrub(AubgError.from_response(resp))
            err.foreign = _foreign(resp)
            raise err
        if _foreign(resp):
            raise _foreign_error(resp.status_code)
        return _parse_response(self._json(resp), model.model_validate, resp.status_code)

    def peek_me(self, *, timeout_s: float = 3.0) -> Me:
        """:meth:`me` in one short try."""
        me: Me = self._one_try("me", Me, timeout_s)
        return me

    def observe(
        self, session_id: str, wait_s: float = 60.0
    ) -> Observation | ObservationNone | ObservationEnded:
        """The frame waiting for a decision, the end, or nothing yet. Call again after
        nothing: that answer never comes sooner than ``wait_s`` or
        :data:`EMPTY_OBSERVE_S`, whichever is shorter, so a loop needs no pause of
        its own."""
        wait = max(0.0, float(wait_s))
        asked = self._clock()
        resp = self._queued_get(
            session_id,
            f"sessions/{session_id}/observation",
            frame=True,
            params={"wait": _fmt_wait(wait)},
            timeout_s=max(self.timeout_s, wait + 30.0),
        )
        obs = _parse_response(self._json(resp), parse_observation, resp.status_code)
        # A frame means the game has started; the other answers say the state.
        self._note_state(session_id, getattr(obs, "state", None))
        if isinstance(obs, ObservationNone) and obs.state not in TERMINAL_STATES:
            short = min(wait, EMPTY_OBSERVE_S) - (self._clock() - asked)
            if short > 0:
                self._sleep(short)
        return obs

    def file(self, ref: str) -> bytes:
        try:
            url = self.resolve(ref)
        except ValueError:  # urljoin: e.g. an unclosed IPv6 bracket
            raise ForeignOriginError(
                "an invalid URL", _origin_text(self._api_origin)
            ) from None
        resp = self._send("GET", url)
        return resp.content

    def file_once(self, ref: str, *, timeout_s: float = 3.0) -> bytes:
        """:meth:`file` in one short try, for a file the caller can do without."""
        url = self.resolve(ref)
        self.check_origin(url)  # before the key goes into any header
        resp = self._http.request(
            "GET",
            url,
            headers=self._headers(),
            timeout=timeout_s,
            follow_redirects=False,
        )
        if resp.status_code != 200:
            raise self._scrub(AubgError.from_response(resp))
        if _foreign(resp):
            raise _foreign_error(resp.status_code)
        return resp.content

    def send_act(
        self,
        session_id: str,
        req: ActRequest | bytes,
        *,
        wait_s: float | None = None,
    ) -> ActReply | ActPending:
        """One act round: returns the reply, or :class:`ActPending` on a 202.

        An :class:`ActRequest` with a system key or shortcut is not sent
        (:func:`_refuse_system_input`); bytes go out as they are.

        A firewall in front of the API may refuse an act for a text in its
        reasoning (:data:`REFUSED_ON_THE_WAY`). The act then goes out without that
        text, so that the game goes on. If it is refused without it too, the network
        is the cause: a running game waits that out like any other lost network
        (:meth:`wait_out_losses`)."""
        if isinstance(req, bytes):
            content = req
        else:
            _refuse_system_input(req.chunk)
            content = encode_act(req)
        if wait_s is None and self._held is not None and self._held[0] == session_id:
            wait_s = SILENT_ANSWER_S  # then a 202, and the same act is sent again
        lean = without_reasoning(content)
        obs_id = _act_fields(content).get("obs_id")
        tried = content != self._lean_acts.pop(session_id, None)
        taken = self._taken_acts.pop(session_id, None) == content
        maybe = self._maybe_acts.pop(session_id, None) == content
        if lean is not None and tried:
            try:
                reply = self._send_act(
                    session_id,
                    content,
                    wait_s,
                    text_refused=not taken,
                    sent_before=maybe,
                )
                if isinstance(reply, ActPending):
                    self._taken_acts[session_id] = content
                return reply
            except AubgError as err:
                if taken:  # and it still has it when this act is sent again
                    self._taken_acts[session_id] = content
                elif err.code != REFUSED_ON_THE_WAY and not err.never_sent:
                    self._maybe_acts[session_id] = content
                if err.code != REFUSED_ON_THE_WAY or taken:
                    raise
            logger.warning(
                "The act for frame %s was refused on the way to the API, perhaps for "
                "a text in its reasoning, such as a path with ../ or an address with "
                "an IP number. It is sent again without its reasoning; its keys and "
                "mouse stay the same.",
                obs_id,
            )
        if lean is not None:
            self._lean_acts[session_id] = content
        try:
            return self._send_act(session_id, lean or content, wait_s)
        except AubgError as err:
            if err.code != REFUSED_ON_THE_WAY:
                err.maybe_played = lean is not None and err.status == 409
                raise
            said = f"It was the act for frame {obs_id}"
            if lean is not None:
                if tried:  # both were refused now, so the text is not the cause
                    self._lean_acts.pop(session_id, None)
                said += (
                    ", and it was refused without its reasoning too, so its text is "
                    "not the cause"
                )
            raise err.adding(said) from None

    def reasoning_note(self, session_id: str) -> dict[str, bool]:
        """What the local row of the session's last act adds: ``reasoning_sent`` False
        when it went out without its reasoning (:meth:`send_act`), else nothing."""
        return {"reasoning_sent": False} if session_id in self._lean_acts else {}

    def _send_act(
        self,
        session_id: str,
        content: bytes,
        wait_s: float | None,
        *,
        text_refused: bool = False,
        sent_before: bool = False,
    ) -> ActReply | ActPending:
        params = {"wait": _fmt_wait(wait_s)} if wait_s is not None else None
        long_wait = wait_s if wait_s is not None else 300.0
        resp = self._send(
            "POST",
            self.url(f"sessions/{session_id}/act"),
            params=params,
            content=content,
            timeout_s=max(self.timeout_s, long_wait + 30.0),
            accept=(200, 202),
            text_refused=text_refused,
            sent_before=sent_before,
        )
        data = self._json(resp)
        if resp.status_code == 202:
            return _parse_response(data, ActPending.model_validate, resp.status_code)
        return _parse_response(data, ActReply.model_validate, resp.status_code)

    def act(
        self,
        session_id: str,
        req: ActRequest,
        *,
        wait_s: float | None = None,
        on_pending: Callable[[ActPending], None] | None = None,
    ) -> ActReply:
        """Send an act and resend the identical bytes on every 202 until it plays.

        An act with a system key or shortcut is not sent: this raises the server's
        own refusal, :class:`AubgError` 422 ``system_input``. After a dropped
        connection the same bytes go out again, and the server counts each arrival
        of such an act: the second one ends the game and revokes the key."""
        _refuse_system_input(req.chunk)
        content = encode_act(req)
        while True:
            out = self.send_act(session_id, content, wait_s=wait_s)
            if isinstance(out, ActReply):
                return out
            if on_pending is not None:
                on_pending(out)

    def stream(self, session_id: str, **kwargs: Any) -> RealtimeClient:
        """A :class:`aubg.realtime.RealtimeClient` for a realtime session's
        stream (needs the ``realtime`` extra); keyword arguments pass through."""
        from aubg.realtime import RealtimeClient

        rtc = RealtimeClient(self.base_url, self._api_key, session_id, **kwargs)
        rtc.ends_sent = self.ends_sent
        return rtc

    def send_receipt(self, receipt: dict[str, Any]) -> None:
        """One private upload, including games that finished without an end call."""
        sid = receipt["session_id"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", sid):
            raise ValueError("invalid session id")
        url = self.url(f"sessions/{sid}/receipt")
        self.check_origin(url)
        response = self._http.request(
            "POST",
            url,
            content=json.dumps(receipt).encode(),
            headers=self._headers(json_body=True),
            timeout=5.0,
            follow_redirects=False,
        )
        if response.status_code != 204:
            raise self._scrub(AubgError.from_response(response))

    def end(
        self,
        session_id: str,
        *,
        usage: Usage | None = None,
        only_if_queued: bool = False,
        crash: CrashReport | None = None,
        reason: str | None = None,
    ) -> EndReply:
        """End the game, or, on a game that has already ended, only report
        *usage*: the model calls no act carried, such as the last response after
        the game's last act (``docs/costs.md``). The board adds its cost to the
        game's; a later end's usage replaces it.

        With *only_if_queued* (``?only_if=queued``) the server ends the session
        only while it is still waiting in the queue. Once it has left the queue
        (``starting`` or ``playing``) nothing changes and :class:`AubgError` is
        raised with status 409 and code ``not_queued`` (``ErrorCode.not_queued``);
        its ``state`` property names where the session is now. An ended session
        answers as for a plain end.

        *crash*: the client ends the game because it crashed (``CrashReport``).
        A server that refuses the field (422) gets the same end without it, so
        the game always ends; ``EndReply.end_note`` says what the server did.

        *reason*: ``agent_timeout`` when the harness ends an Asynchronous game
        after more than ``rules.max_misses_in_row`` missed decisions in a row.
        A server that refuses it (403 or 422) gets a plain end, so the game
        always ends.

        A firewall in front of the API may refuse the end for a text in *crash*
        (:data:`REFUSED_ON_THE_WAY`). The end then goes out again without the text,
        and without the report when that is refused too."""
        # Usage alone is the report that follows a game that is over.
        if usage is None or crash is not None or reason is not None:
            self.ends_sent.add(session_id)
        usage = public_usage(usage)
        full = EndRequest(usage=usage, crash=crash, reason=reason)
        still_open = f"The game {session_id} may still be open"
        try:
            return self._end(session_id, full, only_if_queued)
        except AubgError as err:
            on_the_way = err.code == REFUSED_ON_THE_WAY
            refused = (crash is not None and (err.status == 422 or on_the_way)) or (
                reason is not None and err.status in (403, 422)
            )
            if not refused:
                if on_the_way:
                    raise err.adding(still_open) from None
                raise
        if on_the_way and crash is not None:
            logger.warning(
                "The end of the game was refused on the way to the API, perhaps for "
                "a text in the crash report. It is sent again without that text."
            )
            lean = full.model_copy(update={"crash": bare_crash(crash)})
            try:
                return self._end(session_id, lean, only_if_queued)
            except AubgError as err:
                if err.code != REFUSED_ON_THE_WAY and err.status != 422:
                    raise
        try:
            return self._end(session_id, EndRequest(usage=usage), only_if_queued)
        except AubgError as err:
            if err.code != REFUSED_ON_THE_WAY:
                raise
            raise err.adding(still_open) from None

    def _end(
        self, session_id: str, body: EndRequest, only_if_queued: bool = False
    ) -> EndReply:
        content = None
        payload = body.model_dump(mode="json", exclude_none=True)
        if payload:
            content = json.dumps(payload, separators=(",", ":")).encode()
        resp = self._send(
            "POST",
            self.url(f"sessions/{session_id}/end"),
            params={"only_if": "queued"} if only_if_queued else None,
            content=content,
            accept=(200, 202),
        )
        return _parse_response(
            self._json(resp), EndReply.model_validate, resp.status_code
        )

    def result(self, session_id: str) -> Result:
        try:
            return self._get_model(f"sessions/{session_id}/result", Result)
        except AubgError as err:
            # Older result endpoints omit the code for this exact pending reply.
            # Do not reclassify other conflicts or override an explicit code.
            if (
                err.status == 409
                and "code" not in err.body
                and re.fullmatch(
                    r"the session is (queued|starting|playing); result follows done",
                    err.detail.strip(),
                )
            ):
                raise AubgError(err.status, "not_done", err.detail, err.body) from err
            raise


def _fmt_wait(wait_s: float) -> str:
    w = max(0.0, float(wait_s))
    return str(int(w)) if w == int(w) else f"{w:g}"
