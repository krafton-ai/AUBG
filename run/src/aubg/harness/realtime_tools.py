"""Real-time tool loop: the zero-shot harness's tools on a game that never
waits, for adapters that play through tools only.

The agent CLI adapters (``codex``, ``codex-lean``, ``claude-code``,
``antigravity``) keep one agent session per game and play through tools
(``converse``); they do not implement ``decide``, which the real-time harness
(:mod:`aubg.harness.realtime`) calls. ``aubg play --setting realtime`` plays
them with this loop: the zero-shot prompt in its real-time wording and the same
tools (:mod:`aubg.harness.zero_shot`, ``realtime=True``), over the same
stream, start-up and ending as the real-time harness.

* The game never waits for the agent. The stream reader keeps answering pings
  and keeps the newest frame while the agent thinks. With ``step_frames="all"``
  the ``frames`` tool reads the last act's intermediate frames from the stream.
* The agent gets the newest frame in the first message and in a new message
  after a turn without an act or a failed turn. Every frame text names its
  tick and how long ago it arrived.
* An ``act`` call is checked locally and sent at once, its ``seen_tick`` the
  tick of the frame the agent was shown last; the chunk carries its own steps
  (padded to ``steps_per_act``'s floor). Its result waits for the server's
  answer (at most ``realtime_ack_wait_s``) and then, under ``action_end``, for
  the frame of the tick the chunk ends on (``replace``: any newer frame), and
  carries that frame.
* A refused act (locally or by the server) plays nothing; its result says why
  and carries the newest frame (``act_in_flight``: the frame of the tick it
  names). As on the paused track (:mod:`aubg.harness.tool_loop`), the decision
  stays open only while time and refusals remain. Later calls in the same
  turn get the ended result once either limit is reached, even if time ran
  out waiting for the refusal. After ``max_refusals`` refusals the decision is
  missed: nothing more is sent, its ``no_act`` row says ``refused_out``, and
  the newest frame starts a new decision. A refusal counts in ``refusals``,
  never in ``fallbacks``. Only acknowledged acts count toward ``max_acts`` or
  reset the miss count. A refusal after the result goes on the next message.
* One decision has one budget, ``realtime_turn_timeout_s`` (110 s, the paused
  track's ``decision_budget_s``), across all of its model calls: the first
  call sets its deadline, each later call (including a retry) gets only
  what is left as its timeout, and with ``step_frames="all"`` each new message
  or tool result is stamped with the falling ``decision_seconds_left``. A
  decision that runs out of it (the adapter stops the call at the deadline,
  its turn comes back after it, or none is left before the next call) is
  missed: nothing is sent, a late act or frames call is not carried out, its
  ``no_act`` row says ``expired``, and the newest frame starts a new decision.
* When a model call fails before the deadline, the game keeps moving. Retry
  on the newest frame within the same budget. Wait 0.5 s, doubling to 5 s
  across consecutive failures, less the call time and capped at the deadline.
  Each failure gets a ``failed_call`` row. The decision adds one to ``fallbacks``
  even if a retry plays. If it expires, its single ``no_act`` row also says
  ``failed``. Persistent failures cost one miss per budget, as on paused.
* A turn without an act ends the decision immediately. The next decision
  starts on the newest frame because the game never waits. On paused the
  next frame comes when the server moves on.
* Missed decisions are counted as the paused server counts them: a turn without
  an act, an ``expired`` and a ``refused_out`` decision each add one, and a
  played act starts the count again (a refused act or a call still
  running adds nothing). After more than ``rules.max_misses_in_row`` in a row
  the game is ended ``agent_timeout``, as on the paused track: the stream's end
  names the reason (``POST /end`` when the stream is gone), since a game that
  never waits sees acts, not decisions.
* The agent cannot play on (:class:`~aubg.adapters.base.AdapterFatal`: its CLI
  exited with no restart left, or its setup cannot play): the game is ended as
  failed, as on the paused track (:mod:`aubg.harness.tool_loop`).
* The agent's turn runs in a thread of its own, so the game's end is seen at
  once even while the agent still thinks; ``aubg play`` then closes the
  adapter, which stops the agent.
* Each act's ``acts.jsonl`` row has its timing on the session clock: when its
  frame arrived (``obs_received_s``), when the agent was given it
  (``model_request_s``), when the act call came (``model_end_s``; ``model_s``
  is the agent's time) and when it was sent (``act_sent_s``); the server's ack
  row names its ``delay_ms``. Calls in a decision go with its act. Calls no
  act carried go with the end once the result is in.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any, TypeVar

from aubg.act import ActValidationError, prepare_act
from aubg.adapters.base import (
    Adapter,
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
from aubg.api import AubgClient
from aubg.harness import zero_shot as zs
from aubg.harness.crash import run_guarded
from aubg.harness.fresh import FreshConversation, fresh_name
from aubg.harness.loop import (
    HarnessConfig,
    RunSummary,
)
from aubg.harness.notes import NotesFile
from aubg.harness.realtime import (
    _CHECK_OBS_ID,
    FAILED_CALL_BACKOFF_S,
    AsyncSleep,
    RealtimeHarness,
)
from aubg.harness.tool_loop import (
    act_reasoning,
    delivery_row,
    frames_result,
    trim_images,
)
from aubg.network import env_setting
from aubg.progress import report
from aubg.realtime import (
    Connector,
    Frame,
    RealtimeClient,
    StreamError,
    _ModelCall,
    _require_websockets,
)
from aubg.store import RunStore
from aubg.timing import ActTiming, SessionClock, usage_tokens
from aubg.usage import merge_usage
from aubg.wire.clock import live_tick_hz
from aubg.wire.models import (
    ActRequest,
    ReasoningKind,
    Rules,
    SessionState,
    SessionView,
    Setting,
    StepInput,
    Usage,
)
from aubg.wire.stream import StreamAct, StreamActAck, StreamActRefused

T = TypeVar("T")

#: The agent gets the rules while the session waits for its match, in a turn of their
#: own (``read_rules`` of :class:`aubg.adapters.base.Adapter`), and decides its first
#: act on the first frame. ``0``: rules and first frame come together, once the match
#: plays, as up to harness 11. The same for every player of a match, please.
RULES_EARLY_ENV = "AUBG_RULES_EARLY"
#: What the harness version says when it is switched off.
RULES_LATE_FLAG = "late"
#: The game's record of that turn: its seconds and, where the agent's program gives
#: them, its tokens, its answer and the tools it was refused.
RULES_EARLY_FILE = "rules_early.json"


@dataclass
class _Look:
    """The frame the agent was shown last, and what its next act carries."""

    frame: Frame
    timing: ActTiming
    rounds: int = 0
    usage: Usage | None = None
    summaries: list[str] = field(default_factory=list)
    #: When this decision's budget runs out (the clock's time): set by its
    #: first model call, shared by every later call of the same decision.
    deadline: float | None = None
    #: Refused act calls in this decision (locally or by the server); at
    #: ``max_refusals`` the decision is missed, as on the paused track.
    refusals: int = 0
    #: At least one model call failed before this decision's deadline.
    failed: bool = False
    observed: _ModelCall | None = None

    def no_act_row(self) -> dict[str, Any]:
        row: dict[str, Any] = {
            "type": "no_act",
            "seen_tick": self.frame.tick,
            "rounds": self.rounds,
        }
        if self.failed:
            row["failed"] = True
        return row


class _GameOver(Exception):
    """The game ended (or is ending) while the loop waited."""


class RealtimeToolHarness(RealtimeHarness):
    """``aubg play --setting realtime`` for an adapter that plays through tools
    only (``plays_decide = False`` and ``converse``)."""

    style = "realtime-tools"
    keeps_notes = False  # the memory is the conversation
    supports_sound_files = True

    def __init__(
        self,
        client: AubgClient,
        adapter: Adapter,
        config: HarnessConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: AsyncSleep = asyncio.sleep,
        connect: Connector | None = None,
    ) -> None:
        super().__init__(
            client, adapter, config, clock=clock, sleep=sleep, connect=connect
        )
        #: ``action_end``: the latest tick a chunk plays until, as far as known,
        #: and the act sent last with its steps (a late ack corrects the first).
        self._playing_until = 0
        self._sent: tuple[StreamAct, int] | None = None
        self._action_end = False
        self._act_frames: dict[int, Frame] | None = None
        #: An agent turn is running in its thread (the game may have ended).
        self._agent_busy = False
        self._late_refusals: list[str] = []
        self._fresh = FreshConversation(adapter, config, self.trace)
        can = callable(getattr(adapter, "read_rules", None))
        self._rules_early = can and env_setting(RULES_EARLY_ENV) != "0"
        self._rules_late = can and not self._rules_early
        #: The thread that gives the agent the rules early, what went wrong in
        #: it, and the rules it was given.
        self._early: threading.Thread | None = None
        self._early_error: Exception | None = None
        self._early_system: str | None = None

    def settings(self) -> zs.ZeroShotSettings:
        return zs.ZeroShotSettings(
            frames_tool=self.cfg.step_frames == "all",
            send_audio=self._audio_on(),
            sound_files=self._sound_files_on(),
            pcm_chunks=self.cfg.send_audio is True,
            keep_image_messages=self.cfg.keep_image_messages,
            decision_margin_s=self.cfg.decision_margin_s,
            max_refusals=self.cfg.max_refusals,
            realtime=True,
            wrapper=str(getattr(self.adapter, "harness_wrapper", "") or "")
            + (f"-{RULES_LATE_FLAG}" if self._rules_late else ""),
            turn_budget_s=(
                0.0
                if self.cfg.realtime_turn_timeout_s == zs.REALTIME_TURN_BUDGET_S
                else self.cfg.realtime_turn_timeout_s
            ),
        )

    def harness_version(self) -> str:
        """Include the frames flag whenever the agent can open earlier steps."""
        name = zs.harness_version(self.settings())
        if not self._fresh.possible:
            return name
        return fresh_name(name, self.cfg.fresh_at_tokens)

    # ------------------------------------------------------------- helpers

    def _over(self, rtc: RealtimeClient) -> bool:
        return rtc.done or rtc.ended is not None or self._ending_refused(rtc)

    async def _frame_after(self, rtc: RealtimeClient, after: int | None) -> Frame:
        """The newest frame after tick ``after``, and under ``action_end`` not
        before the playing chunk's end; raises _GameOver when the game ends (or
        after ``max_idle_polls`` empty waits)."""
        idle = 0
        while True:
            if self._action_end and self._sent is not None:
                # An ack that came after its wait names the real end (checked
                # again at every frame, as the real-time harness does).
                end = self._end_tick(rtc, *self._sent) or 0
                self._playing_until = max(self._playing_until, end)
            if self._playing_until:
                floor = self._playing_until - 1
                after = floor if after is None else max(after, floor)
            if self._over(rtc):
                raise _GameOver
            frame = await rtc.wait_frame(
                after_tick=after, timeout_s=self.cfg.realtime_frame_wait_s
            )
            if frame is not None:
                if self._action_end and self._sent is not None:
                    end = self._end_tick(rtc, *self._sent) or 0
                    if frame.tick < end:
                        continue  # mid-chunk after all: wait for its end
                return frame
            if self._over(rtc):
                raise _GameOver
            phase = (
                "Waiting for the first frame."
                if after is None
                else "Waiting for the next frame."
            )
            report(phase, phase=phase)
            idle += 1
            limit = self.cfg.max_idle_polls
            if limit is not None and idle >= limit:
                raise TimeoutError("gave up waiting for a frame")

    def _frame_text(self, rules: Rules, frame: Frame, head: str = "") -> str:
        tick_hz = live_tick_hz(rules.realtime)
        age_ms = (self.clock() - frame.received_at) * 1000.0
        return zs.realtime_frame_text(frame.tick, tick_hz, age_ms, head)

    def _look(self, frame: Frame) -> _Look:
        return _Look(frame, ActTiming(obs_received=frame.received_at))

    async def _in_thread(self, rtc: RealtimeClient, fn: Callable[[], T]) -> T:
        """``fn()`` in a daemon thread of its own; raises _GameOver as soon as
        the stream ends, without waiting for ``fn`` (the adapter's ``close``
        stops it)."""
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[T] = loop.create_future()

        def settle(ok: bool, value: Any) -> None:
            if fut.done():
                return
            if ok:
                fut.set_result(value)
            else:
                fut.set_exception(value)

        def work() -> None:
            try:
                result: Any = fn()
                ok = True
            except BaseException as exc:  # handed to the loop, raised there
                result, ok = exc, False
            self._agent_busy = False
            try:
                loop.call_soon_threadsafe(settle, ok, result)
            except RuntimeError:  # the loop closed: the game is over
                pass

        self._agent_busy = True
        threading.Thread(target=work, name="aubg-agent-turn", daemon=True).start()
        done = asyncio.ensure_future(rtc.wait_done())
        try:
            await asyncio.wait({fut, done}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            done.cancel()
            over = fut.cancel()  # False when the turn has ended
            if not over:
                fut.exception()  # read here: a stop leaves nobody else to read it
        if over:
            raise _GameOver
        return fut.result()

    def _while_waiting(self, view: SessionView) -> None:
        """Give the agent the rules as soon as its match is being set up, in a
        thread of its own; the first decision waits for it (:meth:`_rules_read`).
        A resumed game plays already: its first message brings the rules."""
        if (
            not self._rules_early
            or self._early is not None
            or self.cfg.session_id
            or view.ending
            or view.state != SessionState.starting
            or view.setting != Setting.realtime
            or view.rules.realtime is None
        ):
            return
        settings = self.settings()
        system = zs.system_prompt(view.rules, settings)
        inp = ConverseInput(
            system,
            zs.tool_specs(view.rules, settings),
            [],
            timeout_s=self.cfg.realtime_turn_timeout_s,
        )

        def work() -> None:
            t0 = self.clock()
            try:
                own = self.adapter.read_rules(inp)  # type: ignore[attr-defined]
                took = self.clock() - t0
                report("The agent read the rules in %.0f s.", took)
            except Exception as err:  # raised or reported at the first decision
                self._early_error = err
                return
            # The turn on its own. Its tokens stand in the first act's too.
            record: dict[str, Any] = {
                "seconds": round(took, 3),
                "tokens_also_in": "the first act",
            }
            try:
                self._store(view.session_id).write_json(
                    RULES_EARLY_FILE, {**record, **(own or {})}
                )
            except OSError as err:  # a record, not the game
                report("%s was not written: %s", RULES_EARLY_FILE, err)

        report("Giving the agent the rules while the match is set up.")
        self._early_system = system
        self._early = threading.Thread(target=work, name="aubg-rules", daemon=True)
        self._early.start()

    def _rules_read(self, inp: ConverseInput) -> ConverseInput:
        """Wait for the turn that gives the rules early, at most this decision's
        time: the agent takes one turn at a time. When that turn failed, the
        first message brings the rules, as without it. What is left of the
        decision's time goes on."""
        if self._early is None:
            return inp
        t0 = self.clock()
        self._early.join(inp.timeout_s)
        if self._early.is_alive():
            raise AdapterError("the agent still reads the rules")
        err, self._early, self._early_error = self._early_error, None, None
        if isinstance(err, AdapterFatal) or not isinstance(err, AdapterError | None):
            raise err  # the agent cannot play on, or a fault of the client's own
        if err is not None:
            report("The rules come with the first frame: %s", err)
        return replace(inp, timeout_s=max(inp.timeout_s - (self.clock() - t0), 0.0))

    def _converse(self, inp: ConverseInput) -> ModelTurn | None:
        """One agent turn; None when it failed (each distinct error text is
        reported once per game, as the other harnesses do)."""
        try:
            return self._call_tools(self._rules_read(inp))
        except AdapterFatal:
            raise  # the agent cannot play on: _play ends the game
        except AdapterError as err:
            self._model_failed(err)
            return None

    def _act_request(
        self, look: _Look, call: ToolCall, rules: Rules, kind_hint: ReasoningKind
    ) -> ActRequest:
        """The act for ``call`` (the zero-shot checks); raises
        ActValidationError or ValueError."""
        if call.error:
            raise ValueError(call.error)
        chunk = call.arguments.get("chunk")
        if not isinstance(chunk, list):
            raise ValueError("chunk must be a list of entries")
        reasoning, kind = act_reasoning(look.summaries, call, rules)
        if kind is ReasoningKind.summary:
            kind = kind_hint
        usage = look.usage
        if usage is not None and self.cfg.prices is not None:
            usage = self.cfg.prices.price(usage)
        req = ActRequest(
            obs_id=_CHECK_OBS_ID,
            reasoning=reasoning,
            chunk=[StepInput.model_validate(e) for e in chunk],
            reasoning_kind=kind,
            usage=usage,
        )
        return prepare_act(req, rules, split_mouse=False, pad_to_min=True)

    # ------------------------------------------------------------------ play

    async def _play(
        self,
        rtc: RealtimeClient,
        rules: Rules,
        store: RunStore,
        notes: NotesFile,
        summary: RunSummary,
    ) -> None:
        self._action_end = (
            rules.realtime is not None and rules.realtime.act_rule == "action_end"
        )
        settings = self.settings()
        system = zs.system_prompt(rules, settings)
        tools = zs.tool_specs(rules, settings)
        if self._early_system not in (None, system):
            summary.errors.append("the rules changed after the agent had read them")
        sc = self._sc or SessionClock(self.clock)
        turns: list[Turn] = []
        try:
            frame = await self._frame_after(rtc, None)
            report("First frame received.", phase="Preparing the next action.")
            look = self._look(frame)
            images = self._frame_images(frame)
            audio, sound_text = self._realtime_sound(rtc, rules, frame)
            turns.append(
                UserTurn(
                    self._frame_text(rules, frame) + sound_text, images, audio_wav=audio
                )
            )
            await self._turns(
                rtc, rules, store, sc, system, tools, turns, look, summary
            )
        except _GameOver:
            pass
        except AdapterFatal as err:
            # No turn can play any more: end the game as failed rather than
            # send turns that can only fail until it times out.
            if await self._left_open(rtc, err, summary):
                return
            summary.errors.append(str(err))
            summary.agent_failed = True
            report("%s.", err, phase="Waiting for the game to end.")
            if not self._over(rtc):
                try:
                    await rtc.end()
                except StreamError:
                    await asyncio.to_thread(self.client.end, rtc.session_id)
                self._end_requested = True
        except TimeoutError as err:
            summary.errors.append(str(err))

    async def _turns(
        self,
        rtc: RealtimeClient,
        rules: Rules,
        store: RunStore,
        sc: SessionClock,
        system: str,
        tools: list[ToolSpec],
        turns: list[Turn],
        look: _Look,
        summary: RunSummary,
    ) -> None:
        """Agent turns until the game ends (raises _GameOver)."""
        backoff = FAILED_CALL_BACKOFF_S[0]
        try:
            while True:
                await self._check_receipts(rtc, summary)
                if look.refusals >= self.cfg.max_refusals:
                    # Refused max_refusals times, as on the paused track: a
                    # missed decision, then the newest frame in a new message.
                    look = await self._expired(
                        rtc, rules, store, turns, look, summary, refused_out=True
                    )
                    continue
                if look.deadline is None:  # between two decisions
                    used = self._fresh.step(store, system, tools, turns, summary.acts)
                    look.usage = merge_usage(look.usage, used)
                # One budget per decision, as on the paused clock: its first
                # model call sets the deadline, and every later call of the
                # same decision gets only what is left.
                t0 = self.clock()
                if look.deadline is None:
                    look.deadline = t0 + self.cfg.realtime_turn_timeout_s
                budget = look.deadline - t0
                if budget <= 0:
                    # Out of time before the next call: a missed decision,
                    # nothing sent, then the newest frame in a new message.
                    look = await self._expired(rtc, rules, store, turns, look, summary)
                    continue
                if self._late_refusals:
                    last = turns[-1]
                    message = (
                        last.results[-1] if isinstance(last, ToolResultsTurn) else last
                    )
                    message.text += " " + " ".join(self._late_refusals)
                    self._late_refusals.clear()
                if self.cfg.step_frames == "all":
                    # Stamp only the new turn, never its history.
                    last = turns[-1]
                    left = zs.seconds_left(budget)
                    if isinstance(last, UserTurn):
                        last.text += f" {left}"
                    elif isinstance(last, ToolResultsTurn):
                        for result in last.results:
                            result.text += f" {left}"
                trim_images(turns, self.cfg.keep_image_messages)
                inp = ConverseInput(system, tools, turns, timeout_s=budget)
                if look.timing.model_request is None:
                    look.timing.model_request = t0
                report(
                    "Requesting a model decision.",
                    phase="Waiting for a model decision.",
                )
                self.trace.request(inp, frame_tick=look.frame.tick)
                look.observed = rtc._begin_call(look.frame)
                turn = await self._in_thread(rtc, partial(self._converse, inp))
                if look.observed is not None and turn is not None:
                    look.observed.response = rtc._clock()
                if turn is not None:
                    # Counted before the end check: a turn that completes as
                    # the game ends is still used (and logged as unsent).
                    self._lost_calls -= 1
                    self._count_answer(turn.usage)
                    usage = turn.usage or Usage(calls=1, model=self.adapter.model)
                    if self.cfg.prices is not None:
                        usage = self.cfg.prices.price(usage)
                    look.usage = merge_usage(look.usage, usage)
                await self._check_receipts(rtc, summary)
                if self._over(rtc):
                    raise _GameOver
                if self.clock() >= look.deadline:
                    # The decision's deadline passed: the adapter stopped the
                    # call there, or its turn came back late. Either way a
                    # missed decision, not a failed call (no backoff); a late
                    # turn's act or frames call is not carried out.
                    look = await self._expired(rtc, rules, store, turns, look, summary)
                    continue
                if turn is None:
                    if not look.failed:
                        look.failed = True
                        summary.fallbacks += 1
                    store.log_act({"type": "failed_call", "seen_tick": look.frame.tick})
                    # Earlier calls of this decision stay with it: they ride
                    # its act if a retry plays, or go with the end if it is
                    # missed (_missed) or the game ends first (finally).
                    # The call itself counts toward both waits. Let the outer
                    # loop expire this decision if the back-off uses its budget.
                    wait = min(t0 + backoff, look.deadline) - self.clock()
                    if wait > 0:
                        report(
                            "Model call failed; waiting %.1f s, then for a frame.",
                            wait,
                            phase="Waiting for the next frame.",
                        )
                        await self._sleep(wait)
                    backoff = min(backoff * 2, FAILED_CALL_BACKOFF_S[1])
                    if self.clock() < look.deadline:
                        look = await self._new_message(
                            rtc, rules, turns, look, zs.REALTIME_FAILED, retry=True
                        )
                    continue
                backoff = FAILED_CALL_BACKOFF_S[0]
                look.timing.model_end = self.clock()
                look.timing.first_token_s = turn.first_token_s
                look.timing.retries = turn.retries
                look.rounds += 1
                if turn.reasoning and self.cfg.provider_reasoning:
                    look.summaries.append(turn.reasoning)
                turns.append(turn.assistant)
                self._turn_answered(turn)
                if not turn.assistant.tool_calls:
                    store.log_act(look.no_act_row())
                    await self._missed(rtc, rules, store, look, summary)
                    report(
                        "No act in this turn; waiting for a frame.",
                        phase="Waiting for the next frame.",
                    )
                    look = await self._new_message(
                        rtc, rules, turns, look, zs.REALTIME_NO_ACT
                    )
                    continue
                look = await self._calls(
                    rtc, rules, store, sc, tools, turns, look, turn, summary
                )
        finally:
            if self._fresh.on:
                used = await asyncio.to_thread(self._fresh.finish, store)
                look.usage = merge_usage(look.usage, used)
            await self._late_usage(look)
            self._log_unsent(store, look)

    async def _expired(
        self,
        rtc: RealtimeClient,
        rules: Rules,
        store: RunStore,
        turns: list[Turn],
        look: _Look,
        summary: RunSummary,
        *,
        refused_out: bool = False,
    ) -> _Look:
        """The decision ran out of its budget (or, with ``refused_out``, of
        its refusals): count it missed, log it, and show the newest frame in a
        new message (a new decision)."""
        row = look.no_act_row()
        if refused_out:
            row["refused_out"] = look.refusals
        else:
            row["expired"] = True
        store.log_act(row)
        await self._missed(rtc, rules, store, look, summary)
        report(
            "The decision's acts were refused %s times; waiting for a frame."
            % look.refusals
            if refused_out
            else "The decision ran out of time; waiting for a frame.",
            phase="Waiting for the next frame.",
        )
        head = zs.REALTIME_REFUSED_OUT if refused_out else zs.REALTIME_FAILED
        return await self._new_message(rtc, rules, turns, look, head)

    async def _missed(
        self,
        rtc: RealtimeClient,
        rules: Rules,
        store: RunStore,
        look: _Look,
        summary: RunSummary,
    ) -> None:
        """Count one missed decision. The one past ``rules.max_misses_in_row``
        in a row ends the game ``agent_timeout``, as the paused server ends it,
        and raises _GameOver."""
        self._log_unsent(store, look)
        if await self._count_miss(rtc, rules, summary):
            raise _GameOver

    async def _new_message(
        self,
        rtc: RealtimeClient,
        rules: Rules,
        turns: list[Turn],
        look: _Look,
        head: str,
        *,
        retry: bool = False,
    ) -> _Look:
        """The newest frame as a new message (after a turn that sent nothing)."""
        frame = await self._frame_after(rtc, look.frame.tick)
        if retry and self._decision_over(look):
            # The frame arrived too late. Let _expired show it once.
            return look
        audio, sound_text = self._realtime_sound(rtc, rules, frame)
        turns.append(
            UserTurn(
                self._frame_text(rules, frame, head) + sound_text,
                self._frame_images(frame),
                audio_wav=audio,
            )
        )
        if retry:
            # Refresh the observation and its timing, keeping the decision's
            # deadline, refusal count and history across model calls.
            look.frame = frame
            look.timing = ActTiming(obs_received=frame.received_at)
            return look
        return self._look(frame)

    def _decision_over(self, look: _Look) -> bool:
        return look.refusals >= self.cfg.max_refusals or (
            look.deadline is not None and self.clock() >= look.deadline
        )

    async def _calls(
        self,
        rtc: RealtimeClient,
        rules: Rules,
        store: RunStore,
        sc: SessionClock,
        tools: list[ToolSpec],
        turns: list[Turn],
        look: _Look,
        turn: ModelTurn,
        summary: RunSummary,
    ) -> _Look:
        """Answer a turn's tool calls; the first ``act`` call played ends the
        look. A refused act keeps it open (its frame the newest one shown), and
        the turn's next call is still tried, as on the paused track, until the
        decision runs out of time or refusals."""
        results: list[ToolResult] = []
        nxt: Frame | None = None
        frames_on = self.cfg.step_frames == "all"
        for call in turn.assistant.tool_calls:
            if nxt is not None or self._decision_over(look):
                results.append(
                    ToolResult(call.id, call.name, zs.ALREADY_ENDED, is_error=True)
                )
                continue
            if call.name == zs.FRAMES_TOOL and frames_on:
                results.append(
                    frames_result(
                        call,
                        self._act_frames,
                        lambda frame: frame.data,
                        describe=partial(self._frame_text, rules),
                        resumed=self.cfg.session_id is not None,
                    )
                )
                continue
            if call.name != zs.ACT_TOOL:
                text = zs.unknown_tool_text(call.name, tools)
                results.append(ToolResult(call.id, call.name, text, is_error=True))
                continue
            # Allow a full chunk plus another chunk of slack for late receipts.
            limit = 2 * rules.steps_per_act[1] if frames_on else 0
            with rtc.capture_frames(limit) as frames:
                result, frame, refused = await self._act(
                    rtc, rules, store, sc, look, call, turn, summary, frames
                )
            results.append(result)
            if refused:
                # The decision stays open; its next act is decided on the
                # frame this result showed.
                look.frame = frame
            else:
                nxt = frame
        turns.append(ToolResultsTurn(results))
        if nxt is None:
            return look
        self._log_unsent(store, look)  # any calls left after a failed send
        return self._look(nxt)

    def _refused_text(self, look: _Look, code: str, detail: str) -> str:
        """A refusal's tool result. The one that ends the decision (its
        ``max_refusals``-th, or with the decision's time spent) says so, as on
        the paused track (harness 10)."""
        return zs.realtime_refused_text(code, detail, ended=self._decision_over(look))

    async def _act(
        self,
        rtc: RealtimeClient,
        rules: Rules,
        store: RunStore,
        sc: SessionClock,
        look: _Look,
        call: ToolCall,
        turn: ModelTurn,
        summary: RunSummary,
        frames: Iterable[Frame],
    ) -> tuple[ToolResult, Frame, bool]:
        """Send one act call at once; its result, the frame it carries and
        whether it was refused (the decision stays open)."""
        try:
            req = self._act_request(look, call, rules, turn.reasoning_kind)
        except (ActValidationError, ValueError) as err:
            # Refused locally: nothing sent. A refusal of the decision, as on
            # the paused track; server refusals are counted from the acks.
            look.refusals += 1
            self._local_refusals += 1
            if isinstance(err, ActValidationError):
                code, detail = err.code.value, err.detail
            else:  # pydantic ValidationError is a ValueError
                code, detail = "bad_chunk", str(err).splitlines()[0]
            store.log_act(
                {
                    "type": "no_act",
                    "seen_tick": look.frame.tick,
                    "refused": f"{code}: {detail}",
                }
            )
            frame = await self._frame_after(rtc, look.frame.tick)
            text = self._refused_text(look, code, detail)
            return (
                self._call_result(rtc, rules, call, text, frame, error=True),
                frame,
                True,
            )

        look.timing.act_sent = self.clock()
        extra: dict[str, Any] = {
            "timing": look.timing.record(sc),
            "rounds": look.rounds,
        }
        tokens = usage_tokens(req.usage)
        if tokens:
            extra["tokens"] = tokens
        sent_tick = max(rtc.tick or 0, look.frame.tick)
        report("Sending act %s.", summary.acts + 1, phase="Sending the next act.")
        try:
            act = await rtc.send_act(
                req.chunk,
                req.reasoning,
                seen_tick=look.frame.tick,
                reasoning_kind=req.reasoning_kind,
                usage=req.usage,
                log_extra=extra,
            )
            if look.observed is not None:
                look.observed.act_ids.append(act.act_id)
        except StreamError as err:
            if err.code == "not_playing":
                self._ending = True
                raise _GameOver from err
            summary.errors.append(f"act not sent: {err.code}")
            frame = await self._frame_after(rtc, look.frame.tick)
            text = zs.realtime_not_sent_text(err.code)
            result = self._call_result(rtc, rules, call, text, frame, error=True)
            return result, frame, False
        if req.usage is not None:
            self.ledger.add(act.act_id, req.usage)
            store.log_usage(
                {
                    "act_id": act.act_id,
                    "model_wall_s": extra["timing"].get("model_s"),
                    **req.usage.model_dump(exclude_none=True),
                }
            )
        look.usage = None  # sent with this act
        steps = sum(e.repeat for e in req.chunk)
        self._sent = (act, steps)
        answer = await rtc.wait_ack(act.act_id, timeout_s=self.cfg.realtime_ack_wait_s)
        frame = None
        if answer is None:
            self._pending[act.act_id] = (summary.missed, act.seen_tick)
            if self._action_end:
                self._playing_until = max(self._playing_until, sent_tick + 1 + steps)
            frame = await self._frame_after(rtc, look.frame.tick)
            # The result is still ours to answer if the receipt beat the frame.
            answer = rtc.acks.get(act.act_id)
            if answer is not None:
                del self._pending[act.act_id]
        if isinstance(answer, StreamActRefused) and answer.code == "not_playing":
            self._ending = True
            raise _GameOver
        if isinstance(answer, StreamActRefused):
            if answer.end_tick is not None:
                self._playing_until = max(self._playing_until, answer.end_tick)
            look.refusals += 1
            if frame is None:
                frame = await self._frame_after(rtc, look.frame.tick)
            text = self._refused_text(look, answer.code.value, answer.detail)
            result = self._call_result(rtc, rules, call, text, frame, error=True)
            return result, frame, True
        if answer is None:
            text = zs.realtime_played_text(steps, None, None)
        else:
            summary.acts += 1
            self._misses_in_row = 0
            await self._check_receipts(rtc, summary)
            report("Act %s sent.", summary.acts, phase="Waiting for the next frame.")
            end = self._end_tick(rtc, act, steps)
            if self._action_end and end is not None:
                self._playing_until = max(self._playing_until, end)
            text = zs.realtime_played_text(steps, answer.applied_tick, end)
        if frame is None:
            frame = await self._frame_after(rtc, look.frame.tick)
        if self.cfg.step_frames == "all":
            if isinstance(answer, StreamActAck):
                frame = self._keep_act_frames(answer, steps, frames, frame)
                text += zs.available_frames_text(self._act_frames)
            elif answer is None:
                # Without an answer there is no reliable interval for this act.
                self._act_frames = {}
                text += zs.frames_offer(None)
        # The act's own sound, like a paused step's: the acknowledged interval (a
        # late ack counts). Without an answer it keeps the running window.
        played = None
        if isinstance(answer, StreamActAck):
            end = (
                answer.end_tick
                if answer.end_tick is not None
                else answer.applied_tick + steps
            )
            played = (answer.applied_tick, end)
        result = self._call_result(rtc, rules, call, text, frame, act=played)
        self._log_delivery(store, rtc, act.act_id, answer, steps, frame, result)
        return result, frame, False

    def _collect_late_receipts(self, rtc: RealtimeClient, summary: RunSummary) -> None:
        for tick, answer in self._settle_late(rtc, summary):
            if isinstance(answer, StreamActRefused):
                self._late_refusals.append(
                    zs.realtime_late_refusal_text(
                        tick, answer.code.value, answer.detail
                    )
                )
            else:
                summary.acts += 1

    def _summarize_receipts(self, rtc: RealtimeClient, summary: RunSummary) -> None:
        self._collect_late_receipts(rtc, summary)
        super()._summarize_receipts(rtc, summary)

    async def _check_receipts(self, rtc: RealtimeClient, summary: RunSummary) -> None:
        self._collect_late_receipts(rtc, summary)
        if self.cfg.max_acts is not None and summary.acts >= self.cfg.max_acts:
            if self._over(rtc):
                raise _GameOver
            report("Ending the game.", phase="Waiting for the game to end.")
            try:
                await rtc.end()
            except StreamError:
                await asyncio.to_thread(self.client.end, rtc.session_id)
            self._end_requested = True
            raise _GameOver

    def _log_delivery(
        self,
        store: RunStore,
        rtc: RealtimeClient,
        act_id: str,
        receipt: StreamActAck | StreamActRefused | None,
        steps: int,
        decision: Frame,
        result: ToolResult,
    ) -> None:
        """One played act's delivery row, as the paused harness writes it.
        With step frames, frames the stream dropped before the reader kept
        them are ``missing_frames``: the act's frames up to the decision
        frame, and its end frame when a later frame stands in for it (the
        reader keeps the end frame whenever it arrived). Without step frames
        the act owes only its decision frame, as paused. Without an ack the
        interval, and so what the act owed, is unknown."""
        given = [decision.tick]
        owed: list[int] | None = None
        if isinstance(receipt, StreamActAck):
            owed = [decision.tick]
            if self.cfg.step_frames == "all":
                given += self._act_frames
                start = receipt.applied_tick
                end = receipt.end_tick
                if end is None:
                    end = start + steps
                last = min(end, decision.tick)
                owed += [last, *range(start + 1, last)]
        store.log_act(
            {
                "act_id": act_id,
                **delivery_row(result.images[0], rtc.codec, given, owed),
            }
        )

    def _keep_act_frames(
        self, ack: StreamActAck, steps: int, frames: Iterable[Frame], latest: Frame
    ) -> Frame:
        """Input on tick t first appears in frame t+1. Keep the decision
        frame separate even when the reader has advanced past the act."""
        start = ack.applied_tick
        end = ack.end_tick if ack.end_tick is not None else start + steps
        covered = {f.tick: f for f in frames if start < f.tick <= end}
        decision = covered.pop(end, latest)
        # Under replace the decision can precede the end of the chunk.
        self._act_frames = {t: f for t, f in covered.items() if t < decision.tick}
        return decision

    def _call_result(
        self,
        rtc: RealtimeClient,
        rules: Rules,
        call: ToolCall,
        text: str,
        frame: Frame,
        *,
        error: bool = False,
        act: tuple[int, int] | None = None,
    ) -> ToolResult:
        audio, sound_text = self._realtime_sound(rtc, rules, frame, act)
        return ToolResult(
            call.id,
            call.name,
            f"{text} {self._frame_text(rules, frame)}{sound_text}",
            self._frame_images(frame),
            is_error=error,
            audio_wav=audio,
        )

    @staticmethod
    def _frame_images(frame: Frame) -> list[ImageInput]:
        """The frame as the model gets it, labelled as the zero-shot harness
        labels its decision frame."""
        return [
            replace(img, label=zs.FRAME_LABEL) for img in RealtimeHarness._images(frame)
        ]

    async def _late_usage(self, look: _Look) -> None:
        """An agent that reports usage only when its turn ends (antigravity)
        hands over what no act carried; not while its turn still runs."""
        late = getattr(self.adapter, "unreported_usage", None)
        if self._agent_busy or not callable(late):
            return
        try:
            look.usage = merge_usage(look.usage, await asyncio.to_thread(late))
        except AdapterError:
            pass

    def _log_unsent(self, store: RunStore, look: _Look) -> None:
        """Keep calls no act carried for the end and the local total."""
        self._keep_look(store, look.frame.tick, look.usage)
        look.usage = None


def run_realtime_tools_session(
    client: AubgClient,
    adapter: Adapter,
    config: HarnessConfig,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: AsyncSleep = asyncio.sleep,
    connect: Connector | None = None,
) -> RunSummary:
    """Play one realtime session through the adapter's tools (blocking)."""
    if connect is None:
        _require_websockets()  # fail before a game is spent
    harness = RealtimeToolHarness(
        client, adapter, config, clock=clock, sleep=sleep, connect=connect
    )
    return run_guarded(harness)
