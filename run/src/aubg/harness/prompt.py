"""Public prompt text for the sample harness.

The prompt says only what any participant can know: the objective, the timing
rules, the controls and the answer format. Edit it freely for your own harness.
"""

from __future__ import annotations

import json
from typing import Any

from aubg.act import chunk_json_schema
from aubg.harness.version import REFERENCE_RULES, fingerprint, version_name
from aubg.wire.keys import BUTTON_NAMES, KEY_HINTS, MOUSE_HINT
from aubg.wire.models import ActReply, Observation, Rules, Setting


def decision_schema(rules: Rules) -> dict[str, Any]:
    """JSON Schema of the answer the harness asks the model for."""
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["reasoning", "chunk"],
        "properties": {
            "reasoning": {
                "type": "string",
                "description": "What you see, what you plan and why this action.",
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


def _opponents(rules: Rules) -> str:
    return f"{rules.opponents.count} bots" if rules.opponents else "bots"


def _paused_rules_text(rules: Rules) -> str:
    lo, hi = rules.steps_per_act
    step_ms = round(rules.step_nominal_s * 1000)
    return f"""\
- The game is paused while you think. You see one {rules.media.frame_width}x\
{rules.media.frame_height} frame, then answer with an action chunk that plays \
for {lo} to {hi} steps of about {step_ms} ms each. The game pauses again at the \
next frame.
- You have about {rules.decision_budget_s:.0f} seconds per decision. A missed \
decision plays no input; after {rules.max_misses_in_row} misses in a row the \
match ends.
- You also get a contact sheet of frames from the chunk you just played."""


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


def system_prompt(rules: Rules) -> str:
    lo, hi = rules.steps_per_act
    timing = (
        _realtime_rules_text(rules)
        if rules.setting == Setting.realtime
        else _paused_rules_text(rules)
    )
    return f"""\
You are playing one match of a battle-royale shooter on the {rules.map.title()} \
map against {_opponents(rules)}. Goal: be the last one alive; \
eliminations count next.

How the match runs
{timing}
- You see only frames (and sound if enabled): no map position, health or enemy \
list is given. Read them from the screen.
- Use long chunks while safe (moving, looting) and short chunks in a fight.

Controls (names are case-sensitive)
{controls_table(rules)}
- {MOUSE_HINT}
- |dx| <= {rules.max_dx_per_step} and |dy| <= {rules.max_dy_per_step} per step; \
for a bigger turn spread it over several steps (repeat).

Answer with one JSON object and nothing else:
{{"reasoning": "...", "chunk": [{{"keys": ["w", "LeftShift"], "repeat": 40}}, \
{{"dx": 300, "repeat": 3}}], "notes": "optional new notes text"}}
Each chunk entry is one input held for `repeat` steps: keys, buttons, dx, dy, \
scroll (-1, 0, 1), repeat (>= 1). The sum of repeat must be {lo} to {hi}.
Always explain your reasoning. Your notes file is your only memory between \
decisions: keep it short and rewrite it when your plan changes."""


def turn_text(
    obs: Observation,
    rules: Rules,
    *,
    notes: str,
    last_reply: ActReply | None = None,
    last_action: str | None = None,
    feedback: str | None = None,
) -> str:
    parts = [
        f"Decision frame obs_id={obs.obs_id} at step {obs.step} "
        f"(about {obs.step * rules.step_nominal_s:.0f} s of play so far). "
        f"{obs.decision_seconds_left:.0f} s left to decide."
    ]
    if last_reply is not None and last_reply.act_frames is not None:
        af = last_reply.act_frames
        parts.append(f"Your last chunk played {af.count} frames.")
    if last_action:
        parts.append(f"Your last action: {last_action}")
    if feedback:
        parts.append(f"The server refused or changed your last answer: {feedback}")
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
        parts.append(f"The server refused or changed your last answer: {feedback}")
    parts.append("Your notes file:\n" + (notes.strip() or "(empty)"))
    parts.append("Answer with the JSON object.")
    return "\n\n".join(parts)


def summarize_chunk(chunk: list[dict[str, Any]]) -> str:
    return json.dumps(chunk, separators=(",", ":"))[:600]


#: The json harness's settings the command line cannot change, at their defaults.
JSON_DEFAULTS = {"decision_margin_s": 15.0, "max_refusals": 3}


def json_harness_version(
    *,
    send_sheet: bool,
    send_audio: bool,
    decision_margin_s: float,
    max_refusals: int,
) -> str:
    """The name the json harness declares: ``harness-<N>-json`` plus each setting
    that differs from its default (contact sheet on, no sound)."""
    flags = [f for f, on in (("nosheet", not send_sheet), ("sound", send_audio)) if on]
    rest = {"decision_margin_s": decision_margin_s, "max_refusals": max_refusals}
    custom = None
    if rest != JSON_DEFAULTS:
        custom = json_harness_fingerprint(
            send_sheet=send_sheet, send_audio=send_audio, **rest
        )
    return version_name("json", flags, custom)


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
        "system": system_prompt(rules),
        "schema": decision_schema(rules),
        "turn": turn_text(
            obs, rules, notes="notes", last_action="action", feedback="feedback"
        ),
        "settings": {
            "send_sheet": send_sheet,
            "send_audio": send_audio,
            "decision_margin_s": decision_margin_s,
            "max_refusals": max_refusals,
        },
    }
    return fingerprint(payload)


def realtime_harness_version(*, send_audio: bool, pcm_chunks: bool = False) -> str:
    """The name the real-time harness declares: ``harness-<N>-rt``, plus
    ``sound`` when it sends sound."""
    flags = (["sound"] if send_audio else []) + (["pcmchunks"] if pcm_chunks else [])
    return version_name("rt", flags)


def realtime_harness_fingerprint(*, send_audio: bool, pcm_chunks: bool = False) -> str:
    """The hash over the real-time harness's prompt, answer schema and turn
    text, rendered for the fixed reference rules (aubg.harness.version)."""
    rules = REFERENCE_RULES.model_copy(update={"setting": Setting.realtime})
    payload = {
        "style": "realtime",
        "system": system_prompt(rules),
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
