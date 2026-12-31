"""Pydantic v2 models of the ``aubg-wire/0.1`` participant schema.

Response models ignore unknown fields (servers may add optional fields within a
wire minor). Request models forbid unknown fields, as the server does.

Local checks that depend on the session's ``Rules`` (key names, mouse caps, the
step range, reasoning byte limits) live in :mod:`aubg.act`, not here, so that a
server can answer them with its own error codes.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StrictBool,
    StrictInt,
    field_validator,
    model_serializer,
)

#: Said wherever a participant names something the boards show: the application's
#: nickname and the declared model, harness and harness version.
PUBLIC_NAME_NOTICE = (
    "Shown publicly. Do not enter personal information "
    "(such as your real name, email or phone number)."
)
#: Said wherever a participant writes a session's label.
LABEL_NOTICE = (
    "Kept in the game's record, not shown on the public pages. Do not enter personal "
    "information (such as your real name, email or phone number)."
)

SessionId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
ObsId = Annotated[str, Field(pattern=r"^\d{1,12}$")]
FileRef = str


class _Response(BaseModel):
    model_config = ConfigDict(extra="ignore")


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------- enums


class SessionState(StrEnum):
    queued = "queued"
    starting = "starting"
    playing = "playing"
    done = "done"
    failed = "failed"


class Track(StrEnum):
    # Legacy wire values: t1 + standard = Track 1, t1 + realtime = Track 2;
    # t2 = Track 3 Ladder (not open to participants yet; setting standard).
    # Never reinterpret persisted values.
    t1 = "t1"
    t2 = "t2"


class Setting(StrEnum):
    """The one API flag between the two settings.

    ``standard`` is the paused setting: the game waits for each act. ``realtime``
    never waits: acts apply from the tick they arrive on, over ``.../stream``.
    """

    standard = "standard"
    realtime = "realtime"


class Region(StrEnum):
    """Where the game runs. Placement picks one when a request says ``auto``."""

    seoul = "seoul"
    oregon = "oregon"


RegionChoice = Literal["auto", "seoul", "oregon"]


class EndReason(StrEnum):
    won = "won"
    died = "died"
    game_time_cap = "game_time_cap"
    agent_timeout = "agent_timeout"
    wall_cap = "wall_cap"
    participant_end = "participant_end"
    operator_stop = "operator_stop"
    infra_failure = "infra_failure"
    security_violation = "security_violation"


class ReasoningBudget(StrEnum):
    """The reasoning budget a run declares: one point per budget on the
    score-vs-cost chart. ``custom`` with
    ``AgentInfo.reasoning_budget_tokens`` for a token budget."""

    low = "low"
    medium = "medium"
    high = "high"
    xhigh = "xhigh"
    max = "max"
    custom = "custom"


class ReasoningKind(StrEnum):
    raw = "raw"
    summary = "summary"
    self_report = "self_report"


class ErrorCode(StrEnum):
    bad_request = "bad_request"
    old_act_form = "old_act_form"
    reasoning_missing = "reasoning_missing"
    reasoning_too_long = "reasoning_too_long"
    key_missing = "key_missing"
    key_invalid = "key_invalid"
    key_expired = "key_expired"
    #: 401: the key was revoked; ``ErrorBody.security_event_id`` (and
    #: ``session_id``) are set when a security violation revoked it.
    key_revoked = "key_revoked"
    quota_exhausted = "quota_exhausted"
    #: 403: the start's entry (its model, harness and effort on the env version)
    #: already has the games an entry ranks on; start a new entry under a new
    #: harness name (on the same env version the board ranks only your first
    #: entry with this model). A game that is not scored frees its place.
    entry_full = "entry_full"
    track_not_permitted = "track_not_permitted"
    not_found = "not_found"
    session_open = "session_open"
    obs_stale = "obs_stale"
    obs_expired = "obs_expired"
    act_in_flight = "act_in_flight"
    not_playing = "not_playing"
    not_done = "not_done"
    #: 409: an end sent with ``only_if=queued`` on a session that has left the
    #: queue (``starting`` or ``playing``); nothing changed and ``state`` names
    #: where the session is now.
    not_queued = "not_queued"
    unknown_field = "unknown_field"
    bad_obs_id = "bad_obs_id"
    bad_chunk = "bad_chunk"
    steps_out_of_range = "steps_out_of_range"
    unknown_key = "unknown_key"
    duplicate_input = "duplicate_input"
    mouse_cap = "mouse_cap"
    invalid_act = "invalid_act"
    system_input = "system_input"
    rate_limited = "rate_limited"
    setting_not_permitted = "setting_not_permitted"
    wrong_setting = "wrong_setting"
    #: 403: the start names a region other than the key's own. A key plays only in
    #: its own region (``Me.region``); final, never retried.
    region_not_allowed = "region_not_allowed"
    #: 503 with ``Retry-After``: no game machine is free in the region the start
    #: names; retry later (``auto`` is the key's own region, so it changes nothing).
    region_unavailable = "region_unavailable"
    unavailable = "unavailable"
    #: 503 with ``Retry-After``: the server is in maintenance and opens no new game
    #: until it ends (``Me.maintenance``, ``GET /maintenance``); the detail says when.
    maintenance = "maintenance"
    internal = "internal"
    #: Entry applications (``POST /applications`` and its claim).
    name_taken = "name_taken"
    not_approved = "not_approved"
    already_claimed = "already_claimed"
    application_expired = "application_expired"
    #: 413: the request body is over the server's cap (256 KB).
    too_large = "too_large"


class ApplicationState(StrEnum):
    """Where an entry application stands. ``expired``: it waited, or its key went
    unclaimed, for too long; apply again. ``withdrawn``: its holder withdrew it,
    or a new application with its claim token replaced it."""

    pending = "pending"
    approved = "approved"
    rejected = "rejected"
    claimed = "claimed"
    expired = "expired"
    withdrawn = "withdrawn"


TERMINAL_STATES = frozenset({SessionState.done, SessionState.failed})

# ------------------------------------------------------------------ keys and sessions


class Quota(_Response):
    sessions_at_once: int
    wall_cap_s: int
    games_left: int | None = None
    expires_at: str | None = None
    #: The settings this key may play; null when the server does not say.
    settings: list[Setting] | None = None


class AgentInfo(_Request):
    model: str = Field(
        min_length=1,
        max_length=120,
        description=f"The model, as its provider names it. {PUBLIC_NAME_NOTICE}",
    )
    provider: str | None = None
    harness: str = Field(
        min_length=1,
        max_length=120,
        description=f"Your harness's name. {PUBLIC_NAME_NOTICE}",
    )
    harness_version: str | None = Field(
        default=None,
        description="Your harness build (a hash or version). Every version counts "
        "toward the same leaderboard entry; a rank needs a version in every game. "
        f"{PUBLIC_NAME_NOTICE}",
    )
    self_hosted: bool | None = None
    #: The model's reasoning effort setting for the whole run (score-vs-cost chart).
    reasoning_budget: ReasoningBudget | None = None
    #: A token budget, when the provider takes one (with ``custom`` or alone).
    reasoning_budget_tokens: int | None = Field(default=None, ge=0)


class ClientInfo(_Request):
    name: str
    version: str


StepFramesChoice = Literal["sheet_last", "all"]


class SessionMedia(_Request):
    """Choose ``all`` (default) for intermediate frames of the last act.
    Synchronous replies list them in ``act_frames.frames``. Asynchronous
    harnesses read them from the stream. Choose ``sheet_last`` to omit them."""

    step_frames: StepFramesChoice = "all"


class SessionCreate(_Request):
    map: str = "sanhok"
    label: str = Field(
        min_length=1,
        max_length=120,
        description="Your model and harness, such as 'my-model + my-harness v1'; "
        f"never a person's name. {LABEL_NOTICE}",
    )
    client_token: str = Field(pattern=r"^[A-Za-z0-9._:-]{8,128}$")
    track: Track = Track.t1
    agent: AgentInfo | None = None
    client: ClientInfo | None = None
    setting: Setting = Setting.standard
    region: RegionChoice = "auto"
    #: Client-measured round trip to each region's ping URL. Accepted; it does not
    #: move a game: ``auto`` is the region of your key.
    rtt_hint_ms: dict[Region, float] | None = None
    #: Optional: what act replies carry (:class:`SessionMedia`).
    media: SessionMedia | None = None


class SessionCreated(_Response):
    session_id: SessionId
    state: SessionState


# ------------------------------------------------------------------------- rules


class Opponents(_Response):
    count: int
    kind: str = "bot"
    tag: str


#: The game screen of every env that omits ``MediaRules.game_screen``.
GAME_SCREEN_1080: tuple[int, int] = (1920, 1080)


class MediaRules(_Response):
    frame_width: int = 1024
    frame_height: int = 576
    frame_format: str = "png"
    step_frames: Literal["sheet_last", "all"] = "all"
    step_frame_format: Literal["png", "jpeg"] = "png"
    sheet_max_tiles: int = 16
    sheet_tile: tuple[int, int] = (256, 144)
    audio_sample_rate: int = 32000
    audio_channels: int = 2
    audio_sample_format: str = "s16le"
    #: The game's own screen in pixels (width, height): where a cursor shows
    #: (inventory, map), one mouse count moves it one of these pixels, so
    #: ``frame_width / game_screen[0]`` frame pixels. Omitted (None) by a server that
    #: plays the game at 1920x1080, which is every env before the 1024x576 game window.
    game_screen: tuple[int, int] | None = None

    @model_serializer(mode="wrap")
    def omit_default_screen(self, handler: SerializerFunctionWrapHandler):
        """Leave ``game_screen`` out when unset, so 1920x1080 rules stay byte-identical."""
        data = handler(self)
        if self.game_screen is None:
            data.pop("game_screen", None)
        return data

    def game_screen_size(self) -> tuple[int, int]:
        """``game_screen``, or 1920x1080 when the server omits it."""
        return self.game_screen or GAME_SCREEN_1080


class RealtimeRules(_Response):
    """Present in ``Rules`` only when ``setting == realtime``."""

    tick_ms: int = 50
    # Exact game clock. None keeps legacy absence visible to readers.
    tick_hz: Any = Field(
        default=None,
        json_schema_extra={
            "anyOf": [{"type": "integer", "minimum": 1}, {"type": "null"}],
        },
    )
    stream_fps: int = 20
    video_codec: Literal["h264", "jpeg"] = "h264"
    video_bitrate_kbps: int | None = None
    audio_codec: Literal["pcm_s16le", "opus", "none"] = "pcm_s16le"
    ping_interval_s: float = 5.0
    #: What the game does when a chunk runs out and no new act has arrived.
    idle_input: Literal["release"] = "release"
    #: Path of the WebSocket under ``/sessions/{id}/``.
    stream_path: str = "stream"
    reconnect_grace_s: float = 60.0
    #: The real-time version this session plays ("real-time N"). A server from
    #: before the field plays version 1.
    version: int = 1
    #: When the next act may be decided. ``replace`` (version 1): at any time, and
    #: a new act replaces what is left of the previous chunk. ``action_end``
    #: (version 2): only on a frame from the previous chunk's end or later
    #: (``act_ack.end_tick``), so every chunk plays whole; an earlier act is
    #: refused ``act_in_flight``.
    act_rule: Literal["replace", "action_end"] = "replace"

    @model_serializer(mode="wrap")
    def preserve_clock_presence(self, handler: SerializerFunctionWrapHandler):
        """Keep legacy omission distinct from an explicitly invalid null rate."""
        data = handler(self)
        if "tick_hz" not in self.model_fields_set:
            data.pop("tick_hz", None)
        return data


class Rules(_Response):
    """Session rules. Fields new in ``aubg-wire/0.1`` have defaults so the client
    also reads an older server, which omits them."""

    wire_version: str | None = None
    release: str | None = None
    release_label: str | None = None
    track: Track = Track.t1
    setting: Setting = Setting.standard
    map: str
    #: Read as the object; a server may also send a text (``_v0_opponents``), which
    #: the published schema must allow.
    opponents: Opponents | None = Field(
        default=None,
        description="Opponents, or a text that begins with their count, such as "
        "'99 bots', or null.",
        json_schema_extra=lambda schema: schema["anyOf"].insert(1, {"type": "string"}),
    )
    client_language: str
    action_space: str
    steps_per_act: tuple[int, int]
    step_nominal_s: float
    max_dx_per_step: int
    max_dy_per_step: int
    keys: list[str]
    buttons: list[str]
    decision_budget_s: float
    max_misses_in_row: int
    wall_cap_s: int
    game_time_cap_s: int | None = None
    reasoning_max_bytes: int
    observation_max_wait_s: float = 60.0
    act_wait_s: float = 50.0
    optional_act_fields: list[str] = Field(default_factory=list)
    media: MediaRules = Field(default_factory=MediaRules)
    realtime: RealtimeRules | None = None

    @field_validator("opponents", mode="before")
    @classmethod
    def _v0_opponents(cls, value: Any) -> Any:
        """A v0 server sends a free-text line; keep only its leading count."""
        if isinstance(value, str):
            m = re.match(r"\s*(\d+)\b", value)
            return {"count": int(m.group(1)), "tag": "bot"} if m else None
        return value


class LatencyStats(_Response):
    """Per-run latency, stamped by the server (realtime; null fields = not measured)."""

    region: Region | None = None
    rtt_ms_p50: float | None = None
    rtt_ms_p95: float | None = None
    rtt_samples: int = 0
    act_delay_ms_p50: float | None = None
    act_delay_ms_p95: float | None = None
    acts: int = 0


class MachineStart(_Response):
    """Compatible capacity is starting for this queue; not a reservation or ETA."""

    since: str
    elapsed_s: Annotated[StrictInt, Field(ge=0)]
    typical_s: Annotated[StrictInt, Field(gt=0)] | None = None
    samples: Annotated[StrictInt, Field(ge=0)] = 0


class SettingPause(_Response):
    """The operators paused the games of one setting, for example for an
    environment update. A new start of that setting is still accepted and waits in
    the queue; games of the other setting play on. It is not maintenance, a
    reservation or an ETA."""

    setting: Setting
    #: When the pause began (RFC 3339 UTC).
    since: str
    #: Plain words to show the participant as they are.
    message: str


class SessionView(_Response):
    session_id: SessionId
    label: str
    map: str
    track: Track = Track.t1
    state: SessionState
    #: An end was accepted; no more actions can be applied while it closes.
    ending: bool = False
    reason: EndReason | None = None
    created: str
    queue_position: int | None = None
    machine_start: MachineStart | None = None
    #: While this session waits in the queue and its setting is paused: the pause,
    #: whose ``message`` says so in words; null otherwise.
    paused: SettingPause | None = None
    step: int | None = None
    acts_used: int = 0
    wall_s: float | None = None
    wall_cap_s: int
    decision_seconds_left: float | None = None
    match_id: str | None = None
    rules: Rules
    setting: Setting = Setting.standard
    region: Region | None = None
    latency: LatencyStats | None = None
    #: The public env version the game plays, stamped when a game machine is
    #: assigned; null while queued.
    env_version: int | None = None
    #: The id the game's records and its game page carry (``bs-N`` for a paused
    #: game, ``rt-...`` for a real-time one), once a game machine took it; null
    #: means use ``session_id`` (before a game machine took it, or when both ids are
    #: the same). On the public site the game page opens from this id, or from
    #: ``session_id`` while this is null.
    board_id: str | None = None
    #: Words for the participant about how an ended game was settled, when the
    #: server has something to say: for example that the client stopped, the game
    #: was given back to the key and should be run again. Null otherwise.
    end_note: str | None = None


class WakeProgress(_Response):
    """Preparation for a requested game before a session exists; not an ETA."""

    phase: Literal["starting", "checking", "warming"]
    since: str
    elapsed_s: Annotated[StrictInt, Field(ge=0)]


class Maintenance(_Response):
    """The server's maintenance (``Me.maintenance``, ``GET /maintenance``).

    While ``active``, a new start is refused with 503 ``maintenance`` and
    ``Retry-After``, and every open game, queued or playing, is ended
    ``operator_stop``: not counted, rerun eligible. Times are RFC 3339 UTC."""

    active: bool
    #: While active: when new games open again; null when that is not set yet.
    ends_at: str | None = None
    #: The next scheduled window (the current one while it is on); null when the
    #: server has none.
    next_start: str | None = None
    next_end: str | None = None
    #: The hours of a scheduled window in words, such as "09:00-10:00 KST (00:00-01:00
    #: UTC)". Not every day has one: ``next_start`` names the next. Null when the server
    #: has none.
    daily: str | None = None
    #: The operator's note on this maintenance, or null.
    note: str | None = None
    #: The settings whose games are paused now, each with its words; empty when none
    #: is, null when the server does not report pauses. A pause is not maintenance:
    #: ``active`` stays false, and a start of a paused setting waits in the queue.
    paused: list[SettingPause] | None = None


class Me(_Response):
    name: str
    quota: Quota
    #: The oldest open session (the first of ``sessions``).
    session: SessionView | None = None
    wire_version: str | None = None
    server_time: str | None = None
    #: Every open session of the key, oldest first; null when the server does not
    #: list them (then ``session`` is all it says).
    sessions: list[SessionView] | None = None
    #: The region this key plays in. A key plays only in its own region.
    region: Region | None = None
    #: Active game-machine preparation requests; null means the server does not
    #: report them, while an empty list means it reports none for this key.
    pending_starts: list[WakeProgress] | None = None
    #: The server's maintenance, now and next; null when the server does not
    #: report it.
    maintenance: Maintenance | None = None
    #: The key's id (``gk-...``), to name in a mail about the key instead of the key
    #: itself; null when the server does not report it.
    key_id: str | None = None
    #: The newest released client, such as ``0.1.2``; null when the server does not
    #: say. It only informs: the server refuses no client by its version.
    client_latest: str | None = None


# ------------------------------------------------------------------ observations


class Observation(_Response):
    """A frame waiting for a decision."""

    obs_id: ObsId
    step: int
    image: FileRef
    audio: FileRef | None = None
    audio_layout: FileRef | None = None
    decision_seconds_left: float
    done: Literal[False] = False
    reason: None = None


class ObservationNone(_Response):
    """Nothing to decide by the wait deadline; poll again."""

    waiting: Literal[False] = False
    state: SessionState
    ending: bool = False
    machine_start: MachineStart | None = None


class ObservationEnded(_Response):
    done: Literal[True] = True
    state: SessionState
    reason: EndReason | None = None


class AudioStep(_Response):
    step: int
    first_sample: int
    samples: int
    invalid: bool = False


class AudioLayout(_Response):
    """Per-step slices of a WAV file; sample indices count sample frames."""

    sample_rate: int
    channels: int
    steps: list[AudioStep] = Field(default_factory=list)


def parse_observation(
    data: dict[str, Any],
) -> Observation | ObservationNone | ObservationEnded:
    """Pick the observation variant of a ``GET .../observation`` body."""
    if not isinstance(data, dict):
        raise ValueError("observation body must be a JSON object")
    if data.get("done") is True:
        return ObservationEnded.model_validate(data)
    if data.get("obs_id") is not None:
        return Observation.model_validate(data)
    if "waiting" in data:
        return ObservationNone.model_validate(data)
    raise ValueError("unrecognised observation body")


# --------------------------------------------------------------------------- act


class StepInput(_Request):
    """One step's input (``rules.step_nominal_s``), held for ``repeat`` steps."""

    keys: list[str] = Field(default_factory=list)
    buttons: list[Literal["0", "1", "2"]] = Field(default_factory=list)
    dx: StrictInt = 0
    dy: StrictInt = 0
    scroll: Literal[-1, 0, 1] = 0
    repeat: StrictInt = Field(default=1, ge=1)


