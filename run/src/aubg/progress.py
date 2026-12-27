"""Private, opt-in terminal progress for ``aubg play`` only.

The SDK and MCP install no output handler. The heartbeat reads local phase and
clock state; it never calls the API or changes a request's timeout or retries.
:func:`read_queued_words` does ask the API, once for each wait of a queued game.
"""

from __future__ import annotations

import contextlib
import logging
import queue
import re
import sys
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TextIO, cast

from aubg.wire.models import MachineStart, ObservationNone, SessionState, SessionView

if TYPE_CHECKING:
    from aubg.api import AubgClient

logger = logging.getLogger("aubg.play.progress")
logger.addHandler(logging.NullHandler())
logger.setLevel(logging.INFO)
logger.propagate = False


def machine_start_words(start: MachineStart | None) -> str | None:
    """Shared terminal/watch wording, with history explicitly distinct from ETA."""
    if start is None:
        return None
    elapsed = f"{start.elapsed_s // 60}:{start.elapsed_s % 60:02d}"
    words = f"A game machine is starting for this queue ({elapsed} elapsed)"
    if start.typical_s is None:
        return (
            words + ". A cold start can take about 12 minutes, and games ahead of "
            "yours in the queue go first."
        )
    typical = f"{start.typical_s // 60}:{start.typical_s % 60:02d}"
    return words + f". Recent successful starts typically took {typical}; not an ETA."


def queued_words(view: SessionView) -> str:
    """A queued session in words: its place when the server gives one, why its setting
    is paused, and the machine starting for the queue."""
    pos = view.queue_position
    words = f"Queued, number {pos} in line" if pos else "Queued"
    if view.paused is not None:
        words += f". {view.paused.message}"
    if waking := machine_start_words(view.machine_start):
        words = f"{words.rstrip('.')}. {waking}"
    return words


def place_words(view: SessionView) -> str | None:
    """A sentence for a queued game, or None when it is not queued or the server says
    neither its place nor a pause."""
    if view.state != SessionState.queued or not (view.queue_position or view.paused):
        return None
    return queued_words(view).rstrip(".") + "."


def read_queued_words(
    client: AubgClient, session_id: str, seen: ObservationNone
) -> str | None:
    """The words for a game an observation found queued, since that answer has no place.

    One short read, and only while ``aubg play`` shows its progress. None when the game
    has left the queue, the server says nothing more, or the read fails: the wait goes on
    as before, since the place is only shown.
    """
    if seen.state != SessionState.queued or not _shown():
        return None
    try:
        view = client.peek(session_id)
    except Exception:
        return None
    if view.machine_start is None:
        view = view.model_copy(update={"machine_start": seen.machine_start})
    return place_words(view)


def _shown() -> bool:
    return any(isinstance(handler, PlayProgress) for handler in logger.handlers)


def wait_written() -> None:
    """Before the result goes to stdout: everything said during the game is out."""
    for handler in logger.handlers:
        if isinstance(handler, PlayProgress):
            handler.lines.drain()


def report(message: str, *args: object, phase: str | None = None) -> None:
    # No records at all outside play, even when an embedding app captures logs.
    if _shown():
        logger.info(message, *args, extra={"phase": phase})


#: How long one wait for the terminal lasts. On Windows a longer one keeps Ctrl+C back.
STEP_S = 0.5
#: After the game, how long the result waits for output that does not move.
HELD_LIMIT_S = 10.0


