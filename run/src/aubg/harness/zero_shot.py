"""Zero-shot sample harness: its prompt, its ``act`` tool and its messages.

The prompt says only what the benchmark itself defines: the objective, how a
paused match runs, what an observation holds, the act tool's arguments, the key
names with the game's default controls, and which input is refused. It gives no
strategy, no way to use memory and no example action. The model plays through
tools (``tool_choice`` auto): a decision ends when it calls ``act``; a turn that
ends without one is a missed decision and nothing is sent.

The real-time setting (``ZeroShotSettings.realtime``, played by
:mod:`aubg.harness.realtime_tools`) keeps the objective, the act tool, its
arguments, the keys and the refused input, and says instead that the game keeps
running, that an act is sent the moment it is called and which frame its result
holds.

Everything here goes into the harness version (:mod:`aubg.harness.version`).
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import asdict, dataclass, replace
from functools import partial
from itertools import product
from typing import Any

from aubg.act import chunk_json_schema
from aubg.adapters.base import ToolSpec
from aubg.harness import rules_text
from aubg.harness.version import (
    REFERENCE_RULES,
    custom_name,
    edited,
    fingerprint,
    version_name,
)
from aubg.wire.models import RealtimeRules, Rules, Setting

STYLE = "zero-shot"
ACT_TOOL = "act"
FRAMES_TOOL = "frames"
#: At most this many frames in one ``frames`` call.
MAX_FRAMES_PER_CALL = 8

#: client/docs/api.md "Keys": the game's default controls, word for word.
DEFAULT_CONTROLS = (
    "With the game's default controls: w a s d move, LeftShift sprint, "
    "LeftControl walk, Space jump, c crouch, z prone, q/e lean, LeftAlt free look, "
    "f interact, r reload, 1/2 primary weapons, 3 pistol, 4 melee, 5 throwable, "
    "x holster, b fire mode, v view, g throwables, GraveAccent (held) heal wheel, "
    "m map, Tab inventory."
)
MOUSE = (
    'Mouse button "0" fires, "1" aims, "2" is the middle button. dx/dy are mouse '
    "counts per step: positive dx turns right, positive dy looks down, and about "
    "2,000 counts of dx turn the view 90 degrees."
)
ACT_DESCRIPTION = (
    "Play an action chunk on the current decision frame. Calling it ends this "
    "decision; its result holds the next decision frame."
)
FRAMES_DESCRIPTION = (
    "Show, as images, frames the last played act passed through before the current "
    "decision frame, by step number; that act's result names the steps. Calling it "
    "does not end the decision."
)


@dataclass(frozen=True)
class ZeroShotSettings:
    """What the harness shows the model; all of it is in the version."""

    #: The contact sheet of the chunk just played with each act result. Off by
    #: default: after a short act it repeats the decision frame (2026-11-21).
    send_sheet: bool = False
    #: The chunk's sound with each act result. On by default; off for adapters
    #: whose provider takes no sound input (the prompt then does not mention it).
    send_audio: bool = True
    #: Images of the newest this many image-bearing messages stay in the
    #: conversation; older ones are replaced by a short note.
    keep_image_messages: int = 3
    #: 0: the rule above holds before every model call. More: nothing is taken out
    #: until a call would hold more than this many images (or more than
    #: :data:`CUT_MEDIA_BYTES`, or the provider says that the context is full); then the
    #: rule above is applied once, so between two cuts the conversation only grows and
    #: the provider's cache can read it. For an adapter that asks for it
    #: (``max_pictures``), in Synchronous games.
    max_pictures: int = 0
    #: Seconds kept back from ``decision_seconds_left`` for the act's round trip.
    decision_margin_s: float = 15.0
    #: Refused act calls in one decision before the decision is left as missed.
    max_refusals: int = 3
    #: The session gets every frame an act played; the model opens them with
    #: the ``frames`` tool (``step_frames="all"``).
    frames_tool: bool = False
    #: Instead of the sound itself, each act result names a WAV file with the
    #: chunk's sound, relative to the agent's working directory: for an agent
    #: that reads files (the adapter's ``workdir``) whose provider takes no
    #: sound. What it does with the file is the agent's own (2026-11-21).
    sound_files: bool = False
    #: A lessons file the agent wrote after its earlier matches goes after the
    #: rules, under "Lessons" (``--lessons FILE``). The version names only that
    #: there is one, never its text (2026-11-21).
    lessons: bool = False
    #: The agent CLI that carries the conversation (the adapter's
    #: ``harness_wrapper``), or "" for a provider API. A CLI adds its own
    #: instructions, so its games declare it as a flag of their own
    #: (2026-11-21): ``codexskill`` (``aubg play --adapter codex``) keeps
    #: Codex's instructions, gets this prompt as a skill and the tools as
    #: tools, and ``codexskill-lean`` (``--adapter codex-lean``) is that with
    #: Codex's image viewer off; ``ccskill`` (``--adapter claude-code``) keeps
    #: Claude Code's system prompt, gets this prompt as a skill and the tools as
    #: MCP tools; ``agymsg`` (``--adapter antigravity``) keeps Antigravity's
    #: system prompt, gets this prompt as the session's first message and the
    #: tools as MCP tools; ``codex`` and ``claudecode`` pass the tools as text.
    wrapper: str = ""
    #: The real-time setting (:mod:`aubg.harness.realtime_tools`, 2026-12-03):
    #: the game keeps running while the agent thinks, each act is sent the
    #: moment its call arrives and its result holds the next frame. The prompt's
    #: "Match" section explains the clock and frame ages.
    realtime: bool = False
    #: Named new-chunk real-time sound input; old variants stay immutable.
    pcm_chunks: bool = False
    #: Real-time only: the seconds one decision may take across all of its
    #: model calls (its act and ``frames`` calls), when not the default
    #: :data:`REALTIME_TURN_BUDGET_S`; 0 means the default. A budget of its own
    #: names the game ``-custom-``. The paused budget is ``rules.decision_budget_s``.
    turn_budget_s: float = 0.0


#: Images and sound of one call, before base64 makes them a third larger. Google's audio
#: page: "Maximum request size is 20 MB total (including prompts and all files)".
CUT_MEDIA_BYTES = 12_000_000

REALTIME_TURN_BUDGET_S = rules_text.REALTIME_TURN_BUDGET_S


#: At most this many UTF-8 bytes of a lessons file go into the prompt.
LESSONS_MAX_BYTES = 8192


def lessons_section(text: str) -> list[str]:
    """The prompt lines for a lessons file: its text cut to
    :data:`LESSONS_MAX_BYTES` at a character boundary, or ``(none yet)``."""
    body = text.strip().encode("utf-8")[:LESSONS_MAX_BYTES].decode("utf-8", "ignore")
    return [
        "",
        "Lessons",
        "- Notes you wrote after your earlier matches of this game. Use them as "
        "you judge best.",
        body.strip() or "(none yet)",
    ]


def turn_budget_s(settings: ZeroShotSettings) -> float:
    """The real-time decision budget these settings give, in seconds."""
    return settings.turn_budget_s or REALTIME_TURN_BUDGET_S


def _realtime_match(rules: Rules, settings: ZeroShotSettings) -> list[str]:
    """The game never waits. The act rule determines the next decision tick."""
    rt = rules.realtime
    tick_ms = rt.tick_ms if rt is not None else round(rules.step_nominal_s * 1000)
    if rt is not None and rt.act_rule == "action_end":
        rule = [
            "- Every chunk plays to its end. An act's result holds the frame of the "
            "tick its chunk ends on; an act decided on an earlier frame is refused "
            "and the playing chunk goes on.",
            "- While you think, every key and button is released, so you stand "
            "still while the game moves on.",
        ]
    else:
        rule = [
            "- An act's result holds the newest frame. A new act replaces what is "
            "left of your previous chunk; when a chunk runs out and no new act has "
            "arrived, every key and button is released.",
        ]
    return [
        "Match",
        "- The game does NOT wait for you: it keeps running in ticks of "
        f"{tick_ms} ms while you think and while you use any tool.",
        "- Calling the act tool sends its chunk at once; the chunk starts playing "
        "on the next tick after it arrives.",
        *rule,
        *_decision_lines(rules, settings, turn_budget_s(settings)),
    ]


def _decision_lines(
    rules: Rules, settings: ZeroShotSettings, budget_s: float, margin_s: float = 0.0
) -> list[str]:
    """The decision budget, the missed-decision rule and the match caps, in
    the same words on both tracks: only the numbers come from each clock."""
    return [
        "- Each decision answers one frame and ends when you call the act tool. "
        + rules_text.budget(budget_s, margin_s)
        + (
            "; time spent on the frames tool counts toward it."
            if settings.frames_tool
            else "."
        ),
        *rules_text.missed_and_caps(rules),
    ]


def _observations(rules: Rules, settings: ZeroShotSettings) -> list[str]:
    media = rules.media
    observed = [
        f"A decision frame is a {media.frame_width}x{media.frame_height} image."
    ]
    extra: list[str] = []
    if settings.send_sheet:
        tw, th = media.sheet_tile
        extra.append(
            f"a contact sheet of up to {media.sheet_max_tiles} evenly sampled frames "
            f"from the chunk just played ({tw}x{th} tiles, each labelled "
            "+offset s<step>)"
        )
    channels = "stereo" if media.audio_channels == 2 else "mono"
    sound = f"{media.audio_sample_rate / 1000:g} kHz {channels}"
    if settings.send_audio:
        extra.append(f"the chunk's sound ({sound})")
    elif settings.sound_files:
        extra.append(
            f"the name of a WAV file with the chunk's sound ({sound}), relative "
            "to your working directory"
        )
    if extra:
        observed.append("An act's result also holds " + " and ".join(extra) + ".")
    return [
        "Observations",
        "- The first decision frame comes in the first message. Each act's result "
        "holds the next one; after a missed decision, the next one comes in a new "
        "message.",
        "- " + " ".join(observed),
        *(
            [
                "- An act's result names the steps the frames tool can show: the "
                "frames that act passed through before the next decision frame (at "
                f"most {MAX_FRAMES_PER_CALL} per call). A refused act plays no steps "
                "and adds no frames, and steps not played yet have none."
            ]
            if settings.frames_tool
            else []
        ),
        "- Every frame message and every tool result shows decision_seconds_left: "
        "the seconds left for the current decision.",
        *(_SOUND_OBSERVATION if settings.send_audio or settings.sound_files else []),
    ]


def _paused_match(rules: Rules, settings: ZeroShotSettings) -> list[str]:
    step_ms = round(rules.step_nominal_s * 1000)
    return [
        "Match",
        "- The game is paused while you decide. It advances only while an act "
        f"plays, in steps of {step_ms} ms.",
        rules_text.HELD_BETWEEN_ACTS,
        *_decision_lines(
            rules, settings, rules.decision_budget_s, settings.decision_margin_s
        ),
    ]


_PCM_OBSERVATION = (
    "- An acknowledged act's sound covers only the ticks it played, after "
    "the applied tick through the end tick or the frame tick, whichever "
    "comes first. It skips time spent deciding. Other messages carry "
    "new PCM since the last sound sent. "
    "It may arrive as a WAV attachment or a named WAV file. A partial flag means samples are missing. "
    "Envelope ticks do not prove acoustic alignment."
)

#: The sound lines of Observations, the same on both tracks whenever sound is
#: sent (on the real-time track that is exactly when ``pcm_chunks`` is on).
_SOUND_OBSERVATION = [
    _PCM_OBSERVATION,
    "- An act's result may also hold a notice of missing audio.",
]


def system_prompt(rules: Rules, settings: ZeroShotSettings, lessons: str = "") -> str:
    match = (
        _realtime_match(rules, settings)
        if settings.realtime
        else _paused_match(rules, settings)
    )
    if settings.realtime and not settings.frames_tool:
        observations = _latest_only_observations(settings)
    else:
        observations = _observations(rules, settings)
        if settings.realtime:
            match.append(
                "- Each frame names its tick and how long ago it arrived. "
                "The game keeps running between frames."
            )
    lines = [
        rules_text.objective(rules),
        "",
        *match,
        "",
        *observations,
        "",
        *_act_and_keys(rules, settings),
        *(lessons_section(lessons) if settings.lessons else []),
    ]
    return "\n".join(lines)


def _act_and_keys(rules: Rules, settings: ZeroShotSettings) -> list[str]:
    """The act tool's arguments, the keys and the refused input: the same in
    both settings."""
    buttons = ", ".join(f'"{b}"' for b in rules.buttons)
    return [
        "Act tool arguments",
        "- chunk (required): a list of entries. Each entry is one step's input held "
        "for `repeat` steps: keys (names below, case-sensitive, no duplicates), "
        f"buttons ({buttons}), dx, dy (integer mouse counts per step; |dx| <= "
        f"{rules.max_dx_per_step}, |dy| <= {rules.max_dy_per_step}; larger values "
        "are refused, not clipped), scroll (-1, 0, 1), repeat (>= 1).",
        "- reasoning (optional): a short note on why you chose this act, at most "
        f"{rules.reasoning_max_bytes:,} UTF-8 bytes.",
        *(
            [
                "",
                "Frames tool arguments",
                f"- steps (required): at most {MAX_FRAMES_PER_CALL} step numbers in "
                "the range the last played act's result names.",
            ]
            if settings.frames_tool
            else []
        ),
        "",
        f"Keys ({len(rules.keys)} names)",
        " ".join(rules.keys),
        "",
        f"{DEFAULT_CONTROLS} {MOUSE}",
        "",
        "Refused input",
        *rules_text.refused_lines(rules),
    ]


def _latest_only_observations(settings: ZeroShotSettings) -> list[str]:
    """Original real-time prompt for sessions without intermediate frames."""
    return [
        "Observations",
        "- The first frame comes in the first message. Each act's result holds "
        "the next one, and so does a refused act's; after a turn without an act, "
        "a failed one, or too many refused acts, the newest frame comes in a new "
        "message.",
        "- A frame is one image of the game screen. Every frame message and act "
        "result names the frame's tick and how long ago it arrived: the game has "
        "moved on since.",
        *([_PCM_OBSERVATION] if settings.pcm_chunks else []),
    ]


def act_tool(rules: Rules) -> ToolSpec:
    """The ``act`` tool. The model may send 1 step even where the server's
    floor is higher: the harness pads such an act with no-input steps, and the
    description says so."""
    low, high = rules.steps_per_act
    step_ms = round(rules.step_nominal_s * 1000)
    chunk = chunk_json_schema(rules)
    text = f"Steps of {step_ms} ms; the sum of repeat must be 1..{high}."
    if low > 1:
        text += (
            f" An act shorter than {low} steps is followed by no-input steps up to "
            f"{low}, so each act advances the game at least {low} steps "
            f"({low * step_ms} ms)."
        )
    chunk["description"] = text
    schema: dict[str, Any] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["chunk"],
        "properties": {
            "chunk": chunk,
            "reasoning": {
                "type": "string",
                "description": "Optional: a short note on why you chose this act, at most "
                f"{rules.reasoning_max_bytes:,} UTF-8 bytes.",
            },
        },
    }
    return ToolSpec(ACT_TOOL, ACT_DESCRIPTION, schema)


def frames_tool() -> ToolSpec:
    """The ``frames`` tool: frames the last act played, by step."""
    schema: dict[str, Any] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["steps"],
        "properties": {
            "steps": {
                "type": "array",
                "items": {"type": "integer"},
                "minItems": 1,
                "maxItems": MAX_FRAMES_PER_CALL,
                "description": "Step numbers in the range the last played act's "
                "result names.",
            }
        },
    }
    return ToolSpec(FRAMES_TOOL, FRAMES_DESCRIPTION, schema)


def tool_specs(rules: Rules, settings: ZeroShotSettings) -> list[ToolSpec]:
    """The tools a game offers the model, for either setting: ``act``, and
    ``frames`` when the settings turn it on. Both harnesses take their list from
    here, so the same settings offer the same tools in either setting."""
    tools = [act_tool(rules)]
    if settings.frames_tool:
        tools.append(frames_tool())
    return tools


# ------------------------------------------------------------------ messages


def seconds_left(value: float) -> str:
    return f"decision_seconds_left: {max(0.0, value):.0f}"


def frame_text(left: float, *, missed: bool = False) -> str:
    head = (
        "No act was sent for the previous frame: a missed decision, no input was "
        "played. "
        if missed
        else ""
    )
    return f"{head}Decision frame. {seconds_left(left)}"


def played_text(
    steps: int,
    left: float,
    frames: tuple[int, int] | None = None,
    *,
    frames_tool: bool = False,
    sound: str | None = None,
) -> str:
    """``frames`` is the range of steps the frames tool can show for this act;
    with the tool on and no range, the act had no frames before the decision
    frame (a 1-step act)."""
    shown = frames_offer(frames) if frames or frames_tool else ""
    if sound:
        shown += f" The chunk's sound: {sound}."
    return (
        f"The act played {steps} steps. Next decision frame.{shown} "
        f"{seconds_left(left)}"
    )


def sound_name(first_step: int, last_step: int) -> str:
    """The act result's name for the chunk's sound: its steps, first to last."""
    return f"{SOUND_DIR}/{first_step:06d}-{last_step:06d}.wav"


#: The folder under the agent's working directory that holds the sound files.
SOUND_DIR = "sound"


def frames_offer(frames: tuple[int, int] | None) -> str:
    if not frames:
        return " This act has no frames for the frames tool."
    return (
        f" The frames tool can show steps {frames[0]} to {frames[1]}: this act's "
        "frames before the decision frame."
    )


def available_frames_text(steps: Collection[int] | None) -> str:
    """Name only steps that arrived, including gaps in the video stream."""
    if not steps:
        return frames_offer(None)
    low, high = min(steps), max(steps)
    if len(steps) == high - low + 1:
        return frames_offer((low, high))
    return f" The frames tool can show steps {', '.join(map(str, sorted(steps)))}."


def frames_text(steps: list[int], left: float | None) -> str:
    text = f"Frames of steps {', '.join(map(str, steps))}."
    return text if left is None else f"{text} {seconds_left(left)}"


def frames_refused_text(why: str, left: float | None) -> str:
    text = f"No frames shown: {why}."
    return text if left is None else f"{text} {seconds_left(left)}"


def frames_range_text(low: int, high: int, unknown: list[int]) -> str:
    """Why a ``frames`` call naming steps outside the range was refused."""
    return (
        f"only steps {low} to {high} can be shown (the last played act's frames "
        f"before this decision frame), not {', '.join(map(str, unknown))}"
    )


#: Why a ``frames`` call with nothing to show was refused.
NO_FRAMES = {
    "before_act": "no act has played yet",
    "resumed": "no act has played since this game was resumed, and the frames of "
    "the acts before that are not here",
    "empty_act": "the last played act had no frames before this decision frame",
}


def expired_text(left: float) -> str:
    return (
        "The decision time ran out before this act arrived: a missed decision, no "
        f"input was played. Next decision frame. {seconds_left(left)}"
    )


#: How a refusal that ends its decision closes (harness 10, both tracks): the
#: ``max_refusals``-th refusal, or one with no decision time left, never says
#: the decision is still open.
DECISION_ENDED = (
    "this decision has ended; the next decision frame comes in a new message."
)


def refused_text(code: str, detail: str, left: float, *, ended: bool = False) -> str:
    if ended:
        return f"Refused ({code}): {detail}. No input was played; {DECISION_ENDED}"
    return (
        f"Refused ({code}): {detail}. No input was played; this decision is still "
        f"open. {seconds_left(left)}"
    )


def unknown_tool_text(name: str, tools: list[ToolSpec]) -> str:
    names = [tool.name for tool in tools]
    offered = (
        f"the only tool is {names[0]}"
        if len(names) == 1
        else f"the tools are {' and '.join(names)}"
    )
    return f"There is no tool {name!r}; {offered}."


ALREADY_ENDED = "Not played: this decision already ended with an earlier act call."
IMAGES_REMOVED = "(The images of this message were removed to save context.)"
SOME_IMAGES_REMOVED = "(Some images of this message were removed to save context.)"
SHEET_LABEL = "Contact sheet of the chunk just played:"
FRAME_LABEL = "Decision frame:"

# --------------------------------------------------------- real-time messages

#: Why the newest frame comes in a new message (real-time).
REALTIME_NO_ACT = "No act was sent: your turn ended without one."
REALTIME_FAILED = "Your last turn failed or ran out of time; nothing was sent."
REALTIME_REFUSED_OUT = (
    "Your acts for the last decision were refused too many times: a missed "
    "decision, nothing was sent."
)


def realtime_frame_text(tick: int, tick_hz: int, age_ms: float, head: str = "") -> str:
    """A real-time frame: its tick, the play time and how long ago it arrived."""
    played = tick / tick_hz
    return (
        f"{head + ' ' if head else ''}Frame at tick {tick} (about {played:,.0f} s "
        f"of play), received {max(0.0, age_ms):,.0f} ms ago; the game has moved on "
        "since."
    )


def realtime_played_text(
    steps: int, applied_tick: int | None, end_tick: int | None
) -> str:
    """An act the server took (``applied_tick``), or one it had not answered
    in time (None)."""
    if applied_tick is None:
        return f"The act was sent ({steps} steps); the server had not answered yet."
    until = f" to tick {end_tick}" if end_tick is not None else ""
    return f"The act plays {steps} steps from tick {applied_tick}{until}."


def realtime_refused_text(code: str, detail: str, *, ended: bool = False) -> str:
    if ended:
        return (
            f"Refused ({code}): {detail}. Nothing of this act plays; {DECISION_ENDED}"
        )
    return (
        f"Refused ({code}): {detail}. Nothing of this act plays; this decision is "
        "still open."
    )


def realtime_late_refusal_text(tick: int, code: str, detail: str) -> str:
    return (
        f"The act decided at tick {tick} was refused ({code}): {detail}. "
        "No input played."
    )


def realtime_not_sent_text(code: str) -> str:
    """An act the stream could not take: its decision ends (it is no refusal)."""
    return (
        f"Not sent ({code}): the act could not be sent. Nothing of this act "
        "plays; this decision ended."
    )


def _fewer_settings(settings: ZeroShotSettings) -> list[ZeroShotSettings]:
    """``settings`` first, then every form of it with some settings at their
    default, and an agent CLI's own flag without what follows it
    (``ccskill-isolated1-late``: ``ccskill``). Left out: forms no game plays, whose
    name reads like another form's (both kinds of sound; sound chunks without
    sound)."""
    default = asdict(ZeroShotSettings())
    values: dict[str, set[Any]] = {
        name: {value, default[name]}
        for name, value in asdict(settings).items()
        if name != "realtime"
    }
    plain = settings.wrapper.removesuffix("-late").removesuffix("-isolated1")
    values["wrapper"].add(plain)
    forms = [
        replace(settings, **dict(zip(values, form, strict=True)))
        for form in product(*values.values())
    ]
    return [
        settings,
        *(
            f
            for f in forms
            if not (f.send_audio and f.sound_files)
            and (not f.pcm_chunks or f.send_audio or f.sound_files)
        ),
    ]


def harness_version(settings: ZeroShotSettings) -> str:
    """The name this harness declares (:func:`aubg.harness.version.version_name`):
    ``harness-<N>`` plus each setting that differs from the default. The
    real-time setting is ``harness-<N>-rt-tools`` plus the agent CLI's flag. A
    prompt edited in this copy adds ``custom-<hash>``."""
    name = _settings_name(settings)
    if "-custom-" not in name and edited(
        (_settings_name(s), partial(harness_fingerprint, s))
        for s in _fewer_settings(settings)
    ):
        return custom_name(name, harness_fingerprint(settings))
    return name


def _settings_name(settings: ZeroShotSettings) -> str:
    if settings.realtime:
        rt_named = ZeroShotSettings(
            send_audio=settings.send_audio if settings.pcm_chunks else False,
            sound_files=settings.sound_files if settings.pcm_chunks else False,
            pcm_chunks=settings.pcm_chunks,
            frames_tool=settings.frames_tool,
            realtime=True,
            wrapper=settings.wrapper,
        )
        custom = harness_fingerprint(settings) if rt_named != settings else None
        sound_flags = (
            (["sound"] if settings.send_audio else ["soundfile"]) + ["pcmchunks"]
            if settings.pcm_chunks
            else []
        )
        rt_flags = [
            "tools",
            *sound_flags,
            *(["frames"] if settings.frames_tool else []),
            *([settings.wrapper] if settings.wrapper else []),
        ]
        return version_name("rt", rt_flags, custom)
    flags = [
        flag
        for flag, on in (
            ("nosound", not settings.send_audio and not settings.sound_files),
            ("soundfile", settings.sound_files and not settings.send_audio),
            ("sheet", settings.send_sheet),
            ("frames", settings.frames_tool),
            (f"pictures{settings.max_pictures}", bool(settings.max_pictures)),
            ("lessons", settings.lessons),
            (settings.wrapper, bool(settings.wrapper)),
        )
        if on
    ]
    named = ZeroShotSettings(
        send_sheet=settings.send_sheet,
        send_audio=settings.send_audio,
        frames_tool=settings.frames_tool,
        sound_files=settings.sound_files,
        lessons=settings.lessons,
        wrapper=settings.wrapper,
        max_pictures=settings.max_pictures,
    )
    custom = harness_fingerprint(settings) if named != settings else None
    return version_name(None, flags, custom)


def harness_fingerprint(settings: ZeroShotSettings) -> str:
    """The hash over the prompt, the tools, the messages and the settings,
    rendered for :data:`REFERENCE_RULES`."""
    rules = REFERENCE_RULES
    if settings.realtime:
        return _realtime_fingerprint(settings)
    payload = {
        "style": STYLE,
        "system": system_prompt(rules, settings),
        "tool": asdict(act_tool(rules)),
        **({"frames_tool": asdict(frames_tool())} if settings.frames_tool else {}),
        "tool_choice": "auto",
        "messages": [
            frame_text(110),
            frame_text(110, missed=True),
            played_text(20, 110),
            *(
                [
                    played_text(20, 110, (11, 30), frames_tool=True),
                    played_text(1, 110, frames_tool=True),
                    frames_range_text(11, 30, [99]),
                    *NO_FRAMES.values(),
                    frames_text([11, 12], 110),
                    frames_refused_text("why", 110),
                ]
                if settings.frames_tool
                else []
            ),
            *(
                [played_text(20, 110, sound=sound_name(11, 30))]
                if settings.sound_files
                else []
            ),
            expired_text(110),
            refused_text("code", "detail", 110),
            refused_text("code", "detail", 110, ended=True),
            unknown_tool_text("name", tool_specs(REFERENCE_RULES, settings)),
            ALREADY_ENDED,
            IMAGES_REMOVED,
            SHEET_LABEL,
            FRAME_LABEL,
            *([SOME_IMAGES_REMOVED] if settings.max_pictures else []),
        ],
        **({"cut": [CUT_MEDIA_BYTES]} if settings.max_pictures else {}),
        # A field added later is left out at its default, so the names it does
        # not touch keep their fingerprints.
        # Settings added later and off by default stay out while off, so the
        # earlier names keep their fingerprints.
        "settings": {
            k: v
            for k, v in asdict(settings).items()
            if k
            not in (
                "sound_files",
                "lessons",
                "wrapper",
                "realtime",
                "pcm_chunks",
                "turn_budget_s",
                "max_pictures",
            )
            or v
        },
        # What an act's reasoning holds (tool_loop._reasoning).
        "reasoning": "summary+argument",
    }
    return fingerprint(payload)


def _realtime_fingerprint(settings: ZeroShotSettings) -> str:
    """The real-time setting's hash: the prompt under both act rules, the act
    tool, the real-time messages and the settings."""
    prompts = {
        rule: system_prompt(
            REFERENCE_RULES.model_copy(
                update={
                    "setting": Setting.realtime,
                    "realtime": RealtimeRules(
                        version=2 if rule == "action_end" else 1, act_rule=rule
                    ),
                }
            ),
            settings,
        )
        for rule in ("replace", "action_end")
    }
    frame = realtime_frame_text(1200, 20, 80.0)
    payload = {
        "style": STYLE,
        "setting": "realtime",
        "system": prompts,
        "tool": asdict(act_tool(REFERENCE_RULES)),
        "tool_choice": "auto",
        "messages": [
            frame,
            realtime_frame_text(1200, 20, 80.0, REALTIME_NO_ACT),
            realtime_frame_text(1200, 20, 80.0, REALTIME_FAILED),
            realtime_frame_text(1200, 20, 80.0, REALTIME_REFUSED_OUT),
            realtime_played_text(20, 1201, 1221),
            realtime_played_text(20, 1201, None),
            realtime_played_text(20, None, None),
            realtime_refused_text("code", "detail"),
            realtime_refused_text("code", "detail", ended=True),
            realtime_late_refusal_text(1200, "code", "detail"),
            realtime_not_sent_text("code"),
            unknown_tool_text("name", tool_specs(REFERENCE_RULES, settings)),
            ALREADY_ENDED,
            IMAGES_REMOVED,
            FRAME_LABEL,
        ],
        "settings": {
            k: v
            for k, v in asdict(settings).items()
            if k not in ("pcm_chunks", "max_pictures") or v
        },
        "reasoning": "summary+argument",
    }
    if settings.frames_tool:
        payload["frames_tool"] = asdict(frames_tool())
        payload["frames_messages"] = [
            # A sample of the stamp's format. 300 was the turn cap's old default
            # and stays so the paused names keep their fingerprints.
            seconds_left(settings.turn_budget_s or 300.0),
            available_frames_text(range(11, 31)),
            available_frames_text([11, 13]),
            frames_offer(None),
            frames_text([11, 12], None),
            frames_refused_text("why", None),
            frames_range_text(11, 30, [99]),
            NO_FRAMES,
        ]
    if settings.pcm_chunks:
        from aubg.realtime_audio import PCM_DELIVERY

        # The JSON loop keeps the running window for every observation.
        payload["audio_delivery"] = {
            **PCM_DELIVERY,
            "selection": {
                "acknowledged_act": "after applied tick through min(end tick, frame tick)",
                "otherwise": PCM_DELIVERY["selection"],
            },
        }
    return fingerprint(payload)