class Usage(_Request):
    """Self-reported model cost for one act. Every field is optional."""

    provider: str | None = None
    model: str | None = None
    calls: int | None = None
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    cache_write_input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    image_inputs: int | None = None
    audio_seconds_in: float | None = None
    usd_estimate: float | None = None
    price_source: str | None = None
    model_wall_s: float | None = None
    billing: Literal["api", "subscription", "self_hosted"] | None = None
    gpu_seconds: float | None = None


OPTIONAL_ACT_FIELDS: tuple[str, ...] = (
    "reasoning_kind",
    "reasoning_compacted",
    "usage",
)
#: Base act fields an act may leave out, which a server lists first in
#: ``rules.optional_act_fields``: ``reasoning`` since env 3 (2026-11-20). Unlike
#: ``OPTIONAL_ACT_FIELDS`` they are accepted whether listed or not, and
#: ``aubg.act.prepare_act`` never drops them.
OMITTABLE_ACT_FIELDS: tuple[str, ...] = ("reasoning",)


class ActRequest(_Request):
    obs_id: ObsId
    #: Optional since env 3 (2026-11-20): absent or empty is an act with no
    #: reasoning. Only its size is checked (``rules.reasoning_max_bytes``).
    reasoning: str = ""
    chunk: list[StepInput] = Field(min_length=1, max_length=200)
    reasoning_kind: ReasoningKind | None = None
    reasoning_compacted: str | None = None
    usage: Usage | None = None


