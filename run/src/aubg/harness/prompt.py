"""The prompt of the JSON style, and of API adapters in an Asynchronous game.

It says only what any participant can know: the objective, the timing rules, the
controls, the refused input and the answer format, and gives no strategy. The
default style and the coding agents get :mod:`aubg.harness.zero_shot` instead;
the rules both tell are in :mod:`aubg.harness.rules_text`.

Edit all three freely for your own harness: a game with an edited prompt declares
``-custom-<hash>`` after the version by itself (:mod:`aubg.harness.version`).
"""

from __future__ import annotations

import json
from functools import partial
from typing import Any

from aubg.act import chunk_json_schema
from aubg.harness import rules_text
from aubg.harness.version import (
    REFERENCE_RULES,
    custom_name,
    edited,
    fingerprint,
    version_name,
)
from aubg.wire.keys import BUTTON_NAMES, KEY_HINTS, MOUSE_HINT
from aubg.wire.models import Observation, Rules, Setting


def decision_schema(rules: Rules) -> dict[str, Any]:
    """JSON Schema of the answer the harness asks the model for."""
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["chunk"],
        "properties": {
            "reasoning": {
                "type": "string",
                "description": "Optional: a short note on why you chose this act.",
            },
            "chunk": chunk_json_schema(rules),
            "notes": {
                "type": "string",
                "description": "Optional: the full new text of your notes file.",
            },
        },
    }


def controls_table(rules: Rules) -> str:
    lines = []
    for k in rules.keys:
        hint = KEY_HINTS.get(k)
        lines.append(f"- {k}: {hint}" if hint else f"- {k}")
    btn = ", ".join(f'"{b}" = {BUTTON_NAMES.get(b, b)}' for b in rules.buttons)
    lines.append(f'- buttons: {btn} mouse button ("0" fires, "1" aims)')
    return "\n".join(lines)


def _paused_rules_text(rules: Rules, sheet: bool) -> str:
    lo, hi = rules.steps_per_act
    step_ms = round(rules.step_nominal_s * 1000)
    sheet_line = (
        "\n- You also get a contact sheet of frames from the chunk you just played."
        if sheet
        else ""
    )
    return f"""\
- The game is paused while you think. You see one {rules.media.frame_width}x\
{rules.media.frame_height} frame, then answer with an action chunk that plays \
for {lo} to {hi} steps of about {step_ms} ms each. The game pauses again at the \
next frame.
{rules_text.HELD_BETWEEN_ACTS}{sheet_line}"""


def _realtime_rules_text(rules: Rules) -> str:
    lo, hi = rules.steps_per_act
    rt = rules.realtime
    tick_ms = rt.tick_ms if rt is not None else round(rules.step_nominal_s * 1000)
    if rt is not None and rt.act_rule == "action_end":
        return f"""\
- The game does NOT wait for you: it keeps running while you think. Your answer \
is an action chunk of {lo} to {hi} steps of {tick_ms} ms that starts playing on \
the next tick after it arrives and always plays to its end.
- You look once per action: the frame you see is from the end of your previous \
chunk, and an answer decided on an earlier frame is refused. While you think, \
every key and button is released, so you stand still while the game moves on."""
    return f"""\
- The game does NOT wait for you: it keeps running while you think. You see \
the latest frame; your answer is an action chunk of {lo} to {hi} steps of \
{tick_ms} ms that starts playing on the next tick after it arrives.
- Everything that happened while you were thinking is already in the past. A \
new answer replaces the rest of your previous chunk. When a chunk runs out and \
no new answer has arrived, every key and button is released."""


def system_prompt(
    rules: Rules,
    *,
    budget_s: float | None = None,
    margin_s: float = 0.0,
    sheet: bool = True,
) -> str:
    """``budget_s``: the time for one decision (default: the rules' own).
    ``margin_s``: how long before its end the harness stops a model call.
    ``sheet``: each decision holds a contact sheet (Synchronous games only)."""
    lo, hi = rules.steps_per_act
    timing = (
        _realtime_rules_text(rules)
        if rules.setting == Setting.realtime
        else _paused_rules_text(rules, sheet)
    )
    if budget_s is None:
        budget_s = rules.decision_budget_s
    limits = "\n".join(
        [
            f"- {rules_text.budget(budget_s, margin_s)}.",
            *rules_text.missed_and_caps(rules),
        ]
    )
    refused = "\n".join(rules_text.refused_lines(rules))
    return f"""\
{rules_text.objective(rules)}

How the match runs
{timing}
{limits}
- You see only frames (and sound if enabled): no map position, health or enemy \
list is given. Read them from the screen.

Controls (names are case-sensitive)
{controls_table(rules)}
- {MOUSE_HINT}
- |dx| <= {rules.max_dx_per_step} and |dy| <= {rules.max_dy_per_step} per step; \
a larger value is spread over more steps, so the chunk gets longer.

Refused input
{refused}

Answer with one JSON object and nothing else, in this form:
{{"reasoning": text, "chunk": [{{"keys": [names], "buttons": [names], \
"dx": integer, "dy": integer, "scroll": -1, 0 or 1, "repeat": integer}}], \
"notes": text}}
Each chunk entry is one input held for `repeat` steps (>= 1); leave out what it \
does not use. The sum of repeat must be {lo} to {hi}.
`reasoning` is optional: a short note on why you chose this act.
Your notes file is the only text you keep between decisions: `notes` replaces \
all of it, and without `notes` it stays as it is."""


