"""The paused sample harness never leaves a game running after an unexpected error.

The run loop retries what can be retried: connection errors, timeouts and 429,
500, 502, 503 and 504 answers within the API client's budget, refused acts (409
``obs_stale``, ``obs_expired``, ``act_in_flight``: observe again), local act
refusals and failed model calls (a neutral act). An error that still leaves the
loop after the game started and before its result was read is a crash:
:func:`run_guarded` ends the game with a crash report built from the caught error
(``EndRequest.crash``: the error's type, a short message with secrets and paths
masked, the acts played, where it happened and this client's version; the
participant writes none of it), then raises :class:`HarnessCrashed` with the run's
summary (``summary.crash``: the words for the participant, with the server's
``EndReply.end_note`` on whether the game counts) and the error as its cause. A
script that plays games in a loop still stops at a crash, and the game is not left
running. ``aubg play`` prints the words and the full error, and exits 1.

The server gives a game back only when its own records confirm the report (it
failed, with a 5xx answer, the request the client stopped on), within a per-key
allowance.

Some API errors are raised as before, without an end: the game is already over
(409 ``not_playing``, or its view says it ended), the server is in maintenance (it
stops the game itself, as its own end), or the key or the session is refused (401,
403, 404: an end would be refused too).

The message never carries what follows a word that may introduce a credential
(``Authorization``, ``Bearer``, ``token``, ``password``…): it is cut there.

An error before the game started (a refused start, a session already open) is raised
as before: there is no game to end. So is every error of a command that resumed a game
and has had no act accepted (a runs folder it cannot write to, a missing program): the
game stays open, and the right command plays on. Ctrl-C is not a crash.
"""

from __future__ import annotations

import contextlib
import re
import traceback
from pathlib import Path
from typing import TYPE_CHECKING

from aubg import __version__
from aubg.api import MAINTENANCE, AubgError
from aubg.progress import report
from aubg.wire.models import CrashReport

if TYPE_CHECKING:
    from aubg.harness.loop import RunSummary, SampleHarness

__all__ = ["HarnessCrashed", "crash_report", "run_guarded"]