class StepFrame(_Response):
    step: int
    url: FileRef


class ActFrames(_Response):
    count: int
    steps: tuple[int, int] | None = None
    sheet: FileRef | None = None
    sheet_steps: list[int] = Field(default_factory=list)
    last: FileRef | None = None
    frames: list[StepFrame] = Field(default_factory=list)


class ActReply(_Response):
    """The played chunk plus the next decision frame (when not done)."""

    ok: bool
    nominal_time_s: float
    done: bool
    reason: EndReason | None = None
    act_frames: ActFrames | None = None
    obs_id: ObsId | None = None
    step: int | None = None
    image: FileRef | None = None
    audio: FileRef | None = None
    audio_layout: FileRef | None = None
    decision_seconds_left: float | None = None

    def next_observation(self) -> Observation | None:
        """The next decision frame as an :class:`Observation`, if the reply has one."""
        if self.done or self.obs_id is None or self.image is None:
            return None
        return Observation(
            obs_id=self.obs_id,
            step=self.step if self.step is not None else 0,
            image=self.image,
            audio=self.audio,
            audio_layout=self.audio_layout,
            decision_seconds_left=self.decision_seconds_left or 0.0,
        )


class ActPending(_Response):
    pending: Literal[True] = True
    obs_id: ObsId
    detail: str


