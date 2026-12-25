"""Sample harness, style "json": observe -> model -> act, until the match ends.

The default paused harness is the zero-shot tool harness
(:mod:`aubg.harness.tool_loop`); :func:`run_session` picks by ``config.style``.

The loop uses only the public API. Per decision it shows the model the frame
waiting for a decision (and the last chunk's contact sheet), asks for
``{"reasoning", "chunk", "notes"?}``, checks the answer locally, sends it and
logs everything under ``./aubg-runs/<session_id>/``. The notes file is the
model's only memory across decisions.

Failure handling:

* the model fails or answers badly -> a short no-input act, so the match goes on;
* the server refuses the act (400/422) -> the refusal is shown to the model on
  the same frame; after ``max_refusals`` refusals in a row a no-input act is sent;
* the frame moved on (409 stale/expired) -> observe again.
"""

from __future__ import annotations

import contextlib
import re
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aubg import __version__, still
from aubg.act import ActValidationError, neutral_act, prepare_act, truncate_utf8
from aubg.adapters import isolation
from aubg.adapters.base import (
    ENDS_GAME,
    Adapter,
    AdapterError,
    AdapterFatal,
    ConverseInput,
    Decision,
    DecisionInput,
    ImageInput,
    ModelTurn,
)
from aubg.api import FIRST_FRAME_WAIT_S, AubgClient, AubgError
from aubg.harness.crash import HarnessCrashed
from aubg.harness.limits import ModelLimits
from aubg.harness.notes import NotesFile
from aubg.harness.prompt import (
    json_harness_version,
    summarize_chunk,
    system_prompt,
    turn_text,
)
from aubg.harness.result import RESULT_LOSS_S, mark_result_unread, wait_for_result
from aubg.harness.trace import HarnessTrace, SessionStore
from aubg.harness.version import REFERENCE_RULES
from aubg.harness.zero_shot import ACT_TOOL, REALTIME_TURN_BUDGET_S
from aubg.media import model_image, read_picture
from aubg.progress import (
    machine_start_words,
    place_words,
    read_queued_words,
    report,
)
from aubg.public_names import public_model
from aubg.receipt import Launch
from aubg.store import RunStore
from aubg.timing import ActTiming, SessionClock, usage_tokens
from aubg.usage import PriceTable, UsageLedger, write_model_rerouted, write_rate_limits
from aubg.wire.models import (
    TERMINAL_STATES,
    ActReply,
    ActRequest,
    AgentInfo,
    EndReason,
    LatencyStats,
    Observation,
    ObservationEnded,
    ObservationNone,
    ReasoningBudget,
    Region,
    RegionChoice,
    Result,
    Rules,
    SessionState,
    Setting,
    StepInput,
    Track,
    Usage,
)

# asyncio copies the context for the streaming loop. A mutable launch belongs
# to just one run, including the exception path after a session was allocated.
_launch: ContextVar[Launch | None] = ContextVar("launch", default=None)

HARNESS_NAME = "aubg-sample-harness"
RETRY_OBSERVE_CODES = frozenset({"obs_stale", "obs_expired", "act_in_flight"})


def declared_budget(adapter: Adapter) -> ReasoningBudget | None:
    """The reasoning budget a game start declares for ``adapter``: the effort it
    sends the model (its ``effort``), when that is one of the wire's named budgets.
    None for an adapter that sends no effort, and for an effort the wire does not
    name (it is not mapped, and ``custom`` is only for a token budget)."""
    effort = getattr(adapter, "effort", None)
    if not isinstance(effort, str) or effort == ReasoningBudget.custom:
        return None
    try:
        return ReasoningBudget(effort)
    except ValueError:
        return None


#: Distinct model-call error texts reported per game (each once); later new
#: texts are not reported, so an error text that varies cannot flood the log.
MAX_DISTINCT_ERRORS = 20
MAX_ERROR_TEXT_BYTES = 500


@dataclass
class HarnessConfig:
    label: str
    track: Track = Track.t1
    session_id: str | None = None  # resume this session instead of starting one
    client_token: str | None = None
    max_acts: int | None = None  # end the match after this many acts
    observe_wait_s: float = 60.0
    decision_margin_s: float = 15.0
    min_model_timeout_s: float = 5.0
    #: The last chunk's contact sheet to the model. None: the style's default
    #: (json: on; zero-shot: off).
    send_sheet: bool | None = None
    #: Sound to the model. None: the style's default (zero-shot: on, for adapters
    #: that take sound; json and real-time: off).
    send_audio: bool | None = None
    save_audio: bool = True
    max_refusals: int = 3
    #: The paused harness: "zero-shot" (tools, one conversation; the default)
    #: or "json" (one JSON answer per decision with a notes file).
    style: str = "zero-shot"
    #: Zero-shot: images of the newest this many image-bearing messages stay.
    keep_image_messages: int = 3
    #: ``"all"`` (default): ask for every frame an act played; the zero-shot harness then
    #: keeps them and gives the model a ``frames`` tool to open them.
    step_frames: str | None = "all"
    #: Zero-shot: a lessons file whose text goes after the rules (version
    #: ``...-lessons``); the agent's own notes from earlier matches.
    lessons_path: str | Path | None = None
    max_idle_polls: int | None = None  # give up after this many empty polls
    runs_root: str | Path | None = None
    prices: PriceTable | None = None
    # Setting and placement (one API flag). Paused is the default.
    setting: Setting = Setting.standard
    region: RegionChoice = "auto"
    rtt_hint_ms: dict[Region, float] | None = None
    # Realtime only (``aubg.harness.realtime``).
    realtime_model_timeout_s: float = 30.0
    realtime_start_poll_s: float = 2.0
    realtime_start_timeout_s: float | None = None  # None: wait in the queue
    realtime_frame_wait_s: float = 30.0
    #: ``act_rule == "action_end"``: how long to wait for an act's ack, which
    #: names the tick the action ends on, before estimating that tick.
    realtime_ack_wait_s: float = 5.0
    #: The real-time tool loop (``aubg.harness.realtime_tools``, the agent CLI
    #: adapters): seconds one decision may take across all of its model calls
    #: (its act and ``frames`` calls); each call gets what is left of it. The
    #: paused track's 110 s ``decision_budget_s``.
    realtime_turn_timeout_s: float = REALTIME_TURN_BUDGET_S

    #: Send the provider's reasoning text with each act (it is shown publicly).
    #: False: only the ``reasoning`` the model writes itself.
    provider_reasoning: bool = True

    trace: bool | None = None
    #: Called once with the game's session id, as soon as it is known.
    on_session: Callable[[str], None] | None = None

    def __post_init__(self) -> None:
        # Older callers pass None explicitly; keep the request and tools aligned.
        if self.step_frames is None:
            self.step_frames = "all"


