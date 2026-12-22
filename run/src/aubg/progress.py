"""Private, opt-in terminal progress for ``aubg play`` only.

The SDK and MCP install no output handler. The heartbeat reads local phase and
clock state; it never calls the API or changes a request's timeout or retries.
:func:`read_queued_words` does ask the API, once for each wait of a queued game.
"""

from __future__ import annotations

import logging
import re
import sys
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, TextIO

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
    if view.state != SessionState.queued or not (view.queue_position or view.paused):
        return None
    if view.machine_start is None:
        view = view.model_copy(update={"machine_start": seen.machine_start})
    return queued_words(view).rstrip(".") + "."


def _shown() -> bool:
    return any(isinstance(handler, PlayProgress) for handler in logger.handlers)


def report(message: str, *args: object, phase: str | None = None) -> None:
    # No records at all outside play, even when an embedding app captures logs.
    if _shown():
        logger.info(message, *args, extra={"phase": phase})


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
        try:
            self.stream.write(f"[aubg {elapsed // 60}:{elapsed % 60:02d}] {line}\n")
            self.stream.flush()
        except (OSError, ValueError):
            pass  # a closed diagnostic stream must not interrupt a game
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
                if self.clock() - self.last_output >= 30.0:
                    self._write(self.phase)
                delay = max(0.001, 30.0 - (self.clock() - self.last_output))
            finally:
                self.release()

    def __enter__(self) -> PlayProgress:
        logger.addHandler(self)
        try:
            report("Preparing to play.", phase="Preparing to play.")
            self.worker.start()
        except BaseException:
            logger.removeHandler(self)
            self.close()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop.set()
        try:
            self.worker.join()
        finally:
            logger.removeHandler(self)
            self.close()
