"""A computer that slept, or a paused program, while a game was open.

The server goes on without the player, so the game is lost. A program that wakes sees
only an ended game, and a script around it would ask for the next one, which the next
sleep loses too. So a watch notices the gap, says it, and leaves a mark in the runs
folder: no new game is asked for until ``aubg doctor`` ran there once. A game that ended
without one act leaves the same mark. Games under ``AUBG_AGENT_ISOLATION=required``
run unattended on servers: the watch speaks there, but no mark, refusal or lost game.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from aubg.api import AubgError
from aubg.progress import report
from aubg.store import runs_root
from aubg.wire.models import EndReason

#: How often the watch looks at the clock, and the gap it calls standing still.
TICK_S = 5.0
STILL_S = 60.0
MARK = "check-before-next-game.json"
#: Endings the player did not cause: a game without an act is no sign of a fault here.
_NOT_THE_PLAYER = {
    EndReason.participant_end,
    EndReason.operator_stop,
    EndReason.infra_failure,
    EndReason.security_violation,
}


def steady_now() -> float:
    """Seconds on a clock that goes on while the computer sleeps and that no clock
    correction moves. ``time.monotonic`` stops in a sleep on Linux and macOS."""
    name = getattr(time, "CLOCK_BOOTTIME", None)  # Linux
    if name is None and sys.platform == "darwin":
        name = time.CLOCK_MONOTONIC
    return time.monotonic() if name is None else time.clock_gettime(name)


def minutes(seconds: float) -> str:
    whole = max(1, round(seconds / 60))
    hours, rest = divmod(whole, 60)
    if not hours:
        return f"{whole} minute{'s' if whole > 1 else ''}"
    return f"{hours} h {rest} min"


class StillWatch:
    """Notices a gap in this process's own time. ``check`` is also called right before
    a game is asked for and at the end: a wake can last a few seconds only."""

    def __init__(self, root: str | Path | None) -> None:
        self.root = root
        self.still_s = 0.0
        self._last = steady_now()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._worker = threading.Thread(
            target=self._run, name="aubg-still-watch", daemon=True
        )

    def check(self) -> None:
        with self._lock:
            now = steady_now()
            gap, self._last = now - self._last, now
            if gap < STILL_S:
                return
            self.still_s += gap
            why = (
                "this computer slept, or this program was paused, for about "
                f"{minutes(self.still_s)}"
            )
            _mark(self.root, why)
        report(
            "This computer slept, or this program was paused, for about %s. The game "
            "went on without you. Keep the computer plugged in, its lid open and awake.",
            minutes(gap),
        )

    def _run(self) -> None:
        while not self._stop.wait(TICK_S):
            self.check()

    def __enter__(self) -> StillWatch:
        self._worker.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._worker.join()
        self.check()


_current: ContextVar[StillWatch | None] = ContextVar("aubg_still_watch", default=None)


@contextmanager
def watching(root: str | Path | None) -> Iterator[StillWatch]:
    """The watch of this play; one that runs already is used on."""
    if (running := _current.get()) is not None:
        yield running
        return
    with StillWatch(root) as watch:
        token = _current.set(watch)
        try:
            yield watch
        finally:
            _current.reset(token)


def _unattended() -> bool:
    return os.environ.get("AUBG_AGENT_ISOLATION") == "required"


def _mark(root: str | Path | None, why: str) -> None:
    if _unattended():
        return
    base = runs_root(root)
    try:
        base.mkdir(parents=True, exist_ok=True)
        (base / MARK).write_text(json.dumps({"why": why}) + "\n", "utf-8")
    except OSError:
        pass  # a full disk must not end the game


def read_mark(root: str | Path | None) -> str | None:
    """Why the next game waits for ``aubg doctor``, or None."""
    try:
        why = json.loads((runs_root(root) / MARK).read_text("utf-8"))["why"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return why if isinstance(why, str) else None


def clear_mark(root: str | Path | None) -> None:
    (runs_root(root) / MARK).unlink(missing_ok=True)


def refuse_start(root: str | Path | None) -> None:
    """Raise, before a game is asked for, while the mark is there."""
    if (watch := _current.get()) is not None:
        watch.check()
    if _unattended() or (why := read_mark(root)) is None:
        return
    raise AubgError(
        0,
        "check_before_next_game",
        f"No game was asked for, and none was used. In your last play, {why}. "
        + next_words(root),
    )


def next_words(root: str | Path | None) -> str:
    """What to do before the next game, with the command that allows it."""
    option = "" if root is None else f"--runs-dir {shlex.quote(str(root))} "
    return (
        "Keep the computer plugged in, its lid open and awake, and check that your "
        f"agent answers. Then run: aubg {option}doctor, and start your next game."
    )


def note_end(
    root: str | Path | None,
    session_id: str,
    reason: EndReason | None,
    acts: int,
    *,
    resumed: bool,
    still_s: float,
    agent_failed: bool = False,
) -> str | None:
    """Why an ended game counts as lost on this side, or None. A resumed game may hold
    acts of an earlier command, so its count here says nothing. ``agent_failed``: the
    client ended the game itself, because the agent could not play on."""
    if _unattended():
        return None
    if still_s and reason == EndReason.agent_timeout:
        # The watch left its mark already.
        return (
            f"game {session_id} ended because no answer came: this computer slept, or "
            f"this program was paused, for about {minutes(still_s)}"
        )
    if acts or resumed or reason is None:
        return None
    ours = agent_failed and reason == EndReason.participant_end
    if reason in _NOT_THE_PLAYER and not ours:
        return None
    why = f"game {session_id} ended ({reason.value}) without one act from your agent"
    _mark(root, why)
    return why


@contextmanager
def keep_awake() -> Iterator[None]:
    """Ask macOS or Windows not to sleep by itself while a game runs. A closed lid or
    an empty battery still stops the computer; Linux is left to the person."""
    helper = None
    if sys.platform == "darwin":
        try:
            helper = subprocess.Popen(
                ["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass
    elif sys.platform == "win32":
        import ctypes

        # ES_CONTINUOUS | ES_SYSTEM_REQUIRED, for this thread until it is taken back.
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
    try:
        yield
    finally:
        if helper is not None:
            helper.terminate()
            helper.wait()
        elif sys.platform == "win32":
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