class Lines:
    """Writes text from a thread of its own, in order. A terminal can hold its output
    for as long as it likes (a click into a Windows console, Ctrl+S, a pipe nobody
    reads): the thread that plays must never wait for it."""

    def __init__(self) -> None:
        #: True when a person can let the output go on: then the order of the lines
        #: and the result, both on one screen, is worth any wait.
        self.patient = False
        self._limit_s = HELD_LIMIT_S
        self._queue: queue.SimpleQueue[Any] = queue.SimpleQueue()
        self._thread = threading.Thread(
            target=self._work, name="aubg-play-output", daemon=True
        )
        self._thread.start()

    def put(self, stream: TextIO, text: str) -> None:
        self._queue.put((stream, text))

    def waiting(self) -> bool:
        return not self._queue.empty()

    def drain(self) -> bool:
        """Only for after the game: wait until everything put so far is written. False
        when the output did not move for ``HELD_LIMIT_S``, such as a pipe nobody reads:
        the program at its other end may be waiting for our result."""
        written = threading.Event()
        self._queue.put(written)
        left, moved = self._queue.qsize(), time.monotonic()
        while not written.wait(min(STEP_S, self._limit_s)):
            if (now_left := self._queue.qsize()) != left:
                left, moved = now_left, time.monotonic()
            elif not self.patient and time.monotonic() - moved >= self._limit_s:
                self._limit_s = min(STEP_S, self._limit_s)  # the full wait only once
                return False
        return True

    def close(self) -> bool:
        written = self.drain()
        if written:
            self._queue.put(None)
        return written

    def _work(self) -> None:
        while (item := self._queue.get()) is not None:
            if not isinstance(item, tuple):
                item.set()
                continue
            stream, text = item
            try:
                stream.write(text)
                stream.flush()
            except Exception:  # noqa: BLE001, S110
                pass  # a closed diagnostic stream must not interrupt a game or its end


class LaterStderr:
    """``sys.stderr`` while a game is played: a library's warning or a line of an
    adapter waits for the terminal as little as the progress does."""

    def __init__(self, stream: TextIO, lines: Lines) -> None:
        self._stream, self._lines = stream, lines

    def write(self, text: str) -> int:
        self._lines.put(self._stream, text)
        return len(text)

    def flush(self) -> None:
        pass  # each write is flushed by the thread that writes it

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def _is_terminal(stream: Any) -> bool:
    try:
        return bool(stream.isatty())
    except Exception:  # noqa: BLE001  (no stream, a closed one, a stand-in)
        return False


class PlayProgress(logging.Handler):
    """One command's stderr handler and stoppable 30-second heartbeat."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        stream: TextIO | None = None,
    ) -> None:
        super().__init__()
        self.clock = clock
        self.stream = stream if stream is not None else sys.stderr
        self.started = clock()
        self.last_output = self.started
        self.phase = "Preparing to play."
        self.stop = threading.Event()
        self.lines = Lines()
        self.lines.patient = _is_terminal(self.stream) and _is_terminal(sys.stdout)
        self._stderr = contextlib.ExitStack()
        self.worker = threading.Thread(
            target=self._heartbeat, name="aubg-play-progress", daemon=True
        )

    def _write(self, message: str) -> None:
        now = self.clock()
        elapsed = max(0, int(now - self.started))
        # One line per event, even if a public server detail contains newlines.
        line = re.sub(
            r"https?://\S+",
            "[URL omitted]",
            " ".join(message.split()),
            flags=re.IGNORECASE,
        )
        self.lines.put(
            self.stream, f"[aubg {elapsed // 60}:{elapsed % 60:02d}] {line}\n"
        )
        self.last_output = now

    def emit(self, record: logging.LogRecord) -> None:
        # Handler.handle holds the handler's lock, shared with the heartbeat.
        phase = getattr(record, "phase", None)
        if phase is not None:
            self.phase = phase
        self._write(record.getMessage())

    def _heartbeat(self) -> None:
        delay = 30.0
        while not self.stop.wait(delay):
            self.acquire()
            try:
                delay = 30.0 - (self.clock() - self.last_output)
                if delay <= 0:
                    # Lines that still wait for the terminal say enough.
                    if not self.lines.waiting():
                        self._write(self.phase)
                    delay = 30.0
            finally:
                self.release()

    def __enter__(self) -> PlayProgress:
        logger.addHandler(self)
        later: Any = LaterStderr(sys.stderr, self.lines)
        self._stderr.enter_context(contextlib.redirect_stderr(later))
        try:
            report("Preparing to play.", phase="Preparing to play.")
            self.worker.start()
        except BaseException:
            logger.removeHandler(self)
            self._stderr.close()
            self.close()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop.set()
        try:
            self.worker.join()
        finally:
            logger.removeHandler(self)
            self._stderr.close()
            self.close()
            written = False
            if not any(exc):
                # The result is out: only the person at the terminal waits for the rest.
                self.lines.patient = _is_terminal(self.stream)
            try:
                written = self.lines.close()
            finally:
                if not written and not self.lines.patient:
                    # The last words of the command, and Python's own flush at its end,
                    # must not wait for this output either.
                    sys.stderr = cast(TextIO, LaterStderr(sys.stderr, self.lines))
