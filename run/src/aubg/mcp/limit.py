"""How long one MCP tool call may take when the server does not answer.

An agent cuts a tool call that takes too long, some at 60 seconds (``docs/mcp.md``),
and then its model learns nothing. :class:`~aubg.api.AubgClient` has the patience a
program needs that plays by itself (``aubg play``): up to five tries of 150 s, and
30 minutes for a queued game. :class:`CallLimit` ends its tries when the tool call
that made them has to answer. Work in the background has no call to answer: it keeps
the client's own limits unless it asks for this one.
"""

from __future__ import annotations

import functools
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import httpx

from aubg.api import (
    MAINTENANCE,
    TOO_MANY,
    AubgClient,
    AubgError,
    is_waking,
    new_http,
)

#: One tool call answers within this time: below the 60 s at which some agents cut a
#: call, above the 50 s ``observe`` waits for a frame.
TOOL_CALL_LIMIT_S = 55.0
#: The most one try spends on connecting to one address of the server.
CONNECT_S = 4.0
#: Near the end of a call a connection gets this part of what is left, since a server
#: may have several addresses, tried one after the other.
ADDRESSES = 3
#: The longest silence inside an answer that has begun. One that begins just before
#: the limit ends the call that much after it, still below 60 s.
BODY_GAP_S = 4.0
#: No step of a request gets less, since a time limit of 0 is an error of its own.
LEAST_S = 0.05
NO_ANSWER = "no_answer"


def unanswered(err: AubgError) -> bool:
    """The server gave no answer of its own, or one that cannot be read (a network's
    sign-in page): what was sent may have arrived."""
    if err.code == MAINTENANCE or is_waking(err):
        return False
    return (
        err.code in (NO_ANSWER, "bad_response")
        or err.status in (500, 502, 503, 504)
        or (err.status == 0 and err.code == "connection_error")
    )


def says_nothing_of_the_act(err: AubgError) -> bool:
    """The error is no verdict on an act: an earlier try of the same bytes may have
    been played, and the server gives its one reply again when it is asked later. An
    answer that the server did not write, such as a firewall's 403, is no verdict, and
    neither is a refusal of the act without its reasoning (``maybe_played``)."""
    return (
        unanswered(err)
        or err.foreign
        or err.maybe_played
        or err.status == TOO_MANY
        or err.code == MAINTENANCE
        or is_waking(err)
    )


class _BodyInTime(httpx.SyncByteStream):
    """An answer's body, read only while its tool call has time left."""

    def __init__(self, body: httpx.SyncByteStream, limit: CallLimit) -> None:
        self._body = body
        self._limit = limit

    def __iter__(self) -> Iterator[bytes]:
        for part in self._body:
            self._limit.check()
            yield part

    def close(self) -> None:
        self._body.close()


class CallLimit:
    """The time one tool call has left, kept per thread."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        limit_s: float = TOOL_CALL_LIMIT_S,
    ) -> None:
        self._clock = clock
        self._sleep = sleep
        self.limit_s = limit_s
        self._held = threading.local()

    @contextmanager
    def call(self, *, wait_out: bool = True) -> Iterator[None]:
        """The time limit of one tool call. *wait_out*: a wait that would end after
        the call is cut at the call's end, not skipped, since the server asked for it
        and the agent's next call would come at once. False for a call whose work
        goes on in the background, which does that waiting."""
        if getattr(self._held, "until", None) is not None:
            yield  # inside another tool's call: that one's limit holds
            return
        self._held.until = self._clock() + self.limit_s
        self._held.wait_out = wait_out
        self._held.asked = None
        try:
            yield
        finally:
            self._held.until = None

    def _left(self) -> float | None:
        until = getattr(self._held, "until", None)
        return None if until is None else until - self._clock()

    @contextmanager
    def part(self, seconds: float) -> Iterator[None]:
        """At most *seconds* of the running call, without waiting for a server that
        asks to wait: for what matters less than the rest of the call."""
        left = self._left()
        if left is None:
            yield
            return
        until, wait_out = self._held.until, self._held.wait_out
        self._held.until = self._clock() + min(left, seconds)
        self._held.wait_out = False
        try:
            yield
        finally:
            self._held.until, self._held.wait_out = until, wait_out

    def check(self) -> None:
        """Raise when the call has no time left."""
        left = self._left()
        if left is not None and left <= 0:
            raise self._refuse()

    def _refuse(self) -> AubgError:
        asked = getattr(self._held, "asked", None)
        return AubgError(
            0,
            NO_ANSWER,
            asked or f"the server did not answer within {self.limit_s:.0f} s",
        )

    def sleep(self, seconds: float) -> None:
        """The client's wait between two tries: none that ends after the call."""
        left = self._left()
        if left is not None and seconds >= left:
            if self._held.wait_out:
                self._sleep(max(left, 0.0))
            raise self._refuse()
        self._sleep(seconds)

    def on_request(self, request: httpx.Request) -> None:
        """An ``httpx`` request hook: no try outlives the call."""
        left = self._left()
        if left is None:
            return
        self.check()
        self._held.asked = None
        connect = min(CONNECT_S, max(left / ADDRESSES, LEAST_S))
        most = {"connect": connect, "pool": connect, "write": left, "read": left}
        held: dict[str, Any] = request.extensions.get("timeout") or {}
        times = {
            key: cap if held.get(key) is None else min(cap, held[key])
            for key, cap in most.items()
        }
        request.extensions["timeout"] = times
        request.extensions["trace"] = functools.partial(self._on_step, times)

    def _on_step(
        self, times: dict[str, float], name: str, info: dict[str, Any]
    ) -> None:
        """An ``httpx`` trace: each step of a try (connect, TLS, send, read) gets no
        more than the call has left when the step begins, not when the try began."""
        left = self._left()
        if left is None or not name.endswith(".started"):
            return
        left = max(left, LEAST_S)
        for key in times:
            times[key] = min(times[key], left)
        if info.get("timeout") is not None:
            info["timeout"] = min(info["timeout"], left)

    def on_response(self, response: httpx.Response) -> None:
        """An ``httpx`` response hook, before the body is read: a server that asks to
        wait did answer, and a body that comes in slowly does not outlive the call."""
        times = response.request.extensions.get("timeout")
        if self._left() is not None and times:
            times["read"] = min(times["read"], BODY_GAP_S)
            body = response.stream
            if isinstance(body, httpx.SyncByteStream):
                response.stream = _BodyInTime(body, self)
        after = response.headers.get("Retry-After", "")
        if response.status_code in (429, 503) and after.isdecimal():
            self._held.asked = (
                f"the server is busy (HTTP {response.status_code}) and asked to wait "
                f"{after} s"
            )


def tool_client(
    base_url: str,
    api_key: str,
    *,
    http: httpx.Client | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[AubgClient, CallLimit]:
    """The MCP server's client, and the limit its tool calls keep."""
    limit = CallLimit(clock=clock, sleep=sleep)
    http = http if http is not None else new_http()
    http.event_hooks["request"].append(limit.on_request)
    http.event_hooks["response"].append(limit.on_response)
    return AubgClient(
        base_url, api_key, http=http, clock=clock, sleep=limit.sleep
    ), limit
