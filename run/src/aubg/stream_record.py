"""What happened to a real-time game's stream, kept in the game's run folder.

A real-time match never waits. An agent without the stream stands still, and in the
game that looks the same as an agent that chose to. ``stream.json`` tells the two
apart. :class:`aubg.realtime.RealtimeClient` keeps it, writes it at each change and
every few seconds, and goes on with it when the game is played on by a new command.

=====================  ==========================================================
``state``              ``open`` (also what a killed command leaves), ``ended``
                       (the server said the game is over), ``closed`` (this side
                       closed the stream), ``failed`` (see ``code``)
``code``               why the client stopped: ``connection_error``, ``key_revoked``
``runs``               clients that played this game, one after another
``connections``        connections that delivered the stream
``reconnects``         of those, the ones after a loss
``failed_tries``       tries that got no connection
``away_s``             seconds without a stream, all together: from the last message
                       that came, a sleep of this computer included, and more than
                       10 seconds in which an open connection brought nothing
``longest_away_s``     the longest of these
``oldest_picture_s``   the oldest that the newest picture ever was: the time since
                       it came, and how late the line was then. Without the
                       time from the last picture to the server's end
``end_wait_s``         that time, or until the client stopped; null before
``pictures``           pictures received
``drops``              the first losses: when, for how long, why
``started_at``         the first try, and ``updated_at`` the last write (UTC)
=====================  ==========================================================

A game played on a good line from start to end reads ``ended``, ``runs`` 1,
``reconnects`` 0 and ``away_s`` 0.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from aubg.progress import report
from aubg.store import RunStore

SCHEMA = "aubg-stream/1"
FILE = "stream.json"
#: Losses kept one by one; the counts and seconds hold them all.
MAX_DROPS = 100
#: A stream that runs well is written this often, so a killed command leaves a
#: record at most this old.
WRITE_EVERY_S = 5.0
#: The wall clock ahead of the measuring clock by more than this, between two looks:
#: the computer slept (the measuring clock may stand still then).
ASLEEP_S = 2.0
#: The server pings every 5 seconds: nothing at all for this long is no stream.
SILENT_S = 10.0
NOT_RUNNING = "no client was running"
SLEPT = "this computer slept, or its clock was set"
SILENT = "no message for more than 10 seconds on an open connection"

_COUNTS = ("runs", "connections", "reconnects", "failed_tries", "pictures")
_SECONDS = ("away_s", "longest_away_s", "oldest_picture_s")


def _utc(unix_s: float) -> str:
    return datetime.fromtimestamp(unix_s, UTC).isoformat(timespec="milliseconds")


class StreamRecord:
    """The record of one game's stream. ``clock`` measures, ``wall`` dates."""

    def __init__(
        self,
        session_id: str,
        store: RunStore | None,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self.session_id = session_id
        self._store = store
        self._clock = clock
        self._wall = wall
        self.state = "open"
        self.code: str | None = None
        self.counts = dict.fromkeys(_COUNTS, 0)
        self._seconds = dict.fromkeys(_SECONDS, 0.0)
        self.drops: list[dict[str, Any]] = []
        self._started = wall()
        #: Since when there is no stream, and that loss's row (None: not kept).
        self._away: tuple[float, dict[str, Any] | None] | None = None
        #: When the newest picture came and how late the line was then.
        self._picture: tuple[float, float] | None = None
        self._end_wait: float | None = None
        #: The least (our clock - the server's) of any ping: a ping on an empty line.
        self._floor_ms: float | None = None
        self._late_s = 0.0
        self._written = -1e18
        self._unwritten = False
        #: Both clocks at the last look, and the seconds slept that ``clock`` missed.
        self._looked: tuple[float, float] | None = None
        self._slept = 0.0
        #: When the last message came, and ``_slept`` then.
        self._heard: float | None = None
        self._slept_when_heard = 0.0

    def now(self) -> float:
        """Seconds on ``clock``, a sleep of the computer included."""
        clock, wall = self._clock(), self._wall()
        if self._looked is not None:
            asleep = (wall - self._looked[1]) - (clock - self._looked[0])
            if asleep > ASLEEP_S:
                self._slept += asleep
        self._looked = (clock, wall)
        return clock + self._slept

    # ---------------------------------------------------------------- events

    def heard(self) -> None:
        """A message came."""
        self._settle()
        self._heard, self._slept_when_heard = self.now(), self._slept

    def _settle(self) -> None:
        """The time since the last message is a loss when this computer slept in it, or
        when nothing came for much longer than the server's pings are apart: the
        connection may live through both."""
        if self._heard is None or self._away is not None:
            return
        now = self.now()
        slept = self._slept > self._slept_when_heard
        if slept or now - self._heard > SILENT_S:
            self.lost(SLEPT if slept else SILENT, since=self._heard)
            self._back()

    def begin(self) -> None:
        """A client starts. The time since an earlier one's last write is a loss."""
        earlier = self._earlier()
        if earlier is not None:
            for name in _COUNTS:
                self.counts[name] = int(earlier[name])
            for name in _SECONDS:
                self._seconds[name] = float(earlier[name])
            self.drops = list(earlier["drops"])[:MAX_DROPS]
            self._started = datetime.fromisoformat(earlier["started_at"]).timestamp()
            last = datetime.fromisoformat(earlier["updated_at"]).timestamp()
            since = self.now() - max(0.0, self._wall() - last)
            self.lost(NOT_RUNNING, since=since)
            self._picture = (since, 0.0)
        self.counts["runs"] += 1
        self.write()

    def _earlier(self) -> dict[str, Any] | None:
        if self._store is None:
            return None
        try:
            found = json.loads(self._store.path(FILE).read_text(encoding="utf-8"))
            if found["schema"] != SCHEMA or found["session_id"] != self.session_id:
                return None
            for name in (*_COUNTS, *_SECONDS):
                float(found[name])
            datetime.fromisoformat(found["started_at"])
            datetime.fromisoformat(found["updated_at"])
            return found if isinstance(found["drops"], list) else None
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def lost(self, why: str, *, since: float | None = None) -> None:
        """No stream from *since* (the last message); a loss that already runs goes
        on."""
        if self._away is not None:
            return
        now = self.now()
        if since is None:
            since = now if self._heard is None else self._heard
        row = None
        if len(self.drops) < MAX_DROPS:
            row = {"at": _utc(self._wall() - (now - since)), "away_s": 0.0, "why": why}
            self.drops.append(row)
        self._away = (since, row)

    def failed_try(self, why: str, *, since: float) -> None:
        """A try that began at *since* got no connection."""
        self.counts["failed_tries"] += 1
        self.lost(why, since=since)
        self.write()

    def connected(self) -> None:
        """A connection delivered the stream (its ``hello``)."""
        if self.counts["connections"]:
            self.counts["reconnects"] += 1
        self.counts["connections"] += 1
        self._back()
        self.write()

    def _back(self) -> None:
        if self._away is None:
            return
        since, row = self._away
        now = self.now()
        away = now - since
        self._seconds["away_s"] += away
        self._seconds["longest_away_s"] = max(self._seconds["longest_away_s"], away)
        if row is not None:
            row["away_s"] = round(away, 3)
        self._away = None
        # These seconds are counted: the next silence starts here.
        self._heard, self._slept_when_heard = now, self._slept

    def ping(self, t_server_ms: float) -> None:
        """A ping came down the line behind the pictures sent before it."""
        now = self.now()
        ahead = now * 1000.0 - t_server_ms
        if self._floor_ms is None or ahead < self._floor_ms:
            self._floor_ms = ahead
        self._late_s = (ahead - self._floor_ms) / 1000.0
        if now - self._written >= WRITE_EVERY_S:
            self.write()

    def picture(self) -> None:
        now = self.now()
        self._seconds["oldest_picture_s"] = self._oldest(now)
        self._picture = (now, self._late_s)
        self.counts["pictures"] += 1

    def _oldest(self, now: float) -> float:
        if self._picture is None:
            return self._seconds["oldest_picture_s"]
        came, late = self._picture
        return max(self._seconds["oldest_picture_s"], now - came + late)

    def finish(self, state: str, code: str | None = None) -> None:
        """The client stops, for the reason *state* and *code* give."""
        now = self.now()
        if self._picture is not None:
            self._end_wait = now - self._picture[0]
        if state != "ended":  # a match that is over sends no more pictures
            self._seconds["oldest_picture_s"] = self._oldest(now)
        self._picture = None
        if state != "ended":  # after the end, a slow goodbye is no loss
            self._settle()
        self._back()
        self.state, self.code = state, code
        self.write()

    # ---------------------------------------------------------------- output

    @property
    def away_s(self) -> float:
        """Seconds without a stream so far, a loss that still runs included."""
        running = 0.0 if self._away is None else self.now() - self._away[0]
        return self._seconds["away_s"] + running

    def as_dict(self) -> dict[str, Any]:
        now = self.now()
        running = 0.0 if self._away is None else now - self._away[0]
        drops = [dict(row) for row in self.drops]
        if self._away is not None and self._away[1] is not None:
            drops[-1]["away_s"] = round(running, 3)
        return {
            "schema": SCHEMA,
            "session_id": self.session_id,
            "state": self.state,
            "code": self.code,
            **self.counts,
            "away_s": round(self._seconds["away_s"] + running, 3),
            "longest_away_s": round(max(self._seconds["longest_away_s"], running), 3),
            "oldest_picture_s": round(self._oldest(now), 3),
            "end_wait_s": (
                None if self._end_wait is None else round(self._end_wait, 3)
            ),
            "drops": drops,
            "started_at": _utc(self._started),
            "updated_at": _utc(self._wall()),
        }

    def write(self) -> None:
        """Write the file. A disk that refuses it never ends the game."""
        self._written = self.now()
        if self._store is None:
            return
        try:
            self._store.write_json(FILE, self.as_dict())
        except OSError as exc:
            if not self._unwritten:
                report("%s was not written: %s. The game goes on.", FILE, exc)
            self._unwritten = True


def stream_words(stream: dict[str, Any] | None) -> str | None:
    """What a player reads when the agent was without its stream; None when it never
    was. *stream* is :meth:`StreamRecord.as_dict`."""
    if stream is None or not stream["away_s"]:
        return None
    return (
        f"Your agent was without the game's stream for {stream['away_s']:.1f} seconds"
        " in all. It could not see or act then, and the match went on."
        f" Each loss is in {FILE} in the game's run folder."
    )
