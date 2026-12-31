"""Sample harness, realtime setting: decide on the latest frame, send a chunk.

The game never waits. The loop takes the newest streamed frame, asks the model
(in a worker thread, so the stream keeps answering pings), and sends the chunk
with the tick of the frame it decided on. A slow model simply means fewer acts
and older frames; the loop never holds the game. Frames that arrive while the
model thinks are skipped, except the newest. When an answer was refused
locally the next decision starts at once; after a failed model call it waits
first (0.5 s, doubling to 5 s while calls keep failing, less the time the
failed call took). After an act is sent, the session's
``rules.realtime.act_rule`` says which frame the next decision waits for:

* ``replace`` (real-time version 1): any newer frame, so the next answer may
  arrive mid-action and replace the rest of the chunk;
* ``action_end`` (real-time version 2): the frame of the tick the action ends on
  (the ack's ``end_tick``), so every action plays whole and the model looks
  again only at its end. While it thinks, the game runs with inputs released.

Failure handling: a failed model call or an answer that fails the local checks
sends nothing (the previous chunk plays out, then inputs release); each
distinct error text of a failed call is reported once per game; a server
refusal (``act_refused``) is shown to the model on its next decision; a dropped
socket reconnects within the session (:mod:`aubg.realtime`).

Missed decisions, counted as in the tool loop: a decision stays open over
failed calls and refused answers until an act is taken, for one budget of
``realtime_turn_timeout_s`` (110 s). It is missed when the budget runs out, at its
``max_refusals``-th refusal, or when the stream could not take its act. After more
than ``rules.max_misses_in_row`` in a row the game is ended ``agent_timeout``. An act
the server has not answered by the next frame closes its decision and leaves the
count as it is until the answer comes, as in the tool loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import time
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Any

from aubg import network
from aubg.act import ActValidationError, prepare_act, truncate_utf8
from aubg.adapters.base import (
    Adapter,
    AdapterFatal,
    Decision,
    DecisionInput,
    ImageInput,
)
from aubg.api import AubgClient, AubgError
from aubg.harness.crash import run_guarded
from aubg.harness.daemon import in_daemon
from aubg.harness.loop import HarnessConfig, RunSummary, SampleHarness
from aubg.harness.notes import NotesFile
from aubg.harness.prompt import (
    realtime_harness_version,
    realtime_turn_text,
    summarize_chunk,
    system_prompt,
)
from aubg.harness.result import wait_for_result_async
from aubg.harness.stop import run_game
from aubg.progress import machine_start_words, queued_words, report
from aubg.realtime import (
    Connector,
    Frame,
    RealtimeClient,
    RealtimeUnavailable,
    StreamError,
    StreamNotOurs,
    _require_websockets,
)
from aubg.store import RunStore
from aubg.timing import ActTiming, SessionClock, usage_tokens
from aubg.usage import merge_usage
from aubg.video import VideoDecoder, VideoUnavailable
from aubg.wire.models import (
    TERMINAL_STATES,
    ActRequest,
    EndReason,
    Result,
    Rules,
    SessionState,
    SessionView,
    Setting,
    StepInput,
    Usage,
)
from aubg.wire.stream import StreamAct, StreamActAck, StreamActRefused

AsyncSleep = Callable[[float], Awaitable[None]]
#: Placeholder obs_id: the paused-form request is only used for local checks.
_CHECK_OBS_ID = "0"


#: After the reason why no game was asked for, when the way out may be open after all.
GO_ON_ANYWAY = (
    " If you know that the stream works from here, add --skip-stream-check: the game is"
    " then asked for without this try, and it counts even if its stream never opens."
)

#: The wait after a failed model call (seconds): the first, and the most
#: after doubling.
FAILED_CALL_BACKOFF_S = (0.5, 5.0)


class RealtimeHarness(SampleHarness):
    """The realtime loop; shares start-up, model calls and logging with paused."""

    style = "realtime"
    supports_sound_files = False
    #: Whether the model's memory between turns is the notes file.
    keeps_notes = True

    def harness_version(self) -> str:
        """``harness-<N>-rt...`` (:mod:`aubg.harness.version`)."""
        return realtime_harness_version(
            send_audio=self._audio_on(),
            pcm_chunks=self._audio_on(),
            budget_s=self.cfg.realtime_turn_timeout_s,
        )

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
        super().__init__(client, adapter, config, clock=clock)
        self._sleep = sleep
        self._connect = connect
        self._sound_after = -1
        self._sound_unsaved = False  # said once that a sound file failed
        if config.send_audio is True and not (
            getattr(adapter, "accepts_audio", False)
            or (self.supports_sound_files and getattr(adapter, "workdir", None))
        ):
            raise ValueError(
                "the sound variant needs an audio adapter or a file-reading workdir"
            )
        self._sc: SessionClock | None = None  # set when the session starts
        self._ending = False
        self._end_requested = False
        #: The game's stream, once it was opened.
        self._rtc: RealtimeClient | None = None
        self._acts_told = False  # the acts without a receipt, with the game's end
        #: Acts refused before they were sent (the tool loop's local checks);
        #: the server's refusals are counted from the acks.
        self._local_refusals = 0
        #: Missed decisions since the last played act (the paused server's
        #: count): more than ``rules.max_misses_in_row`` ends the game.
        self._misses_in_row = 0
        #: Each act the server had not answered in time: the miss total and the
        #: decision tick when it was sent (:meth:`_settle_late`).
        self._pending: dict[str, tuple[int, int]] = {}

    # ------------------------------------------------------------------ setup

    def _audio_on(self) -> bool:
        """Sending sound is an explicit consumer condition, not availability."""
        return self.cfg.send_audio is True and bool(
            getattr(self.adapter, "accepts_audio", False)
        )

    def _sound_files_on(self) -> bool:
        return (
            self.supports_sound_files
            and self.cfg.send_audio is True
            and not self._audio_on()
            and bool(getattr(self.adapter, "workdir", None))
        )

    def _realtime_sound(
        self,
        rtc: RealtimeClient,
        rules: Rules,
        frame: Frame,
        act: tuple[int, int] | None = None,
    ) -> tuple[bytes | None, str]:
        """Sound for one message. ``act`` is an acknowledged act's (applied tick, end
        tick): its result carries the sound of the ticks it played (after the applied
        tick through its end, no later than ``frame``), as a paused step carries its
        own. Any other message carries the sound since the last one sent."""
        if self.cfg.send_audio is not True:
            return None, ""
        rt = rules.realtime
        if rt is None or rt.audio_codec != "pcm_s16le":
            return None, " Sound unavailable in this session's rules."
        if act is None:
            after, through = self._sound_after, frame.tick
        else:
            after, through = act[0], min(act[1], frame.tick)
        window = rtc.audio_window(after_tick=after, through_tick=through)
        if window.last_tick is not None:
            self._sound_after = max(self._sound_after, window.last_tick)
        status = (
            " Sound is partial (buffer overflow or reconnect)."
            if window.truncated
            else ""
        )
        if window.wav is None:
            return None, status + " No new sound chunk is available."
        label = (
            f" Sound: {window.frames} sample frames at {rules.media.audio_sample_rate} Hz, "
            f"chunk envelope ticks {window.first_tick} through {window.last_tick}. "
            "Envelope ticks do not prove acoustic alignment."
        )
        if self._audio_on():
            return window.wav, status + label
        if self._sound_files_on():
            folder = getattr(self.adapter, "workdir", None)
            if folder is None:
                raise ValueError("soundfile consumer has no workdir")
            workdir = Path(folder)
            name = f"sound/realtime-{window.first_tick}-{window.last_tick}.wav"
            try:
                (workdir / "sound").mkdir(parents=True, exist_ok=True)
                (workdir / name).write_bytes(window.wav)
            except OSError as err:  # a full disk never ends the game
                if not self._sound_unsaved:
                    self._sound_unsaved = True
                    print(f"aubg: sound files not saved: {err}", file=sys.stderr)
                return None, status + " The sound file could not be saved."
            self.trace.sound_file(window.wav, name)
            return None, status + label + f" Sound file: {name}."
        return None, status

    async def _wait_playing(self, sid: str, summary: RunSummary) -> SessionView:
        """Poll the session until it plays (the stream refuses before that)."""
        t0 = self.clock()
        last_progress: tuple[object, ...] | None = None
        while True:
            view = await in_daemon(self.client.session, sid)
            self._while_waiting(view)
            waking = machine_start_words(view.machine_start)
            start = view.machine_start
            # The operators paused this setting: the server's words say why it waits.
            paused = view.paused.message if view.paused is not None else None
            current = (
                view.state,
                None
                if start is None
                else (
                    start.since,
                    start.elapsed_s // 30,
                    start.typical_s,
                    start.samples,
                ),
                paused,
                view.queue_position,
            )
            if current != last_progress:
                phase = paused or waking or "Waiting for the first frame."
                if view.state == SessionState.queued and view.queue_position:
                    phase = queued_words(view).rstrip(".") + "."
                report(
                    "%s Server state: %s.",
                    phase,
                    view.state.value,
                    phase=phase,
                )
                last_progress = current
            if (
                view.ending
                or view.state == SessionState.playing
                or view.state in TERMINAL_STATES
            ):
                return view
            limit = self.cfg.realtime_start_timeout_s
            if limit is not None and self.clock() - t0 >= limit:
                summary.errors.append("gave up waiting for the game to start")
                return view
            await self._sleep(self.cfg.realtime_start_poll_s)

    def _while_waiting(self, view: SessionView) -> None:
        """Called with every reading of the session before it plays."""

    @staticmethod
    def _images(frame: Frame) -> list[ImageInput]:
        if frame.codec == "jpeg":
            return [ImageInput(frame.data, "image/jpeg", "Latest frame (now):")]
        raise StreamError(
            "video_decode_failed", "the model needs a decoded video frame"
        )

    def _act_parts(
        self, rules: Rules, d: Decision
    ) -> tuple[ActRequest | None, str | None]:
        """Run the paused-form local checks on the model's answer."""
        if not self.cfg.provider_reasoning:
            d = d.without_provider_reasoning()
        usage = d.usage
        if usage is not None and self.cfg.prices is not None:
            usage = self.cfg.prices.price(usage)
        try:
            req = ActRequest(
                obs_id=_CHECK_OBS_ID,
                reasoning=truncate_utf8(d.reasoning, rules.reasoning_max_bytes),
                chunk=[StepInput.model_validate(e) for e in d.chunk],
                reasoning_kind=d.reasoning_kind,
                reasoning_compacted=d.reasoning_compacted,
                usage=usage,
            )
            return prepare_act(req, rules, pad_to_min=True), None
        except ActValidationError as err:
            return None, err.detail
        except ValueError as err:  # pydantic ValidationError is a ValueError
            return None, f"bad chunk: {str(err).splitlines()[0]}"

    @staticmethod
    def _refusal_feedback(rtc: RealtimeClient, act: StreamAct | None) -> str | None:
        if act is None:
            return None
        ack = rtc.acks.get(act.act_id)
        if isinstance(ack, StreamActRefused):
            return (
                f"your act was refused and not played ({ack.code.value}: {ack.detail})"
            )
        return None

    @staticmethod
    def _end_tick(rtc: RealtimeClient, act: StreamAct, steps: int) -> int | None:
        """``action_end``: the tick whose frame the next decision waits for
        because of ``act``, once the server has answered it. An ack: the tick
        its chunk ends on. An ``act_in_flight`` refusal: the tick the chunk that
        was playing ends on. ``None`` before the answer, and for any other
        refusal (nothing of the act plays)."""
        answer = rtc.acks.get(act.act_id)
        if isinstance(answer, StreamActRefused):
            return answer.end_tick
        if isinstance(answer, StreamActAck):
            if answer.end_tick is not None:
                return answer.end_tick
            return answer.applied_tick + steps  # a server before the field
        return None

    async def _action_end(
        self, rtc: RealtimeClient, act: StreamAct, sent_tick: int, steps: int
    ) -> int | None:
        """``action_end``: the tick whose frame the next decision waits for after
        ``act`` was sent while ``sent_tick`` was the latest frame. The server's
        answer names it (:meth:`_end_tick`); without an answer in time, the
        earliest tick the chunk can end on (the loop corrects it when the answer
        arrives)."""
        answer = await rtc.wait_ack(act.act_id, timeout_s=self.cfg.realtime_ack_wait_s)
        if answer is None:
            return sent_tick + 1 + steps
        return self._end_tick(rtc, act, steps)

    # -------------------------------------------------------------------- run

    def run(self) -> RunSummary:
        """Play the game (blocking). :func:`~aubg.harness.crash.run_guarded` calls
        it and ends the game when an error leaves it."""
        try:
            return run_game(self.run_async())
        except Exception:
            if self._ending or self._end_requested:
                self.ending_seen = True
            if self._rtc is not None and self.summary is not None:
                self.summary.stream = self._rtc.record.as_dict()
            raise

    def _acts_accepted(self) -> int:
        return self._accepted(self._rtc) if self._rtc is not None else 0

    async def run_async(self) -> RunSummary:
        try:
            return await self._run_async()
        finally:
            self.trace.writer.close()

    async def _run_async(self) -> RunSummary:
        try:
            decoder = VideoDecoder()  # fail before a game is spent
        except VideoUnavailable as exc:
            raise RealtimeUnavailable(str(exc)) from exc
        check = self._connect is None and not self.cfg.skip_stream_check
        if check and not self.cfg.session_id:
            # The same, for the network.
            try:
                doubt = await network.check_stream(self.client)
            except RealtimeUnavailable as exc:
                on = GO_ON_ANYWAY if isinstance(exc, StreamNotOurs) else ""
                why = str(exc).removesuffix(".")
                raise RealtimeUnavailable(f"{why}. No game was used.{on}") from exc
            if doubt:
                report("Before the game: %s The game is asked for all the same.", doubt)
        sid = self.session_id = self._start()
        store = self._store(sid)
        store.mark_current()
        self._sc = SessionClock(self.clock)
        self._sc.write_anchor(store)
        notes = self._notes(store)
        summary = RunSummary(session_id=sid, setting=Setting.realtime)
        self.summary = summary

        view = await self._wait_playing(sid, summary)
        if view.ending:
            await self._read_result(sid, store, summary, self._ending_result(sid, view))
            return self._finish(store, summary)
        if view.state != SessionState.playing:
            report("Waiting for the result.", phase="Waiting for the result.")
            over = view.state in TERMINAL_STATES
            await self._read_result(
                sid, store, summary, self._result_async(sid, required=over)
            )
            return self._finish(store, summary)
        rules = view.rules
        if view.setting != Setting.realtime or rules.realtime is None:
            if self._not_played_on(0):  # a game of the other setting: not ours to end
                summary.gave_up = "this session is not realtime; it was left open"
                summary.errors.append(summary.gave_up)
                return self._finish(store, summary)
            # A server that ignores ``setting`` started a paused game: end it, so it
            # does not stay open on the key with nobody playing it.
            ended = await self._end_quietly(sid)
            summary.errors.append(
                "this session is not realtime"
                + ("; it was ended" if ended else f"; end it with: aubg end {sid}")
            )
            return self._finish(store, summary)

        if self.keeps_notes:
            self._say_no_notes(store, view)
        rtc = self._rtc = self.client.stream(
            sid,
            rules=rules.realtime,
            media=rules.media,
            store=store,
            connect=self._connect,
            clock=self.clock,
            sleep=self._sleep,
            video_decoder=decoder,
        )
        reader = asyncio.create_task(rtc.run())
        await self._play(rtc, rules, store, notes, summary)
        self._ending_refused(rtc)  # the reader may have closed with the refusal
        if summary.gave_up is not None:  # nobody plays on here: do not wait for the end
            await rtc.close()
            with contextlib.suppress(StreamError):
                await reader
            summary.stream = rtc.record.as_dict()
            return self._finish(store, summary)

        report("Waiting for the game to end.", phase="Waiting for the game to end.")
        if self._ending or not await rtc.wait_done(timeout_s=60.0):
            await rtc.close()
        try:
            await reader
        except StreamError as err:
            if err.code == "not_playing":
                self._ending = True
            elif err.code == "video_decode_failed":
                if self._not_played_on(self._accepted(rtc)):
                    after = "; the game stays open"
                elif await self._end_quietly(sid):
                    after = "; the game was ended"
                else:
                    after = f"; end the game with: aubg end {sid}"
                self.ending_seen = True  # settled here: no crash report after it
                detail = err.detail + after
                store.write_json(
                    "video_error.json", {"code": err.code, "detail": detail}
                )
                raise AubgError(0, err.code, detail) from err
            else:
                summary.gave_up = f"{err.code}: {err.detail}"
                summary.errors.append(summary.gave_up)
        summary.stream = rtc.record.as_dict()
        # Retain a final refusal even without an ended message.
        self._ending_refused(rtc)
        self._summarize_receipts(rtc, summary)
        if rtc.stats is not None:
            summary.latency = rtc.stats.latency
        report("Waiting for the result.", phase="Waiting for the result.")
        await self._read_result(
            sid,
            store,
            summary,
            self._ending_result(sid)
            if self._ending or self._end_requested
            else self._result_async(sid, required=rtc.ended is not None),
        )
        if summary.result is not None:
            if summary.result.latency is not None:
                summary.latency = summary.result.latency
            await asyncio.to_thread(self._end_with_usage, sid, store)
        return self._finish(store, summary)

    def _take_unsent(self) -> Usage | None:
        """Also the calls of every act without the server's receipt that it took it: a
        refused act, or one without an answer, may lose its counts."""
        acks = self._rtc.acks if self._rtc is not None else {}
        told, self._acts_told = self._acts_told, True
        for act_id, usage in [] if told else self.ledger.entries:
            if not (
                act_id.startswith("unsent-")
                or isinstance(acks.get(act_id), StreamActAck)
            ):
                self._note_refused(usage)
        return super()._take_unsent()

    def _summarize_receipts(self, rtc: RealtimeClient, summary: RunSummary) -> None:
        """Include receipts that arrived while the stream was closing."""
        summary.refusals = self._local_refusals + sum(
            isinstance(a, StreamActRefused) for a in rtc.acks.values()
        )

    async def _play(
        self,
        rtc: RealtimeClient,
        rules: Rules,
        store: RunStore,
        notes: NotesFile,
        summary: RunSummary,
    ) -> None:
        system = system_prompt(rules, budget_s=self.cfg.realtime_turn_timeout_s)
        sc = self._sc or SessionClock(self.clock)
        # Real-time version 2: decide again only on the frame an action ends on.
        action_end = (
            rules.realtime is not None and rules.realtime.act_rule == "action_end"
        )
        last_tick: int | None = None
        last_act: StreamAct | None = None
        #: ``action_end``: the act sent last and its steps, and the latest tick
        #: the server has said an action plays until.
        sent: tuple[StreamAct, int] | None = None
        playing_until = 0
        last_action: str | None = None
        feedback: str | None = None
        #: The refused act whose reason the model has read.
        told: str | None = None
        idle = 0
        first_frame = True
        #: Seconds to wait after a failed model call before deciding again;
        #: doubles per failure in a row, back to the start after a decision.
        backoff = FAILED_CALL_BACKOFF_S[0]
        #: The open decision: when its budget runs out (None: no call made yet)
        #: and its refused answers.
        deadline: float | None = None
        refusals = 0
        budget_s = self.cfg.realtime_turn_timeout_s
        #: With less than this left, no further call is made in the decision.
        least_s = min(self.cfg.min_model_timeout_s, budget_s / 2)
        #: The act sent last, until the next frame. Unanswered by then, it closes
        #: its decision and waits in ``_pending``; the count of misses stays.
        unjudged: StreamAct | None = None

        while not (rtc.done or rtc.ended):
            if self._ending_refused(rtc):
                return
            frame = await rtc.wait_frame(
                after_tick=last_tick, timeout_s=self.cfg.realtime_frame_wait_s
            )
            if self._ending_refused(rtc):
                return
            if frame is None:
                if rtc.done or rtc.ended:
                    return
                phase = (
                    "Waiting for the first frame."
                    if first_frame
                    else "Waiting for the next frame."
                )
                report(phase, phase=phase)
                idle += 1
                limit = self.cfg.max_idle_polls
                if limit is not None and idle >= limit:
                    summary.errors.append("gave up waiting for a frame")
                    return
                continue
            idle = 0
            if sent is not None:
                # An answer that came after its wait names the real end of the action.
                playing_until = max(playing_until, self._end_tick(rtc, *sent) or 0)
            self._settle_late(rtc, summary)
            if unjudged is not None:
                answer = rtc.acks.get(unjudged.act_id)
                if isinstance(answer, StreamActRefused):
                    refusals += 1  # nothing played: the decision stays open
                else:
                    deadline, refusals = None, 0
                    if answer is None:
                        self._pending[unjudged.act_id] = (
                            summary.missed,
                            unjudged.seen_tick,
                        )
                    else:
                        self._misses_in_row = 0
                unjudged = None
            if refusals >= self.cfg.max_refusals or (
                deadline is not None and deadline - self.clock() < least_s
            ):
                deadline, refusals = None, 0
                if await self._count_miss(rtc, rules, summary):
                    return
            if frame.tick < playing_until:
                last_tick = playing_until - 1
                continue
            images = self._images(frame)
            if first_frame:
                report("First frame received.", phase="Preparing the next action.")
                first_frame = False
            # The server's refusal once, with what happened to the answer after
            # it: the act stays the last one sent until another one is.
            refused = None
            if last_act is not None and last_act.act_id != told:
                refused = self._refusal_feedback(rtc, last_act)
            said = [t for t in (refused, feedback) if t]
            text = realtime_turn_text(
                frame.tick,
                rules,
                notes=notes.read(),
                frame_age_ms=(self.clock() - frame.received_at) * 1000.0,
                last_action=last_action,
                feedback="; then ".join(said) or None,
            )
            audio, sound_text = self._realtime_sound(rtc, rules, frame)
            text += sound_text
            t0 = self.clock()
            if deadline is None:
                deadline = t0 + budget_s
            timeout_s = deadline - t0
            if self.cfg.realtime_model_timeout_s is not None:
                timeout_s = min(timeout_s, self.cfg.realtime_model_timeout_s)
            inp = DecisionInput(
                system=system,
                text=text,
                images=images,
                audio_wav=audio,
                rules=rules,
                notes=notes.read(),
                timeout_s=timeout_s,
            )
            timing = ActTiming(obs_received=frame.received_at, model_request=t0)
            report(
                "Requesting a model decision.", phase="Waiting for a model decision."
            )
            self.trace.request(inp, frame_tick=frame.tick)
            observed = rtc._begin_call(frame)
            try:
                decision = await in_daemon(
                    self._decide, inp, store, seen_tick=frame.tick
                )
            except AdapterFatal as err:
                # As in the tools style: no later call can succeed.
                if await self._left_open(rtc, err, summary):
                    return
                summary.errors.append(str(err))
                summary.agent_failed = True
                report("%s.", err, phase="Waiting for the game to end.")
                if not (rtc.done or rtc.ended or self._ending_refused(rtc)):
                    try:
                        await rtc.end()
                    except StreamError:
                        # Refused: it ended by itself meanwhile, its result says how.
                        await self._end_quietly(rtc.session_id)
                    self._end_requested = True
                return
            if decision is not None and observed is not None:
                observed.response = rtc._clock()
            timing.model_end = self.clock()
            if rtc.done or rtc.ended or self._ending_refused(rtc):
                if decision is not None:  # it came as the game ended
                    self._keep_unsent(store, decision.usage, seen_tick=frame.tick)
                return
            # Nothing sent -> decide again on the newest frame (maybe the same
            # one), after the wait below when the call failed; after a sent act,
            # wait for a frame newer than it.
            if refused and decision is not None and last_act is not None:
                told = last_act.act_id
            if decision is None:
                summary.fallbacks += 1
                feedback = "the model call failed; nothing was sent"
                report(
                    "Model call failed; waiting %.1f s, then for a frame.",
                    backoff,
                    phase="Waiting for the next frame.",
                )
                # A model that fails at once would otherwise be called again at
                # once, many times a second, for the whole game. A call that
                # failed slowly (a timeout) has already waited that long.
                wait = min(t0 + backoff, deadline) - timing.model_end
                if wait > 0:
                    await self._sleep(wait)
                backoff = min(backoff * 2, FAILED_CALL_BACKOFF_S[1])
                continue
            backoff = FAILED_CALL_BACKOFF_S[0]
            if timing.model_end >= deadline:
                # Late: the decision is over, so its act is not sent.
                self._keep_unsent(store, decision.usage, seen_tick=frame.tick)
                feedback = "your answer came too late; nothing was sent"
                report(
                    "Model answer came too late; waiting for a frame.",
                    phase="Waiting for the next frame.",
                )
                continue
            notes.update(decision.notes)
            req, refusal = self._act_parts(rules, decision)
            if req is None:
                store.log_act(  # the trace's refusal comes from this row
                    {
                        "type": "no_act",
                        "seen_tick": frame.tick,
                        "refused": f"invalid_act: {refusal}",
                    }
                )
                self._keep_unsent(store, decision.usage, seen_tick=frame.tick)
                summary.fallbacks += 1
                refusals += 1
                feedback = f"your answer was refused ({refusal}); nothing was sent"
                report(
                    "Model answer refused locally; waiting for a frame.",
                    phase="Waiting for the next frame.",
                )
                continue
            self._lost_calls -= 1  # its act carries its counts
            last_tick = frame.tick
            feedback = None
            timing.first_token_s = decision.first_token_s
            timing.retries = decision.retries
            timing.act_sent = self.clock()
            extra: dict[str, Any] = {"timing": timing.record(sc)}
            tokens = usage_tokens(req.usage)
            if tokens:
                extra["tokens"] = tokens
            sent_tick = max(rtc.tick or 0, frame.tick)
            try:
                report(
                    "Sending act %s.", summary.acts + 1, phase="Sending the next act."
                )
                last_act = await rtc.send_act(
                    req.chunk,
                    req.reasoning,
                    seen_tick=frame.tick,
                    reasoning_kind=req.reasoning_kind,
                    reasoning_compacted=req.reasoning_compacted,
                    usage=req.usage,
                    log_extra=extra,
                )
                if observed is not None:
                    observed.act_ids.append(last_act.act_id)
            except StreamError as err:
                if err.code == "not_playing":
                    self._ending = True
                    report(
                        "Game is ending; waiting for the result.",
                        phase="Waiting for the game to end.",
                    )
                    return
                summary.errors.append(f"act not sent: {err.code}")
                report(
                    "Act was not sent; waiting for a frame.",
                    phase="Waiting for the next frame.",
                )
                self._keep_look(store, frame.tick, decision.usage)
                deadline, refusals = None, 0
                if await self._count_miss(rtc, rules, summary):
                    return
                continue
            summary.acts += 1
            unjudged = last_act
            if action_end:
                steps = sum(e.repeat for e in req.chunk)
                sent = (last_act, steps)
                end = await self._action_end(rtc, last_act, sent_tick, steps)
                if end is not None:
                    last_tick = max(last_tick, end - 1)
                report(
                    "Act %s sent.",
                    summary.acts,
                    phase="Waiting for the action to end.",
                )
            else:
                report(
                    "Act %s sent.", summary.acts, phase="Waiting for the next frame."
                )
            last_action = summarize_chunk(
                [e.model_dump(exclude_defaults=True) for e in req.chunk]
            )
            self._count_answer(req.usage)
            if req.usage is not None:
                self.ledger.add(last_act.act_id, req.usage)
                store.log_usage(
                    {
                        "act_id": last_act.act_id,
                        "model_wall_s": round(self.clock() - t0, 3),
                        **req.usage.model_dump(exclude_none=True),
                    }
                )
            if self.cfg.max_acts is not None and summary.acts >= self.cfg.max_acts:
                if rtc.done or rtc.ended or self._ending_refused(rtc):
                    return
                report("Ending the game.", phase="Waiting for the game to end.")
                try:
                    await rtc.end()
                except StreamError:
                    await asyncio.to_thread(self.client.end, rtc.session_id)
                self._end_requested = True
                return

    async def _left_open(
        self, rtc: RealtimeClient, err: AdapterFatal, summary: RunSummary
    ) -> bool:
        """:meth:`_stays_open` for a game that is not over yet."""
        if rtc.done or rtc.ended or self._ending_refused(rtc):
            return False
        return await in_daemon(
            self._stays_open, rtc.session_id, err, summary, self._accepted(rtc)
        )

    @staticmethod
    def _accepted(rtc: RealtimeClient) -> int:
        """The acts of this command the server has accepted."""
        return sum(isinstance(ack, StreamActAck) for ack in rtc.acks.values())

    def _keep_look(self, store: RunStore, tick: int, usage: Usage | None) -> None:
        """Keep the usage of a look whose act did not go out, for the end and the local
        total. Its calls are out of ``_lost_calls`` already (see ``_keep_unsent``)."""
        if usage is None:
            return
        if self.cfg.prices is not None:
            usage = self.cfg.prices.price(usage)
        self._unsent = merge_usage(self._unsent, usage)
        self.ledger.add(f"unsent-{tick}", usage)
        store.log_usage(
            {"unsent": True, "seen_tick": tick, **usage.model_dump(exclude_none=True)}
        )

    def _settle_late(
        self, rtc: RealtimeClient, summary: RunSummary
    ) -> list[tuple[int, StreamActAck | StreamActRefused]]:
        """The answers that came since the last look to acts in ``_pending``, each
        with its decision tick. An acceptance clears the misses in a row up to its
        act, not the ones after it; a refusal clears none."""
        settled: list[tuple[int, StreamActAck | StreamActRefused]] = []
        for act_id, (missed, tick) in list(self._pending.items()):
            answer = rtc.acks.get(act_id)
            if answer is None:
                continue
            del self._pending[act_id]
            if isinstance(answer, StreamActAck):
                self._misses_in_row = min(self._misses_in_row, summary.missed - missed)
            settled.append((tick, answer))
        return settled

    async def _count_miss(
        self, rtc: RealtimeClient, rules: Rules, summary: RunSummary
    ) -> bool:
        """Count one missed decision. The one past ``rules.max_misses_in_row`` in a
        row ends the game ``agent_timeout``, as the paused server ends it: True."""
        summary.missed += 1
        self._misses_in_row += 1
        if self._misses_in_row <= rules.max_misses_in_row:
            return False
        report(
            "%s missed decisions in a row; ending the game.",
            self._misses_in_row,
            phase="Waiting for the game to end.",
        )
        if not (rtc.done or rtc.ended is not None or self._ending_refused(rtc)):
            reason = EndReason.agent_timeout.value
            try:
                await rtc.end(reason=reason)
            except StreamError:
                await asyncio.to_thread(
                    partial(self.client.end, rtc.session_id, reason=reason)
                )
            self._end_requested = True
        return True

    def _ending_refused(self, rtc: RealtimeClient) -> bool:
        if not self._ending and any(
            isinstance(ack, StreamActRefused) and ack.code == "not_playing"
            for ack in rtc.acks.values()
        ):
            self._ending = True
            report(
                "Game is ending or already ended; waiting for the result.",
                phase="Waiting for the game to end.",
            )
        return self._ending

    async def _read_result(
        self,
        sid: str,
        store: RunStore,
        summary: RunSummary,
        read: Awaitable[Result | None],
    ) -> None:
        try:
            with self.client.reading_the_end(sid):
                summary.result = await read
        except BaseException as err:
            self._count_restarts(summary)
            if isinstance(err, AubgError):
                await asyncio.to_thread(self._result_unread, sid, store, summary, err)
            else:  # stopped: only the files, no call to the server
                self._result_unread(sid, store, summary, err)
            raise

    async def _ending_result(
        self, sid: str, view: SessionView | None = None
    ) -> Result | None:
        report(
            "Game is ending or already ended; waiting for the result.",
            phase="Waiting for the game to end.",
        )
        self.ending_seen = True
        view = view or await in_daemon(self.client.session, sid)
        while view.state not in TERMINAL_STATES:
            await self._sleep(self.cfg.realtime_start_poll_s)
            view = await in_daemon(self.client.session, sid)
        return await self._result_async(sid, required=True)

    async def _result_async(self, sid: str, *, required: bool = False) -> Result | None:
        if required:
            self.ending_seen = True
            return await wait_for_result_async(
                self.client.result, sid, clock=self.clock, sleep=self._sleep
            )
        for _ in range(5):
            try:
                return await in_daemon(self.client.result, sid)
            except AubgError as err:
                if err.code != "not_done":
                    return None
            await self._sleep(2.0)
        return None

    async def _end_quietly(self, sid: str) -> bool:
        """End *sid*; False when the server refused or could not be reached."""
        try:
            await asyncio.to_thread(self.client.end, sid)
        except AubgError:
            return False
        return True

    def _count_restarts(self, summary: RunSummary) -> None:
        restarts = getattr(self.adapter, "restarts", None)
        if isinstance(restarts, int):  # final: the game is over
            summary.agent_restarts = restarts

    def _finish(self, store: RunStore, summary: RunSummary) -> RunSummary:
        self._count_restarts(summary)
        if summary.result is not None:
            store.save_result(summary.result)
        self._keep_end(store, summary)
        return summary


def run_realtime_session(
    client: AubgClient,
    adapter: Adapter,
    config: HarnessConfig,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: AsyncSleep = asyncio.sleep,
    connect: Connector | None = None,
) -> RunSummary:
    """Play one realtime session with the sample harness (blocking)."""
    if connect is None:
        _require_websockets()  # fail before a game is spent
    harness = RealtimeHarness(
        client, adapter, config, clock=clock, sleep=sleep, connect=connect
    )
    return run_guarded(harness)
