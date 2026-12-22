"""Per-act timing for the local run folder (``acts.jsonl``, ``timing.json``).

A realtime score mixes model time with time that is not the model's: the
provider's queue, the network, the harness and the game server. To tell them
apart, the sample harness stamps each act on one monotonic clock:

* ``obs_received_s``   the frame the model decides on reached the harness;
* ``model_request_s``  the model request was handed to the adapter;
* ``model_end_s``      the adapter returned (answer or failure);
* ``act_sent_s``       the act left the harness;
* ``reply_s``          paused only: the server's act reply arrived.

Each stamp is seconds since the session's anchor. ``timing.json`` holds the
anchor's monotonic and wall-clock times, so a stamp converts to wall time as
``anchor_wall_unix + stamp``. Durations come from the monotonic clock only.

Adapters may add two values they alone can see: ``first_token_s`` (request
sent to the first response byte or token, a duration) and ``retries`` (how
many times the call was retried). A harness that cannot see them leaves them
out. Every field is optional; readers must accept records without them.

This is a local record only: nothing here is sent to the server.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from aubg.store import RunStore
from aubg.wire.models import Usage

TIMING_VERSION = "aubg-act-timing/1"
TIMING_FILE = "timing.json"
_TOKEN_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "reasoning_tokens",
)


class SessionClock:
    """One monotonic clock per session, anchored to wall time once."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self.clock = clock
        self.anchor_mono = clock()
        self.anchor_wall = wall()

    def now(self) -> float:
        return self.clock()

    def rel(self, t: float | None) -> float | None:
        if t is None:
            return None
        return round(t - self.anchor_mono, 4)

    @classmethod
    def for_run(
        cls,
        store: RunStore,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> SessionClock:
        """The clock of a run folder that several processes may write to.

        The first process anchors the session and writes ``timing.json``. A later
        one (an MCP server started again in the middle of a game) keeps that
        wall-clock anchor, so every act stamp of the run stays on one scale.
        """
        sc = cls(clock, wall)
        try:
            held = json.loads((store.dir / TIMING_FILE).read_text("utf-8"))
            anchor_wall = float(held["anchor_wall_unix"])
        except (OSError, ValueError, KeyError, TypeError):
            sc.write_anchor(store)
            return sc
        sc.anchor_mono -= sc.anchor_wall - anchor_wall
        sc.anchor_wall = anchor_wall
        return sc

    def write_anchor(self, store: RunStore) -> None:
        store.write_json(
            TIMING_FILE,
            {
                "version": TIMING_VERSION,
                "clock": "monotonic",
                "anchor_wall_unix": round(self.anchor_wall, 4),
                "note": "act stamps are seconds since this anchor",
            },
        )


@dataclass
class ActTiming:
    """Stamps for one act, on the session clock (raw monotonic values)."""

    obs_received: float | None = None
    model_request: float | None = None
    model_end: float | None = None
    act_sent: float | None = None
    reply: float | None = None
    first_token_s: float | None = None  # duration, from the adapter
    retries: int | None = None  # from the adapter
    model_failed: bool = False

    def record(self, sc: SessionClock) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in (
            ("obs_received_s", self.obs_received),
            ("model_request_s", self.model_request),
            ("model_end_s", self.model_end),
            ("act_sent_s", self.act_sent),
            ("reply_s", self.reply),
        ):
            rel = sc.rel(value)
            if rel is not None:
                out[key] = rel
        if self.model_request is not None and self.model_end is not None:
            out["model_s"] = round(self.model_end - self.model_request, 4)
        if self.first_token_s is not None:
            out["first_token_s"] = round(self.first_token_s, 4)
        if self.retries is not None:
            out["retries"] = self.retries
        if self.model_failed:
            out["model_failed"] = True
        return out


def usage_tokens(usage: Usage | None) -> dict[str, int]:
    """The token counts of one act's usage, only those the provider returned."""
    if usage is None:
        return {}
    out: dict[str, int] = {}
    for name in _TOKEN_FIELDS:
        value = getattr(usage, name)
        if value is not None:
            out[name] = value
    return out