@dataclass
class RunSummary:
    session_id: str
    acts: int = 0
    fallbacks: int = 0
    #: How many of ``acts`` were the harness's own neutral ones: the model had none.
    neutral_acts: int = 0
    refusals: int = 0
    missed: int = 0  # zero-shot: decisions that ended without an act
    result: Result | None = None
    errors: list[str] = field(default_factory=list)
    setting: Setting = Setting.standard
    latency: LatencyStats | None = None  # realtime: the server's latest stats
    #: Realtime: what happened to the stream (:mod:`aubg.stream_record`); None when
    #: the game never streamed.
    stream: dict[str, Any] | None = None
    #: Why the client stopped before the server said the game was over: a stream that
    #: is gone (the match may go on without its agent, however many acts it sent), an
    #: agent that could not play on in a resumed game, or a network lost for longer than
    #: a paused game waits. None otherwise.
    gave_up: str | None = None
    #: The words for the participant when the client crashed and ended the game
    #: with a crash report (:mod:`aubg.harness.crash`); None otherwise.
    crash: str | None = None
    #: Why the game counts as lost on this side: it ended without one act, or while
    #: the computer slept (:mod:`aubg.still`); None otherwise.
    lost: str | None = None
    #: The agent could not play on and the harness ended the game (its CLI
    #: exited with no restart left): a failed game, however many acts it sent.
    agent_failed: bool = False
    #: How many times the agent's CLI was started again in the game, for an
    #: adapter that restarts it (None: the adapter does not). A restarted agent
    #: lost the game's earlier conversation: not a clean play.
    agent_restarts: int | None = None
    #: What the model provider's limits cost the game
    #: (:meth:`aubg.harness.limits.ModelLimits.total`); None: it did not start.
    model_limits: dict[str, Any] | None = None
    #: The changes of the model that the agent reported
    #: (:func:`aubg.usage.write_model_rerouted`); None: not known.
    model_rerouted: list[dict[str, Any]] | None = None
    #: Why the newest model call failed; None when it was answered.
    last_call_failed: str | None = None
    #: The most seconds a decision gave the model, when it never answered in time; None
    #: once it answered, or a call failed for another reason.
    never_in_time_s: float | None = None

    @property
    def own_acts(self) -> int:
        """The accepted acts that were the model's own."""
        return self.acts - self.neutral_acts


def game_waits_s(rules: Rules) -> float:
    """How long a Synchronous game waits for a silent player. It ends once more than
    ``max_misses_in_row`` decisions in a row are missed, each after its budget; the
    one the player was in has used part of its own, so it is not counted."""
    return rules.max_misses_in_row * rules.decision_budget_s


def resume_limit(
    setting: Setting, rules: Rules | None = None, away_s: float = 0.0
) -> str:
    """How long an open game waits for its player (:func:`game_waits_s`), who has been
    away for *away_s* already. The minutes are rounded down. No *rules*: the reference
    ones."""
    if setting == Setting.realtime:
        return "The match goes on without you and counts, so resume now."
    minutes = int((game_waits_s(rules or REFERENCE_RULES) - away_s) / 60)
    if away_s and minutes < 1:
        return "It has waited about as long as it can, so it may have ended by now."
    about = minutes - minutes % 5 if minutes >= 10 else max(1, minutes)
    return (
        f"Resume within about {about} minute{'s' if about > 1 else ''}, or the game"
        " ends as agent_timeout."
    )


def resume_words(
    sid: str,
    state: str | None = "playing",
    setting: Setting | None = None,
    rules: Rules | None = None,
    away_s: float = 0.0,
) -> str:
    """What to tell a player about an open game that no ``aubg play`` of theirs
    plays: that it goes on, the command that resumes it and, when the setting is
    known and the game has started, how long it waits. *state* None: unknown.
    *away_s*: how long the server has not heard from the player already."""
    if state is None:
        still = "may still be running"
    elif state in (SessionState.queued, SessionState.starting):
        still, setting = "is still waiting to start", None
    else:
        still = "is still running"
    return (
        f"Your game {still}. Resume with: aubg play --session {sid}"
        " (add the --adapter and options you used)"
        + (f". {resume_limit(setting, rules, away_s)}" if setting is not None else "")
    )