# ---------------------------------------------------------------- end and result


class CrashReport(_Request):
    """Why a client ended its game because it crashed (``EndRequest.crash``).

    Plain one-line text, no secrets and no file paths: the server keeps it with
    the game and shows it back to the key's owner only. A server may refund a
    crashed game within a per-key allowance when its own records confirm the
    report (it failed the request the client stopped on, which the message
    names); ``EndReply.end_note`` says what it did."""

    #: The error's type, such as ``KeyError``.
    error: Annotated[str, Field(min_length=1, max_length=80)]
    #: A short message (no secrets, no paths).
    message: Annotated[str, Field(max_length=240)] = ""
    #: Acts the server had accepted when the client crashed.
    act: Annotated[StrictInt, Field(ge=0)] = 0
    #: Where in the client it crashed, such as ``decide``.
    phase: Annotated[str, Field(max_length=40)] = ""
    #: The client's name and version, such as ``aubg 0.1.0``.
    client: Annotated[str, Field(max_length=60)] = ""


class EndRequest(_Request):
    """``POST /sessions/{id}/end``'s optional body: the model calls no act
    carried (``docs/costs.md``), and ``crash`` when the client ends the game
    because it crashed. On a game that has already ended, the end only records
    its usage."""

    usage: Usage | None = None
    crash: CrashReport | None = None
    #: ``agent_timeout`` on an Asynchronous game the harness ends after more
    #: than ``rules.max_misses_in_row`` missed decisions in a row; any other
    #: value, or one on a Synchronous game, is refused (403).
    reason: str | None = None


