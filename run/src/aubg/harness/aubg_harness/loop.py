"""The loop of AUBG Harness: one conversation per match, played through tools.

It differs from the sample harness (:mod:`aubg.harness.tool_loop`) in how it plays:

* The conversation is never cut from the front: every screen stays. When it is almost
  full, the model writes a summary, and the conversation starts again with the goal, that
  summary and the last screens. The model may also do this itself (``compact``). One that
  the provider does not take whole is summed up in two halves.
* An act is sent in pieces, and stops when the health bar fell or a sudden loud sound came.
* An act that comes too late plays on the screen the game has gone on to, and its result
  says so.
* A model call that fails is tried again, for as long as the game runs.
* The model looks back at any act of the match (``frames``, ``sound``) and keeps notes.
* An act's public reasoning is the ``reason`` the model wrote with it, and nothing else.
"""

from __future__ import annotations

import io
import json
import logging
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from importlib import import_module
from typing import Any

import httpx

from aubg.act import (
    ActValidationError,
    check_system_input,
    prepare_act,
    truncate_utf8,
)
from aubg.adapters.base import (
    ENDS_GAME,
    AdapterError,
    AdapterFatal,
    ConverseInput,
    ImageInput,
    ModelTurn,
    ToolCall,
    ToolResult,
    ToolResultsTurn,
    ToolSpec,
    Turn,
    UserTurn,
)
from aubg.api import AubgError
from aubg.extra import install_hint
from aubg.harness.aubg_harness import prompt
from aubg.harness.aubg_harness.notes import Notes
from aubg.harness.loop import CONTEXT_FULL, RunSummary
from aubg.harness.tool_loop import (
    RETRY_OBSERVE_CODES,
    ZeroShotHarness,
    _Decision,
    _Ended,
)
from aubg.harness.version import REFERENCE_RULES
from aubg.harness.zero_shot import seconds_left, unknown_tool_text
from aubg.media import is_jpeg, model_image, read_picture
from aubg.progress import report
from aubg.store import RunStore
from aubg.timing import ActTiming, SessionClock
from aubg.usage import merge_usage
from aubg.wire.models import (
    TERMINAL_STATES,
    ActReply,
    ActRequest,
    AudioLayout,
    ErrorCode,
    Observation,
    ReasoningKind,
    Rules,
    StepInput,
    Usage,
)

logger = logging.getLogger(__name__)

STYLE = "aubg"
#: The conversation's size, in tokens, at which it is compacted: 90% of 272,000.
FULL_TOKENS = 244_800
#: What a picture is taken to cost before the provider has counted it.
IMAGE_TOKENS = 700
#: Seconds before a failed model call is made again; then the last one again and again.
RETRY_S = (2.0, 10.0, 30.0, 60.0)
#: The most one model call may take. A game waits less, but a late act still plays.
MODEL_TIMEOUT_S = 300.0
#: The same for the small request before a game.
TRIAL_TIMEOUT_S = 60.0
#: Answers in a row that play nothing: the game then ends as failed.
MAX_IDLE = 20
#: Tool calls in a row that play nothing, and refused acts in a row, before the model is
#: told to go on.
MAX_CALLS, MAX_REFUSED = 50, 3
#: Times in a row that a provider may refuse one request before it is changed.
MAX_NOES = 3
#: Times in a row one act may come late, or find its frame held by another act.
MAX_LATE = 30
#: How long the sound of a piece may take to fetch; without it the act just goes on.
SOUND_WAIT_S = 3.0
SUMMARY_FILE = "summary.md"
#: Loaded when a game of this harness starts, since it needs numpy and pillow, which
#: ``aubg doctor`` must not ask of everybody.
LOOK = "aubg.harness.aubg_harness.look"


def prepare(adapter: Any) -> None:
    """Before a game is requested: raise AdapterError when this harness cannot play."""
    keep_whole = getattr(adapter, "keep_whole", None)
    if not callable(keep_whole):
        raise AdapterError(
            f"the {adapter.name} adapter cannot play {prompt.HARNESS_NAME}; use openai, "
            "anthropic or gemini"
        )
    try:
        import_module(LOOK)
    except ImportError as exc:
        raise AdapterError(install_hint(prompt.OURS)) from exc
    if prompt.HARNESS_NAME == prompt.OURS and not prompt.lessons_are_ours():
        raise AdapterError(
            f"lessons.md is not the one of {prompt.OURS} version {prompt.VERSION}. To play "
            "with lessons of your own, give the harness a name of your own first: "
            "HARNESS_NAME in run/src/aubg/harness/aubg_harness/prompt.py"
        )
    keep_whole(f"aubg-{uuid.uuid4().hex}")