#: What providers and model servers say when the text no longer fits in the model's
#: context: Anthropic, OpenAI and OpenRouter, Google, vLLM and other servers.
CONTEXT_FULL = re.compile(
    r"prompt is too long|context_length_exceeded|context_window_exceeded"
    r"|input token count .{0,40}exceeds the maximum"
    r"|(?:maximum|model's) context length|exceeds? the (?:available )?context",
    re.IGNORECASE,
)


class SampleHarness:
    #: Whether a game is one conversation, whose text grows with every act.
    one_conversation = False

    def __init__(
        self,
        client: AubgClient,
        adapter: Adapter,
        config: HarnessConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.client = client
        self.adapter = adapter
        self.cfg = config
        self.clock = clock
        self.ledger = UsageLedger()
        self.trace = HarnessTrace(adapter, config.trace)
        #: The model calls that met a provider limit (``model_limits.json``).
        self.limits = ModelLimits(clock, adapter)
        self._rerouted_to: RunStore | None = None
        self._rerouted: list[dict[str, Any]] | None = None
        # Model calls no act carried, reported once with the game's end.
        self._unsent: Usage | None = None
        # Model calls whose token counts no act and no report holds yet: one that
        # is running or failed, or whose answer came without counts.
        self._uncounted_calls = 0
        #: The game is over or ending and only its result is still to be read, so a
        #: failed read leaves no game to end with a crash report.
        self.ending_seen = False
        #: The adapter error texts already reported, so a failing model is
        #: named once per distinct error instead of once per call.
        self._adapter_errors: set[str] = set()
        self._full_said = False
        self._last_failure: str | None = None  # of the newest model call
        self._asked_s = 0.0  # the time the newest model call had
        self._late_s: float | None = None  # the most a call without an answer had
        self._only_late = True  # no call did anything else so far
        self._model_failures = 0
        self._no_act_turns = 0  # in a row
        #: The game being played and its summary, once it started (the crash
        #: guard, :mod:`aubg.harness.crash`, ends that game).
        self.session_id: str | None = None
        self.summary: RunSummary | None = None
        self.rules = REFERENCE_RULES  # the game's own once its view is read

    # ------------------------------------------------------------------ setup

    def _store(self, sid: str) -> RunStore:
        store = SessionStore(sid, self.cfg.runs_root, self.trace)
        track = (
            "track2"
            if self.cfg.setting == Setting.realtime
            else "track3"
            if self.cfg.track == Track.t2
            else "track1"
        )
        self.trace.writer.bind(sid, track_id=track)
        bind = getattr(self.adapter, "bind_session", None)
        if callable(bind) and not self.trace.from_cli:
            bind(sid, self.harness_version())
        self.limits.keep(store, resumed=self.cfg.session_id is not None)
        self._rerouted_to = store
        return store

    def keep_rerouted(self) -> list[dict[str, Any]] | None:
        """Write the changes of the model once, on whatever way the play ends."""
        store, self._rerouted_to = self._rerouted_to, None
        if store is not None:
            self._rerouted = write_model_rerouted(
                store, self.adapter, resumed=self.cfg.session_id is not None
            )
        return self._rerouted

    def say_model_notes(self, summary: RunSummary) -> None:
        """Put what the run folder says about the model (its changes, its provider's
        limits) into *summary*: the same on every way a game ends, a crash too."""
        if self.limits.kept:
            summary.model_limits = self.limits.total()
        summary.model_rerouted = self.keep_rerouted()
        summary.last_call_failed = self._last_failure
        summary.never_in_time_s = self._late_s if self._only_late else None

    def _count_answer(self, usage: Usage | None) -> None:
        """An answer's counts are kept: for an act the server took, or for the end."""
        if usage is not None and usage.input_tokens is not None:
            self._uncounted_calls -= 1

    def _call_tools(self, inp: ConverseInput) -> ModelTurn:
        self._uncounted_calls += 1
        self._asked_s = inp.timeout_s
        try:
            turn: ModelTurn = self.limits.watch(
                self.adapter,
                lambda: self.adapter.converse(inp),  # type: ignore[attr-defined]
            )
        except AdapterFatal as err:
            self._no_later_call(err)
            raise
        self._last_failure = None
        self._only_late = False
        self.trace.response(turn)
        return turn

    def _start(self) -> str:
        sid = self._start_or_resume()
        if self.cfg.on_session is not None:
            self.cfg.on_session(sid)
        if (launch := _launch.get()) is not None:
            launch.session_id = sid
        return sid

    def _wait_out_losses(self, sid: str, rules: Rules = REFERENCE_RULES) -> None:
        """A lost network does not end the game: its calls keep trying for as long as
        the server holds it."""
        self.rules = rules
        self.client.wait_out_losses(sid, game_waits_s(rules))

    def _start_or_resume(self) -> str:
        if self.cfg.session_id:
            report(
                "Resuming game %s; waiting for the first frame.",
                self.cfg.session_id,
                phase="Waiting for the first frame.",
            )
            return self.cfg.session_id
        report(
            "Requesting a game; waiting for the start response.",
            phase="Waiting for the start response.",
        )
        agent = AgentInfo(
            model=public_model(self.adapter.model)[:120],
            provider=self.adapter.provider,
            harness=HARNESS_NAME,
            harness_version=self.harness_version(),
            reasoning_budget=declared_budget(self.adapter),
        )
        try:
            created = self.client.start(
                self.cfg.label,
                client_token=self.cfg.client_token,
                track=self.cfg.track,
                agent=agent,
                setting=self.cfg.setting,
                region=self.cfg.region,
                rtt_hint_ms=self.cfg.rtt_hint_ms,
                attach_existing=False,
                step_frames=self.cfg.step_frames,  # type: ignore[arg-type]
            )
        except AubgError as err:
            if err.status == 409 and err.body.get("session_id"):
                sid = err.body["session_id"]
                raise AubgError(
                    409,
                    "session_open",
                    f"{resume_words(sid, err.body.get('state'))}. This play command "
                    "did not attach; if another client plays that game, stop it first.",
                    err.body,
                ) from err
            raise
        report(
            "Game %s returned state %s; waiting for the first frame.",
            created.session_id,
            created.state.value,
            phase="Waiting for the first frame.",
        )
        return created.session_id

    style = "json"

    def harness_version(self) -> str:
        """``harness-<N>-json...`` (:mod:`aubg.harness.version`)."""
        return json_harness_version(
            send_sheet=self._sheet_on(),
            send_audio=self._audio_on(),
            decision_margin_s=self.cfg.decision_margin_s,
            max_refusals=self.cfg.max_refusals,
        )

    # ------------------------------------------------------------------- steps

    def _images(
        self, store: RunStore, obs: Observation, last: ActReply | None
    ) -> list[ImageInput]:
        png = read_picture(self.client.file, obs.image)
        store.save_bytes("obs", obs.image, png)
        data, mime = model_image(png)
        images = [ImageInput(data, mime, "Decision frame (now):")]
        af = last.act_frames if last is not None else None
        if self._sheet_on() and af is not None and af.sheet:
            sheet = read_picture(self.client.file, af.sheet)
            store.save_bytes("frames", af.sheet, sheet)
            sdata, smime = model_image(sheet)
            images.append(
                ImageInput(sdata, smime, "Contact sheet of the chunk you just played:")
            )
        return images

    def _audio_on(self) -> bool:
        """Whether the model is sent sound."""
        return bool(self.cfg.send_audio)

    def _sheet_on(self) -> bool:
        """Whether the model is sent the last chunk's contact sheet (on unless
        turned off)."""
        return self.cfg.send_sheet is not False

    def _audio(self, store: RunStore, obs: Observation) -> bytes | None:
        send = self._audio_on()
        if not (send or self.cfg.save_audio) or not obs.audio:
            return None
        wav = self.client.file(obs.audio)
        if self.cfg.save_audio:
            store.save_bytes("obs", obs.audio, wav)
            if obs.audio_layout:
                store.save_bytes(
                    "obs", obs.audio_layout, self.client.file(obs.audio_layout)
                )
        return wav if send else None

    def _decide(self, inp: DecisionInput) -> Decision | None:
        self._uncounted_calls += 1
        self._asked_s = inp.timeout_s
        try:
            decision: Decision = self.limits.watch(
                self.adapter, lambda: self.adapter.decide(inp)
            )
            self._last_failure = None
            self._only_late = False
            return decision
        except AdapterFatal as err:
            self.trace.event("failed_call")
            self._no_later_call(err)
            raise
        except AdapterError as err:
            self.trace.event("failed_call")
            self._model_failed(err)
            return None

    def _not_played_on(self, own_acts: int) -> bool:
        """Whether this command resumed a game and none of its model's acts was
        accepted yet (*own_acts*: how many were, without the harness's neutral ones).
        What fails then is the command (its key, login, model name, program or
        folder), not the game, so it never ends the game."""
        return self.cfg.session_id is not None and not own_acts

    def _stays_open(
        self, sid: str, err: AdapterFatal, summary: RunSummary, own_acts: int
    ) -> bool:
        """Whether the game outlives an agent that cannot play on
        (:meth:`_not_played_on`); says so when it does."""
        if not self._not_played_on(own_acts):
            return False
        try:
            view = self.client.session(sid)
        except AubgError:
            pass  # it cannot say: the game is not ended on a guess
        else:
            if view.ending or view.state in TERMINAL_STATES:
                return False  # it ended by itself: its result says how
        said = str(err).removesuffix(ENDS_GAME)
        summary.errors.append(said)
        summary.gave_up = said
        self.limits.left_open()
        report("%s. The game stays open.", said, phase="Stopped; the game is open.")
        return True

    def _no_later_call(self, err: AdapterFatal) -> None:
        """Keep why no later call can succeed: a refused key or model name, mostly."""
        self._only_late = False
        text = (str(err) or type(err).__name__).removesuffix(ENDS_GAME)
        self._last_failure = truncate_utf8(text, MAX_ERROR_TEXT_BYTES)

    def _model_failed(self, err: AdapterError) -> None:
        """Name each distinct model error text once per game (at most
        ``MAX_DISTINCT_ERRORS`` texts, each cut to ``MAX_ERROR_TEXT_BYTES``), and
        say the count at 2, 4, 8, ... failures, so repeats are not silent."""
        self._model_failures += 1
        if err.timed_out:
            self._late_s = max(self._late_s or 0.0, self._asked_s)
        else:
            self._only_late = False
        if err.limited:
            self._uncounted_calls -= 1  # refused before it ran: nothing to count
        text = truncate_utf8(str(err) or type(err).__name__, MAX_ERROR_TEXT_BYTES)
        self._last_failure = text
        if (
            text not in self._adapter_errors
            and len(self._adapter_errors) < MAX_DISTINCT_ERRORS
        ):
            self._adapter_errors.add(text)
            report("Model call failed: %s", text)
            if (
                self.one_conversation
                and not self._full_said
                and CONTEXT_FULL.search(str(err))
            ):
                self._full_said = True
                report(
                    "The game's conversation no longer fits in the model's context, so "
                    "every further call will be refused. Stop this command now and "
                    "resume the game with aubg play --session and the same options: it "
                    "goes on with an empty conversation."
                )
        elif self._model_failures.bit_count() == 1:
            report(
                "Model calls failed so far: %d. Last: %s", self._model_failures, text
            )

    def _turn_answered(self, turn: ModelTurn) -> None:
        """Say what the agent answers when turns pass without an act: at 2, 4,
        8, ... turns in a row, its last answer cut to ``MAX_ERROR_TEXT_BYTES``
        (a turn with an act call starts the count again)."""
        if any(call.name == ACT_TOOL for call in turn.assistant.tool_calls):
            self._no_act_turns = 0
            return
        if turn.assistant.tool_calls:
            return  # another tool: the turn goes on
        self._no_act_turns += 1
        if self._no_act_turns < 2 or self._no_act_turns.bit_count() != 1:
            return
        said = turn.assistant.text.strip()
        if said:
            report(
                "%d turns in a row without an act. The agent answered: %s",
                self._no_act_turns,
                truncate_utf8(said, MAX_ERROR_TEXT_BYTES),
            )
        else:
            report(
                "%d turns in a row without an act. The agent answered without text%s.",
                self._no_act_turns,
                f" (stop reason: {turn.stop_reason})" if turn.stop_reason else "",
            )

    def _send_paused(
        self, sid: str, req: ActRequest, timing: dict[str, Any] | None = None
    ) -> ActReply:
        """Record the actual request, including rejected attempts and neutral fallbacks."""
        self.trace.safely(self.trace.sent, req, timing)
        emit = self.trace.writer.emit
        try:
            reply = self.client.act(sid, req)
        except AubgError as err:
            if 400 <= err.status < 500:
                emit("harness", "refusal", obs_ref=req.obs_id, text=err.detail)
            raise
        emit("harness", "ack", obs_ref=req.obs_id)
        return reply

    def _request(
        self, obs: Observation, rules: Rules, d: Decision
    ) -> tuple[ActRequest, str | None]:
        """Build and check the act; on a local refusal return a no-input act and
        the refusal text."""
        if not self.cfg.provider_reasoning:
            d = d.without_provider_reasoning()
        usage = d.usage
        if usage is not None and self.cfg.prices is not None:
            usage = self.cfg.prices.price(usage)
        try:
            req = ActRequest(
                obs_id=obs.obs_id,
                reasoning=truncate_utf8(d.reasoning, rules.reasoning_max_bytes),
                chunk=[StepInput.model_validate(e) for e in d.chunk],
                reasoning_kind=d.reasoning_kind,
                reasoning_compacted=d.reasoning_compacted,
                usage=usage,
            )
            return prepare_act(req, rules, pad_to_min=True), None
        except ActValidationError as err:
            detail = err.detail
        except ValueError as err:  # pydantic ValidationError is a ValueError
            detail = f"bad chunk: {str(err).splitlines()[0]}"
        fallback = neutral_act(
            obs.obs_id, rules, f"invalid answer ({detail}); no input"
        )
        return prepare_act(fallback, rules), detail

    # -------------------------------------------------------------------- run

    def run(self) -> RunSummary:
        try:
            return self._run()
        finally:
            self.trace.writer.close()

    def _run(self) -> RunSummary:
        sid = self.session_id = self._start()
        self._wait_out_losses(sid)
        store = self._store(sid)
        store.mark_current()
        sc = SessionClock(self.clock)
        sc.write_anchor(store)
        notes = NotesFile(store.notes_path)
        summary = self.summary = RunSummary(session_id=sid)
        view = self.client.session(sid)
        rules = view.rules
        self._wait_out_losses(sid, rules)
        system = system_prompt(rules)
        wait = min(self.cfg.observe_wait_s, rules.observation_max_wait_s)

        pending: Observation | None = None
        pending_at: float | None = None  # when ``pending`` reached the harness
        last: ActReply | None = None
        last_action: str | None = None
        feedback: str | None = None
        refusals_in_row = 0
        idle = 0
        ending = view.ending
        completed = view.state in TERMINAL_STATES
        first_frame = True
        if ending:
            report(
                "Game is ending; waiting for the result.",
                phase="Waiting for the game to end.",
            )
        elif (place := place_words(view)) is not None:
            # The first wait for a frame takes up to a minute: say it before that.
            report("%s", place, phase=place)

        while not completed:
            if pending is None:
                hold = min(wait, FIRST_FRAME_WAIT_S) if first_frame else wait
                o = self.client.observe(sid, wait_s=hold)
                if isinstance(o, ObservationEnded):
                    completed = True
                    break
                if isinstance(o, ObservationNone):
                    if o.ending and not ending:
                        report(
                            "Game is ending; waiting for the result.",
                            phase="Waiting for the game to end.",
                        )
                        ending = True
                    if o.state in TERMINAL_STATES:
                        completed = True
                        break
                    phase = (
                        "Waiting for the game to end."
                        if ending
                        else "Waiting for the first frame."
                        if first_frame
                        else "Waiting for the next frame."
                    )
                    if not ending and first_frame:
                        place = read_queued_words(self.client, sid, o)
                        phase = place or machine_start_words(o.machine_start) or phase
                    report("%s Server state: %s.", phase, o.state.value, phase=phase)
                    idle += 1
                    if (
                        not ending
                        and self.cfg.max_idle_polls is not None
                        and idle >= self.cfg.max_idle_polls
                    ):
                        summary.errors.append("gave up waiting for a frame")
                        break
                    continue
                if ending:
                    continue  # we asked to end; wait for the server to finish
                pending, pending_at = o, self.clock()
            obs, pending = pending, None
            idle = 0
            if first_frame:
                report("First frame received.", phase="Preparing the next action.")
                first_frame = False
            report(
                "Preparing act %s.",
                summary.acts + 1,
                phase="Preparing the next action.",
            )

            t0 = self.clock()
            timing = ActTiming(obs_received=pending_at)
            images = self._images(store, obs, last)
            audio = self._audio(store, obs)
            budget = obs.decision_seconds_left - self.cfg.decision_margin_s
            inp = DecisionInput(
                system=system,
                text=turn_text(
                    obs,
                    rules,
                    notes=notes.read(),
                    last_reply=last,
                    last_action=last_action,
                    feedback=feedback,
                ),
                images=images,
                rules=rules,
                notes=notes.read(),
                audio_wav=audio,
                timeout_s=max(self.cfg.min_model_timeout_s, budget),
            )
            timing.model_request = self.clock()
            report(
                "Requesting a model decision.", phase="Waiting for a model decision."
            )
            self.trace.request(inp, obs_ref=obs.obs_id)
            try:
                decision = self._decide(inp)
            except AdapterFatal as err:
                if self._stays_open(sid, err, summary, summary.own_acts):
                    break
                # As in the tools style: no later call can succeed, so end the
                # game as failed rather than miss every decision.
                summary.errors.append(str(err))
                summary.agent_failed = True
                report("%s.", err, phase="Waiting for the game to end.")
                ending = True
                if not self._game_over(sid):
                    try:
                        self.client.end(sid)
                    except AubgError as end_err:
                        if end_err.network_lost:
                            raise  # still open, as far as anyone here knows
                        # it ended by itself meanwhile: its result says how
                continue
            timing.model_end = self.clock()
            neutral = True  # until the model's own act stands
            if decision is None:
                timing.model_failed = True
                summary.fallbacks += 1
                req = prepare_act(neutral_act(obs.obs_id, rules), rules)
                feedback = "your last model call failed; no input was played"
            else:
                timing.first_token_s = decision.first_token_s
                timing.retries = decision.retries
                notes.update(decision.notes)
                req, local_refusal = self._request(obs, rules, decision)
                if local_refusal:
                    self.trace.event("refusal", text=local_refusal)
                    summary.fallbacks += 1
                neutral = local_refusal is not None
                feedback = local_refusal

            timing.act_sent = self.clock()
            report(
                "Sending act %s; waiting for the act reply.",
                summary.acts + 1,
                phase="Waiting for the act reply.",
            )
            try:
                reply = self._send_paused(sid, req, timing.record(sc))
            except AubgError as err:
                timing.reply = self.clock()
                record = {
                    "obs_id": obs.obs_id,
                    "error": err.code,
                    "detail": err.detail,
                    "timing": timing.record(sc),
                }
                store.log_act(record)
                if err.status == 409 and err.code == "not_playing":
                    ending, pending = True, None
                    report(
                        "Game is ending or already ended; waiting for the result.",
                        phase="Waiting for the game to end.",
                    )
                    continue
                if err.code in RETRY_OBSERVE_CODES or err.status == 409:
                    feedback = err.detail
                    report(
                        "Act was not applied; waiting for a frame.",
                        phase="Waiting for the next frame.",
                    )
                    continue
                if err.status in (400, 422):
                    summary.refusals += 1
                    refusals_in_row += 1
                    feedback = err.detail
                    if refusals_in_row >= self.cfg.max_refusals:
                        refusals_in_row = 0
                        neutral = True
                        self._uncounted_calls += 1  # no act carries this one's counts
                        try:
                            reply = self._send_paused(
                                sid, neutral_act(obs.obs_id, rules)
                            )
                        except AubgError as err2:
                            if err2.status == 409 and err2.code == "not_playing":
                                store.log_act(
                                    {
                                        "obs_id": obs.obs_id,
                                        "error": err2.code,
                                        "detail": err2.detail,
                                    }
                                )
                                ending, pending = True, None
                                report(
                                    "Game is ending or already ended; waiting for the result.",
                                    phase="Waiting for the game to end.",
                                )
                                continue
                            summary.errors.append(f"{err2.code}: {err2.detail}")
                            continue
                    else:
                        pending = obs  # same frame, ask the model again
                        continue  # pending_at stays: the frame came then
                elif not err.network_lost and self._game_over(sid):
                    ending, pending = True, None
                    report(
                        "Game already ended; waiting for the result.",
                        phase="Waiting for the game to end.",
                    )
                    continue
                else:
                    raise
            timing.reply = self.clock()
            refusals_in_row = 0
            summary.acts += 1
            summary.neutral_acts += neutral
            report(
                "Act %s completed.", summary.acts, phase="Waiting for the next frame."
            )
            last, last_action = (
                reply,
                summarize_chunk(
                    [e.model_dump(exclude_defaults=True) for e in req.chunk]
                ),
            )
            self._log(
                store, obs, req, reply, self.clock() - t0, timing=timing.record(sc)
            )
            if reply.done:
                completed = True
                break
            pending, pending_at = reply.next_observation(), timing.reply
            if self.cfg.max_acts is not None and summary.acts >= self.cfg.max_acts:
                report("Ending the game.", phase="Waiting for the game to end.")
                end = self.client.end(sid)
                if end.state in TERMINAL_STATES:
                    completed = True
                    break
                ending, pending = True, None

        if summary.gave_up is None:
            report("Waiting for the result.", phase="Waiting for the result.")
            try:
                summary.result = self._result(sid, required=ending or completed)
            except BaseException as err:
                self._result_unread(sid, store, summary, err)
                raise
        if summary.result is not None:
            store.save_result(summary.result)
            self._end_with_usage(sid, store)
        self._keep_end(store, summary)
        return summary

    def _keep_end(self, store: RunStore, summary: RunSummary) -> None:
        """Write what the run folder keeps of a play that is over."""
        total = self.ledger.total()
        if total is not None:
            store.write_json("usage_total.json", total.model_dump(exclude_none=True))
        write_rate_limits(store, self.adapter)
        self.say_model_notes(summary)

    def _result_unread(
        self, sid: str, store: RunStore, summary: RunSummary, err: BaseException
    ) -> None:
        """*err* stopped the read of the result at the end of a play: the caller
        raises it, after the run folder has everything else."""
        if self.ending_seen:
            mark_result_unread(err)
        with contextlib.suppress(OSError):  # a full disk must not hide the error
            self._keep_end(store, summary)
        if (
            isinstance(err, AubgError)
            and self._unsent is not None
            and self._game_over(sid)
        ):
            with contextlib.suppress(OSError):
                self._end_with_usage(sid, store)

    def _log(
        self,
        store: RunStore,
        obs: Observation,
        req: ActRequest,
        reply: ActReply,
        elapsed_s: float,
        *,
        timing: dict[str, Any] | None = None,
    ) -> None:
        store.save_last_reply(reply)
        record: dict[str, Any] = {
            "obs_id": obs.obs_id,
            "step": obs.step,
            "reasoning": req.reasoning,
            "reasoning_kind": req.reasoning_kind,
            "chunk": [e.model_dump(exclude_defaults=True) for e in req.chunk],
            "elapsed_s": round(elapsed_s, 3),
            "reply_step": reply.step,
            "done": reply.done,
            "reason": reply.reason,
        }
        if timing:
            record["timing"] = timing
        tokens = usage_tokens(req.usage)
        if tokens:
            record["tokens"] = tokens
        store.log_act(record)
        usage = req.usage
        self._count_answer(usage)
        if usage is not None:
            self.ledger.add(obs.obs_id, usage)
            store.log_usage(
                {"obs_id": obs.obs_id, **usage.model_dump(exclude_none=True)}
            )

    def _take_unsent(self) -> Usage | None:
        usage, self._unsent = self._unsent, None
        return usage

    def _end_with_usage(self, sid: str, store: RunStore) -> None:
        """Report the calls no act carried with an end on the ended game, so the
        board counts them in the game's cost, or that there were none, where that is
        known. A refusal is logged, never fatal: the game is over either way."""
        usage = self._take_unsent()
        if usage is None:
            if not self._all_calls_sent():
                return
            usage = Usage(calls=0, input_tokens=0, output_tokens=0)
        sent: dict[str, Any] = {"usage": usage.model_dump(exclude_none=True)}
        try:
            self.client.end(sid, usage=usage)
        except AubgError as err:
            sent["refused"] = {"status": err.status, "code": err.code}
        store.write_json("end_usage.json", sent)

    def _all_calls_sent(self) -> bool:
        """Whether the acts of this game are known to have carried the counts of every
        model call. Not known for a game that an earlier command began, nor for an
        agent that reports its last call late or not at all."""
        return (
            bool(self.ledger.entries)
            and self._uncounted_calls == 0
            and self.cfg.session_id is None
            and getattr(self.adapter, "counts_every_call", False)
        )

    def _game_over(self, sid: str) -> bool:
        """Whether the session has reached a terminal state; False if it cannot say.

        An act the game had already ended for is answered 409 ``not_playing``, but
        also with a retryable error until the resends run out: a game that reaches
        its wall cap while an act is in flight can answer it 503 ``unavailable``. The
        session's own state then says whether the game is over, and the harness
        reads the end instead of leaving without its result.
        """
        try:
            return self.client.session(sid).state in TERMINAL_STATES
        except AubgError:
            return False

    def _result(self, sid: str, *, required: bool = False) -> Result | None:
        try:
            return self._fetch_result(sid, required)
        finally:  # what is still to be sent must not hold the command as long
            self.client.leave_queue_wait(sid)

    def _fetch_result(self, sid: str, required: bool) -> Result | None:
        if required:
            self.ending_seen = True
            self.client.wait_out_losses(sid, RESULT_LOSS_S, over=True)
            return wait_for_result(
                self.client.result, sid, clock=self.clock, sleep=self.client._sleep
            )
        for _ in range(3):
            try:
                return self.client.result(sid)
            except AubgError as err:
                if err.code != "not_done":
                    return None
                o = self.client.observe(sid, wait_s=10)
                if isinstance(o, Observation):
                    return None
        return None


def plays_decide(adapter: Adapter) -> bool:
    """False for an adapter that does not implement ``decide`` (it sets
    ``plays_decide = False``): it plays through tools only (the zero-shot
    harness, paused or real-time)."""
    return getattr(adapter, "plays_decide", True) is not False


def plays_realtime_tools(adapter: Adapter) -> bool:
    """True for an adapter that plays through tools only (no ``decide``, and a
    ``converse``): the realtime setting plays it with the real-time tool loop
    (:mod:`aubg.harness.realtime_tools`)."""
    return not plays_decide(adapter) and callable(getattr(adapter, "converse", None))


def refused_where(adapter: Adapter, setting: Setting, style: str) -> str | None:
    """What ``adapter`` cannot play of ``setting`` and ``style``, in words, or
    None when it can play them. The realtime setting needs ``decide`` or tools;
    the paused json style needs ``decide``."""
    if setting == Setting.realtime:
        if plays_decide(adapter) or plays_realtime_tools(adapter):
            return None
        return "the realtime setting: it implements neither decide nor tools"
    if style == "json" and not plays_decide(adapter):
        return "the json harness style: it plays through tools only"
    return None


def run_session(
    client: AubgClient,
    adapter: Adapter,
    config: HarnessConfig,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> RunSummary:
    """Play one session with the sample harness and return its summary.

    ``config.setting == realtime`` runs the realtime loop
    (:mod:`aubg.harness.realtime`, needs the ``realtime`` extra), or for an
    adapter that plays through tools only the real-time tool loop
    (:mod:`aubg.harness.realtime_tools`); paused otherwise. A paused game the
    harness crashes in is ended with a crash report, then ``HarnessCrashed`` is
    raised with the run's summary (:mod:`aubg.harness.crash`). A paused game that
    loses the network is never ended for it: its calls keep trying for as long as the
    server holds the game, then ``HarnessCrashed`` is raised with the game left open.
    """
    if config.lessons_path is not None and (
        config.setting == Setting.realtime or config.style != "zero-shot"
    ):
        raise ValueError("a lessons file needs the paused zero-shot harness")
    if config.lessons_path is not None:
        Path(config.lessons_path).read_text("utf-8")  # unreadable: fail before start
    where = refused_where(adapter, config.setting, config.style)
    if where is not None:
        # Refused before a game is requested: every decide call would fail.
        raise AdapterError(f"the {adapter.name} adapter cannot play {where}")
    # A resume carries the old ID but cannot attest the original launch.
    # Mask any enclosing launch, even when this invocation takes no turns.
    launch = None if config.session_id else Launch.capture(adapter, isolation.SWITCH)
    token = _launch.set(launch)
    try:
        player = still.Player(
            config.runs_root, getattr(client, "_api_key", None), adapter.model
        )
        with still.watching(player) as watch:
            try:
                summary = _play_session(client, adapter, config, clock)
            except HarnessCrashed as crashed:
                # A fault of the server's or the network's is not this computer's.
                if not isinstance(crashed.__cause__, AubgError):
                    _note_crash(player, crashed.summary, config)
                raise
            watch.check()
            if summary.result is not None:
                summary.lost = still.note_end(
                    watch.player,
                    summary.session_id,
                    summary.result.reason,
                    summary.own_acts,
                    resumed=config.session_id is not None,
                    still_s=watch.still_s,
                    agent_failed=summary.agent_failed,
                    call_failed=summary.last_call_failed,
                    late_s=summary.never_in_time_s,
                )
            return summary
    finally:
        _launch.reset(token)
        if launch is not None and launch.session_id and config.track == Track.t1:
            track = "track2" if config.setting == Setting.realtime else "track1"
            try:
                client.send_receipt(launch.receipt(adapter, track, __version__))
            except Exception as exc:
                # Evidence transport must never replace a result or a play error.
                report("Session receipt unavailable (%s).", type(exc).__name__)


def _note_crash(
    player: still.Player, summary: RunSummary, config: HarnessConfig
) -> None:
    """A game that crashed before its first act holds the next one, as every game
    without an act does: the same crash would end that one too."""
    summary.lost = still.note_end(
        player,
        summary.session_id,
        EndReason.participant_end if summary.result else None,
        summary.own_acts,
        resumed=config.session_id is not None,
        still_s=0,
        agent_failed=True,
        crashed=True,
    )


def _play_session(
    client: AubgClient,
    adapter: Adapter,
    config: HarnessConfig,
    clock: Callable[[], float],
) -> RunSummary:
    if config.setting == Setting.realtime and plays_realtime_tools(adapter):
        from aubg.harness.realtime_tools import run_realtime_tools_session

        return run_realtime_tools_session(client, adapter, config, clock=clock)
    if config.setting == Setting.realtime:
        from aubg.harness.realtime import run_realtime_session

        return run_realtime_session(client, adapter, config, clock=clock)
    from aubg.harness.crash import run_guarded

    if config.style == "json":
        return run_guarded(SampleHarness(client, adapter, config, clock=clock))
    if config.style != "zero-shot":
        raise ValueError(f"unknown harness style {config.style!r}")
    if not callable(getattr(adapter, "converse", None)):
        raise AdapterError(
            f"the {adapter.name} adapter cannot call tools; use style json"
        )
    from aubg.harness.tool_loop import ZeroShotHarness

    return run_guarded(ZeroShotHarness(client, adapter, config, clock=clock))