class EndReply(_Response):
    state: SessionState
    reason: EndReason | None = None
    ending: bool = False
    #: Words for the participant about how this end will be settled (as
    #: ``SessionView.end_note``), such as a crash given back; null otherwise.
    end_note: str | None = None


class PublicOutcome(_Response):
    """Public game outcome. A null field means "not measured", never zero."""

    available: bool
    won: bool | None = None
    placement: int | None = None
    placement_range: tuple[int, int] | None = None
    kills: int | None = None
    survival_s: float | None = None
    survival_censored: bool | None = None
    damage_dealt: float | None = None
    points: int | None = None


class Result(_Response):
    """A finished session's result. ``rerun_eligible`` and ``metric_set`` are 0.1
    fields: an older server omits them, and its outcome may be an error
    object instead, which reads as "not available"."""

    session_id: SessionId
    state: SessionState
    reason: EndReason | None = None
    rerun_eligible: bool = False
    outcome: PublicOutcome | None = None
    metric_set: str | None = None
    setting: Setting = Setting.standard
    region: Region | None = None
    latency: LatencyStats | None = None
    #: What the game was played under: the public env version and the release.
    env_version: int | None = None
    release: str | None = None
    #: Words for the participant about how the game was settled (as
    #: ``SessionView.end_note``); null when the server has nothing to say.
    end_note: str | None = None

    @field_validator("outcome", mode="before")
    @classmethod
    def _v0_outcome(cls, value: Any) -> Any:
        if isinstance(value, dict) and "available" not in value:
            return {"available": False}
        return value


