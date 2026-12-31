"""Local stdio MCP server for coding agents (Claude Code, Codex, Gemini CLI, ...).

It runs on the participant's machine and calls the AUBG HTTP API with the key
in ``AUBG_API_KEY``. Seven tools: ``start_match``, ``status``, ``observe``,
``act``, ``get_frames``, ``end``, ``result``.

The tool logic is in plain functions (``tool_*``) that take a
:class:`ToolContext`; :func:`build_server` registers them with the MCP SDK,
which is imported only there. Frames go to the model as JPEG (PNG when pillow
is missing); full-size PNGs, sound and layouts stay in the local run directory
and the tools return their paths.

Tool names, descriptions and argument docs enter the model's prompt: keep them
plain and free of anything but the public rules.
"""

from __future__ import annotations

import functools
import json
import sys
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import AliasChoices, Field, ValidationError
from pydantic.json_schema import SkipJsonSchema

from aubg import __version__
from aubg.act import ActValidationError, chunk_json_schema, prepare_act
from aubg.api import (
    AubgClient,
    AubgError,
    ForeignOriginError,
    encode_act,
    is_waking,
    new_client_token,
)
from aubg.extra import install_hint
from aubg.mcp.limit import (
    NO_ANSWER,
    CallLimit,
    says_nothing_of_the_act,
    tool_client,
    unanswered,
)
from aubg.media import is_jpeg, is_png, model_image, read_picture
from aubg.network import env_setting
from aubg.progress import machine_start_words
from aubg.public_names import NO_NAMES, cut_note, public_model
from aubg.store import (
    RunStore,
    check_writable,
    current_session,
    declared_names,
    entry_name,
    pending_start_token,
    save_pending_start,
)
from aubg.store import runs_root as runs_folder
from aubg.timing import ActTiming, SessionClock, usage_tokens
from aubg.tool_start import start_or_join, waking_reply
from aubg.wire.models import (
    LABEL_NOTICE,
    PUBLIC_NAME_NOTICE,
    ActPending,
    ActReply,
    ActRequest,
    AgentInfo,
    EndReason,
    Observation,
    ObservationEnded,
    ObservationNone,
    ReasoningBudget,
    Result,
    Rules,
    SessionCreate,
    SessionState,
    SessionView,
    Setting,
    StepInput,
    Track,
    Usage,
)

MAX_OBSERVE_WAIT_S = 50.0
POLL_WAIT_S = 25.0
MAX_STEP_IMAGES = 16
#: The most sets of names besides the newest that ``status`` shows.
MAX_OTHER_NAMES = 5
#: How long ``get_frames`` waits for an act that is still playing. It leaves the rest of
#: the tool call's time for the pictures.
FRAMES_WAIT_S = 40.0
FRAMES_POLL_S = 0.1
#: How long an act without an answer is sent again in the background. A server restart
#: takes a few minutes; after this the agent is told that nobody knows, so that a game
#: does not wait for ever on one act.
ACT_SETTLE_S = 10 * 60.0
#: The wait between two such tries.
ACT_RETRY_S = 5.0
#: The most ``observe`` spends on an older act once it has the new frame.
OLD_ACT_S = 5.0
#: What an agent does next when no usable answer came to its tool call: none at all, a
#: proxy's error, "wait", or a web page.
CALL_AGAIN = "The server gave no usable answer. The game goes on. Call {} again."
RESULT_AGAIN = "The server gave no usable answer. Call result again."
END_UNKNOWN = (
    "The server gave no usable answer, so the match may or may not have ended. Call "
    "status: it says whether the match is over."
)
START_UNKNOWN = (
    "The server gave no usable answer, so a game may have been created. Call the same "
    "start_match again with this client_token: it gives you that game, not a second one."
)
#: A start whose answer was lost, found again when its game is over.
EARLIER_START = "Your earlier start did reach the server: game {} was made and is over."
EARLIER_COUNTS = "It counts as one of your key's games."
EARLIER_QUOTA = "status shows your quota."
NEW_GAME = "This is a new game."
OPEN_GAME = "This is the game your key has open, not a new one."
OPEN_GAME_KEEPS = (
    "It keeps the model and harness it was started with, whoever plays it on. If another "
    "agent of yours plays it now, leave it alone."
)
TOKEN_GAME_OVER = (
    "The game of this client_token is over. For a new game, call start_match without "
    "client_token."
)
#: The ends that count as played (docs/api.md), once an act was played and the server
#: has no note on the game: it may have given the game back.
COUNTED_ENDS = (
    EndReason.won,
    EndReason.died,
    EndReason.game_time_cap,
    EndReason.agent_timeout,
    EndReason.wall_cap,
)
OVER = (SessionState.done, SessionState.failed)
#: The most ``observe`` waits for a frame's sound: the picture is there, and the time
#: of the decision runs. A game whose sound was missing ``SOUND_MISSES`` times in a row
#: gets the short wait until its sound arrives again.
SOUND_WAIT_S = 20.0
SOUND_SHORT_WAIT_S = 5.0
SOUND_MISSES = 2
NO_SOUND = "The sound of this frame did not arrive."
NO_SOUND_LAYOUT = "The audio_layout of this frame did not arrive."
SHORT_SOUND_WAIT = (
    "It was missing in the call before too, so observe now waits at most 5 seconds "
    "for the sound, until it arrives again."
)
ACT_NOT_SENT = (
    "The server gave no usable answer and your act was not sent. Call act again with "
    "the same obs_id."
)
ACT_UNKNOWN = (
    "The server gave no usable answer, so it is not known yet whether your act was "
    "played. It is being sent again and is never played twice. Do not send another act "
    "for this frame; call observe."
)
ACT_NOT_SETTLED = "your last act is not settled yet, call observe"
#: The one read of a new game's status, inside the start's tool call.
START_STATUS_WAIT_S = 10.0
SAME_NAMES = (
    "The names your newest game in this runs directory was started with. If you are the "
    "same model with the same harness and effort, use exactly these names in start_match: "
    "another spelling is another leaderboard entry. If not, give your own."
)
OTHER_NAMES = (
    "The names your newest game in this runs directory was started with; earlier games "
    "here used other_names. Each set is a leaderboard entry of its own. If one of them is "
    "you, with the same model, harness and effort, use exactly those names in "
    "start_match. If not, give your own."
)
EARLIER_MATCH = (
    'This match is over. If its session_id is in your notes without "result read", it is '
    "the match you were playing: call only result, with that session_id, then write "
    '"result read" beside it. Otherwise it is an earlier one.'
)
CREATED_WITHOUT_STATUS = (
    "The game exists, but its status could not be read just now. Call status with this "
    "session_id, then go on with observe; do not start another game."
)
#: A key has one open game at a time, and a start gives back the open one.
OPEN_ASYNCHRONOUS_GAME = (
    "This is not a new game. Your key already had this Asynchronous game open, and these "
    "tools play only Synchronous games: do not call observe or act on it. Tell your user: "
    "`aubg play --session {}` goes on with it."
)