MESSAGE_MAX = 240
#: This package's directory: a crash's phase is the innermost frame inside it.
_PACKAGE = Path(__file__).resolve().parent.parent
#: A word that may introduce a credential: the message is cut from it to its end,
#: whatever follows (``Authorization: Bearer <token>``, ``password is <x>``).
_CREDENTIAL = re.compile(
    r"(?i)(?:authori[sz]ation|bearer|api[\s_-]?key|access[\s_-]?key|token|secret"
    r"|passw(?:or)?d|passphrase|cookie|credential|private[\s_-]?key|signature)"
)
#: Masked in a crash message before it leaves the machine: addresses, e-mail
#: addresses, file paths and opaque tokens (24 or more token characters, or 16 or
#: more with letters and digits mixed).
_MASKS = (
    (re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S+"), "<url>"),
    (re.compile(r"\S+@\S+"), "<email>"),
    (re.compile(r"(?:[A-Za-z]:)?[\\/](?:[^\s\\/]+[\\/])+[^\s\\/]*"), "<path>"),
    (re.compile(r"[A-Za-z0-9_+/=.\-]{24,}"), "<redacted>"),
    (
        re.compile(
            r"(?=[A-Za-z0-9_+/=.\-]*\d)(?=[A-Za-z0-9_+/=.\-]*[A-Za-z])"
            r"[A-Za-z0-9_+/=.\-]{16,}"
        ),
        "<redacted>",
    ),
)


def _message(exc: BaseException) -> str:
    """The error's first line, masked, printable, at most :data:`MESSAGE_MAX`."""
    text = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
    found = _CREDENTIAL.search(text)
    if found is not None:
        text = text[: found.start()] + "<redacted>"
    for pattern, mask in _MASKS:
        text = pattern.sub(mask, text)
    text = "".join(c if c.isprintable() and c.isascii() else "?" for c in text)
    return " ".join(text.split())[:MESSAGE_MAX]


def _in_package(filename: str) -> bool:
    try:
        return Path(filename).resolve().is_relative_to(_PACKAGE)
    except (OSError, ValueError):
        return False


def _phase(exc: BaseException) -> str:
    """The innermost function of this package the error passed through."""
    names = [
        frame.name
        for frame in traceback.extract_tb(exc.__traceback__)
        if _in_package(frame.filename)
    ]
    return names[-1][:40] if names else ""


def crash_report(exc: BaseException, *, acts: int) -> CrashReport:
    """The report of an error that ended a game after ``acts`` acts."""
    return CrashReport(
        error=type(exc).__name__[:80] or "Exception",
        message=_message(exc),
        act=max(0, acts),
        phase=_phase(exc),
        client=f"aubg {__version__}"[:60],
    )


class HarnessCrashed(RuntimeError):
    """The harness crashed after its game started, and the game was ended with a
    crash report. ``summary``: the run so far; ``summary.crash`` holds the words
    for the participant. The original error is the ``__cause__``."""

    def __init__(self, summary: RunSummary) -> None:
        super().__init__(summary.crash or "the harness crashed")
        self.summary = summary


def run_guarded(harness: SampleHarness) -> RunSummary:
    """``harness.run()``; a crash after the game started ends the game with a
    crash report, then raises :class:`HarnessCrashed`."""
    try:
        return harness.run()
    except Exception as exc:
        sid = harness.session_id
        summary = harness.summary
        if sid is None or (summary is not None and summary.result is not None):
            raise  # no game yet, or its result is read: nothing to end
        if harness._not_played_on(summary.acts if summary is not None else 0):
            raise  # the command failed, not the game: the right one plays on
        # The run already failed: its own requests from here keep the ordinary
        # budget, never the wait a queued session gets through a server outage.
        harness.client.leave_queue_wait(sid)
        if isinstance(exc, AubgError) and _not_ours_to_end(harness, sid, exc):
            raise
        raise HarnessCrashed(_crashed(harness, sid, exc)) from exc
    finally:
        with contextlib.suppress(OSError):
            harness.keep_rerouted()


#: API answers after which the client does not end the game (module docstring).
_NO_END_STATUSES = frozenset({401, 403, 404})


def _not_ours_to_end(harness: SampleHarness, sid: str, err: AubgError) -> bool:
    if err.status in _NO_END_STATUSES or err.code in (MAINTENANCE, "not_playing"):
        return True
    return harness._game_over(sid)


def _crashed(harness: SampleHarness, sid: str, exc: Exception) -> RunSummary:
    from aubg.harness.loop import RunSummary

    summary = harness.summary
    if summary is None or summary.session_id != sid:
        summary = RunSummary(session_id=sid, setting=harness.cfg.setting)
    crash = crash_report(exc, acts=summary.acts)
    said = f"Your client crashed at act {crash.act}: {crash.error}"
    if crash.message:
        said += f": {crash.message}"
    note = None
    try:
        note = harness.client.end(
            sid, crash=crash, usage=harness._take_unsent()
        ).end_note
    except Exception as err:  # the end itself failed: say so, never raise
        summary.errors.append(f"the crash end was not sent: {type(err).__name__}")
        note = (
            "The game could not be ended: it ends by itself after its missed decisions."
        )
    if note is None:
        note = (
            f"The game was ended. Check `aubg result {sid}` to see whether it"
            " counted; fix the cause and run it again."
        )
    with contextlib.suppress(OSError):  # a full disk must not hide the crash
        harness.say_model_notes(summary)
    summary.errors.append(f"crashed: {crash.error}")
    summary.crash = f"{said}. {note}"
    report("%s", summary.crash, phase="The client crashed.")
    try:
        summary.result = harness._result(sid)
    except Exception:  # the result is optional here
        summary.result = None
    return summary