class ErrorBody(_Response):
    detail: str
    code: ErrorCode
    session_id: str | None = None
    state: SessionState | None = None
    obs_id: str | None = None
    #: With 401 ``key_revoked`` after a security violation: the event to quote
    #: when reporting a false positive.
    security_event_id: str | None = None


# ------------------------------------------------------------- entry applications


class ApplicationCreate(_Request):
    """``POST /applications``: a first application comes from the entry's join page,
    not from this call; an existing nickname needs ownership proof. ``name`` is the public leaderboard nickname;
    applicant_name, email, affiliation (optional) and purpose are private review
    fields."""

    name: str = Field(
        pattern=r"^[A-Za-z0-9._-]{1,40}$",
        description="Your public leaderboard nickname: choose one of your own. "
        f"{PUBLIC_NAME_NOTICE}",
    )
    applicant_name: str = Field(min_length=1, max_length=200, repr=False)
    email: str = Field(min_length=3, max_length=254, repr=False)
    #: Optional: an organisation, or left out (or blank) for an independent applicant.
    affiliation: str | None = Field(default=None, max_length=200, repr=False)
    purpose: str = Field(min_length=1, max_length=1000, repr=False)
    #: Requested storage region. Omission keeps the receiving site's local region;
    #: a different region is refused, never silently redirected or substituted.
    region: Region | None = None
    #: The version of the participant terms the applicant accepts, as the site shows
    #: it with the terms. Under those terms the video, reasoning and actions of the
    #: key's games are shown publicly, live and after the game. A site that requires
    #: the terms takes the acceptance only from a person, on the site: it files an
    #: application sent through the API without one, and its ticket says where to accept.
    accepted_terms: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._-]{1,64}$")
    #: ``true``: the applicant confirms being 14 or older; under-14s may not
    #: participate. A site that requires it refuses an application without ``true``.
    age_confirmed: StrictBool | None = None
    #: The tracks you ask to join: ``track1`` (Track 1 Synchronous) and/or ``track2``
    #: (Track 2 Asynchronous). Each approved track gets its own key, which plays only
    #: that track. Track 3 is not open yet. Leave it out to ask for Track 1 alone, as
    #: before; a site that requires it refuses an application without it.
    tracks: list[Literal["track1", "track2"]] | None = Field(
        default=None, min_length=1, max_length=2
    )
    #: The region closest to where your agent runs (its server or cloud), not
    #: where you live: ``kr`` or ``us``. Your keys play through that region's
    #: entry only; US opens on 12/22. Not ``region``, which is where the
    #: application itself is stored. Leave it out for KR.
    play_region: Literal["kr", "us"] | None = None

    @field_validator("tracks")
    @classmethod
    def distinct_tracks(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and len(set(value)) != len(value):
            raise ValueError("each track at most once")
        return value

    @field_validator("affiliation", mode="before")
    @classmethod
    def optional_affiliation(cls, value: object) -> object:
        # Blank means "not given": the store keeps None, never a made-up value.
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("applicant_name", "affiliation", "purpose")
    @classmethod
    def private_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value or any(ord(c) < 32 and c not in "\n\t" for c in value):
            raise ValueError("nonblank text without control characters is required")
        if "\x7f" in value:
            raise ValueError("control characters are not allowed")
        return value

    @field_validator("email")
    @classmethod
    def email_address(cls, value: str) -> str:
        # Syntax only: email ownership and key uniqueness are separate checks.
        pattern = (
            r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
            r"(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*@"
            r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
            r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+"
        )
        if re.fullmatch(pattern, value) is None or len(value.partition("@")[0]) > 64:
            raise ValueError("an ASCII email address is required")
        local, _, domain = value.partition("@")
        return f"{local}@{domain.lower()}"


class ApplicationTicket(_Response):
    """202 to an application. ``claim_token`` is shown once: it alone reads the
    application and claims its key."""

    application_id: str
    claim_token: str
    state: ApplicationState
    detail: str


class ApplicationView(_Response):
    application_id: str
    name: str
    state: ApplicationState
    submitted: str
    quota: Quota | None = None
    key_id: str | None = None


class TrackKey(_Response):
    """One more key of a claim, for another track: shown this once, like the first.
    Its ``quota.settings`` names the one setting (track) it plays."""

    key_id: str
    key: str
    quota: Quota


class KeyClaim(_Response):
    """200 to a claim: the key, shown this once. ``region`` is the key's home
    region: the key plays only on that region's API (null from a server that does
    not say). An application for both tracks gets a key per track: ``key`` plays
    Track 1 and ``more_keys`` holds the Track 2 key; each plays only its track."""

    key_id: str
    key: str
    participant: str
    quota: Quota
    detail: str
    region: Region | None = None
    more_keys: list[TrackKey] = Field(default_factory=list)


ALL_MODELS: tuple[type[BaseModel], ...] = (
    Quota,
    TrackKey,
    WakeProgress,
    SettingPause,
    Maintenance,
    Me,
    AgentInfo,
    ClientInfo,
    SessionCreate,
    SessionCreated,
    Opponents,
    MediaRules,
    RealtimeRules,
    Rules,
    LatencyStats,
    SessionView,
    Observation,
    ObservationNone,
    ObservationEnded,
    AudioStep,
    AudioLayout,
    StepInput,
    Usage,
    ActRequest,
    StepFrame,
    ActFrames,
    ActReply,
    ActPending,
    CrashReport,
    EndRequest,
    EndReply,
    PublicOutcome,
    Result,
    ErrorBody,
    ApplicationCreate,
    ApplicationTicket,
    ApplicationView,
    KeyClaim,
)
