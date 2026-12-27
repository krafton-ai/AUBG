"""What the model provider's limits cost a game: every model call that met one, with
its time. A game may stall on a limit for a while and play on, and its result does not
show that; the run folder's ``model_limits.json`` and the ``model_limits`` of ``aubg
play``'s output do. Local only: nothing of it goes to the server.

Three outcomes of a call that met a limit (HTTP 429, or a used-up quota):

- ``ended``: the usage limit is used up, and the harness ended the game;
- ``lost``: the call failed, so its decision was missed or asked again;
- ``delayed``: the agent tried again by itself and answered.

An adapter names the outcomes it can see (``limits_seen``). One it cannot see is None
until it is met: "not known", never 0. The SDKs of ``openai`` and ``anthropic`` retry a
short 429 without a word (``delayed``), and Antigravity shows only a used-up quota.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, TypeVar

from aubg.adapters.base import AdapterError, AdapterFatal
from aubg.store import RunStore

FILE = "model_limits.json"
OUTCOMES = ("ended", "lost", "delayed")
T = TypeVar("T")


class ModelLimits:
    def __init__(self, clock: Callable[[], float], adapter: Any) -> None:
        self._clock = clock
        self._store: RunStore | None = None
        self._calls: list[dict[str, Any]] = []
        self._seen: tuple[str, ...] = tuple(getattr(adapter, "limits_seen", ()))

    def keep(self, store: RunStore, resumed: bool = False) -> None:
        """Write to this run folder from now on, after what an earlier ``aubg
        play`` of the same game kept. A game without a limit says so too. What the
        earlier part could not see stays not known, whatever plays on; so does
        everything when its file cannot be read, or a resumed game has none."""
        before: list[Any] = []
        try:
            kept = json.loads((store.dir / FILE).read_text("utf-8"))
            before = list(kept["calls"])
            seen = tuple(o for o in self._seen if kept[o] is not None)
        except FileNotFoundError:
            seen = () if resumed else self._seen
        except (OSError, ValueError, KeyError, TypeError):
            seen = ()
        self._seen = seen
        self._store = store
        self._calls = [c for c in before if isinstance(c, dict)] + self._calls
        self._write()

    @property
    def kept(self) -> bool:
        """Whether the game got as far as its run folder."""
        return self._store is not None

    def watch(self, adapter: Any, call: Callable[[], T]) -> T:
        """Make one model call and keep it when it met a limit."""
        met, start = getattr(adapter, "limit_refusals", 0), self._clock()
        try:
            answer = call()
        except AdapterError as err:
            if err.limited or getattr(adapter, "limit_refusals", 0) > met:
                # A game can also end for another reason after a call met a limit.
                ended = err.limited and isinstance(err, AdapterFatal)
                self._note("ended" if ended else "lost", start)
            raise
        if getattr(adapter, "limit_refusals", 0) > met:
            self._note("delayed", start)
        return answer

    def total(self) -> dict[str, Any]:
        said = [c.get("outcome") for c in self._calls]
        times = [c["t_utc"] for c in self._calls if "t_utc" in c]
        return {
            **{o: said.count(o) or (0 if o in self._seen else None) for o in OUTCOMES},
            "seconds": round(sum(c.get("seconds", 0) for c in self._calls), 1),
            "first_utc": min(times, default=None),
            "last_utc": max(times, default=None),
        }

    def left_open(self) -> None:
        """The harness did not end the game after all: its last limit lost a call."""
        if self._calls and self._calls[-1].get("outcome") == "ended":
            self._calls[-1]["outcome"] = "lost"
            self._write()

    def _note(self, outcome: str, start: float) -> None:
        self._calls.append(
            {
                "t_utc": datetime.now(UTC).isoformat(timespec="seconds"),
                "outcome": outcome,
                "seconds": round(self._clock() - start, 1),
            }
        )
        self._write()

    def _write(self) -> None:
        if self._store is not None:
            self._store.write_json(FILE, {**self.total(), "calls": self._calls})
