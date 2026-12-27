"""A computer that slept, or a paused program, while a game was open.

The server goes on without the player, so the game is lost. A program that wakes sees
only an ended game, and a script around it would ask for the next one, which the next
sleep loses too. So a watch notices the gap, says it, and leaves a mark: no
new game is asked for until ``aubg doctor`` ran once. The mark lies in the runs folder
and, for a script with a folder per game, in the home, by key and model. A game that ended
without one act leaves the same mark. ``aubg doctor`` asks no model, so after two such
games in a row it wants ``--next-game``: ``aubg doctor && aubg play`` in a loop would
lose them all. Games under ``AUBG_AGENT_ISOLATION=required`` run unattended on servers:
a sleep, or one game without an act, stops nothing there; two in a row in one runs
folder do. They leave no mark in the home: a game there may be one of many side by side.
"""

from __future__ import annotations

import hashlib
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
from dataclasses import dataclass
from pathlib import Path

from aubg.adapters.base import SAFEGUARDS
from aubg.api import AubgError
from aubg.network import env_setting
from aubg.progress import report
from aubg.store import runs_root
from aubg.wire.models import EndReason, Setting

#: How often the watch looks at the clock, and the gap it calls standing still.
TICK_S = 5.0
STILL_S = 60.0
MARK = "check-before-next-game.json"
#: The marks by key and model, for games with a runs folder each.
HOME_MARKS = "~/.cache/aubg/next-game"
#: So many games in a row without one act: the fault stays, whatever ``doctor`` says.
IN_A_ROW = 2
#: What a mark says when the game's last model call failed. The provider's own words
#: stay out of it: they can name the model.
_CALL_FAILED = ", whose last model call failed"
_LATE = ", whose model never answered within "
FASTER = "Use a lower --effort or a faster model."
_STOPPED = ", whose last answer was stopped by the model's own safeguards"
_CRASHED = ", because aubg play itself stopped with an error"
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


