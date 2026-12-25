"""Run an Asynchronous game so that a stop always reaches it.

asyncio answers the first Ctrl-C by cancelling the game and a second one with an error
in whatever code runs at that moment. When a program sends the two at once, the second
can break into the answer to the first: the game is then not cancelled, a library that
drops the error (the stream's parser) hides it, and the game goes on without its agent.

A terminate signal or a hang-up has the same danger alone: ``aubg play`` turns it into an
exit, and an exit raised inside the parser breaks it, so that closing the stream hangs.
In here it cancels the game, and the exit follows when the game is left.
"""

from __future__ import annotations

import asyncio
import signal
import threading
import time
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager
from typing import Any, TypeVar

T = TypeVar("T")

#: A Ctrl-C this soon after one that was answered is the same stop. A later one gets
#: through, so a program that hangs can still be left.
SAME_STOP_S = 1.0
#: How long the clean-up of a stopped ``aubg play`` lets no further Ctrl-C in: an agent
#: that does not end when asked is killed after 10 seconds.
CLEAN_UP_S = 15.0


@contextmanager
def _one_stop_at_a_time() -> Iterator[None]:
    before = signal.getsignal(signal.SIGINT)
    if threading.current_thread() is not threading.main_thread() or not callable(
        before
    ):
        yield  # no handler can be set here, or the caller ignores Ctrl-C
        return
    answered = float("-inf")

    def pressed(number: int, frame: Any) -> None:
        nonlocal answered
        now = time.monotonic()
        if now - answered < SAME_STOP_S:
            return
        answered = now
        before(number, frame)

    signal.signal(signal.SIGINT, pressed)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, before)


@contextmanager
def quick_presses_wait() -> Iterator[None]:
    """A Ctrl-C in here does nothing for :data:`CLEAN_UP_S` seconds: the second of two
    quick presses would cut the clean-up short, and leave the game's copy of the
    sign-in behind. A later one gets through, so a clean-up that hangs can be left."""
    before = signal.getsignal(signal.SIGINT)
    if threading.current_thread() is not threading.main_thread() or not callable(
        before
    ):
        yield  # no handler can be set here, or the caller ignores Ctrl-C
        return
    began = time.monotonic()

    def pressed(number: int, frame: Any) -> None:
        if time.monotonic() - began >= CLEAN_UP_S:
            before(number, frame)

    signal.signal(signal.SIGINT, pressed)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, before)


@contextmanager
def exits_wait(asked: Callable[[SystemExit], None]) -> Iterator[None]:
    """Where the caller turns a terminate signal or a hang-up into an exit, hand that exit
    to *asked* instead of raising it in whatever code runs. What the caller's handler
    says about a second signal holds: a second terminate signal ends the process."""
    mine: dict[signal.Signals, tuple[Any, Any]] = {}
    if threading.current_thread() is threading.main_thread():
        for name in ("SIGTERM", "SIGHUP"):  # Windows has no SIGHUP
            sig = getattr(signal, name, None)
            before = sig and signal.getsignal(sig)
            if not callable(before):
                continue

            def told(number: int, frame: Any, before: Any = before) -> None:
                try:
                    before(number, frame)
                except SystemExit as leaving:
                    asked(leaving)

            signal.signal(sig, told)
            mine[sig] = (told, before)
    try:
        yield
    finally:
        for sig, (told, before) in mine.items():
            if signal.getsignal(sig) is told:  # else the caller's handler changed it
                signal.signal(sig, before)


def run_game(game: Coroutine[Any, Any, T]) -> T:
    """``asyncio.run(game)``, with two quick presses of Ctrl-C taken as one, and an exit
    that a signal asks for raised after the game is left."""
    leaving: list[SystemExit] = []
    playing: list[tuple[asyncio.AbstractEventLoop, asyncio.Task[Any]]] = []

    def leave(exit_: SystemExit) -> None:
        leaving.append(exit_)
        for loop, task in playing:
            task.cancel()
            loop.call_soon_threadsafe(lambda: None)  # wakes a loop that waits

    async def played() -> T:
        task = asyncio.current_task()
        assert task is not None
        playing.append((asyncio.get_running_loop(), task))
        try:
            if leaving:  # the signal came before the game began
                game.close()
                raise asyncio.CancelledError
            # In here asyncio has set its own handler, the one to pass a press on to.
            with _one_stop_at_a_time():
                return await game
        finally:
            playing.clear()

    try:
        # Around the whole run: after the game asyncio still closes its stream.
        with exits_wait(leave):
            return asyncio.run(played())
    finally:
        if leaving:
            raise leaving[0] from None