def trial(adapter: Any) -> None:
    """Before a game is requested: send the model one small request the way the game will
    (key, model, effort, tools and a picture), and raise AdapterError when the provider
    refuses it. A game that ends at its first request still uses one of the key's games.
    A provider that is busy or out of reach stops nothing: the game waits for it."""
    dot = io.BytesIO()
    import_module(LOOK).Image.new("RGB", (64, 64)).save(dot, "JPEG")
    asked = UserTurn(
        "This is a check before a game. Reply only OK.",
        [ImageInput(dot.getvalue(), "image/jpeg", "")],
    )
    system, tools = "You are playing a PC game.", prompt.tool_specs(REFERENCE_RULES)
    try:
        adapter.converse(ConverseInput(system, tools, [asked], TRIAL_TIMEOUT_S))
    except AdapterFatal as err:
        why = str(err).removesuffix(ENDS_GAME)
    except AdapterError as err:
        if not (err.__cause__ and _answered_no(err)):
            return
        why = str(err)
    else:
        return
    raise AdapterError(f"{why}. No game was started")


class _Refused(Exception):
    """The act, or the rest of it, is not played; says why."""


class _Unsure(Exception):
    """The answer to a piece was lost and the game has gone on: it may have played."""


@dataclass
class _Played:
    """What an act did so far."""

    steps: int = 0
    late: int = 0
    notes: list[str] = field(default_factory=list)
    pieces: list[Any] = field(default_factory=list)  # look.Piece


# ---------------------------------------------------------------- the act's input


def _whole(e: dict[str, Any], name: str, default: int, lo: int, hi: int) -> int:
    v = e.get(name, default)
    if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
        raise ValueError(f"{name} must be an integer from {lo} to {hi}")
    return v


def read_chunk(chunk: Any, rules: Rules) -> list[StepInput]:
    """The entries of an act; ValueError (ActValidationError too) says what is wrong. An
    empty chunk is right: it plays nothing."""
    if not isinstance(chunk, list):
        raise ValueError("chunk must be a list of entries")
    if len(chunk) > 200:
        raise ValueError(f"chunk has {len(chunk)} entries; at most 200")
    most = rules.steps_per_act[1]
    held_for = [e.get("repeat", 1) for e in chunk if isinstance(e, dict)]
    if sum(n for n in held_for if isinstance(n, int)) > most:
        raise ValueError(f"the act is longer than {most} steps")
    dx, dy = rules.max_dx_per_step, rules.max_dy_per_step
    entries = []
    for i, e in enumerate(chunk):
        if not isinstance(e, dict):
            raise ValueError(f"chunk[{i}]: an entry is an object")
        if extra := sorted(set(e) - set(StepInput.model_fields)):
            raise ValueError(f"chunk[{i}]: unknown field {extra[0]!r}")
        names = {}
        for name in ("keys", "buttons"):
            held = e.get(name, [])
            if not (isinstance(held, list) and all(isinstance(k, str) for k in held)):
                raise ValueError(f"chunk[{i}]: {name} is a list of names")
            names[name] = list(dict.fromkeys(held))
        if odd := [b for b in names["buttons"] if b not in rules.buttons]:
            raise ValueError(f"chunk[{i}]: unknown button {odd[0]!r}")
        try:
            entries.append(
                StepInput(
                    keys=names["keys"],
                    buttons=names["buttons"],  # type: ignore[arg-type]
                    dx=_whole(e, "dx", 0, -dx, dx),
                    dy=_whole(e, "dy", 0, -dy, dy),
                    scroll=_whole(e, "scroll", 0, -1, 1),  # type: ignore[arg-type]
                    repeat=_whole(e, "repeat", 1, 1, most),
                )
            )
        except ValueError as err:
            raise ValueError(f"chunk[{i}]: {err}") from None
    check_system_input(entries)
    if entries:  # the names of the keys
        check = ActRequest(obs_id="0", chunk=entries)
        prepare_act(check, rules, split_mouse=False, pad_to_min=True)
    return entries