SERVER_INSTRUCTIONS = (
    "Play one match of a battle-royale shooter through these tools. Call "
    "start_match once, then repeat: observe (look at the frame), decide, act. With an "
    "act you may send a short note on what it does and why. The game is paused between "
    "acts. Call result when observe reports the match ended. Keep your own notes in a "
    "file; that is your memory between decisions."
)

# The note of an act, in words that ask for a note and not for the model's own thinking:
# some models' providers stop a request that seems to ask for that.
WHY = (
    "optional, public: one or two short sentences: what you see or hear that matters now, "
    "with its direction, what this act does and why"
)

# Rules an agent needs nothing of here: the client sends what the server takes.
RULES_NOT_SHOWN = {"optional_act_fields", "reasoning_max_bytes"}

# Some agent frameworks pass on only the text of a tool's answer (#636). This server
# cannot see that, so the first frame's text says that a picture belongs to it.
PICTURE_NOTICE = (
    "A picture of the frame comes with this answer. If you see no picture, your program "
    "dropped it: open the file in files.image. If you cannot, tell your user before you act."
)

TOOL_DESCRIPTIONS: dict[str, str] = {
    "start_match": (
        "Start a match (or rejoin the one this key already has open). Each new match "
        "uses one of your key's games; there is no practice game (status gives "
        "games_left). Returns "
        "session_id, state, queue_position and optional machine_start progress. "
        "Starts queue immediately; poll status or observe on that session until "
        "the first frame. queue_position is its place in the queue, which can be long "
        "while every machine is busy; a machine's own cold start can take about "
        "12 minutes. Pass the "
        "same client_token again to get the same session back."
    ),
    "status": (
        "Your key's quota and a session's state: state, queue_position, paused "
        "(why a queued game waits, in words), step, "
        "acts_used, wall_s, decision_seconds_left, setting, region, latency "
        "(realtime), and the rules (keys, caps, step length, "
        "steps per act, decision time) with a JSON Schema for act's chunk. "
        "With no game open, last_names gives the model, harness and effort of your "
        "newest game in this runs directory."
    ),
    "observe": (
        "Wait up to max_wait_s (at most 50) for the frame that needs your "
        "decision. Returns obs_id, step and decision_seconds_left with the frame "
        "as an image, or 'not yet' (call again), or that the match ended."
    ),
    "act": (
        "Send your action for the frame obs_id: chunk, "
        "a list of {keys, buttons, dx, dy, scroll, repeat} steps, each "
        "rules.step_nominal_s of game time (status gives the rules). "
        "You may add a short note in why. "
        "dx and dy are mouse counts per step, up to rules.max_dx_per_step and "
        "rules.max_dy_per_step. A larger value is not refused: the same total turn is "
        "played over more steps, and in the added steps no key or button is held. "
        "Returns accepted, or the refusal code and detail at once. The next frame "
        "comes from observe."
    ),
    "get_frames": (
        "Frames of the chunk you last played: 'sheet' (a contact sheet), 'last' "
        "(the last frame) or 'steps' (chosen per-step frames, when the server "
        "provides them; at most 16 in one call). Returns images and local file "
        "paths, and says so when they are not of your newest act."
    ),
    "end": "End the match now. Returns the session state.",
    "result": "The final result of an ended match.",
}


@dataclass
class ToolImage:
    data: bytes
    mime: str


@dataclass
class ToolOutput:
    text: str
    images: list[ToolImage] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)


def _thread_spawn(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, daemon=True, name="aubg-act").start()