def turn_text(
    obs: Observation,
    rules: Rules,
    *,
    notes: str,
    played: int | None = None,
    last_action: str | None = None,
    feedback: str | None = None,
) -> str:
    """``played``: the steps the last played chunk ran, counted as the ``act``
    tool's answer counts them."""
    parts = [
        f"Decision frame obs_id={obs.obs_id} at step {obs.step} "
        f"(about {obs.step * rules.step_nominal_s:.0f} s of play so far). "
        f"{obs.decision_seconds_left:.0f} s left to decide."
    ]
    if played is not None:
        parts.append(f"Your last chunk played {played} steps.")
    if last_action:
        parts.append(f"Your last action: {last_action}")
    if feedback:
        parts.append(f"Your last decision: {feedback}")
    parts.append("Your notes file:\n" + (notes.strip() or "(empty)"))
    parts.append("Answer with the JSON object.")
    return "\n\n".join(parts)


def realtime_turn_text(
    tick: int,
    rules: Rules,
    *,
    notes: str,
    frame_age_ms: float | None = None,
    last_action: str | None = None,
    feedback: str | None = None,
) -> str:
    """The per-decision text of the realtime loop."""
    rt = rules.realtime
    tick_s = (rt.tick_ms / 1000) if rt is not None else rules.step_nominal_s
    first = f"Latest frame at tick {tick} (about {tick * tick_s:.0f} s of play)."
    if frame_age_ms is not None:
        first += f" It arrived {frame_age_ms:.0f} ms ago; the game has moved on."
    parts = [first]
    if last_action:
        parts.append(f"Your last action: {last_action}")
    if feedback:
        parts.append(f"Your last decision: {feedback}")
    parts.append("Your notes file:\n" + (notes.strip() or "(empty)"))
    parts.append("Answer with the JSON object.")
    return "\n\n".join(parts)


def summarize_chunk(chunk: list[dict[str, Any]]) -> str:
    return json.dumps(chunk, separators=(",", ":"))[:600]


#: The json harness's settings the command line cannot change, at their defaults.
JSON_DEFAULTS = {"decision_margin_s": 15.0, "max_refusals": 3}


def _json_name(send_sheet: bool, send_audio: bool) -> str:
    flags = [f for f, on in (("nosheet", not send_sheet), ("sound", send_audio)) if on]
    return version_name("json", flags)


def json_harness_version(
    *,
    send_sheet: bool,
    send_audio: bool,
    decision_margin_s: float,
    max_refusals: int,
) -> str:
    """The name the json harness declares: ``harness-<N>-json`` plus each setting
    that differs from its default (contact sheet on, no sound). Another setting
    changed, or a prompt edited in this copy, adds ``custom-<hash>``."""
    rest = {"decision_margin_s": decision_margin_s, "max_refusals": max_refusals}

    def shown(sheet: bool, audio: bool) -> str:
        return json_harness_fingerprint(send_sheet=sheet, send_audio=audio, **rest)

    name = _json_name(send_sheet, send_audio)
    if rest != JSON_DEFAULTS or edited(
        (_json_name(sheet, audio), partial(shown, sheet, audio))
        for sheet in {send_sheet, True}
        for audio in {send_audio, False}
    ):
        return custom_name(name, shown(send_sheet, send_audio))
    return name


def json_harness_fingerprint(
    *,
    send_sheet: bool,
    send_audio: bool,
    decision_margin_s: float,
    max_refusals: int,
) -> str:
    """The hash over this harness's prompt, answer schema, turn text and
    settings, rendered for the fixed reference rules (aubg.harness.version)."""
    rules = REFERENCE_RULES
    obs = Observation.model_construct(
        obs_id="000001", step=20, image="", decision_seconds_left=110.0
    )
    payload = {
        "style": "json",
        "system": system_prompt(rules, margin_s=decision_margin_s, sheet=send_sheet),
        "schema": decision_schema(rules),
        "turn": turn_text(
            obs,
            rules,
            notes="notes",
            played=20,
            last_action="action",
            feedback="feedback",
        ),
        "settings": {
            "send_sheet": send_sheet,
            "send_audio": send_audio,
            "decision_margin_s": decision_margin_s,
            "max_refusals": max_refusals,
        },
    }
    return fingerprint(payload)


def realtime_harness_version(
    *,
    send_audio: bool,
    pcm_chunks: bool = False,
    budget_s: float = rules_text.REALTIME_TURN_BUDGET_S,
) -> str:
    """The name the real-time harness declares: ``harness-<N>-rt``, plus
    ``sound`` when it sends sound. A decision budget of its own, or a prompt
    edited in this copy, adds ``custom-<hash>``."""
    flags = (["sound"] if send_audio else []) + (["pcmchunks"] if pcm_chunks else [])
    name = version_name("rt", flags)
    shown = partial(
        realtime_harness_fingerprint,
        send_audio=send_audio,
        pcm_chunks=pcm_chunks,
        budget_s=budget_s,
    )
    if budget_s != rules_text.REALTIME_TURN_BUDGET_S or edited([(name, shown)]):
        return custom_name(name, shown())
    return name


def realtime_harness_fingerprint(
    *,
    send_audio: bool,
    pcm_chunks: bool = False,
    budget_s: float = rules_text.REALTIME_TURN_BUDGET_S,
) -> str:
    """The hash over the real-time harness's prompt, answer schema and turn
    text, rendered for the fixed reference rules (aubg.harness.version)."""
    rules = REFERENCE_RULES.model_copy(update={"setting": Setting.realtime})
    payload = {
        "style": "realtime",
        "system": system_prompt(rules, budget_s=budget_s),
        "schema": decision_schema(rules),
        "turn": realtime_turn_text(
            100,
            rules,
            notes="notes",
            frame_age_ms=50.0,
            last_action="action",
            feedback="feedback",
        ),
        "settings": {"send_audio": send_audio},
    }
    if pcm_chunks:
        from aubg.realtime_audio import PCM_DELIVERY

        payload["audio_delivery"] = PCM_DELIVERY
    return fingerprint(payload)
