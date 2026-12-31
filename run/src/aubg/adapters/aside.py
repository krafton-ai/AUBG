"""A second conversation of an agent program beside the one that plays.

:mod:`aubg.harness.fresh` prepares it while the game goes on and lets the game go over
to it between two decisions. An adapter that can do so (``codex``, ``codex-lean``,
``claude-code``) inherits :class:`Asides` and names in ``CONVERSATION`` the attributes
that belong to one conversation. A second conversation is a copy of the adapter with
attributes of its own for these; everything else (the game's folder, the sign-in, the
trace) is the game's and shared. When the game goes over, the two swap them: the
adapter plays on in the new conversation, and the copy ends the old one.

Everything slow runs in a thread of the copy: the game never waits for it. A second
conversation that fails only ends itself. Its model calls are counted once each, through
:meth:`Asides.collect_asides`, :meth:`Asides.take_over` and :meth:`Asides.end_asides`.
"""

from __future__ import annotations

import copy
import threading
import time
from collections.abc import Callable
from typing import Any, Self

from aubg.adapters.base import AdapterError, ConverseInput, call_not_counted
from aubg.usage import merge_usage
from aubg.wire.models import Usage

#: The answer to a tool call in a conversation that does not play yet.
NOT_PLAYING = "Not played: do not act yet. Answer with the one word ready."
#: A second conversation that calls tools this often will not answer.
MOST_REFUSED = 3
#: How long the game's end waits for a second conversation to end, in seconds.
END_WAIT_S = 8.0


class Aside:
    """A conversation beside the game's: being prepared, ready, or being ended."""

    def __init__(self, agent: Any) -> None:
        self.agent = agent
        self.error: str | None = None
        self.preparing = True
        #: It answered and waits for the game.
        self.ready = False
        #: Nothing of it runs any more, and its calls can be counted.
        self.ended = False
        self.prepare_s = 0.0
        self.tokens = 0
        self._thread: threading.Thread | None = None

    def run(self, job: Callable[[], None]) -> None:
        self._thread = threading.Thread(target=job, name="aubg-aside", daemon=True)
        self._thread.start()

    def join(self, seconds: float) -> None:
        if self._thread is not None:
            self._thread.join(timeout=seconds)


class Asides:
    """For an adapter that can open a second conversation."""

    #: The attributes that belong to one conversation.
    CONVERSATION: tuple[str, ...] = ()
    #: The conversations beside the game's that have not been counted yet.
    _asides: list[Aside]
    #: How many conversations the game has had besides the first.
    _opened: int
    #: This is a copy, for a conversation beside the game's.
    _is_aside = False
    #: The game ended while this copy was being prepared.
    _cut_off = False
    limit_refusals: int

    # What the adapter does in its own way ----------------------------------

    @property
    def context_tokens(self) -> int:
        """The input tokens of the conversation's newest model call."""
        raise NotImplementedError

    @property
    def context_weight(self) -> int:
        """How long the conversation is to read, in input tokens: what else in it makes
        an answer slower counts as the tokens that take as long."""
        return self.context_tokens

    @property
    def summing_up(self) -> bool:
        """The agent program sums the conversation up by itself right now."""
        return False

    def _second(self) -> Self:
        """A copy with an empty conversation; raises AdapterError when this is no
        time for one. The game's thread calls it, between two decisions."""
        raise NotImplementedError

    def _get_ready(self, inp: ConverseInput) -> None:
        """Start the conversation, give it ``inp`` and wait for its answer."""
        raise NotImplementedError

    def _still_there(self) -> bool:
        """The program of this conversation runs."""
        raise NotImplementedError

    def _cut(self) -> None:
        """Make ``_get_ready`` or ``_leave`` in another thread return soon."""
        raise NotImplementedError

    def _leave(self) -> None:
        """End the conversation without asking its model anything more, and read
        what is left of its token counts."""
        raise NotImplementedError

    def _own_usage(self) -> Usage | None:
        """The model calls of this conversation that nothing has carried yet."""
        raise NotImplementedError

    def _add_up(self, agent: Any) -> None:
        """Take over what ``agent``, an ended copy, counted for the game."""

    # The same for every adapter --------------------------------------------

    def _copy(self) -> Self:
        agent = copy.copy(self)
        agent._is_aside = True
        agent._asides = []
        agent.limit_refusals = 0
        agent.calls_not_counted = 0  # type: ignore[attr-defined]
        return agent

    def prepare_aside(self, inp: ConverseInput) -> Aside:
        """Open a second conversation and give it ``inp``, in a thread of its own."""
        aside = Aside(self._second())
        self._asides.append(aside)

        def job() -> None:
            t0 = time.monotonic()
            try:
                aside.agent._get_ready(inp)
                aside.tokens = aside.agent.context_tokens
            except Exception as exc:  # noqa: BLE001 - the game goes on without it
                aside.error = str(exc) or type(exc).__name__
            aside.prepare_s = time.monotonic() - t0
            failed = aside.error is not None
            aside.preparing = False
            # From here on the game's thread may take it over, and clears it again.
            aside.ready = not failed
            if failed:
                self._end(aside)

        aside.run(job)
        return aside

    @staticmethod
    def _end(aside: Aside) -> None:
        try:
            aside.agent._leave()
        except Exception as exc:  # noqa: BLE001 - as above
            aside.error = aside.error or str(exc) or type(exc).__name__
        aside.ended = True

    def take_over(self, aside: Aside, seen: int) -> Usage | None:
        """Play on in ``aside``, which is ready, and end the old conversation in the
        background. ``seen``: how many of the harness's turns it has been given.
        Returns the calls that prepared it; raises AdapterError when its program has
        ended meanwhile (the game then stays where it is)."""
        agent = aside.agent
        aside.ready = False
        if not agent._still_there():
            aside.error = "its program ended while it waited"
            aside.run(lambda: self._end(aside))
            raise AdapterError(aside.error)
        usage: Usage | None = agent._own_usage()
        mine, its = self.__dict__, agent.__dict__
        for name in self.CONVERSATION:
            mine[name], its[name] = its[name], mine[name]
        mine["_seen"] = seen
        aside.run(lambda: self._end(aside))
        return usage

    def collect_asides(self) -> Usage | None:
        """The calls of the conversations that have ended since the last time."""
        usage: Usage | None = None
        for aside in [a for a in self._asides if a.ended]:
            self._asides.remove(aside)
            usage = merge_usage(usage, aside.agent._own_usage())
            self.limit_refusals += aside.agent.limit_refusals
            for _ in range(aside.agent.calls_not_counted):
                call_not_counted(self)
            self._add_up(aside.agent)
        return usage

    def end_asides(self) -> Usage | None:
        """At the game's end: stop every conversation beside the game's, and return
        what they still had to report."""
        self._finish_asides(cut_all=False)
        return self.collect_asides()

    def _finish_asides(self, *, cut_all: bool) -> None:
        for aside in self._asides:
            if cut_all or aside.preparing:
                aside.agent._cut()
        until = time.monotonic() + END_WAIT_S
        for aside in self._asides:
            aside.join(max(0.0, until - time.monotonic()))
            if not aside.ended:  # it was ready, or it hangs
                self._end(aside)

    def _stop_asides(self) -> None:
        """For ``close``: nothing of a second conversation stays, whatever it does."""
        self._finish_asides(cut_all=True)
        self._asides.clear()