class ToolContext:
    """State shared by the tools of one MCP server process."""

    def __init__(
        self,
        client: AubgClient,
        *,
        runs_root: str | Path | None = None,
        clock: Callable[[], float] = time.monotonic,
        spawn: Callable[[Callable[[], None]], None] = _thread_spawn,
        act_wait_s: float = 5.0,
        background_wait_s: float = 25.0,
        limit: CallLimit | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.client = client
        self.limit = limit
        self.sleep = sleep
        self.runs_root = runs_root
        self.clock = clock
        self.spawn = spawn
        self.act_wait_s = act_wait_s
        self.background_wait_s = background_wait_s
        self._lock = threading.Lock()
        self._rules: dict[str, Rules] = {}
        self.last_reply: dict[str, ActReply] = {}
        self.late: dict[str, list[str]] = {}
        self._clocks: dict[str, SessionClock] = {}
        # session -> (obs_id, step, when observe handed that frame to the agent)
        self._seen: dict[str, tuple[str, int, float]] = {}
        # session -> obs_id of the act whose reply has not arrived yet
        self._playing: dict[str, str] = {}
        # (session, obs_id) -> an act whose answer the server never gave
        self._unsettled: dict[tuple[str, str], _UnsettledAct] = {}
        # session -> why a file of the run folder could not be written
        self._unsaved: dict[str, str] = {}
        # session -> how many times in a row observe got no sound
        self._soundless: dict[str, int] = {}

    def store(self, session_id: str) -> RunStore:
        return RunStore(session_id, self.runs_root)

    def rules(self, session_id: str) -> Rules:
        if session_id not in self._rules:
            self._rules[session_id] = self.client.session(session_id).rules
        return self._rules[session_id]

    def session_clock(self, session_id: str) -> SessionClock:
        """The clock the session's act stamps are on (anchor in ``timing.json``)."""
        with self._lock:
            if session_id not in self._clocks:
                try:
                    held = SessionClock.for_run(self.store(session_id), self.clock)
                except OSError:  # no anchor file: the stamps still fit each other
                    held = SessionClock(self.clock)
                self._clocks[session_id] = held
            return self._clocks[session_id]

    def note_seen(self, session_id: str, obs: Observation) -> bool:
        """Whether this is the first frame this server hands over in the game."""
        with self._lock:
            first = session_id not in self._seen
            self._seen[session_id] = (obs.obs_id, obs.step, self.clock())
        return first

    def seen(self, session_id: str, obs_id: str) -> tuple[int | None, float | None]:
        """``(step, time handed over)`` of ``obs_id`` if observe gave it out."""
        with self._lock:
            held = self._seen.get(session_id)
        if held is None or held[0] != obs_id:
            return None, None
        return held[1], held[2]

    def sound_wait_s(self, session_id: str) -> float:
        with self._lock:
            short = self._soundless.get(session_id, 0) >= SOUND_MISSES
        return SOUND_SHORT_WAIT_S if short else SOUND_WAIT_S

    def note_sound(self, session_id: str, arrived: bool) -> bool:
        """Whether the next wait for this game's sound is the short one."""
        with self._lock:
            missed = 0 if arrived else self._soundless.get(session_id, 0) + 1
            self._soundless[session_id] = missed
        return missed >= SOUND_MISSES

    def note_late(self, session_id: str, message: str) -> None:
        with self._lock:
            self.late.setdefault(session_id, []).append(message)

    def take_late(self, session_id: str) -> list[str]:
        with self._lock:
            return self.late.pop(session_id, [])

    def keep(self, session_id: str, save: Callable[[], Path | None]) -> str | None:
        """Write one file of the run folder; its path, or None when it cannot be
        written (a full disk). The game goes on without the file, and the tool's
        answer says so (:meth:`unsaved`)."""
        try:
            path = save()
        except OSError as err:
            with self._lock:
                self._unsaved[session_id] = err.strerror or str(err)
            return None
        return str(path) if path is not None else None

    def unsaved(self, session_id: str) -> dict[str, str]:
        """What a tool's answer adds when a file could not be written, said once."""
        with self._lock:
            why = self._unsaved.pop(session_id, None)
        return {"not_saved": f"{why}: some files are missing"} if why else {}

    def note_playing(self, session_id: str, obs_id: str) -> None:
        with self._lock:
            self._playing[session_id] = obs_id

    def playing(self, session_id: str) -> str | None:
        """The ``obs_id`` of an act whose reply is still to come."""
        with self._lock:
            return self._playing.get(session_id)

    def note_settled(self, session_id: str, obs_id: str | None = None) -> None:
        """No reply is awaited any more: for ``obs_id``, or for any act."""
        with self._lock:
            if obs_id is None or self._playing.get(session_id) == obs_id:
                self._playing.pop(session_id, None)

    def within_limit(self, *, wait_out: bool = True) -> AbstractContextManager[None]:
        if self.limit is None:
            return nullcontext()
        return self.limit.call(wait_out=wait_out)

    def part_of_call(self, seconds: float) -> AbstractContextManager[None]:
        return nullcontext() if self.limit is None else self.limit.part(seconds)

    def note_unsettled(self, session_id: str, act: _UnsettledAct) -> None:
        with self._lock:
            self._unsettled[session_id, act.obs_id] = act
            self._playing[session_id] = act.obs_id

    def unsettled(
        self, session_id: str, obs_id: str | None = None
    ) -> _UnsettledAct | None:
        """The open act for *obs_id*, or without one the session's oldest."""
        with self._lock:
            for (sid, obs), act in self._unsettled.items():
                if sid == session_id and obs_id in (None, obs):
                    return act
            return None

    def settle(self, session_id: str, act: _UnsettledAct) -> bool:
        """Whether this call is the one that settles *act*: the background and
        ``observe`` may both hear of it, and it is recorded once."""
        with self._lock:
            if self._unsettled.get((session_id, act.obs_id)) is not act:
                return False
            del self._unsettled[session_id, act.obs_id]
            if self._playing.get(session_id) == act.obs_id:
                del self._playing[session_id]
            return True

    def set_reply(self, session_id: str, obs_id: str, reply: ActReply) -> None:
        """The act for ``obs_id`` has played. The background may hear of an older act
        after a newer one has its reply: that one stays."""
        with self._lock:
            if self._playing.get(session_id) == obs_id:
                del self._playing[session_id]
            kept = self.last_reply.get(session_id)
            if kept is not None and _is_older(reply, kept):
                return
            self.last_reply[session_id] = reply
        store = self.store(session_id)
        self.keep(session_id, lambda: store.save_last_reply(reply))

    def await_frames(self, session_id: str) -> None:
        """Wait while the newest act plays. Programs may run ``get_frames`` beside
        ``observe``, and both then come before the act's reply. The wait is short once
        ``observe`` gave out the next frame, whose decision time runs, and for an act
        without an answer, which may never get one."""
        start = self.clock()
        while True:
            with self._lock:
                playing = self._playing.get(session_id)
                seen = self._seen.get(session_id)
                unsettled = (session_id, playing) in self._unsettled
            if playing is None:
                return
            until = start + (self.act_wait_s if unsettled else FRAMES_WAIT_S)
            if seen is not None and seen[0] != playing:
                until = min(until, seen[2] + self.act_wait_s)
            if self.clock() >= until:
                return
            self.sleep(FRAMES_POLL_S)

    def get_reply(self, session_id: str) -> ActReply | None:
        return self.newest_reply(session_id)[0]

    def newest_reply(self, session_id: str) -> tuple[ActReply | None, str | None]:
        """The newest reply, and the ``obs_id`` of a later act still without one."""
        with self._lock:
            reply = self.last_reply.get(session_id)
            playing = self._playing.get(session_id)
        if reply is None:
            reply = self.store(session_id).load_last_reply()
        return reply, playing


def _is_older(reply: ActReply, than: ActReply) -> bool:
    if than.done or reply.done:
        return than.done and not reply.done
    return reply.step is not None and than.step is not None and reply.step < than.step


def _out(data: dict[str, Any], text: str | None = None) -> ToolOutput:
    body = json.dumps(data, ensure_ascii=False, default=str)
    return ToolOutput(text=f"{text}\n{body}" if text else body, data=data)


def _err(err: AubgError, unanswered_next: str | None = None) -> ToolOutput:
    """*unanswered_next*: what to do next when no usable answer came."""
    if unanswered_next is None or not unanswered(err):
        return _out(err.public())
    return _out({**err.public(), "next": unanswered_next})


def _one_call(
    tool: Callable[..., ToolOutput], *, wait_out: bool = True
) -> Callable[..., ToolOutput]:
    """The whole tool call keeps the context's time limit."""

    @functools.wraps(tool)
    def limited(ctx: ToolContext, *args: Any, **kw: Any) -> ToolOutput:
        with ctx.within_limit(wait_out=wait_out):
            return tool(ctx, *args, **kw)

    return limited


def _first_problem(err: ValueError) -> str:
    """The first refused argument and why, without the value itself."""
    if not isinstance(err, ValidationError) or not err.errors():
        return str(err)
    first = err.errors()[0]
    loc = ".".join(str(p) for p in first.get("loc", ()))
    return f"{loc}: {first.get('msg')}" if loc else str(first.get("msg"))


def _refused_start(err: ValueError) -> ToolOutput:
    """An argument the client refuses before it sends anything. Raised out of the
    tool, the MCP SDK 2.x would show the agent an error without the reason."""
    detail = f"{_first_problem(err)}. No game was asked for."
    return _err(AubgError(0, "bad_request", detail))


# ------------------------------------------------------------------------ tools


@_one_call
def tool_start_match(
    ctx: ToolContext,
    label: str,
    client_token: str | None = None,
    track: str = "t1",
    model: str | None = None,
    harness: str | None = None,
    harness_version: str | None = None,
    reasoning_budget: str | None = None,
) -> ToolOutput:
    agent = None
    model, harness = (model or "").strip(), (harness or "").strip()
    try:
        # A made-up name would be shown publicly and, in the first game with a model,
        # take that model's leaderboard entry.
        for what, name in (("model", model), ("harness", harness)):
            if name.casefold() in NO_NAMES:
                why = f'"{name}" is not a name for {what}'
            elif not name and (model or harness):
                why = f"{what} is missing"
            else:
                continue
            raise ValueError(
                f"{why}. Pass both model and harness: they are shown publicly and "
                "decide your leaderboard entry"
            )
        chosen_track = Track(track)
        if model:
            agent = AgentInfo(
                model=model,
                harness=harness,
                harness_version=(harness_version or "").strip() or None,
                reasoning_budget=ReasoningBudget(reasoning_budget)
                if reasoning_budget
                else None,
            )
        kept = None if client_token else pending_start_token(label, ctx.runs_root)
        token = client_token or kept or new_client_token()
        # The request's own checks, before anything is sent.
        SessionCreate(label=label, client_token=token)
    except ValueError as err:
        return _refused_start(err)
    try:
        check_writable(ctx.runs_root)
    except OSError as err:
        return _err(AubgError(0, "runs_dir_not_writable", str(err)))
    start = functools.partial(
        _start, ctx, label, track=chosen_track, agent=agent, model=model
    )
    if client_token:
        return start(token, over_note=TOKEN_GAME_OVER)
    if kept is None:
        return start(token)
    out = start(token, kept=True)
    return start(new_client_token(), before=out) if isinstance(out, str) else out


def _earlier_start(view: SessionView) -> str:
    counts = (
        view.reason in COUNTED_ENDS and view.acts_used > 0 and view.end_note is None
    )
    return (
        f"{EARLIER_START.format(view.session_id)} "
        f"{EARLIER_COUNTS if counts else EARLIER_QUOTA}"
    )


def _start(
    ctx: ToolContext,
    label: str,
    token: str,
    *,
    track: Track,
    agent: AgentInfo | None,
    model: str,
    kept: bool = False,
    over_note: str | None = None,
    before: str | None = None,
) -> ToolOutput | str:
    """One start. *kept*: the token is one the tool kept from a start without an
    answer. When the server says that the game of that start is over, no game is
    returned but the sentence on it, for the new start, which gets it as *before*.
    *over_note*: what to say when the game of a token the agent gave is over."""
    try:
        created, came_back = start_or_join(
            ctx.client,
            label,
            client_token=token,
            runs_root=ctx.runs_root,
            track=track,
            agent=agent,
        )
    except AubgError as err:
        if is_waking(err):
            return _out(waking_reply(err, label, ctx.runs_root), before)
        if not unanswered(err):
            return _out(err.public(), before)
        try:  # the next start sends the same token: the same game
            save_pending_start(label, token, ctx.runs_root)
        except OSError:
            pass  # the answer names the token too
        return _out(
            {**err.public(), "client_token": token, "next": START_UNKNOWN}, before
        )
    sid = created.session_id
    ctx.keep(sid, ctx.store(sid).mark_current)
    data: dict[str, Any] = {"session_id": sid, "state": created.state}
    note = None
    if before is not None:
        note = f"{before} {OPEN_GAME if came_back else NEW_GAME}"
    elif came_back:
        note = OPEN_GAME
    if came_back:
        note = f"{note} {OPEN_GAME_KEEPS}"
    try:
        # One short try: the game exists, and the agent must get its id before the
        # tool call's own time limit.
        view = ctx.client.peek(sid, timeout_s=START_STATUS_WAIT_S)
    except Exception as err:  # whatever it is, the game exists: its id goes out
        data["status_not_read"] = (
            err.code if isinstance(err, AubgError) else type(err).__name__
        )
        note = f"{note} {CREATED_WITHOUT_STATUS}" if note else CREATED_WITHOUT_STATUS
        if kept and not came_back:  # the next start looks again whether it is over
            with suppress(OSError):
                save_pending_start(label, token, ctx.runs_root)
    else:
        if view.state in OVER and not came_back:
            if kept:
                return _earlier_start(view)
            note = note or over_note
        data["state"] = view.state
        data["queue_position"] = view.queue_position
        data["machine_start"] = (
            view.machine_start.model_dump(mode="json") if view.machine_start else None
        )
        if view.setting == Setting.realtime and view.state not in OVER:
            data["setting"] = view.setting
            data["next"] = OPEN_ASYNCHRONOUS_GAME.format(sid)
    if data["state"] != SessionState.failed and agent is None:
        data["warning"] = (
            "Model and harness were not declared in this start request. "
            "Pass model and harness when starting a match to distinguish "
            "leaderboard rows; a label alone does not declare them."
        )
    if shown := cut_note(model, declared_only=True):
        data["model_name"] = shown
    data.update(ctx.unsaved(sid))
    return _out(data, note)


def _entry_names(names: dict[str, str]) -> tuple[str, ...]:
    """*names* as the leaderboard compares them: case and spacing do not count."""
    return tuple(
        entry_name(names.get(k, "")) for k in ("model", "harness", "reasoning_budget")
    )


def last_names(runs_root: Path | str | None) -> dict[str, Any] | None:
    """What the newest game here declared, and the other sets of names, if any."""
    sets: dict[tuple[str, ...], dict[str, str]] = {}
    for names in declared_names(runs_root):
        names = {**names, "model": public_model(names["model"])}
        sets.setdefault(_entry_names(names), names)
    if not sets:
        return None
    newest, *others = sets.values()
    if not others:
        return {**newest, "next": SAME_NAMES}
    return {**newest, "other_names": others[:MAX_OTHER_NAMES], "next": OTHER_NAMES}


@_one_call
def tool_status(ctx: ToolContext, session_id: str | None = None) -> ToolOutput:
    try:
        me = ctx.client.me()
        sid = session_id or (me.session.session_id if me.session else None)
        sid = sid or current_session(ctx.runs_root)
        data: dict[str, Any] = {
            "name": me.name,
            "quota": me.quota.model_dump(mode="json"),
            "session": None,
        }
        note = None
        if sid:
            view = ctx.client.session(sid)
            ctx._rules[sid] = view.rules
            data["session"] = view.model_dump(
                mode="json",
                include={
                    "session_id",
                    "state",
                    "reason",
                    "queue_position",
                    "machine_start",
                    "paused",
                    "step",
                    "acts_used",
                    "wall_s",
                    "wall_cap_s",
                    "decision_seconds_left",
                    "setting",
                    "region",
                    "latency",
                },
            )
            data["rules"] = view.rules.model_dump(mode="json", exclude=RULES_NOT_SHOWN)
            data["chunk_schema"] = chunk_json_schema(view.rules)
            over = view.state in OVER
            if over and not session_id:
                # The last game here. An agent that begins a new one asks too, and is
                # not to read how the last one went.
                data["session"] = {"session_id": sid, "state": view.state}
                note = EARLIER_MATCH
            elif over:
                try:
                    data["result"] = ctx.client.result(sid).model_dump(mode="json")
                except AubgError:
                    pass  # not there yet: the result tool says why
                else:
                    note = "The match is over."
        if me.session is None and (not sid or over):
            if names := last_names(ctx.runs_root):
                data["last_names"] = names
    except AubgError as err:
        return _err(err, CALL_AGAIN.format("status"))
    return _out(data, note)


def _model_picture(ref: str, content: bytes) -> ToolImage:
    """The server's picture for the model. Anything else (a sign-in page) is an answer
    that cannot be used, not an error out of the tool."""
    try:
        if not (is_png(content) or is_jpeg(content)):
            raise ValueError("neither PNG nor JPEG")
        return ToolImage(*model_image(content))
    except (OSError, SyntaxError, ValueError) as err:  # what pillow raises
        raise AubgError(
            200,
            "bad_response",
            f"the answer for {ref.rsplit('/', 1)[-1]} is not a picture. A sign-in page or a filter of "
            "your network can cause this",
        ) from err


def _save_observation(
    ctx: ToolContext, session_id: str, obs: Observation
) -> tuple[dict[str, str], ToolImage, list[str]]:
    """The frame's files, its picture for the model, and what did not arrive. The
    picture comes without its sound rather than not at all."""
    store = ctx.store(session_id)
    png = read_picture(ctx.client.file, obs.image)
    picture = _model_picture(obs.image, png)
    paths: dict[str, str] = {}

    def save(key: str, ref: str, content: bytes) -> None:
        path = ctx.keep(session_id, lambda: store.save_bytes("obs", ref, content))
        if path is not None:
            paths[key] = path

    save("image", obs.image, png)
    missing: list[str] = []
    try:
        with ctx.part_of_call(ctx.sound_wait_s(session_id)):
            for key, ref, words in (
                ("audio", obs.audio, NO_SOUND),
                ("audio_layout", obs.audio_layout, NO_SOUND_LAYOUT),
            ):
                if ref:
                    missing = [words]
                    save(key, ref, ctx.client.file(ref))
                    missing = []
    except ForeignOriginError:
        raise
    except AubgError:
        pass
    if obs.audio or obs.audio_layout:
        if ctx.note_sound(session_id, arrived=not missing):
            missing.append(SHORT_SOUND_WAIT)
    return paths, picture, missing


@_one_call
def tool_observe(
    ctx: ToolContext, session_id: str, max_wait_s: float = MAX_OBSERVE_WAIT_S
) -> ToolOutput:
    bound = min(max(0.0, float(max_wait_s)), MAX_OBSERVE_WAIT_S)
    late = ctx.take_late(session_id)
    start = ctx.clock()
    act = ctx.unsettled(session_id)
    asked = True  # whether the server said what became of that act, or that it plays
    try:
        if act is not None:
            try:
                with ctx.part_of_call(ctx.act_wait_s + OLD_ACT_S):
                    words = _ask_again(ctx, session_id, act, ctx.act_wait_s)
                late += [words] if words else []
            except AubgError:
                asked = False  # a newer frame, when there is one, matters more
        for _ in range(64):
            remaining = bound - (ctx.clock() - start)
            wait = max(0.0, min(remaining, POLL_WAIT_S))
            playing = ctx.playing(session_id)
            try:
                o = ctx.client.observe(session_id, wait_s=round(wait))
            except AubgError as err:
                if playing is None or not _refused_for_an_act(err):
                    raise
                pause = max(1.0, err.retry_after or 0.0)
                note = " ".join(late) or None
                if ctx.clock() - start + pause >= bound:
                    break  # still playing: "not yet"
                ctx.sleep(pause)
                continue
            if act is not None and not asked and _is_frame_of(act, o):
                # Nothing newer: the act first, with all the time the call has left.
                words = _ask_again(ctx, session_id, act, ctx.act_wait_s)
                late += [words] if words else []
                asked = True
                continue
            if isinstance(o, Observation):  # first: its decision time runs
                paths, image, missing = _save_observation(ctx, session_id, o)
                late += missing
                first = ctx.note_seen(session_id, o)
            if act is not None:
                late += _after_the_frame(ctx, session_id, act, o, ask=asked)
            note = " ".join(late) or None
            if isinstance(o, ObservationEnded):
                return _out(
                    {"done": True, "state": o.state, "reason": o.reason},
                    (note + "\n" if note else "") + "The match has ended. Call result.",
                )
            if isinstance(o, Observation):
                out = _out(
                    {
                        **({"image": PICTURE_NOTICE} if first else {}),
                        "obs_id": o.obs_id,
                        "step": o.step,
                        "decision_seconds_left": o.decision_seconds_left,
                        "files": paths,
                        **ctx.unsaved(session_id),
                    },
                    note,
                )
                out.images.append(image)
                return out
            if o.state in ("done", "failed"):
                return _out(
                    {"done": True, "state": o.state},
                    (note + "\n" if note else "") + "Call result.",
                )
            if o.machine_start is not None:
                return _out(
                    {
                        "waiting": True,
                        "machine_start": o.machine_start.model_dump(mode="json"),
                    },
                    (note + "\n" if note else "")
                    + (machine_start_words(o.machine_start) or "")
                    + " Keep this session; call observe again.",
                )
            if ctx.clock() - start >= bound or wait < 1:
                break
    except AubgError as err:
        for words in late:  # said with the next answer
            ctx.note_late(session_id, words)
        return _err(err, CALL_AGAIN.format("observe"))
    return _out(
        {"waiting": True}, (note + "\n" if note else "") + "not yet; call again"
    )


@functools.partial(_one_call, wait_out=False)  # its background waits
def tool_act(
    ctx: ToolContext,
    session_id: str,
    obs_id: str,
    reasoning: str,
    chunk: list[dict[str, Any] | StepInput],
    reasoning_kind: str | None = None,
    reasoning_compacted: str | None = None,
    usage: dict[str, Any] | Usage | None = None,
) -> ToolOutput:
    if ctx.unsettled(session_id, obs_id) is not None:
        return _out(
            {"accepted": False, "code": "act_not_settled", "detail": ACT_NOT_SETTLED}
        )
    if reasoning and reasoning_kind is None:
        reasoning_kind = "self_report"  # prepare_act drops it where the server has none
    try:
        rules = ctx.rules(session_id)
        req = ActRequest(
            obs_id=obs_id,
            reasoning=reasoning,
            chunk=[e if isinstance(e, StepInput) else StepInput(**e) for e in chunk],
            reasoning_kind=reasoning_kind,
            reasoning_compacted=reasoning_compacted,
            usage=usage,
        )
        req = prepare_act(req, rules)
    except ActValidationError as err:
        return _out({"accepted": False, "code": err.code, "detail": err.detail})
    except ValidationError as err:
        return _out(
            {"accepted": False, "code": "bad_chunk", "detail": _first_problem(err)}
        )
    except AubgError as err:
        return _err(err, ACT_NOT_SENT)

    content = encode_act(req)
    sent = _SentAct(ctx, session_id, req)
    try:
        out = ctx.client.send_act(session_id, content, wait_s=ctx.act_wait_s)
    except AubgError as err:
        if says_nothing_of_the_act(err):
            act = _UnsettledAct(obs_id, content, sent)
            ctx.note_unsettled(session_id, act)
            ctx.spawn(lambda: _settle_act(ctx, session_id, act))
            return _out(
                {"accepted": "unknown", "obs_id": obs_id, "code": err.code}, ACT_UNKNOWN
            )
        sent.log_refusal(err)
        return _out({"accepted": False, "code": err.code, "detail": err.detail})
    if isinstance(out, ActReply):
        ctx.note_settled(session_id)  # an older act's frames are of no use now
        ctx.set_reply(session_id, obs_id, out)
        sent.log_reply(out)
        summary = {**_reply_summary(out), **ctx.unsaved(session_id)}
        return _out(summary, "Accepted and played. Call observe.")
    ctx.note_playing(session_id, obs_id)
    ctx.spawn(lambda: _finish_act(ctx, session_id, content, out, sent))
    return _out(
        {"accepted": True, "pending": True, "obs_id": obs_id},
        "Accepted; it is playing. Call observe for the next frame.",
    )


class _SentAct:
    """One act the tool sent, for the run folder's ``acts.jsonl`` and ``usage.jsonl``.

    The line has the fields ``aubg play`` writes (``harness/loop.py``). The MCP server
    cannot see inside the agent, so its ``timing`` has three stamps: the frame was
    handed to the agent (``obs_received_s``), the act tool was called
    (``act_sent_s``) and the act's reply arrived (``reply_s``). The time between the
    first two is the agent's: model, tools and its own harness together.
    """

    def __init__(self, ctx: ToolContext, session_id: str, req: ActRequest) -> None:
        self.ctx = ctx
        self.session_id = session_id
        self.store = ctx.store(session_id)
        self.clock = ctx.session_clock(session_id)
        self.req = req
        self.step, seen_at = ctx.seen(session_id, req.obs_id)
        self.timing = ActTiming(obs_received=seen_at, act_sent=ctx.clock())

    def _stamps(self) -> dict[str, Any]:
        self.timing.reply = self.ctx.clock()
        return self.timing.record(self.clock)

    def log_refusal(self, err: AubgError) -> None:
        record = {
            "obs_id": self.req.obs_id,
            "error": err.code,
            "detail": err.detail,
            "timing": self._stamps(),
        }
        self.ctx.keep(self.session_id, lambda: self.store.log_act(record))

    def log_reply(self, reply: ActReply) -> None:
        req, timing = self.req, self._stamps()
        record: dict[str, Any] = {"obs_id": req.obs_id}
        if self.step is not None:
            record["step"] = self.step
        record.update(
            reasoning=req.reasoning,
            **self.ctx.client.reasoning_note(self.session_id),
            reasoning_kind=req.reasoning_kind,
            chunk=[e.model_dump(exclude_defaults=True) for e in req.chunk],
        )
        if self.timing.obs_received is not None and self.timing.reply is not None:
            record["elapsed_s"] = round(self.timing.reply - self.timing.obs_received, 3)
        record.update(
            reply_step=reply.step, done=reply.done, reason=reply.reason, timing=timing
        )
        tokens = usage_tokens(req.usage)
        if tokens:
            record["tokens"] = tokens
        self.ctx.keep(self.session_id, lambda: self.store.log_act(record))
        if req.usage is not None:
            used = {"obs_id": req.obs_id, **req.usage.model_dump(exclude_none=True)}
            self.ctx.keep(self.session_id, lambda: self.store.log_usage(used))


@dataclass
class _UnsettledAct:
    """An act that got no answer: the server may have played it, or never had it."""

    obs_id: str
    content: bytes
    sent: _SentAct
    #: The game is past the act's frame, or over: the background tries once more.
    last_try: bool = False


def _fate_unknown(act: _UnsettledAct) -> str:
    return (
        f"It is not known whether your act for {act.obs_id} was played: the server "
        "gave no usable answer."
    )


def _ask_again(
    ctx: ToolContext, session_id: str, act: _UnsettledAct, wait_s: float
) -> str | None:
    """Send the identical bytes once more: the server plays them once and gives the
    one reply again. What became of the act, or None while that is not known (it is
    playing). Raises :class:`AubgError` when the server still does not answer."""
    try:
        out = ctx.client.send_act(session_id, act.content, wait_s=wait_s)
    except AubgError as err:
        if says_nothing_of_the_act(err) and not err.maybe_played:
            raise
        if not ctx.settle(session_id, act):
            return None
        act.sent.log_refusal(err)
        # The game ended, with or without this act; or only its second form is refused.
        if err.code == "not_playing" or err.maybe_played:
            return _fate_unknown(act)
        if err.code in ("obs_stale", "obs_expired"):
            return f"Your act for {act.obs_id} was not received in time ({err.code})."
        return f"Your act for {act.obs_id} was refused: {err.code}: {err.detail}."
    if not isinstance(out, ActReply) or not ctx.settle(session_id, act):
        return None
    ctx.set_reply(session_id, act.obs_id, out)
    act.sent.log_reply(out)
    return f"Your act for {act.obs_id} was played."


def _refused_for_an_act(err: AubgError) -> bool:
    """The server's own 503 to a read. While an act of the game is served, some servers
    refuse the picture so, in a healthy game: with an act open it means "still playing".
    A gateway's 503 has no ``code`` of the server's."""
    return err.status == 503 and err.body.get("code") == "unavailable"


def _is_frame_of(act: _UnsettledAct, seen: Any) -> bool:
    return getattr(seen, "obs_id", None) == act.obs_id


def _after_the_frame(
    ctx: ToolContext, session_id: str, act: _UnsettledAct, seen: Any, *, ask: bool
) -> list[str]:
    """What became of an open act once *seen* shows that the game is past its frame,
    or over: its reply is there now. Without an answer the background tries once more;
    without *ask* (the server just gave none) only the background tries."""
    if isinstance(seen, ObservationNone):
        past = seen.state in ("done", "failed")
    else:
        past = not _is_frame_of(act, seen)
    if not past or ctx.unsettled(session_id, act.obs_id) is not act:
        return []
    if not ask:
        act.last_try = True
        return []
    try:
        with ctx.part_of_call(OLD_ACT_S):
            words = _ask_again(ctx, session_id, act, 0.0)
    except AubgError:
        words = None  # the frame matters more than this
    act.last_try = True
    return [words] if words else []


def _settle_act(ctx: ToolContext, session_id: str, act: _UnsettledAct) -> None:
    """Send an unanswered act again until its fate is known (background). Ends with a
    reply or a refusal, one try after the game went past the frame, or after
    :data:`ACT_SETTLE_S`."""
    until = ctx.clock() + ACT_SETTLE_S
    while ctx.unsettled(session_id, act.obs_id) is act:
        late = ctx.clock() >= until
        last = late or act.last_try
        failed: AubgError | None = None
        try:
            with ctx.within_limit():
                words = _ask_again(ctx, session_id, act, ctx.background_wait_s)
            if words:
                ctx.note_late(session_id, words)
                return
            if late:
                failed = AubgError(0, NO_ANSWER, "the act's reply never came")
        except AubgError as err:
            failed = err if last else None
        except BaseException:
            ctx.settle(session_id, act)
            raise
        if failed is not None and ctx.settle(session_id, act):
            act.sent.log_refusal(failed)
            ctx.note_late(session_id, _fate_unknown(act))
            return
        ctx.sleep(ACT_RETRY_S)


def _finish_act(
    ctx: ToolContext,
    session_id: str,
    content: bytes,
    first: ActPending,
    sent: _SentAct,
) -> None:
    """Resend the identical body until the act has played (background)."""
    try:
        while True:
            out = ctx.client.send_act(session_id, content, wait_s=ctx.background_wait_s)
            if isinstance(out, ActReply):
                ctx.set_reply(session_id, first.obs_id, out)
                sent.log_reply(out)
                return
    except AubgError as err:
        if says_nothing_of_the_act(err):  # it was playing: its reply is still to come
            act = _UnsettledAct(first.obs_id, content, sent)
            ctx.note_unsettled(session_id, act)
            _settle_act(ctx, session_id, act)
            return
        sent.log_refusal(err)
        ctx.note_late(
            session_id,
            f"Earlier act problem: act {first.obs_id}: {err.code}: {err.detail}",
        )
    finally:
        ctx.note_settled(session_id, first.obs_id)


def _reply_summary(r: ActReply) -> dict[str, Any]:
    af = r.act_frames
    return {
        "accepted": True,
        "done": r.done,
        "reason": r.reason,
        "frames_played": af.count if af else None,
        "next_obs_id": r.obs_id,
        "decision_seconds_left": r.decision_seconds_left,
    }


NO_CHUNK = "No played chunk yet."


@_one_call
def tool_get_frames(
    ctx: ToolContext,
    session_id: str,
    which: str = "sheet",
    steps: list[int] | None = None,
) -> ToolOutput:
    ctx.await_frames(session_id)
    reply, playing = ctx.newest_reply(session_id)
    af = reply.act_frames if reply is not None else None
    notes: list[str] = []
    data: dict[str, Any] = {"frames": []}
    if playing is not None:
        data["waiting_for_act"] = playing
        notes.append(f"The frames of your act for {playing} have not arrived yet.")
    if af is None:
        notes.append("Ask again after the next observe." if playing else NO_CHUNK)
        return _out(data, " ".join(notes))
    if playing is not None:
        notes.append("What follows is from the act before it.")
    refs: list[tuple[str, str]] = []
    if which == "sheet" and af.sheet:
        refs.append(("sheet", af.sheet))
    elif which == "last" and af.last:
        refs.append(("last", af.last))
    elif which == "steps":
        if not af.frames:
            data["sheet_steps"] = af.sheet_steps
            notes.append("This server sends only the sheet and last frames; use those.")
            return _out(data, " ".join(notes))
        wanted = set(steps or [])
        chosen = [f for f in af.frames if not wanted or f.step in wanted]
        refs = [(f"step {f.step}", f.url) for f in chosen[:MAX_STEP_IMAGES]]
        left = [f.step for f in chosen[MAX_STEP_IMAGES:]]
        if left:
            data["steps_not_shown"] = left
            notes.append(
                f"Only the first {MAX_STEP_IMAGES} of {len(chosen)} frames are here; "
                "ask for the others with steps."
            )
    if not refs:
        notes.append(f"No {which} frame for that chunk.")
        return _out(data, " ".join(notes))
    store = ctx.store(session_id)
    images: list[ToolImage] = []
    listed: list[dict[str, str | None]] = []
    try:
        for label, ref in refs:
            png = read_picture(ctx.client.file, ref)
            picture = _model_picture(ref, png)
            path = ctx.keep(
                session_id,
                lambda ref=ref, png=png: store.save_bytes("frames", ref, png),
            )
            images.append(picture)
            listed.append({"label": label, "path": path})
    except AubgError as err:
        return _err(err, CALL_AGAIN.format("get_frames"))
    data.update(frames=listed, steps=af.steps, sheet_steps=af.sheet_steps)
    data.update(ctx.unsaved(session_id))
    out = _out(data, " ".join(notes) or None)
    out.images = images
    return out


@_one_call
def tool_end(
    ctx: ToolContext, session_id: str, usage: dict[str, Any] | Usage | None = None
) -> ToolOutput:
    """*usage*: the model calls no act carried (``docs/costs.md``); on a match
    that has already ended, the end only reports it."""
    try:
        given = usage if usage is None or isinstance(usage, Usage) else Usage(**usage)
    except ValidationError as err:
        first = err.errors()[0] if err.errors() else {"msg": str(err)}
        return _out({"accepted": False, "code": "bad_request", "detail": first["msg"]})
    try:
        r = ctx.client.end(session_id, usage=given)
    except AubgError as err:
        return _err(err, END_UNKNOWN)
    return _out(r.model_dump(mode="json"))


@_one_call
def tool_result(ctx: ToolContext, session_id: str) -> ToolOutput:
    try:
        r = ctx.client.result(session_id)
    except AubgError as err:
        return _err(err, RESULT_AGAIN)
    store = ctx.store(session_id)
    kept: list[Result] = []

    def save() -> None:
        # With the saved numbers, when the server no longer has them.
        if (saved := store.save_result(r)) is not None:
            kept.append(saved)

    ctx.keep(session_id, save)
    data = (kept[0] if kept else r).model_dump(mode="json")
    mark = {"from_saved_result": True} if kept else {}
    return _out({**data, **mark, **ctx.unsaved(session_id)})


# Marked as reading for the programs that ask before a tool that acts. `observe` may
# send an act again whose answer was lost: that act was asked for when it was made.
READING_TOOLS = frozenset({"status", "observe", "get_frames", "result"})

TOOLS: dict[str, Callable[..., ToolOutput]] = {
    "start_match": tool_start_match,
    "status": tool_status,
    "observe": tool_observe,
    "act": tool_act,
    "get_frames": tool_get_frames,
    "end": tool_end,
    "result": tool_result,
}


# ------------------------------------------------------------------ SDK binding


def _sdk() -> tuple[Any, Any]:
    """The MCP SDK's server class and image helper (2.x first, then 1.x)."""
    try:
        from mcp.server.mcpserver import Image, MCPServer

        return MCPServer, Image
    except ImportError:
        pass
    try:
        from mcp.server.fastmcp import FastMCP, Image  # verify against the SDK docs

        return FastMCP, Image
    except ImportError as exc:
        raise RuntimeError(
            f"the MCP server needs the mcp package: {install_hint('mcp')}"
        ) from exc


def _content(out: ToolOutput, image_cls: Any) -> list[Any]:
    items: list[Any] = [out.text]
    for img in out.images:
        fmt = "jpeg" if img.mime == "image/jpeg" else "png"
        items.append(image_cls(data=img.data, format=fmt))
    return items


def _off_the_loop(fn: Any) -> Any:
    """`fn` for a 1.x SDK: in a worker thread, and silent once it is cancelled.

    A 1.x SDK runs a plain function on its own event loop, so it reads nothing
    else meanwhile. It answers a cancelled call at once, and the whole server
    ends when the function's own answer then follows. The 2.x SDK does neither.
    """
    import anyio.lowlevel
    import anyio.to_thread

    @functools.wraps(fn)
    async def run(**kwargs: Any) -> Any:
        out = await anyio.to_thread.run_sync(functools.partial(fn, **kwargs))
        await anyio.lowlevel.checkpoint_if_cancelled()  # no second answer
        return out

    return run


def build_server(ctx: ToolContext) -> Any:
    server_cls, image_cls = _sdk()
    own_threads = not server_cls.__module__.startswith("mcp.server.fastmcp")
    try:
        server = server_cls(
            "aubg", instructions=SERVER_INSTRUCTIONS, version=__version__
        )
    except TypeError:  # older SDKs take fewer constructor arguments
        server = server_cls("aubg", instructions=SERVER_INSTRUCTIONS)

    def start_match(
        label: Annotated[
            str,
            Field(
                description=f"model + harness; never a person's name. {LABEL_NOTICE}"
            ),
        ],
        client_token: Annotated[
            str | None, Field(description="8-128 chars; reuse to rejoin")
        ] = None,
        track: Annotated[
            Literal["t1", "t2"],
            Field(
                description="Keep the default. t1 is the Synchronous track here; t2 is the Ladder, Track 3 on the site (not open to participants yet). The Asynchronous track is not played over MCP: use `aubg play --setting realtime`."
            ),
        ] = "t1",
        model: Annotated[
            str | None,
            Field(
                description="the model, as its provider names it; pass harness "
                f"too. {PUBLIC_NAME_NOTICE}"
            ),
        ] = None,
        harness: Annotated[
            str | None,
            Field(
                description=f"your harness's name; pass model too. {PUBLIC_NAME_NOTICE}"
            ),
        ] = None,
        harness_version: Annotated[
            str | None,
            Field(
                max_length=120,
                description="your harness build (a hash or version); change it "
                "when your prompt, tools or settings change. Send one in every game: "
                "a rank needs it. Every version counts toward the same leaderboard "
                f"entry. {PUBLIC_NAME_NOTICE}",
            ),
        ] = None,
        reasoning_budget: Literal["low", "medium", "high", "xhigh", "max"]
        | None = None,
    ) -> list[Any]:
        return _content(
            tool_start_match(
                ctx,
                label,
                client_token,
                track,
                model,
                harness,
                harness_version,
                reasoning_budget,
            ),
            image_cls,
        )

    def status(session_id: str | None = None) -> list[Any]:
        return _content(tool_status(ctx, session_id), image_cls)

    def observe(
        session_id: str,
        max_wait_s: Annotated[float, Field(ge=0, le=MAX_OBSERVE_WAIT_S)] = 50.0,
    ) -> list[Any]:
        return _content(tool_observe(ctx, session_id, max_wait_s), image_cls)

    def act(
        session_id: str,
        obs_id: str,
        chunk: list[StepInput],
        # `reasoning`, the API's name for `why`, and the two after it are taken, not shown.
        why: Annotated[
            str,
            Field(description=WHY, validation_alias=AliasChoices("why", "reasoning")),
        ] = "",
        reasoning_kind: SkipJsonSchema[
            Literal["raw", "summary", "self_report"] | None
        ] = None,
        reasoning_compacted: SkipJsonSchema[str | None] = None,
        usage: Usage | None = None,
    ) -> list[Any]:
        return _content(
            tool_act(
                ctx,
                session_id,
                obs_id,
                why,
                list(chunk),
                reasoning_kind,
                reasoning_compacted,
                usage,
            ),
            image_cls,
        )

    def get_frames(
        session_id: str,
        which: Literal["sheet", "last", "steps"] = "sheet",
        steps: list[int] | None = None,
    ) -> list[Any]:
        return _content(tool_get_frames(ctx, session_id, which, steps), image_cls)

    def end(session_id: str, usage: Usage | None = None) -> list[Any]:
        return _content(tool_end(ctx, session_id, usage), image_cls)

    def result(session_id: str) -> list[Any]:
        return _content(tool_result(ctx, session_id), image_cls)

    for fn in (start_match, status, observe, act, get_frames, end, result):
        name = fn.__name__
        tool = fn if own_threads else _off_the_loop(fn)
        reads = {"readOnlyHint": True} if name in READING_TOOLS else None
        try:
            server.add_tool(
                tool,
                name=name,
                description=TOOL_DESCRIPTIONS[name],
                annotations=reads,
                structured_output=False,
            )
        except TypeError:  # SDKs without structured_output
            server.add_tool(tool, name=name, description=TOOL_DESCRIPTIONS[name])
    return server


def main(
    argv: list[str] | None = None,
    *,
    base_url: str | None = None,
    runs_root: str | Path | None = None,
) -> int:
    del argv
    base_url = base_url or env_setting("AUBG_BASE_URL")
    api_key = env_setting("AUBG_API_KEY")
    if not base_url or not api_key:
        print("aubg mcp: set AUBG_BASE_URL and AUBG_API_KEY", file=sys.stderr)
        return 2
    folder = str(runs_folder(runs_root))
    try:
        folder.encode("utf-8")  # as every answer that names a file of the game is
    except UnicodeEncodeError:
        print(
            f"aubg mcp: the runs folder {folder!a} has characters that cannot be read "
            "in this computer's encoding; no game was asked for. Use another folder: "
            "--runs-dir DIR or AUBG_RUNS_DIR",
            file=sys.stderr,
        )
        return 2
    try:
        client, limit = tool_client(base_url, api_key)
    except ValueError as exc:  # a base URL the client refuses
        print(f"aubg mcp: {exc}", file=sys.stderr)
        return 2
    try:
        server = build_server(ToolContext(client, runs_root=runs_root, limit=limit))
    except RuntimeError as exc:
        print(f"aubg mcp: {exc}", file=sys.stderr)
        return 2
    server.run()  # stdio
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