def _short(kind: str, text: str) -> str:
    return hashlib.sha256(f"aubg {kind}\n{text}".encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Player:
    """Whose next game waits: the games in one runs folder, and those of one key and
    model on this computer. No ``model``: those of every model with the key."""

    root: str | Path | None
    key: str | None = None
    model: str | None = None

    def folder_mark(self) -> Path:
        return runs_root(self.root) / MARK

    def home_marks(self) -> list[Path]:
        if not self.key or _unattended():
            return []
        try:
            home = Path(HOME_MARKS).expanduser()
        except RuntimeError:  # no home
            return []
        key = _short("key", self.key)
        if self.model is None:
            return sorted(home.glob(f"{key}-*.json"))
        return [home / f"{key}-{_short('model', self.model)}.json"]

    def marks(self) -> list[Path]:
        return [self.folder_mark(), *self.home_marks()]


#: A :class:`Player`, or only its runs folder.
Whose = Player | str | Path | None


def _player(whose: Whose) -> Player:
    return whose if isinstance(whose, Player) else Player(whose)


class StillWatch:
    """Notices a gap in this process's own time. ``check`` is also called right before
    a game is asked for and at the end: a wake can last a few seconds only."""

    def __init__(self, whose: Whose) -> None:
        self.player = _player(whose)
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
            _mark(self.player, why)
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
def watching(whose: Whose) -> Iterator[StillWatch]:
    """The watch of this play; one that runs already is used on."""
    if (running := _current.get()) is not None:
        yield running
        return
    with StillWatch(whose) as watch:
        token = _current.set(watch)
        try:
            yield watch
        finally:
            _current.reset(token)


def _unattended() -> bool:
    return env_setting("AUBG_AGENT_ISOLATION") == "required"


def _held(mark: Path) -> tuple[str | None, int]:
    """What one mark holds: why the next game waits, and how many games in a row ended
    without one act (kept when ``doctor`` allowed the next game)."""
    try:
        held = json.loads(mark.read_text("utf-8"))
        why, empty = held["why"], held.get("empty_games", 0)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None, 0
    return why if isinstance(why, str) else None, empty if type(empty) is int else 0


def _read(whose: Whose) -> tuple[str | None, int]:
    held = [_held(mark) for mark in _player(whose).marks()]
    whys = [why for why, _ in held if why is not None]
    return whys[0] if whys else None, max(empty for _, empty in held)


def _write(mark: Path, why: str | None, empty: int) -> None:
    try:
        if why is None and not empty:
            mark.unlink(missing_ok=True)
            return
        mark.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps({"why": why, "empty_games": empty})
        mark.write_text(text + "\n", "utf-8")
    except OSError:
        pass  # a full disk must not end the game


def _mark(whose: Whose, why: str, *, empty: int = 0) -> None:
    """Stop the next game; ``empty`` more games in a row had no act."""
    if _unattended() and not empty:
        return
    for mark in _player(whose).marks():
        _write(mark, why, _held(mark)[1] + empty)


def read_mark(whose: Whose) -> str | None:
    """Why the next game waits for ``aubg doctor``, or None."""
    return _read(whose)[0]


def fault_stays(whose: Whose) -> bool:
    """Whether the last games in a row all ended without one act."""
    return _read(whose)[1] >= IN_A_ROW


def clear_mark(whose: Whose, *, forget: bool = False) -> None:
    """Allow the next game; the games without an act stay counted until one has an act
    or ``forget``."""
    for mark in _player(whose).marks():
        _write(mark, None, 0 if forget else _held(mark)[1])


def refuse_start(whose: Whose) -> None:
    """Raise, before a game is asked for, while the mark is there."""
    if (watch := _current.get()) is not None:
        watch.check()
    if (why := read_mark(whose)) is None or (_unattended() and not fault_stays(whose)):
        return
    raise AubgError(
        0,
        "check_before_next_game",
        f"No game was asked for, and none was used. In your last play, {why}. "
        + next_words(whose),
    )


def slow_words(late_s: float | None) -> str:
    """What to say when the model answered no decision of a game in the time it had."""
    if not late_s:
        return ""
    return f"The model answered no decision within the {late_s:.0f} s it had. {FASTER}"


def next_words(whose: Whose) -> str:
    """What to do before the next game, with the command that allows it."""
    root = _player(whose).root
    option = "" if root is None else f"--runs-dir {shlex.quote(str(root))} "
    why = read_mark(whose) or ""
    known = (
        "This is not a fault of your computer or of the game server. "
        'docs/harness.md, "A model\'s own safeguards", says what you can do. '
        if _STOPPED in why
        else f"That is all the time one decision has for the model. {FASTER} "
        if _LATE in why
        else ""
    )
    if fault_stays(whose):
        return known + (
            f"The last {_read(whose)[1]} games ended like that, and aubg doctor does not "
            "ask your model, so it cannot see why. Check that your model answers "
            f"outside a game. Then run: aubg {option}doctor --next-game, and start "
            "your next game."
        )
    if known:
        first = known
    elif _CALL_FAILED in why:
        first = (
            "Look at why the call failed, and check that your model answers outside a "
            "game. "
        )
    elif _CRASHED in why:
        first = "Look at the error that aubg play printed. "
    else:
        first = (
            "Keep the computer plugged in, its lid open and awake, and check that your "
            "agent answers. "
        )
    return first + f"Then run: aubg {option}doctor, and start your next game."


def note_end(
    whose: Whose,
    session_id: str,
    reason: EndReason | None,
    acts: int,
    *,
    resumed: bool,
    still_s: float,
    agent_failed: bool = False,
    call_failed: str | None = None,
    late_s: float | None = None,
    crashed: bool = False,
    setting: Setting = Setting.standard,
) -> str | None:
    """Why an ended game counts as lost on this side, or None. A resumed game may hold
    acts of an earlier command, so its count here says nothing. ``agent_failed``: the
    client ended the game itself, because the agent could not play on. ``call_failed``:
    why the game's last model call failed. ``late_s``: the seconds a decision gave the
    model, when it never answered in time. ``crashed``: the client itself failed."""
    if acts:  # the agent does play
        for mark in _player(whose).marks():
            _write(mark, None if _unattended() else _held(mark)[0], 0)
    if still_s and not _unattended() and reason == EndReason.agent_timeout:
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
    kind = "Asynchronous" if setting is Setting.realtime else "Synchronous"
    why = (
        f"game {session_id} ({kind}) ended ({reason.value}) without one act from "
        "your agent"
    )
    if crashed:
        why += _CRASHED
    elif late_s and not agent_failed:
        why += f"{_LATE}{late_s:.0f} s"
    elif call_failed:
        why += _STOPPED if call_failed.startswith(SAFEGUARDS) else _CALL_FAILED
    _mark(whose, why, empty=1)
    return None if _unattended() else why


def agent_stopped(reason: EndReason | None) -> bool:
    """Whether a game with acts ended because the agent answered no more: a script must
    not read that as a game played to its end. Isolated runs keep their exit status."""
    return reason == EndReason.agent_timeout and not _unattended()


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