def split(entries: list[StepInput], most: int) -> list[list[StepInput]]:
    """The entries in pieces of at most ``most`` steps, in order."""
    pieces: list[list[StepInput]] = []
    room = 0
    for e in entries:
        left = e.repeat
        while left:
            if not room:
                pieces.append([])
                room = most
            n = min(left, room)
            pieces[-1].append(e.model_copy(update={"repeat": n}))
            left, room = left - n, room - n
    return pieces


# ------------------------------------------------------------- the conversation


def _pictures(turn: Turn) -> list[ImageInput]:
    if isinstance(turn, UserTurn):
        return turn.images
    if isinstance(turn, ToolResultsTurn):
        return [img for r in turn.results for img in r.images]
    return []


def _screens(turn: Turn) -> list[ImageInput]:
    """The pictures of a turn that were the screen of their time, not a look back."""
    if isinstance(turn, ToolResultsTurn):
        acts = [r for r in turn.results if r.name == prompt.ACT_TOOL]
        return [img for r in acts for img in r.images]
    return _pictures(turn)


def estimate(turn: Turn) -> int:
    """About how many tokens a turn adds, before the provider has counted it."""
    if isinstance(turn, UserTurn):
        text = turn.text
    elif isinstance(turn, ToolResultsTurn):
        text = "".join(r.text for r in turn.results)
    else:
        text = turn.text + "".join(json.dumps(c.arguments) for c in turn.tool_calls)
    return IMAGE_TOKENS * len(_pictures(turn)) + len(text) // 3


def end_that_fits(turns: list[Turn], tokens: int) -> list[Turn]:
    """The end of a conversation, about ``tokens`` long at most. It does not begin with
    the results of calls that are left out."""
    sizes = [estimate(t) for t in turns]
    first = 0
    while first < len(turns) and (
        sum(sizes[first:]) > tokens or isinstance(turns[first], ToolResultsTurn)
    ):
        first += 1
    return turns[first:]


