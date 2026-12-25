"""Bounded polling after the harness has observed game completion.

The budget limits polling, not an in-flight HTTP request. The API client's
existing timeout and transport retry limits still apply to each request.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from aubg.api import AubgError
from aubg.harness.daemon import in_daemon
from aubg.wire.models import Result

_WAIT_S = 300.0
_POLL_S = 2.0
#: How long the read of a result keeps trying while the server does not answer.
RESULT_LOSS_S = _WAIT_S


def mark_result_unread(err: BaseException) -> None:
    """*err* stopped the read of the result of a game that is over."""
    err.__dict__["aubg_result_unread"] = True


def result_unread(err: BaseException) -> bool:
    """Whether *err* left a game that is over: nothing of it can be resumed."""
    return err.__dict__.get("aubg_result_unread", False) is True


class _ResultWait:
    def __init__(self, clock: Callable[[], float]) -> None:
        self.clock = clock
        self.deadline = clock() + _WAIT_S
        self.waited_s = 0.0
        self.pending: AubgError | None = None

    def check(self) -> None:
        if self.pending is not None and self._remaining() <= 0:
            self._timeout()

    def _remaining(self) -> float:
        return min(self.deadline - self.clock(), _WAIT_S - self.waited_s)

    def _timeout(self) -> None:
        assert self.pending is not None
        raise AubgError(
            self.pending.status,
            self.pending.code,
            f"Result is still unavailable after the {_WAIT_S:g} s polling "
            f"budget: {self.pending.detail}",
            self.pending.body,
        ) from self.pending

    def delay(self, error: AubgError) -> float:
        if error.status != 409 or error.code != "not_done":
            raise error
        self.pending = error
        remaining = self._remaining()
        if remaining <= 0:
            self._timeout()
        delay = min(_POLL_S, remaining)
        # Counting scheduled waits also bounds tests with a no-op sleep, and
        # never lets an immediate server response burn through retries in a spin.
        self.waited_s += delay
        return delay


def wait_for_result(
    fetch: Callable[[str], Result],
    session_id: str,
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> Result:
    wait = _ResultWait(clock)
    while True:
        wait.check()
        try:
            return fetch(session_id)
        except AubgError as err:
            delay = wait.delay(err)
        sleep(delay)


async def wait_for_result_async(
    fetch: Callable[[str], Result],
    session_id: str,
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], Awaitable[None]],
) -> Result:
    wait = _ResultWait(clock)
    while True:
        wait.check()
        try:
            return await in_daemon(fetch, session_id)
        except AubgError as err:
            delay = wait.delay(err)
        await sleep(delay)
