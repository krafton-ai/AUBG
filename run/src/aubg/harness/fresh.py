"""A fresh conversation for an Asynchronous game whose old one has grown long.

An agent program keeps the whole match in one conversation, and each answer takes longer
the more of it there is to read. How much longer depends on the model: from 0.6 s to 3.0 s
more per 100,000 input tokens in the games measured. The game does not wait, so the player
stands still for that time. The program's own summary is no way out: the player also stands
still while it is written.

So, with an adapter that can hold two conversations (:mod:`aubg.adapters.aside`):

* From :data:`PREPARE_SHARE` of ``fresh_at_tokens`` on, a second conversation is prepared
  in the background. It gets the same prompt and tools and one message with the match so
  far (:func:`match_so_far`), made here from the conversation's own turns without a model
  call. It answers one word, which also puts all of this into the provider's cache.
* Once an answer has read ``fresh_at_tokens`` and the second conversation is ready, the
  game goes on in it. That happens only between two decisions, after an act's result. The
  first message then holds what was played since the preparation, and the newest frame.
* A model that gets each act's sound itself goes over sooner: its answers take longer the
  more recordings the conversation holds (:attr:`Asides.context_weight`).
* A second conversation that is late is not waited for, and one that failed is tried again
  :data:`RETRY_ACTS` acts later. The game never ends because of it.

Each change, and each try that failed, is a line of ``fresh_conversations.jsonl`` in the
run folder. The preparing calls count in the game's usage as every other call does.
``fresh_at_tokens`` 0 turns all of this off. The game's name then says so, as with any other
number than the default (:func:`fresh_name`).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from aubg.adapters.aside import MOST_REFUSED, NOT_PLAYING, Aside, Asides
from aubg.adapters.base import (
    AdapterError,
    AssistantTurn,
    ConverseInput,
    ImageInput,
    ToolCall,
    ToolResult,
    ToolResultsTurn,
    ToolSpec,
    Turn,
    UserTurn,
)
from aubg.harness.version import (
    FRESH_FINGERPRINT,
    custom_name,
    fingerprint,
)
from aubg.progress import report
from aubg.usage import merge_usage
from aubg.wire.models import Usage

if TYPE_CHECKING:
    from aubg.harness.loop import HarnessConfig
    from aubg.harness.trace import HarnessTrace
    from aubg.store import RunStore

#: The input tokens of one answer from which the game goes on in a fresh conversation.
FRESH_AT_TOKENS = 40_000
#: The second conversation is prepared from this share of it on.
PREPARE_SHARE = 0.8
#: And not before the conversation has grown to this many times what it began with: one
#: that begins near the limit would otherwise be left again at once.
GROWTH = 1.25
#: How long its preparation may take, in seconds.
PREPARE_S = 90.0
#: After a second conversation that failed, the next is tried this many acts later.
RETRY_ACTS = 5

#: The newest acts it is told word for word, and how many before them on a line each.
WHOLE_ACTS = 8
SHORT_ACTS = 30
#: The most characters of an older act's input, of its reasoning and of its result.
SHORT_TEXT = 120
#: The newest pictures that go with them.
PICTURES = 2

LOG_FILE = "fresh_conversations.jsonl"

HEAD = (
    "You are in the middle of this match. The conversation you played it in had grown "
    "long, so you go on in this new one. Files you wrote in your working directory are "
    "still there. The match so far:"
)
OLDER = "Your earlier acts, shortened:"
LEFT_OUT = "({} acts before these are left out.)"
NEWEST = "Your newest acts, word for word:"
PICTURE_LABEL = "Frame at tick {}:"
ASK = (
    "The match goes on meanwhile. Do not act yet: answer with the one word ready. The "
    "newest frame comes with the next message."
)
SINCE = "Since then you played, word for word:"
GO_ON = "The match goes on in this conversation. The result of your newest act:"

_STAMP = re.compile(r" ?decision_seconds_left: \d+")
_REMOVED = re.compile(r" ?\((?:The|Some) images of this message were removed[^)]*\)")
_TICK = re.compile(r"Frame at tick (\d+)")


# ------------------------------------------------------------------ what it is told


def _plain(text: str) -> str:
    """A message without what was true only when it was given."""
    return _REMOVED.sub("", _STAMP.sub("", text)).strip()


def _cut(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= SHORT_TEXT else text[: SHORT_TEXT - 3].rstrip() + "..."


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _acts(turn: Turn) -> list[ToolCall]:
    if not isinstance(turn, AssistantTurn):
        return []
    return [call for call in turn.tool_calls if call.name == "act"]


def _short(history: list[Turn]) -> list[str]:
    """One line for each act: its input, its reasoning and how it ended."""
    results = {
        r.call_id: r
        for turn in history
        if isinstance(turn, ToolResultsTurn)
        for r in turn.results
    }
    lines = []
    for call in (call for turn in history for call in _acts(turn)):
        said = call.arguments.get("reasoning")
        result = results.get(call.id)
        ended = _plain(result.text).split(" Frame at tick ")[0] if result else ""
        parts = [_cut(_json(call.arguments.get("chunk")))]
        if isinstance(said, str) and said.strip():
            parts.append(f"Reasoning: {_cut(said)}")
        if ended:
            parts.append(f"Result: {_cut(ended)}")
        lines.append("- " + " | ".join(parts))
    return lines


def _whole(turns: Iterable[Turn]) -> list[str]:
    """Every message of ``turns`` in full, without its pictures."""
    lines = []
    for turn in turns:
        if isinstance(turn, AssistantTurn):
            if turn.text.strip():
                lines.append(f"You wrote: {turn.text.strip()}")
            for call in turn.tool_calls:
                lines.append(f"You called {call.name}: {_json(call.arguments)}")
        elif isinstance(turn, ToolResultsTurn):
            lines += [f"Result: {_plain(r.text)}" for r in turn.results]
        else:
            lines.append(f"Message: {_plain(turn.text)}")
    return lines


def _pictures(history: list[Turn]) -> list[ImageInput]:
    """The newest frames, oldest first, each named by its tick."""
    found: list[ImageInput] = []
    for turn in reversed(history):
        holders: list[UserTurn | ToolResult] = []
        if isinstance(turn, ToolResultsTurn):
            holders = list(reversed(turn.results))
        elif isinstance(turn, UserTurn):
            holders = [turn]
        for holder in holders:
            tick = _TICK.search(holder.text)
            if holder.images and tick and len(found) < PICTURES:
                label = PICTURE_LABEL.format(tick[1])
                found.append(replace(holder.images[-1], label=label))
    return found[::-1]


def match_so_far(history: list[Turn]) -> UserTurn:
    """The one message that tells a second conversation what the first one knows."""
    with_act = [i for i, turn in enumerate(history) if _acts(turn)]
    split = with_act[-WHOLE_ACTS] if len(with_act) > WHOLE_ACTS else 0
    lines = [HEAD]
    if short := _short(history[:split]):
        lines += ["", OLDER]
        if len(short) > SHORT_ACTS:
            lines.append(LEFT_OUT.format(len(short) - SHORT_ACTS))
        lines += short[-SHORT_ACTS:]
    lines += ["", NEWEST, *_whole(history[split:]), "", ASK]
    return UserTurn("\n".join(lines), _pictures(history))


def since_then(played: list[Turn], result: ToolResultsTurn) -> UserTurn:
    """The first message once the game goes on there: what was ``played`` since
    :func:`match_so_far`, and the newest ``result`` with its frame."""
    lines = [SINCE, *_whole(played), ""] if played else []
    lines += [GO_ON, *(_plain(r.text) for r in result.results)]
    images = [image for r in result.results for image in r.images]
    sound = [r.audio_wav for r in result.results if r.audio_wav is not None]
    return UserTurn("\n".join(lines), images, audio_wav=sound[-1] if sound else None)


# ------------------------------------------------------------------ its version


def fresh_fingerprint(fresh_at_tokens: int) -> str:
    """The hash over what a second conversation is told and the settings above."""

    def sample(n: int) -> list[Turn]:
        chunk = [{"keys": ["w"], "dx": 4, "repeat": 20}]
        call = ToolCall(str(n), "act", {"chunk": chunk, "reasoning": "why " * 40})
        text = f"The act plays 20 steps from tick {n}. Frame at tick {n + 20}, new."
        image = ImageInput(b"", "image/jpeg", "Decision frame:")
        text += " decision_seconds_left: 110"
        return [
            AssistantTurn("text", [call]),
            ToolResultsTurn([ToolResult(call.id, "act", text, [image])]),
        ]

    acts = range(WHOLE_ACTS + SHORT_ACTS + 2)
    history: list[Turn] = [UserTurn("Frame at tick 1")]
    history += [turn for n in acts for turn in sample(n)]
    newest = ToolResultsTurn([ToolResult("0", "act", "The act plays.")])
    told = [match_so_far(history), since_then(history[-3:-1], newest)]
    return fingerprint(
        {
            "messages": [[t.text, [i.label for i in t.images]] for t in told],
            "not_playing": NOT_PLAYING,
            "most_refused": MOST_REFUSED,
            "fresh_at_tokens": fresh_at_tokens,
            "prepare_share": PREPARE_SHARE,
            "growth": GROWTH,
            "prepare_s": PREPARE_S,
            "retry_acts": RETRY_ACTS,
        }
    )


def fresh_name(name: str, fresh_at_tokens: int) -> str:
    """The harness name of an Asynchronous game whose adapter can go on in a fresh
    conversation: ``name``. Another ``fresh_at_tokens``, 0 too, or texts edited in this
    copy, make it a custom one."""
    shown = fresh_fingerprint(fresh_at_tokens)
    return name if shown == FRESH_FINGERPRINT else custom_name(name, shown)


# ------------------------------------------------------------------ in the game


class FreshConversation:
    """Prepares a second conversation in time and lets the game go over to it."""

    def __init__(
        self, adapter: Any, config: HarnessConfig, trace: HarnessTrace
    ) -> None:
        self._adapter = adapter
        self._cfg = config
        self._trace = trace
        self._at = config.fresh_at_tokens
        #: Whether the adapter can hold two conversations.
        self.possible = isinstance(adapter, Asides)
        #: Whether this game is played this way.
        self.on = self._at > 0 and self.possible
        #: Every turn of the game, over all its conversations; the harness's own list
        #: holds the current conversation's. ``_known`` of that list are in here.
        self._history: list[Turn] = []
        self._known = 0
        self._aside: Aside | None = None
        self._told: UserTurn | None = None
        self._told_until = 0  # of the history
        self._next_try = 0  # the act from which on one may be prepared
        self._began_with = 0  # tokens, for a conversation the game went over to
        #: The newest change's line, until the first answer there gave its tokens.
        self._row: dict[str, Any] | None = None

    def step(
        self,
        store: RunStore,
        system: str,
        tools: list[ToolSpec],
        turns: list[Turn],
        acts: int,
    ) -> Usage | None:
        """Between two decisions: go over to the second conversation when it is time
        (``turns`` then holds that one's), or prepare one. Never waits. Returns the
        model calls that no act has carried yet, for the next one."""
        if not self.on:
            return None
        self._history += turns[self._known :]
        self._known = len(turns)
        self._write_row(store)
        usage = self._adapter.collect_asides()
        aside = self._aside
        if aside is not None and aside.error is not None:
            self._failed(store, aside, acts)
        elif not isinstance(turns[-1], ToolResultsTurn) or self._adapter.summing_up:
            pass  # after a missed decision, the next act comes first
        elif aside is not None:
            if aside.ready and self._adapter.context_weight >= self._at:
                usage = merge_usage(usage, self._go_over(store, aside, turns, acts))
        elif acts >= self._next_try and self._adapter.context_weight >= max(
            self._at * PREPARE_SHARE, self._began_with * GROWTH
        ):
            self._prepare(store, system, tools, acts)
        return self._priced(usage)

    def finish(self, store: RunStore) -> Usage | None:
        """At the game's end: nothing of a second conversation stays, and its calls
        that no act carried are returned."""
        self._aside = None
        self._write_row(store)
        return self._priced(self._adapter.end_asides())

    def _priced(self, usage: Usage | None) -> Usage | None:
        if usage is None or self._cfg.prices is None:
            return usage
        return self._cfg.prices.price(usage)

    def _prepare(
        self, store: RunStore, system: str, tools: list[ToolSpec], acts: int
    ) -> None:
        try:
            told = match_so_far(self._history)
            self._aside = self._adapter.prepare_aside(
                ConverseInput(system, tools, [told], timeout_s=PREPARE_S)
            )
        except Exception as err:  # noqa: BLE001 - the game goes on without it
            self._try_later(store, acts, str(err) or type(err).__name__, None)
            return
        self._told, self._told_until = told, len(self._history)
        self._trace.safely(self._trace_told, told)

    def _trace_told(self, told: UserTurn) -> None:
        self._trace.writer.emit("model_input", "prompt", text=told.text)

    def _go_over(
        self, store: RunStore, aside: Aside, turns: list[Turn], acts: int
    ) -> Usage | None:
        before = self._adapter.context_tokens
        result = self._history[-1]
        assert self._told is not None and isinstance(result, ToolResultsTurn)
        since = self._history[self._told_until :]
        # The input of the act whose result is the newest is told with the others.
        first = since_then(since[:-1], result)
        try:
            usage: Usage | None = self._adapter.take_over(aside, seen=2)
        except AdapterError:
            self._failed(store, aside, acts)
            return None
        turns[:] = [self._told, AssistantTurn("ready", []), first]
        self._known = len(turns)
        self._aside = None
        self._row = {
            "act": acts,
            "failed": False,
            "tokens_before": before,
            "tokens_after": aside.tokens,
            "prepare_s": round(aside.prepare_s, 3),
            "acts_since": sum(len(_acts(turn)) for turn in since),
        }
        report("The agent goes on in a fresh conversation (the old one was long).")
        return usage

    def _write_row(self, store: RunStore) -> None:
        """The change's line, now that an answer there gave its tokens."""
        row, self._row = self._row, None
        if row is not None:
            row["tokens_after"] = self._adapter.context_tokens or row["tokens_after"]
            self._began_with = row["tokens_after"]
            store.append_jsonl(LOG_FILE, row)

    def _failed(self, store: RunStore, aside: Aside, acts: int) -> None:
        self._aside = None
        self._try_later(store, acts, aside.error or "", aside.prepare_s)

    def _try_later(
        self, store: RunStore, acts: int, error: str, prepare_s: float | None
    ) -> None:
        self._next_try = acts + RETRY_ACTS
        row = {
            "act": acts,
            "failed": True,
            "error": error[:400],
            "tokens_before": self._adapter.context_tokens,
        }
        if prepare_s is not None:
            row["prepare_s"] = round(prepare_s, 3)
        store.append_jsonl(LOG_FILE, row)
