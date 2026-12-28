"""Zero-shot sample harness: one conversation per match, actions through tools.

The model gets the zero-shot prompt (:mod:`aubg.harness.zero_shot`) and the
``act`` tool with ``tool_choice`` auto. The first decision frame comes as the
first user message; every ``act`` result carries the next decision frame and the
contact sheet of the chunk just played, so the match is one conversation.

* The model calls ``act``: the act is checked locally and sent; its result
  (the next frame, or the refusal) goes back as the tool result. A refused act
  leaves the decision open, so the model can try again while time is left.
* The model ends its turn without ``act``, its call fails, or it is refused
  ``max_refusals`` times: nothing is sent (a missed decision, no input). The
  next frame comes as a new user message once the server has moved on. A
  failed call also counts in ``fallbacks``.
* The agent cannot play on (:class:`~aubg.adapters.base.AdapterFatal`: its CLI
  exited with no restart left, or its setup cannot play): the game is ended as
  failed, as on the real-time track, instead of missing every decision until
  the server ends it.
* Every frame message and tool result says ``decision_seconds_left``.
* Only the newest ``keep_image_messages`` image-bearing messages keep their
  images; older ones are replaced by a short note, so long matches fit.
* An act's reasoning is the provider's reasoning summary of the decision's
  model turns and the ``reasoning`` argument, both when both exist, else
  whichever exists, else none (empty).
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

from aubg.act import ActValidationError, prepare_act, truncate_utf8
from aubg.adapters.base import (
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
from aubg.api import FIRST_FRAME_WAIT_S, AubgError
from aubg.harness import zero_shot as zs
from aubg.harness.loop import RunSummary, SampleHarness
from aubg.media import is_jpeg, model_image, read_picture
from aubg.progress import (
    machine_start_words,
    place_words,
    read_queued_words,
    report,
)
from aubg.store import RunStore
from aubg.timing import ActTiming, SessionClock, usage_tokens
from aubg.usage import merge_usage
from aubg.wire.models import (
    TERMINAL_STATES,
    ActReply,
    ActRequest,
    ErrorCode,
    Observation,
    ObservationEnded,
    ObservationNone,
    ReasoningKind,
    Rules,
    SessionView,
    StepInput,
    Usage,
)

RETRY_OBSERVE_CODES = frozenset({"obs_stale", "obs_expired", "act_in_flight"})


@dataclass
class _Decision:
    obs: Observation
    at: float  # when the frame reached the harness
    rounds: int = 0
    refusals: int = 0
    usage: Usage | None = None
    summaries: list[str] = field(default_factory=list)
    timing: ActTiming | None = None


class _Ended(Exception):
    """The game ended or is ending; stop deciding and fetch the result.

    ``drain``: observe until the server says the game ended before asking for
    the result (an accepted end). An act reply that says ``done`` needs no
    drain: the result follows it.
    """

    def __init__(self, *, drain: bool = True) -> None:
        super().__init__()
        self.drain = drain


def trim_images(turns: list[Turn], keep: int) -> None:
    """Keep the images (and sound) of the newest ``keep`` image-bearing
    messages; older ones get a short note instead."""
    seen = 0
    for turn in reversed(turns):
        holders: list[Any] = []
        if isinstance(turn, UserTurn) and (turn.images or turn.audio_wav):
            holders = [turn]
        elif isinstance(turn, ToolResultsTurn):
            holders = [r for r in turn.results if r.images or r.audio_wav]
        if not holders:
            continue
        seen += 1
        if seen <= keep:
            continue
        for h in holders:
            h.images = []
            h.audio_wav = None
            h.text = f"{h.text} {zs.IMAGES_REMOVED}"


def act_reasoning(
    summaries: list[str], call: ToolCall, rules: Rules
) -> tuple[str, ReasoningKind | None]:
    """An act's reasoning: the provider's reasoning summaries of the decision's
    turns and the model's own ``reasoning`` argument, both when both exist
    (summary first), so neither is lost."""
    summary = "\n\n".join(s.strip() for s in summaries if s and s.strip())
    own = call.arguments.get("reasoning")
    own = own.strip() if isinstance(own, str) else ""
    text = "\n\n".join(t for t in (summary, own) if t)
    if summary:
        kind: ReasoningKind | None = ReasoningKind.summary
    else:
        kind = ReasoningKind.self_report if own else None
    return truncate_utf8(text, rules.reasoning_max_bytes), kind


FrameSource = TypeVar("FrameSource")


def frames_result(
    call: ToolCall,
    available: Mapping[int, FrameSource] | None,
    read: Callable[[FrameSource], bytes],
    *,
    left: Callable[[], float] | None = None,
    describe: Callable[[FrameSource], str] | None = None,
) -> ToolResult:
    """Read only requested steps of the last played act, in request order."""

    def refused(why: str) -> ToolResult:
        text = zs.frames_refused_text(why, left() if left else None)
        return ToolResult(call.id, call.name, text, is_error=True)

    steps = call.arguments.get("steps")
    if call.error or not (
        isinstance(steps, list)
        and 1 <= len(steps) <= zs.MAX_FRAMES_PER_CALL
        and all(type(s) is int for s in steps)
    ):
        return refused(f"steps is a list of 1 to {zs.MAX_FRAMES_PER_CALL} step numbers")
    if not available:
        return refused(zs.NO_FRAMES["before_act" if available is None else "empty_act"])
    unknown = [s for s in steps if s not in available]
    if unknown:
        return refused(zs.frames_range_text(min(available), max(available), unknown))

    images = []
    for step in steps:
        body, mime = model_image(read(available[step]))
        images.append(ImageInput(body, mime, f"Frame s{step}:"))
    text = zs.frames_text(steps, left() if left else None)
    if describe:
        text += " " + " ".join(describe(available[step]) for step in steps)
    return ToolResult(call.id, call.name, text, images)


def delivery_row(
    decision: ImageInput,
    source_codec: str,
    delivered: Iterable[int],
    expected: Iterable[int] | None,
) -> dict[str, Any]:
    """The act log row of the frames one played act gave the model, the same on
    both tracks: the decision frame in the act result and the intermediate frames
    the ``frames`` tool may read. ``codec`` is what the model receives,
    ``source_codec`` what the frames came as (a paused frame file, the real-time
    video stream), ``delivered_indices`` the steps or ticks given and
    ``missing_frames`` those the act should have given and did not (``None`` when
    the act's interval is unknown)."""
    given = sorted(set(delivered))
    return {
        "type": "delivery",
        "codec": decision.mime.removeprefix("image/"),
        "source_codec": source_codec,
        "delivered_indices": given,
        "missing_frames": None
        if expected is None
        else sorted(set(expected).difference(given)),
    }


class ZeroShotHarness(SampleHarness):
    """``aubg play``'s default paused harness (``--harness-style zero-shot``)."""

    one_conversation = True
    style = zs.STYLE

    def settings(self) -> zs.ZeroShotSettings:
        return zs.ZeroShotSettings(
            send_sheet=self._sheet_on(),
            send_audio=self._audio_on(),
            keep_image_messages=self.cfg.keep_image_messages,
            decision_margin_s=self.cfg.decision_margin_s,
            max_refusals=self.cfg.max_refusals,
            frames_tool=self.cfg.step_frames == "all",
            sound_files=self._sound_dir() is not None,
            lessons=self.cfg.lessons_path is not None,
            wrapper=str(getattr(self.adapter, "harness_wrapper", "") or ""),
        )

    def _lessons(self) -> str:
        """The lessons file's text, read once when the game starts."""
        path = self.cfg.lessons_path
        return Path(path).read_text("utf-8") if path is not None else ""

    def _sound_dir(self) -> Path | None:
        """Where each act's sound goes as a WAV file, or None: only for an agent
        that reads files (an adapter with a ``workdir``) whose provider takes no
        sound, unless sound is turned off."""
        workdir = getattr(self.adapter, "workdir", None)
        if workdir is None or self._audio_on() or self.cfg.send_audio is False:
            return None
        return Path(workdir) / zs.SOUND_DIR

    def _sound_file(
        self, d: _Decision, obs: Observation, wav: bytes | None
    ) -> str | None:
        """Write the chunk just played (steps after ``d``'s frame up to ``obs``)
        into the sound folder and return its name for the act result."""
        folder = self._sound_dir()
        if folder is None or not obs.audio:
            return None
        wav = wav or self.client.file(obs.audio)
        name = zs.sound_name(d.obs.step + 1, obs.step)
        path = folder.parent / name
        try:
            path.write_bytes(wav)
        except OSError as err:  # a full disk: this result names no sound
            with contextlib.suppress(OSError):
                path.unlink()
            if not self._sound_lost:
                self._sound_lost = True
                report(
                    "Cannot write the game's sound to %s (%s). The game goes on, and "
                    "the agent gets no sound while it cannot.",
                    folder,
                    err.strerror or err,
                )
            return None
        self.trace.sound_file(wav, name)
        return name

    def harness_version(self) -> str:
        return zs.harness_version(self.settings())

    def _sheet_on(self) -> bool:
        """Off unless turned on (``send_sheet=True``)."""
        return self.cfg.send_sheet is True

    def _audio_on(self) -> bool:
        """On unless turned off, for adapters whose provider takes sound."""
        wanted = self.cfg.send_audio is not False
        return wanted and bool(getattr(self.adapter, "accepts_audio", False))

    # ------------------------------------------------------------- helpers

    def _left(self, d: _Decision) -> float:
        return d.obs.decision_seconds_left - (self.clock() - d.at)

    def _frame_image(self, store: RunStore, obs: Observation) -> ImageInput:
        png = read_picture(self.client.file, obs.image)
        store.save_bytes("obs", obs.image, png)
        self._frame_source = "jpeg" if is_jpeg(png) else "png"
        data, mime = model_image(png)
        return ImageInput(data, mime, zs.FRAME_LABEL)

    def _frames_on(self) -> bool:
        return self.cfg.step_frames == "all"

    def _frames(self, store: RunStore, d: _Decision, call: ToolCall) -> ToolResult:
        def read(url: str) -> bytes:
            data = read_picture(self.client.file, url)
            store.save_bytes("frames", url, data)
            return data

        return frames_result(call, self._act_frames, read, left=lambda: self._left(d))

    def _sheet_image(self, store: RunStore, reply: ActReply) -> ImageInput | None:
        af = reply.act_frames
        if not self._sheet_on() or af is None or not af.sheet:
            return None
        sheet = read_picture(self.client.file, af.sheet)
        store.save_bytes("frames", af.sheet, sheet)
        data, mime = model_image(sheet)
        return ImageInput(data, mime, zs.SHEET_LABEL)

    def _trim_images(self, turns: list[Turn]) -> None:
        trim_images(turns, self.cfg.keep_image_messages)

    def _await_frame(
        self, sid: str, wait: float, *, after: str | None = None, first: bool = False
    ) -> Observation:
        """The next frame needing a decision (not ``after``), or raise _Ended."""
        idle = 0
        while True:
            o = self.client.observe(sid, wait_s=wait)
            if isinstance(o, ObservationEnded):
                raise _Ended(drain=False)
            if isinstance(o, ObservationNone):
                if o.state in TERMINAL_STATES:
                    raise _Ended(drain=False)
                if o.ending:
                    phase = "Waiting for the game to end."
                    report("%s Server state: %s.", phase, o.state.value, phase=phase)
                    raise _Ended
                phase = (
                    "Waiting for the first frame."
                    if first
                    else "Waiting for the next frame."
                )
                place = read_queued_words(self.client, sid, o)
                phase = place or machine_start_words(o.machine_start) or phase
                report("%s Server state: %s.", phase, o.state.value, phase=phase)
                idle += 1
                if (
                    self.cfg.max_idle_polls is not None
                    and idle >= self.cfg.max_idle_polls
                ):
                    raise TimeoutError("gave up waiting for a frame")
                continue
            if after is not None and o.obs_id == after:
                # The missed frame is still waiting: the server moves on when its
                # decision time runs out. Poll slowly until then.
                self.client._sleep(min(5.0, max(1.0, o.decision_seconds_left)))
                idle += 1
                if (
                    self.cfg.max_idle_polls is not None
                    and idle >= self.cfg.max_idle_polls
                ):
                    raise TimeoutError("gave up waiting for the next frame")
                continue
            return o

    def _wait_for_end(self, sid: str, wait: float) -> None:
        """The game is ending: observe until the server says it ended. A frame
        seen now is never acted on (the end was accepted)."""
        report(
            "Game is ending; waiting for the result.",
            phase="Waiting for the game to end.",
        )
        while True:
            o = self.client.observe(sid, wait_s=wait)
            if isinstance(o, ObservationEnded):
                return
            if isinstance(o, ObservationNone):
                if o.state in TERMINAL_STATES:
                    return
                phase = "Waiting for the game to end."
                report("%s Server state: %s.", phase, o.state.value, phase=phase)

    def _reasoning(
        self, d: _Decision, call: ToolCall, rules: Rules
    ) -> tuple[str, ReasoningKind | None]:
        """The act's reasoning (:func:`act_reasoning`)."""
        return act_reasoning(d.summaries, call, rules)

    def _act_request(
        self, d: _Decision, call: ToolCall, rules: Rules, kind_hint: ReasoningKind
    ) -> ActRequest:
        """The act for ``call``; raises ActValidationError or ValueError."""
        if call.error:
            raise ActValidationError(ErrorCode.bad_request, call.error)
        chunk = call.arguments.get("chunk")
        if not isinstance(chunk, list):
            raise ValueError("chunk must be a list of entries")
        reasoning, kind = self._reasoning(d, call, rules)
        if kind is ReasoningKind.summary:
            kind = kind_hint
        usage = d.usage
        if usage is not None and self.cfg.prices is not None:
            usage = self.cfg.prices.price(usage)
        req = ActRequest(
            obs_id=d.obs.obs_id,
            reasoning=reasoning,
            chunk=[StepInput.model_validate(e) for e in chunk],
            reasoning_kind=kind,
            usage=usage,
        )
        return prepare_act(req, rules, split_mouse=False, pad_to_min=True)

    # ----------------------------------------------------------------- run

    def _told(self, rules: Rules) -> tuple[str, list[ToolSpec]]:
        """The system prompt and the tools of the whole game."""
        settings = self.settings()
        system = zs.system_prompt(rules, settings, self._lessons())
        return system, zs.tool_specs(rules, settings)

    def _first_turn(self, store: RunStore, obs: Observation, rules: Rules) -> UserTurn:
        """The first message, with the first frame."""
        text = zs.frame_text(obs.decision_seconds_left)
        return UserTurn(text, [self._frame_image(store, obs)])

    def _run(self) -> RunSummary:
        sid = self.session_id = self._start()
        self._wait_out_losses(sid)
        store = self._store(sid)
        store.mark_current()
        sc = SessionClock(self.clock)
        sc.write_anchor(store)
        summary = self.summary = RunSummary(session_id=sid)
        view = self.client.session(sid)
        rules = view.rules
        self._wait_out_losses(sid, rules)
        system, tools = self._told(rules)
        #: The last played act's frames by step (``step_frames="all"``); None
        #: until an act has played.
        self._act_frames: dict[int, str] | None = None
        self._sound_lost = False  # said once a game
        self._frame_source = "png"  # the format of the last decision frame file
        folder = self._sound_dir()
        if folder is not None:  # a fresh folder per game: earlier games' files go
            with contextlib.suppress(OSError):  # told at the first sound it loses
                folder.mkdir(parents=True, exist_ok=True)
                for old in folder.glob("*.wav"):
                    old.unlink()
        wait = min(self.cfg.observe_wait_s, rules.observation_max_wait_s)
        turns: list[Turn] = []
        ending = view.ending or view.state in TERMINAL_STATES
        # A resumed session may already have accepted acts.
        self._initial_acts = view.acts_used
        d: _Decision | None = None

        try:
            if ending:
                raise _Ended
            # The first wait may be long: say a place in the queue before it.
            phase = place_words(view) or "Waiting for the first frame."
            report("%s", phase, phase=phase)
            obs = self._await_frame(sid, min(wait, FIRST_FRAME_WAIT_S), first=True)
            report("First frame received.", phase="Preparing the next action.")
            d = _Decision(obs, self.clock())
            self._say_short_cap(sid)
            self._audio(store, obs)  # saved locally; act results carry sound
            turns.append(self._first_turn(store, obs, rules))
            while True:
                d = self._play_decision(
                    sid, store, sc, rules, system, tools, turns, d, summary
                )
        except _Ended as end:
            ending = True
            if end.drain:
                self._wait_for_end(sid, wait)
        except AdapterFatal as err:
            # As on the real-time track: no turn can play any more, so end the
            # game as failed rather than miss every decision until the server
            # ends the match.
            if not self._stays_open(sid, err, summary, summary.own_acts):
                summary.errors.append(str(err))
                summary.agent_failed = True
                report("%s.", err, phase="Waiting for the game to end.")
                ending = True
                if not self._game_over(sid):
                    try:
                        self.client.end(sid)  # the end's usage follows the result
                    except AubgError as end_err:
                        if end_err.network_lost or end_err.foreign:
                            raise  # still open, as far as anyone here knows
                        # it ended by itself meanwhile: its result says how
                    self._wait_for_end(sid, wait)
        except TimeoutError as err:
            summary.errors.append(str(err))

        if summary.gave_up is None:
            report("Waiting for the result.", phase="Waiting for the result.")
            try:
                summary.result = self._result(sid, required=ending)
            except BaseException as err:
                with contextlib.suppress(OSError):
                    self._keep_late(store, d)
                self._result_unread(sid, store, summary, err)
                raise
        if summary.result is not None:
            store.save_result(summary.result)
            self._keep_late(store, d)
            # Only once the game has ended: an end sent while it still closes
            # would be the participant's end of a game that ended by itself.
            self._end_with_usage(sid, store)
        self._keep_end(store, summary)
        return summary

    def _keep_late(self, store: RunStore, d: _Decision | None) -> None:
        """Keep the usage of the calls no act carried when the game ended."""
        if d is None:
            return
        # An agent that reports usage only when its turn ends (antigravity) hands
        # over what no act carried.
        late = getattr(self.adapter, "unreported_usage", None)
        if callable(late):
            d.usage = merge_usage(d.usage, late())
        self._unsend(store, d)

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
        """Play one decision; returns the next one (or raises _Ended)."""
        wait = min(self.cfg.observe_wait_s, rules.observation_max_wait_s)
        margin = self.cfg.decision_margin_s
        d.timing = ActTiming(obs_received=d.at)
        report(
            "Preparing act %s.", summary.acts + 1, phase="Preparing the next action."
        )
        while True:
            left = self._left(d)
            if left <= margin or d.refusals >= self.cfg.max_refusals:
                return self._missed(sid, store, turns, d, wait, summary)
            self._trim_images(turns)
            inp = ConverseInput(
                system,
                tools,
                turns,
                timeout_s=max(self.cfg.min_model_timeout_s, left - margin),
            )
            report(
                "Requesting a model decision.", phase="Waiting for a model decision."
            )
            if d.timing.model_request is None:
                d.timing.model_request = self.clock()
            try:
                self.trace.request(inp, obs_ref=d.obs.obs_id)
                turn = self._call_tools(inp)
            except AdapterFatal:
                raise  # the agent cannot play on: run() ends the game as failed
            except AdapterError as err:
                d.timing.model_failed = True
                summary.fallbacks += 1
                self._model_failed(err)
                store.log_act({"obs_id": d.obs.obs_id, "model_error": str(err)})
                return self._missed(sid, store, turns, d, wait, summary)
            d.timing.model_end = self.clock()
            d.rounds += 1
            # Each provider response is priced before combining tool-only turns
            # with the eventual act. Missing usage remains an unpriced call.
            self._lost_calls -= 1
            self._count_answer(turn.usage)
            usage = turn.usage or Usage(calls=1, model=self.adapter.model)
            if self.cfg.prices is not None:
                usage = self.cfg.prices.price(usage)
            d.usage = merge_usage(d.usage, usage)
            if turn.reasoning and self.cfg.provider_reasoning:
                d.summaries.append(turn.reasoning)
            turns.append(turn.assistant)
            self._turn_answered(turn)
            if not turn.assistant.tool_calls:
                return self._missed(sid, store, turns, d, wait, summary)

            results: list[ToolResult] = []
            nxt: _Decision | None = None
            for call in turn.assistant.tool_calls:
                if nxt is not None:
                    results.append(
                        ToolResult(call.id, call.name, zs.ALREADY_ENDED, is_error=True)
                    )
                    continue
                if call.name == zs.FRAMES_TOOL and self._frames_on():
                    results.append(self._frames(store, d, call))
                    continue
                if call.name != zs.ACT_TOOL:
                    results.append(
                        ToolResult(
                            call.id,
                            call.name,
                            zs.unknown_tool_text(call.name, tools),
                            is_error=True,
                        )
                    )
                    continue
                result, nxt = self._act(sid, store, sc, rules, d, call, turn, summary)
                results.append(result)
            turns.append(ToolResultsTurn(results))
            if nxt is not None:
                return nxt

    def _act(
        self,
        sid: str,
        store: RunStore,
        sc: SessionClock,
        rules: Rules,
        d: _Decision,
        call: ToolCall,
        turn: ModelTurn,
        summary: RunSummary,
    ) -> tuple[ToolResult, _Decision | None]:
        """Send one act call; the tool result and, if the decision ended, the
        next decision."""
        wait = min(self.cfg.observe_wait_s, rules.observation_max_wait_s)
        try:
            req = self._act_request(d, call, rules, turn.reasoning_kind)
        except ActValidationError as err:
            d.refusals += 1
            summary.refusals += 1
            self.trace.event("refusal", text=err.detail)
            self._log_not_sent(store, d.obs, err.code.value, err.detail)
            text = self._refused(d, err.code.value, err.detail)
            return ToolResult(call.id, call.name, text, is_error=True), None
        except ValueError as err:  # pydantic ValidationError is a ValueError
            d.refusals += 1
            summary.refusals += 1
            detail = str(err).splitlines()[0]
            self.trace.event("refusal", text=detail)
            self._log_not_sent(store, d.obs, "bad_chunk", detail)
            text = self._refused(d, "bad_chunk", detail)
            return ToolResult(call.id, call.name, text, is_error=True), None

        assert d.timing is not None
        d.timing.act_sent = self.clock()
        report(
            "Sending act %s; waiting for the act reply.",
            summary.acts + 1,
            phase="Waiting for the act reply.",
        )
        try:
            reply = self._send_paused(sid, req, d.timing.record(sc))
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
            if err.status == 409 and err.code == "not_playing":
                if err.maybe_played or err.sent_before:  # it may have ended the game
                    self._usage_after_loss(store, d, summary, self._look_at(sid), err)
                raise _Ended from err
            self._note_stale(err.code)
            if err.code in RETRY_OBSERVE_CODES or err.status == 409:
                # Not applied. If the frame moved on, the decision was missed;
                # if the same frame still waits, the decision stays open. The
                # refused act carried this usage: logged before the wait, so a
                # game that ends during it never sends the same calls again with
                # its end, and the retry carries only the calls after it.
                self._log_refused(store, d)
                obs = self._await_frame(sid, wait)
                if obs.obs_id == d.obs.obs_id:
                    d.refusals += 1
                    summary.refusals += 1
                    text = self._refused(d, err.code or "conflict", err.detail)
                    return ToolResult(call.id, call.name, text, is_error=True), None
                nxt = _Decision(obs, self.clock())
                text = zs.expired_text(obs.decision_seconds_left)
                images = [self._frame_image(store, obs)]
                return ToolResult(call.id, call.name, text, images, True), nxt
            if err.status in (400, 422):
                d.refusals += 1
                summary.refusals += 1
                self._log_refused(store, d)  # as above: the refused act sent it
                text = self._refused(d, err.code, err.detail)
                return ToolResult(call.id, call.name, text, is_error=True), None
            # A lost reply can hide an applied act. Use the session check we
            # already make here to avoid sending that act's usage twice.
            view = None if err.network_lost else self._look_at(sid)
            if err.foreign or err.status == 0 or err.status >= 500:
                self._usage_after_loss(store, d, summary, view, err)
            if view is not None and view.state in TERMINAL_STATES:
                raise _Ended from err  # e.g. a 503 for a game past its wall cap
            raise
        d.timing.reply = self.clock()
        self._note_stale(None)
        summary.acts += 1
        report("Act %s completed.", summary.acts, phase="Waiting for the next frame.")
        self._log_zero_shot(store, d, req, reply, sc)
        steps = sum(e.repeat for e in req.chunk)
        if reply.done:
            self._save_last_act(store, reply)
            raise _Ended(drain=False)
        if self.cfg.max_acts is not None and summary.acts >= self.cfg.max_acts:
            report("Ending the game.", phase="Waiting for the game to end.")
            self.client.end(sid)  # the end's usage follows once the result is in
            raise _Ended
        obs = reply.next_observation()
        if obs is None:
            obs = self._await_frame(sid, wait, after=d.obs.obs_id)
        nxt = _Decision(obs, d.timing.reply)
        images = [i for i in (self._sheet_image(store, reply),) if i is not None]
        decision = self._frame_image(store, obs)
        images.append(decision)
        listed = reply.act_frames.frames if reply.act_frames is not None else []
        self._act_frames = {f.step: f.url for f in listed}
        # With step frames, the act owes a frame for every step it played
        # before the next decision frame (``act_frames.steps``: first, last).
        span = reply.act_frames.steps if reply.act_frames is not None else None
        first, last = span if isinstance(span, tuple) else (d.obs.step + 1, obs.step)
        owed = range(first, last) if self._frames_on() else ()
        store.log_act(
            {
                "obs_id": d.obs.obs_id,
                **delivery_row(
                    decision,
                    self._frame_source,
                    [*self._act_frames, obs.step],
                    [*owed, obs.step],
                ),
            }
        )
        shown = (min(self._act_frames), max(self._act_frames)) if listed else None
        audio = self._audio(store, obs)  # the sound of the chunk just played
        sound = self._sound_file(d, obs, audio)
        text = zs.played_text(
            steps,
            obs.decision_seconds_left,
            shown,
            frames_tool=self._frames_on(),
            sound=sound,
        )
        return ToolResult(call.id, call.name, text, images, audio_wav=audio), nxt

    def _refused(self, d: _Decision, code: str, detail: str) -> str:
        """A refusal's tool result. The one that ends the decision (its
        ``max_refusals``-th, or with no time left past the margin) says so,
        as on the real-time track (harness 10)."""
        left = self._left(d)
        ended = (
            d.refusals >= self.cfg.max_refusals or left <= self.cfg.decision_margin_s
        )
        return zs.refused_text(code, detail, left, ended=ended)

    def _missed(
        self,
        sid: str,
        store: RunStore,
        turns: list[Turn],
        d: _Decision,
        wait: float,
        summary: RunSummary,
    ) -> _Decision:
        """Nothing is sent; wait for the server to move on, then show the next
        frame as a new message."""
        summary.missed += 1
        self._unsend(store, d)
        store.log_act(
            {"obs_id": d.obs.obs_id, "missed": True, "rounds": d.rounds, "sent": False}
        )
        report(
            "No act for this frame; waiting for the next one.",
            phase="Waiting for the next frame.",
        )
        obs = self._await_frame(sid, wait, after=d.obs.obs_id)
        nxt = _Decision(obs, self.clock())
        self._audio(store, obs)  # saved locally; act results carry sound
        turns.append(
            UserTurn(
                zs.frame_text(obs.decision_seconds_left, missed=True),
                [self._frame_image(store, obs)],
            )
        )
        return nxt

    def _look_at(self, sid: str) -> SessionView | None:
        try:
            return self.client.session(sid)
        except AubgError:
            return None

    def _usage_after_loss(
        self,
        store: RunStore,
        d: _Decision,
        summary: RunSummary,
        view: SessionView | None,
        err: AubgError,
    ) -> None:
        """Whether *d*'s act went out with its counts, by the acts the game has. The
        server's count is up to two seconds old while the game runs, less than the tries
        of an act take, and it stays old once the game is over: then the same number as
        before proves nothing."""
        over = err.code == "not_playing" or (
            view is not None and view.state in TERMINAL_STATES
        )
        if view is not None and view.acts_used > self._initial_acts + summary.acts:
            self._log_usage(store, d)
        else:
            self._unsend(store, d, sure=view is not None and not over)

    def _unsend(self, store: RunStore, d: _Decision, *, sure: bool = True) -> None:
        """*d*'s calls went out on no act the server keeps: logged, and kept for
        the game's end. Not *sure*: the act may have played, with these counts. The
        end then names the calls without their tokens, so that the board never adds
        them twice and shows the cost as partial."""
        pending = d.usage
        self._log_usage(store, d, unsent=True)
        if pending is not None:
            if not sure:
                pending = Usage(calls=1 if pending.calls is None else pending.calls)
            elif self.cfg.prices is not None:
                pending = self.cfg.prices.price(pending)
            self._unsent = merge_usage(self._unsent, pending)

    def _log_refused(self, store: RunStore, d: _Decision) -> None:
        """The server refused the act that carried *d*'s calls: it need not keep
        their counts, so the game's end names them without."""
        if d.usage is not None:
            self._refused_calls += 1 if d.usage.calls is None else d.usage.calls
        self._log_usage(store, d)

    def _log_usage(
        self, store: RunStore, d: _Decision, *, unsent: bool = False
    ) -> None:
        if d.usage is not None:
            usage = d.usage
            if self.cfg.prices is not None:
                usage = self.cfg.prices.price(usage)
            self.ledger.add(d.obs.obs_id, usage)
            store.log_usage(
                {
                    "obs_id": d.obs.obs_id,
                    **({"unsent": True} if unsent else {}),
                    **usage.model_dump(exclude_none=True),
                }
            )
            d.usage = None

    def _log_zero_shot(
        self,
        store: RunStore,
        d: _Decision,
        req: ActRequest,
        reply: ActReply,
        sc: SessionClock,
    ) -> None:
        store.save_last_reply(reply)
        record: dict[str, Any] = {
            "obs_id": d.obs.obs_id,
            "step": d.obs.step,
            "reasoning": req.reasoning,
            **self.client.reasoning_note(store.session_id),
            "reasoning_kind": req.reasoning_kind,
            "chunk": [e.model_dump(exclude_defaults=True) for e in req.chunk],
            "rounds": d.rounds,
            "refusals": d.refusals,
            "reply_step": reply.step,
            "done": reply.done,
            "reason": reply.reason,
        }
        if d.timing is not None:
            record["timing"] = d.timing.record(sc)
        tokens = usage_tokens(req.usage)
        if tokens:
            record["tokens"] = tokens
        store.log_act(record)
        if req.usage is not None:
            self.ledger.add(d.obs.obs_id, req.usage)
            store.log_usage(
                {"obs_id": d.obs.obs_id, **req.usage.model_dump(exclude_none=True)}
            )
        d.usage = None