class AubgHarness(ZeroShotHarness):
    """``aubg play --harness-style aubg``."""

    harness_name = prompt.HARNESS_NAME
    style = STYLE

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        prepare(self.adapter)
        self._look = import_module(LOOK)
        self._health = self._look.Health()
        self._loud = self._look.Loud()
        self._acts: list[Any] = []  # look.Act, every act of this command
        self._goal = ""
        #: The conversation's tokens as the provider counted them, at this many turns.
        self._counted = self._counted_turns = 0
        self._answered = False  # whether the model has answered in this command
        self._idle = 0  # answers in a row that played nothing
        self._calls = 0  # tool calls in a row that played nothing
        self._refused_acts = 0  # in a row
        self._new_since_summary = True
        self._summary = ""  # the last one: it holds what is in no conversation any more
        self._screen_now = b""  # the picture of the frame that waits for an act
        self._fetch = ThreadPoolExecutor(2, thread_name_prefix="aubg-sound")

    def harness_version(self) -> str:
        return str(prompt.VERSION)

    # ------------------------------------------------------- what the model is told

    def _told(self, rules: Rules) -> tuple[str, list[ToolSpec]]:
        self._goal = prompt.goal_text(rules)
        return prompt.system_prompt(rules), prompt.tool_specs(rules)

    def _first_turn(self, store: RunStore, obs: Observation, rules: Rules) -> UserTurn:
        self._note_files = Notes(store.dir / "notes")
        text = self._goal
        if self._initial_acts:  # an earlier command played: its conversation is gone
            try:
                summary = (store.dir / SUMMARY_FILE).read_text("utf-8")
            except (OSError, ValueError):
                summary = ""
            self._summary = summary
            notes = (store.dir / "notes").is_dir()
            text += "\n\n" + prompt.resumed_text(summary, notes=notes)
        self._see(store, obs)
        return UserTurn(text, [self._screen()])

    def _see(self, store: RunStore, obs: Observation) -> tuple[float, float] | None:
        """Take the frame that waits for an act; (before, now) when the health fell."""
        data = read_picture(self.client.file, obs.image)
        store.save_bytes("obs", obs.image, data)
        self._frame_source = "jpeg" if is_jpeg(data) else "png"
        self._screen_now = data
        return self._health.read(self._look.picture(data))

    def _screen(self) -> ImageInput:
        return _image(self._screen_now)

    def _left(self, d: _Decision) -> float:
        """Seconds left to send the next act in time, with a margin kept back."""
        return super()._left(d) - self.cfg.decision_margin_s

    # ----------------------------------------------------------------- one answer

    def _play_decision(
        self,
        sid: str,
        store: RunStore,
        sc: SessionClock,
        rules: Rules,
        system: str,
        tools: list[Any],
        turns: list[Turn],
        d: _Decision,
        summary: RunSummary,
    ) -> _Decision:
        """Take one answer of the model and do what it calls. Returns the decision that
        is open then: a new one after an act, else the same."""
        if d.timing is None:
            d.timing = ActTiming(obs_received=d.at)
        report(
            "Preparing act %s.",
            len(self._acts) + 1,
            phase="Preparing the next action.",
        )
        turn = self._answer(sid, store, system, tools, turns, d, summary)
        turns.append(turn.assistant)
        self._count(turn, turns)
        self._turn_answered(turn)
        acts = len(self._acts)
        results: list[ToolResult] = []
        compacted: str | None = None
        played = False
        for call in turn.assistant.tool_calls:
            self._calls += 1
            if call.name == prompt.ACT_TOOL and played:
                # The model has not seen what the act before it came to.
                result = ToolResult(call.id, call.name, prompt.ONE_ACT)
            elif call.name == prompt.ACT_TOOL:
                result, d = self._act_call(sid, store, sc, rules, d, call, summary)
                played = bool(result.images)  # a refused act has none
            elif call.name == "compact":
                text, asked = self._compact_call(call)
                if asked and len(turn.assistant.tool_calls) > 1:
                    # The results of the other calls would be lost with the conversation.
                    text, asked = prompt.COMPACT_ALONE, None
                compacted = asked or compacted
                result = ToolResult(call.id, call.name, text)
            else:
                result = self._other_call(store, d, call, tools)
            results.append(result)
        if results:
            turns.append(ToolResultsTurn(results))
        if compacted is not None:
            self._restart(store, turns, compacted)
        if len(self._acts) > acts:
            self._idle = 0
        if not results or self._calls >= MAX_CALLS or self._refused_acts >= MAX_REFUSED:
            self._go_on(turns)
        return d

    def _go_on(self, turns: list[Turn]) -> None:
        """The model stopped, or gets nowhere: tell it to continue."""
        self._idle += 1
        if self._idle >= MAX_IDLE:
            raise AdapterFatal(
                f"the model answered {MAX_IDLE} times without playing" + ENDS_GAME
            )
        self._calls = self._refused_acts = 0
        turns.append(UserTurn(prompt.CONTINUE))

    def _answer(
        self,
        sid: str,
        store: RunStore,
        system: str,
        tools: list[Any],
        turns: list[Turn],
        d: _Decision,
        summary: RunSummary,
    ) -> ModelTurn:
        """The model's next answer. A failed call is made again until the game is over;
        a conversation that is too long is compacted first."""

        def ask(given: list[Turn], *, no_tools: bool = False) -> ModelTurn:
            return self._ask(system, tools, given, d, no_tools=no_tools)

        tries, noes, busy, compacted = 0, 0, 0, False
        while True:
            try:
                if not compacted and self._size(turns) >= FULL_TOKENS:
                    self._compact(store, ask, turns)
                    compacted = True
                answer = ask(turns)
                self._answered = True
                return answer
            except AdapterFatal:
                raise
            except AdapterError as failed:
                err = failed
            if _too_long(err) and not compacted:
                try:
                    self._compact(store, ask, turns)
                    compacted = True
                    continue
                except AdapterFatal:
                    raise
                except AdapterError as again:
                    err = again
            assert d.timing is not None
            d.timing.model_failed = True
            summary.fallbacks += 1
            self._model_failed(err)
            if _answered_no(err):
                noes += 1
                if not self._answered and not self._acts and not self._initial_acts:
                    if (
                        noes >= MAX_NOES
                    ):  # nothing has played: such a game is not counted
                        raise AdapterFatal(str(err) + ENDS_GAME) from err
                elif noes >= MAX_NOES and not compacted:
                    # Something in the conversation is not taken, too many pictures for
                    # example: go on without it, from a summary of its halves.
                    try:
                        self._compact(store, ask, turns, whole=False)
                        compacted = True
                    except AdapterFatal:
                        raise
                    except AdapterError as again:
                        # Busy, not a no: the conversation stays, and its summary is asked
                        # for again after the wait; not forever, a fault may never pass, and
                        # not after a call that ran out of time: each one takes minutes.
                        err, busy = again, busy + 1
                        if again.timed_out or busy >= MAX_NOES:
                            said = self._summary or prompt.NO_SUMMARY
                            self._restart(store, turns, said)
                            compacted = True
            store.log_act({"obs_id": d.obs.obs_id, "model_error": str(err)})
            view = self._look_at(sid)
            if view is not None and (view.ending or view.state in TERMINAL_STATES):
                raise _Ended from err
            self.client._sleep(RETRY_S[min(tries, len(RETRY_S) - 1)])
            tries += 1

    def _ask(
        self,
        system: str,
        tools: list[Any],
        turns: list[Turn],
        d: _Decision,
        *,
        no_tools: bool = False,
    ) -> ModelTurn:
        """One model call; its usage goes with the next act."""
        assert d.timing is not None
        inp = ConverseInput(system, tools, turns, MODEL_TIMEOUT_S, no_tools=no_tools)
        report("Requesting a model decision.", phase="Waiting for a model decision.")
        if d.timing.model_request is None:
            d.timing.model_request = self.clock()
        self.trace.request(inp, obs_ref=d.obs.obs_id)
        turn = self._call_tools(inp)
        d.timing.model_end = self.clock()
        d.rounds += 1
        self._lost_calls -= 1
        self._count_answer(turn.usage)
        usage = turn.usage or Usage(calls=1, model=self.adapter.model)
        if self.cfg.prices is not None:
            usage = self.cfg.prices.price(usage)
        d.usage = merge_usage(d.usage, usage)
        return turn

    # ------------------------------------------------------ the conversation's size

    def _count(self, turn: ModelTurn, turns: list[Turn]) -> None:
        u = turn.usage
        if u is not None and u.input_tokens is not None:
            self._counted = u.input_tokens + (u.output_tokens or 0)
            self._counted_turns = len(turns)

    def _size(self, turns: list[Turn]) -> int:
        """As the provider last counted it, and an estimate of what came since."""
        return self._counted + sum(estimate(t) for t in turns[self._counted_turns :])

    def _compact(
        self,
        store: RunStore,
        ask: Callable[..., ModelTurn],
        turns: list[Turn],
        *,
        whole: bool = True,
    ) -> None:
        """Ask the model for a summary of the conversation and start again from it. Not
        ``whole``: the provider has refused the conversation as it is."""
        report("The conversation is almost full; the model sums it up.")

        def sum_up(part: list[Turn]) -> str:
            """The summary, or nothing when the provider does not take this part."""
            asked = [*part, UserTurn(prompt.SUMMARY_PROMPT)]
            try:
                return ask(asked, no_tools=True).assistant.text.strip()
            except AdapterFatal:
                raise
            except AdapterError as err:
                if _too_long(err) or _answered_no(err):
                    return ""
                raise

        summary = sum_up(turns) if whole else ""
        # The later half, by what comes after the goal; the first one holds an earlier
        # summary, so what happened before is in both.
        end = end_that_fits(turns, sum(estimate(t) for t in turns[1:]) // 2)
        if not summary and 0 < len(end) < len(turns):
            early = sum_up(turns[: -len(end)]) or self._summary
            told = [UserTurn(prompt.SUMMARY_LEAD + early)] if early else []
            summary = sum_up([UserTurn(self._goal), *told, *end]) or early
        self._restart(store, turns, summary or self._summary or prompt.NO_SUMMARY)

    def _compact_call(self, call: ToolCall) -> tuple[str, str | None]:
        """The model's own compaction: what it is told, and its summary if it may."""
        summary = call.arguments.get("summary")
        if call.error or not isinstance(summary, str) or not summary.strip():
            return "refused: compact takes one argument: summary, a text", None
        if len(summary) > prompt.SUMMARY_CHARS:
            return (
                f"refused: a summary holds at most {prompt.SUMMARY_CHARS} characters; "
                f"this has {len(summary)}",
                None,
            )
        if not self._new_since_summary:
            why = "nothing has been played since the context was last compacted"
            return f"refused: {why}", None
        return "compacted", summary

    def _restart(self, store: RunStore, turns: list[Turn], summary: str) -> None:
        """The conversation starts again: the goal, the summary, the last screens."""
        summary = _whole_characters(summary)
        screens: list[ImageInput] = []
        for img in [*(i for t in turns for i in _screens(t)), self._screen()]:
            if not screens or screens[-1].data != img.data:
                screens.append(img)
        screens = screens[-prompt.KEEP_SCREENS :]
        turns[:] = [
            UserTurn(self._goal),
            UserTurn(prompt.SUMMARY_LEAD + summary),
            UserTurn(prompt.SCREENS_LEAD.format(n=len(screens)), screens),
        ]
        self._counted = self._counted_turns = 0
        self._new_since_summary = False
        if summary != prompt.NO_SUMMARY:  # for a command that resumes this game
            self._summary = summary
            store.write_atomic(SUMMARY_FILE, summary.encode())

    # ------------------------------------------------------------- the other tools

    def _other_call(
        self, store: RunStore, d: _Decision, call: ToolCall, tools: list[Any]
    ) -> ToolResult:
        """``notes``, ``frames`` and ``sound``, or a tool that is not there."""

        def result(text: str, images: list[bytes] | None = None) -> ToolResult:
            return ToolResult(
                call.id, call.name, text, [_image(i) for i in images or []]
            )

        if call.name not in ("notes", "frames", "sound"):
            return result(unknown_tool_text(call.name, tools))
        if call.error:
            return result(call.error)
        if call.name == "notes":
            said = self._note_files.call(call.arguments)[0]
            return result(said or prompt.EMPTY_NOTE)
        back = call.arguments.get("back", 0)
        try:
            if call.name == "sound":
                text, images = self._look.sound(self._acts, back, self.client.file)
            else:
                text, images = self._look.frames(
                    self._acts, back, call.arguments.get("steps"), self._picture(store)
                )
        except (AubgError, httpx.HTTPError, OSError, ValueError) as err:
            if isinstance(err, AubgError) and err.network_lost:
                raise
            text, images = f"the tool failed: {type(err).__name__}: {err}", []
        dot = "" if images or text.endswith(".") else "."
        return result(f"{text}{dot} {seconds_left(self._left(d))}", images)

    def _picture(self, store: RunStore) -> Callable[[str], bytes]:
        def read(ref: str) -> bytes:
            data = read_picture(self.client.file, ref)
            store.save_bytes("frames", ref, data)
            return data

        return read

    # --------------------------------------------------------------------- an act

    def _act_call(
        self,
        sid: str,
        store: RunStore,
        sc: SessionClock,
        rules: Rules,
        d: _Decision,
        call: ToolCall,
        summary: RunSummary,
    ) -> tuple[ToolResult, _Decision]:
        """Play an ``act`` call; its result, and the decision that is open then."""

        def refused(code: str, why: str, text: str) -> tuple[ToolResult, _Decision]:
            summary.refusals += 1
            self.trace.event("refusal", text=why)
            self._log_not_sent(store, d.obs, code, why)
            return ToolResult(call.id, call.name, text), d

        if call.error:
            return refused("bad_request", call.error, call.error)
        reason = call.arguments.get("reason")
        if not (isinstance(reason, str) and reason.strip()):
            return refused("no_reason", "no reason was given", prompt.NO_REASON)
        reason = _whole_characters(reason)
        try:
            entries = read_chunk(call.arguments.get("chunk"), rules)
        except ValueError as err:
            self._refused_acts += 1
            code, why = "bad_chunk", str(err)
            if isinstance(err, ActValidationError):
                code, why = err.code.value, err.detail
            return refused(code, why, prompt.refused_text(why))

        done = _Played()
        try:
            d = self._play_pieces(
                sid, store, sc, rules, d, entries, reason.strip(), summary, done
            )
        except _Refused as err:
            self._refused_acts += 1
            summary.refusals += 1
            text = prompt.refused_text(str(err))
            return ToolResult(call.id, call.name, text), d
        if done.pieces:
            self._acts.append(self._look.Act(done.steps, done.pieces))
            self._calls = self._refused_acts = 0
            self._new_since_summary = True
        if done.late:
            late = prompt.late_note(done.late, rules.decision_budget_s)
            done.notes.insert(0, late)
        text = prompt.act_text(done.steps, done.notes, self._left(d))
        if done.pieces and self._acts_done(summary):
            report("Ending the game.", phase="Waiting for the game to end.")
            self.client.end(sid)  # the end's usage follows once the result is in
            raise _Ended
        return ToolResult(call.id, call.name, text, [self._screen()]), d

    def _acts_done(self, summary: RunSummary) -> bool:
        return self.cfg.max_acts is not None and len(self._acts) >= self.cfg.max_acts

    def _play_pieces(
        self,
        sid: str,
        store: RunStore,
        sc: SessionClock,
        rules: Rules,
        d: _Decision,
        entries: list[StepInput],
        reason: str,
        summary: RunSummary,
        done: _Played,
    ) -> _Decision:
        """Send the act piece by piece until it is over, the player was hit or a sudden
        loud sound came. ``done`` says what was played. Returns the open decision."""
        pieces = split(entries, min(rules.steps_per_act[1], prompt.PIECE_STEPS))
        total = sum(e.repeat for e in entries)
        said = truncate_utf8(reason, rules.reasoning_max_bytes)
        for i, piece in enumerate(pieces):
            try:
                reply, d = self._send(
                    sid,
                    store,
                    sc,
                    rules,
                    d,
                    piece,
                    said if i == 0 else "",
                    summary,
                    done,
                )
            except _Unsure:
                done.notes.append(prompt.UNSURE)
                break
            except _Refused as err:
                if i == 0 and not done.late:
                    raise
                rest = "this act" if i == 0 else "the rest of this act"
                done.notes.append(f"The server refused {rest}: {err}")
                break
            done.steps += sum(e.repeat for e in piece)
            obs = d.obs
            done.pieces.append(self._piece(reply, obs))
            fired = any("0" in e.buttons for e in piece)
            if fired:
                self._loud.fired()
            fell = self._see(store, obs)
            side = self._hear(store, obs, fired or fell is not None)
            if fell:
                done.notes.append(prompt.hit_note(*fell, done.steps, total))
                break
            if side:
                done.notes.append(prompt.loud_note(side, done.steps, total))
                break
        return d

    def _piece(self, reply: ActReply, obs: Observation) -> Any:
        af = reply.act_frames
        return self._look.Piece(
            step=obs.step,
            image=obs.image,
            steps=af.steps if af else None,
            frames={f.step: f.url for f in af.frames} if af else {},
            sheet=af.sheet if af else None,
            audio=obs.audio,
            audio_layout=obs.audio_layout,
        )

    def _hear(self, store: RunStore, obs: Observation, known: bool) -> str | None:
        """The side of a sudden loud sound in the piece just played, or None. ``known``:
        the sound tells nothing new (one's own shots, a hit), and is only saved. A sound
        that cannot be fetched or read stops nothing."""
        refs = (obs.audio, obs.audio_layout)
        if not all(refs) or (known and not self.cfg.save_audio):
            return None
        try:
            tasks = [
                self._fetch.submit(self.client.file_once, ref, timeout_s=SOUND_WAIT_S)
                for ref in refs
                if ref
            ]
            files = [t.result() for t in tasks]
            if self.cfg.save_audio:
                for ref, data in zip(refs, files, strict=True):
                    store.save_bytes("obs", ref or "", data)
            if known:
                return None
            layout = AudioLayout.model_validate_json(files[1])
            side: str | None = self._loud.hear(files[0], layout)
            return side
        except (AubgError, httpx.HTTPError, httpx.InvalidURL, ValueError) as err:
            logger.info("The sound of a piece could not be read: %s", err)
            return None

    def _send(
        self,
        sid: str,
        store: RunStore,
        sc: SessionClock,
        rules: Rules,
        d: _Decision,
        piece: list[StepInput],
        reason: str,
        summary: RunSummary,
        done: _Played,
    ) -> tuple[ActReply, _Decision]:
        """Play one piece on the frame that waits, or on the next one when it comes too
        late. Raises ``_Refused`` when the server does not take it."""
        wait = min(self.cfg.observe_wait_s, rules.observation_max_wait_s)
        tries, unsure = 0, False
        while True:
            req = self._piece_request(d, rules, piece, reason)
            assert d.timing is not None
            d.timing.act_sent = self.clock()
            report(
                "Sending act %s; waiting for the act reply.",
                len(self._acts) + 1,
                phase="Waiting for the act reply.",
            )
            try:
                reply = self._send_paused(sid, req, d.timing.record(sc))
                break
            except AubgError as err:
                d.timing.reply = self.clock()
                store.log_act(
                    {
                        "obs_id": d.obs.obs_id,
                        "error": err.code,
                        "detail": err.detail,
                        "timing": d.timing.record(sc),
                    }
                )
                self._not_taken(sid, store, d, summary, err)
                self._note_stale(err.code)
                if err.status in (400, 422):
                    self._log_refused(store, d)
                    raise _Refused(err.detail or err.code or "refused") from err
                if err.maybe_played or err.sent_before:
                    # An earlier try may have carried these counts already.
                    self._log_refused(store, d)
                unsure = unsure or err.maybe_played or err.sent_before
                obs = self._await_frame(sid, wait)
                tries += 1
                if tries > MAX_LATE:
                    raise
                if obs.obs_id == d.obs.obs_id:  # not late: the server holds this frame
                    self.client._sleep(RETRY_S[0])
                    continue
                # The timing keeps the arrival of the frame the model answered.
                d.obs, d.at = obs, self.clock()
                self._see(store, obs)  # a hit while the game went on is not the act's
                if unsure:
                    self._acts_in_doubt += 1  # the game may have one act more
                    raise _Unsure from err  # sent again, it could play twice
                done.late += 1
                summary.missed += 1
        d.timing.reply = self.clock()
        self._note_stale(None)
        summary.acts += 1
        kept = req if d.usage is not None else req.model_copy(update={"usage": None})
        self._log_zero_shot(store, d, kept, reply, sc)
        if reply.done:
            self._save_last_act(store, reply)
            raise _Ended(drain=False)
        obs = reply.next_observation() or self._await_frame(
            sid, wait, after=d.obs.obs_id
        )
        at = d.timing.reply
        return reply, _Decision(obs, at, timing=ActTiming(obs_received=at))

    def _piece_request(
        self, d: _Decision, rules: Rules, piece: list[StepInput], reason: str
    ) -> ActRequest:
        usage = d.usage
        if usage is None:  # every model call has been reported: this act cost none
            usage = Usage(calls=0)
        elif self.cfg.prices is not None:
            usage = self.cfg.prices.price(usage)
        req = ActRequest(
            obs_id=d.obs.obs_id,
            reasoning=reason,
            chunk=piece,
            reasoning_kind=ReasoningKind.self_report if reason else None,
            usage=usage,
        )
        return prepare_act(req, rules, split_mouse=False, pad_to_min=True)

    def _not_taken(
        self,
        sid: str,
        store: RunStore,
        d: _Decision,
        summary: RunSummary,
        err: AubgError,
    ) -> None:
        """Raise when an act's error ends the game or this command; return when the act
        was late or refused, and the game goes on."""
        if err.status == 409 and err.code == ErrorCode.not_playing:
            if err.maybe_played or err.sent_before:  # it may have ended the game
                self._usage_after_loss(store, d, summary, self._look_at(sid), err)
            raise _Ended from err
        if err.code in RETRY_OBSERVE_CODES or err.status in (400, 409, 422):
            return
        view = None if err.network_lost else self._look_at(sid)
        if err.foreign or err.status == 0 or err.status >= 500:
            self._usage_after_loss(store, d, summary, view, err)
        if view is not None and view.state in TERMINAL_STATES:
            raise _Ended from err
        raise err


def _whole_characters(text: str) -> str:
    """``text`` without halves of a character (lone surrogates), which nothing can send."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _answered_no(err: AdapterError) -> bool:
    """Whether the provider or its safeguards answered this request with a no, which the
    same request would get again; not a lost line, a rate limit or a call out of time."""
    if err.limited or err.timed_out:
        return False
    return err.__cause__ is None or _status(err) in (400, 413, 422)


def _status(err: AdapterError) -> Any:
    """The provider's HTTP status, when the error has one."""
    cause = err.__cause__
    return getattr(cause, "status_code", None) or getattr(cause, "code", None)


def _too_long(err: AdapterError) -> bool:
    """Whether the provider said that the conversation is too long, in tokens or (413) in
    bytes."""
    return _status(err) == 413 or bool(CONTEXT_FULL.search(str(err)))


def _image(data: bytes) -> ImageInput:
    body, mime = model_image(data)
    return ImageInput(body, mime, "")
