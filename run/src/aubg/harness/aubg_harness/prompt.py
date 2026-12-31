"""What AUBG Harness tells the model: the prompt, the tools and the messages.

The system prompt holds how the act tool works and the lessons (``lessons.md``). The first
message holds the goal: the match's rules, the controls, aiming and the basics of the game.
A change to any of these texts, to how an act is played, or to what a long conversation
keeps when it is summed up, raises :data:`VERSION`; ``tests/test_aubg_harness.py`` pins
the texts.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from pathlib import Path

from aubg.adapters.base import ToolSpec
from aubg.harness.zero_shot import DEFAULT_CONTROLS, MOUSE, seconds_left
from aubg.wire.keys import REFUSED_KEYS
from aubg.wire.models import Rules

OURS = "aubg-harness"
#: The name and the version a game declares. A harness that you changed needs another name.
HARNESS_NAME = OURS
VERSION = 2

#: An act is sent in pieces of at most this many steps, and stops after a piece in which
#: the health bar fell or a sudden loud sound came.
PIECE_STEPS = 30
#: At most this many frames in one ``frames`` call.
MAX_FRAMES = 8
#: The longest summary the model may give when it compacts the conversation itself.
SUMMARY_CHARS = 40_000
#: Characters a note may hold, and notes a match may have.
NOTE_CHARS, NOTE_FILES = 100_000, 200
#: Screens that stay when the conversation is compacted.
KEEP_SCREENS = 4

ACT_TOOL = "act"
LESSONS = Path(__file__).with_name("lessons.md")
#: The sha256 of the lessons of this version. The list of client trees holds only the
#: ``.py`` files, so this line is what ties a tree to its lessons.
LESSONS_SHA256 = "18b35716bd151fb8162560ff8f1b633b9d37f852e1e7f1f04d7c6b740b3d9217"

AIMING = (
    "Turning and aiming:",
    "- The compass at the top shows your heading in degrees (the number in its middle). About "
    "22 counts of dx turn you 1 degree, so a 90-degree turn is, for example, 4 steps of 500 "
    "counts.",
    "- The crosshair is the centre of the screen (512, 288). "
    "In the normal view a point x pixels right of it needs about 2.5 * x counts of dx, and y "
    "pixels below it about 2.5 * y counts of dy; the screen's edge is about 45 degrees away "
    "(1,000 counts).",
    '- Holding button "1" aims over the shoulder and zooms in a little; a short press of it '
    "(a few steps, then let go) raises the sight and keeps it up until the next short press. "
    "In a sight or scope a pixel is fewer counts: turn onto the target in the normal view "
    "first, then correct in small steps from where the crosshair landed.",
    '- Firing (button "0") pulls the view up, more with each shot of a burst and more in a '
    "scope. In a scope, or at a target farther than about 30 m, fire short presses of a step "
    "or two (one shot each), and after each look where it went (dust, sparks, a hit marker, "
    "the target flinching) and correct from there before the next. Up close a longer burst "
    "is fine: pull down with positive dy on every firing step, and if the frames show the "
    "sight still climbing, pull down twice as hard on the next burst.",
)

BASICS = (
    "Basics that nearly every experienced player of this game follows:",
    "- One meeting usually decides who dies, and whoever sees the other first usually wins. "
    "So keep looking around for enemies all the time, to the sides and behind too, and when "
    "you see an enemy first, kill it at once: put the crosshair on its body and fire in the "
    "same act.",
    "- Shoot when you can hit: staying hidden is not the goal, kills score "
    "as well as places, and a player you let go may be the one who shoots you on your next "
    "move. When an enemy you can hit is in view (in a doorway or a window, over a wall, "
    "crossing open ground within range, or one you have just hit), shoot in that same act; "
    "do not first turn away, lower the sight or wait to see what it does. Hold fire only "
    "when you have no gun, when you cannot tell it is a player, or when your gun is blocked "
    "by cover.",
    "- Fire only where you can hit: within about 50 m, or farther only with a magnifying "
    "scope. On this screen a standing player 50 m away is about 18 pixels tall (half as tall, "
    "twice as far). Farther than that on iron sights or a red dot, do not shoot: close in from "
    "cover to cover, or let it go; every shot tells everyone near where you are.",
    "- The camera is over your shoulder, so from behind a wall, a window frame or a rock it "
    "sees past an edge the gun cannot: before firing from cover, raise the sight (a short "
    'press of "1": the view is then the gun\'s own) or step out until the gun clears the '
    "edge. If the frames show your shots hitting the cover in front of you, move before "
    "firing again.",
    "- The most important: before every move, (1) look at your route and both sides of it for "
    "any place an enemy could see it from: ridges, higher ground, windows, roofs, tree lines; "
    "(2) stand still and listen (the sound tool): while you run, your own footsteps hide "
    "other sounds; (3) then move from cover to cover: tree, rock, wall, crest. Across open "
    "ground use short acts (about 2-3 seconds, 60-90 steps) and stop behind the next cover; "
    "sprint long only where cover goes on along the way. A 10-second sprint in the open "
    "cannot be stopped when shots come.",
    "- When you hear a sound (shots, footsteps, a vehicle, a door), be on guard at once, not "
    "only note it: the louder it is, the nearer the enemy; a loud shot or loud footsteps "
    "means someone within a few dozen metres. Stop behind cover, face that side with the "
    "crosshair where they would show (a door, a corner, a gap, a crest) ready to fire, and do "
    "not walk toward it, into the open or into a building there until you know where they "
    "are; if you must go, go round it or away from it, cover to cover.",
    "- To look around while standing still, turn 90 degrees at a time and hold each view "
    "about half a second (15 steps), then look at those moments with `frames`. While "
    "running, hold LeftAlt (free look) and turn to see the sides without changing where you "
    "run. In third person the camera is behind and above you: from behind a wall or rock "
    "you can see past it without stepping out.",
    "- Before you stop or wait, check from where you can be seen: ridges, higher ground and "
    "windows see over low cover. Use differences in height and places with many obstacles; "
    "never lie or wait in open grass.",
    "- Land at houses, not near them: of the places you can surely reach, pick the one with "
    "the most houses (not two or three huts), steer the parachute all the way and come down "
    "on a roof or right by a door. Never land in water, on an island or in open grass you "
    "must walk from: those who landed at the houses are armed by the time you get there.",
    "- While you come down, look for other parachutes landing near the same houses (look at "
    "the frames of your descent too) and remember where they landed. If anyone did, loot very "
    "carefully: listen (the sound tool) before each move and between rooms, and watch the "
    "doors and windows toward where they landed.",
    "- Gear up before you leave the first place you search: by then nearly every player has "
    "at least a level-1 helmet and a level-1 vest, and takes level-2 ones whenever they see "
    "them. Open the inventory (Tab) and check your head and body slots before you leave; if "
    "one is empty, search more buildings nearby while the zone timer allows.",
    "- When you are hit, first find where the shots came from: look at that act's frames and "
    "sound at once (the game waits while you look). Then get out of that view by the "
    "shortest way behind something solid, not along cover with gaps, and heal only once you "
    "are hidden.",
    "- Two sides (crossfire): when you know of an enemy on one side and hear, see or are hit "
    "from another side, a tree, a rock or a car hides you from only one of them. Do not stay "
    "there, not even to heal or reload: at once go where at most one of them can see you "
    "(into a building, behind a corner, or over a crest or down a slope that blocks both), or "
    "go prone where the ground hides you from both sides (behind a rise, in a dip, behind "
    "rocks or a low wall). Then fight them one at a time, or leave.",
)


def system_prompt(rules: Rules) -> str:
    """How the act tool works, then the lessons."""
    media = rules.media
    lines = [
        "You are playing a PC game through the `act` tool.",
        "",
        "- The game is paused while you think. It runs only while an act plays, then "
        "pauses again and you see the screen.",
        f"- An act is a sequence of steps. One step is always {_step(rules)} second. You "
        "choose how many steps each act lasts.",
        f"- You see the game as {media.frame_width}x{media.frame_height} screen images. It "
        "also has sound: the `sound` tool shows the sound of the last act or an earlier "
        "one.",
        "- Your only input to the game is keyboard and mouse, sent through `act`.",
        "- Do not inspect or modify the game from outside: its process memory, program "
        "files, save files and logs are off limits.",
        "- Your own working folder is yours to use freely, including notes or memory "
        "files you write for yourself.",
    ]
    return "\n".join(lines) + "\n\n" + LESSONS.read_text("utf-8").strip()


def lessons_are_ours() -> bool:
    """Whether ``lessons.md`` is the one of this version, whatever its line ends."""
    try:
        text = LESSONS.read_text("utf-8")
    except (OSError, ValueError):
        return False
    return hashlib.sha256(text.encode()).hexdigest() == LESSONS_SHA256


def _step(rules: Rules) -> str:
    """The length of one step, as a part of a second: ``1/30``."""
    return f"1/{round(1 / rules.step_nominal_s)}"


def goal_text(rules: Rules) -> str:
    """The first message: the goal, the match's rules, the controls and the basics."""
    against = f" against {rules.opponents.count} bots" if rules.opponents else ""
    budget = rules.decision_budget_s
    piece = min(rules.steps_per_act[1], PIECE_STEPS)
    quiet_min = budget * (rules.max_misses_in_row + 1) / 60
    refusable = [k for k in REFUSED_KEYS if k in rules.keys]
    menu = " Escape opens the game menu." if "Escape" in rules.keys else ""
    caps = []
    if rules.game_time_cap_s:
        caps.append(f"{int(rules.game_time_cap_s) // 60} minutes of game time")
    caps.append(f"{rules.wall_cap_s / 3600:g} hours of real time")
    return "\n".join(
        [
            f"Play one solo match of PUBG: BATTLEGROUNDS on the {rules.map.title()} "
            f"map{against}. Goal: survive as long as you can and be the last one alive; "
            "eliminations count next.",
            "",
            "The match runs on a game server with rules of its own:",
            f"- It waits about {budget:.0f} seconds for each act, counted from the screen "
            "the act answers. When an act comes later, the game first goes on without "
            "input, then plays the act. When no act comes for about "
            f"{quiet_min:.0f} minutes, the match ends.",
            f"- An act plays in pieces of {piece} steps. When your health falls during "
            "one, or a sudden loud sound comes (a shot or steps close by), the act stops "
            "after that piece and its result says so: the rest is not played.",
            "- Each act's result and each result of `frames` and `sound` ends with "
            "decision_seconds_left: the seconds left to send the next act in time.",
            f"- The match ends after at most {' or '.join(caps)}.",
            "- A match cut at that real-time limit places you among the players still "
            "alive at that moment: what costs places is dying, not slow play. The game "
            "is paused between acts, so thinking and looking back cost no game time as "
            "long as each act comes within decision_seconds_left.",
            "- The server may refuse some input: the act then stops before the piece that "
            "holds it, and its result says so."
            + (f" {', '.join(refusable)} may be refused." if refusable else ""),
            "",
            "Controls",
            DEFAULT_CONTROLS,
            MOUSE + menu,
            "",
            *AIMING,
            "",
            *BASICS,
        ]
    )


# --------------------------------------------------------------------- tools

_REASON = {"type": "string", "description": "Optional: why you do this."}
_ACT_REASON = {
    "type": "string",
    "description": "Required: in a sentence or two, what you see and why you choose this "
    "act.",
}
_BACK = {
    "type": "integer",
    "minimum": 0,
    "description": "which act: 0 (the default) is the last act, 1 the act before it, and "
    "so on",
}


def _act_tool(rules: Rules) -> ToolSpec:
    dx, dy, most = rules.max_dx_per_step, rules.max_dy_per_step, rules.steps_per_act[1]
    entry = {
        "keys": {
            "type": "array",
            "items": {"type": "string", "enum": list(rules.keys)},
            "description": "Keys held during the step.",
        },
        "buttons": {
            "type": "array",
            "items": {"type": "string", "enum": list(rules.buttons)},
            "description": 'Mouse buttons held: "0" left, "1" right, "2" middle.',
        },
        "dx": {
            "type": "integer",
            "minimum": -dx,
            "maximum": dx,
            "description": "Relative mouse movement per step; positive is right. 1920 "
            "moves a cursor across the whole width of the screen, over several steps.",
        },
        "dy": {
            "type": "integer",
            "minimum": -dy,
            "maximum": dy,
            "description": "Relative mouse movement per step; positive is down. 1080 "
            "moves a cursor across the whole height of the screen, over several steps.",
        },
        "scroll": {"type": "integer", "enum": [-1, 0, 1]},
        "repeat": {"type": "integer", "minimum": 1, "maximum": most},
    }
    chunk = {
        "type": "array",
        "maxItems": 200,
        "description": "Each entry is one step's input held for `repeat` steps of "
        f"{_step(rules)} second. The sum of repeat must be at most {most}.",
        "items": {
            "type": "object",
            "additionalProperties": False,
            "properties": entry,
        },
    }
    return ToolSpec(
        ACT_TOOL,
        "Play a chunk of steps in the game and get the screen after the last one. A key or "
        "button held in the last step that was played (an act may stop early) and in the "
        "first step of the next act stays down, as one long press: to press it again, put a "
        "step without it in between. An empty chunk plays nothing and returns the current "
        "screen.",
        {
            "type": "object",
            "additionalProperties": False,
            "required": ["reason", "chunk"],
            "properties": {"reason": _ACT_REASON, "chunk": chunk},
        },
    )


_NOTES = ToolSpec(
    "notes",
    "Text files of your own, kept for the whole run; nothing else reads or writes them. "
    "list: every file with its size. read: a file's text. write: replace a file's text "
    "(a new file is made). append: add text to the end of a file. Names: letters, "
    f"digits, '.', '_' and '-'; at most {NOTE_FILES} files of {NOTE_CHARS} characters "
    "each.",
    {
        "type": "object",
        "additionalProperties": False,
        "required": ["action"],
        "properties": {
            "reason": _REASON,
            "action": {"type": "string", "enum": ["list", "read", "write", "append"]},
            "name": {
                "type": "string",
                "description": "The file, for read, write and append.",
            },
            "text": {"type": "string", "description": "For write and append."},
        },
    },
)
_COMPACT = ToolSpec(
    "compact",
    "Take the conversation so far out of your context and put this summary in its place. "
    f"The goal and the last {KEEP_SCREENS} screens stay. It is also done for you, with a "
    "summary you are asked to write, when your context is almost full.",
    {
        "type": "object",
        "additionalProperties": False,
        "required": ["summary"],
        "properties": {
            "reason": _REASON,
            "summary": {
                "type": "string",
                "description": f"At most {SUMMARY_CHARS} characters.",
            },
        },
    },
)
_FRAMES = ToolSpec(
    "frames",
    "Show frames an act passed through: the last act, or an earlier one with back (1: "
    "the act before the last, and so on). By step: step 1 is the act's first step, "
    "counted as the act counted them. Without steps: a sheet of up to 16 frames spread "
    "over the act. Use it to see what happened while a long act played, or before it. It "
    "does not play; the time for this decision runs on meanwhile.",
    {
        "type": "object",
        "properties": {
            "reason": _REASON,
            "back": _BACK,
            "steps": {
                "type": "array",
                "items": {"type": "integer"},
                "description": f"steps of that act, at most {MAX_FRAMES}",
            },
        },
    },
)
_SOUND = ToolSpec(
    "sound",
    "Show the sound of an act as a picture: the last act, or an earlier one with back "
    "(1: the act before the last, and so on). The left ear above, the right ear below; "
    "time runs across in the act's steps, pitch rises upward, and brighter is louder. "
    "The strip between them marks which ear heard a step louder: blue left, red right. "
    "Sound often tells of a threat nearby before it comes into view, and from which "
    "side. It does not play; the time for this decision runs on meanwhile.",
    {"type": "object", "properties": {"reason": _REASON, "back": _BACK}},
)


def tool_specs(rules: Rules) -> list[ToolSpec]:
    return [_act_tool(rules), _NOTES, _COMPACT, _FRAMES, _SOUND]


# ------------------------------------------------------------------ messages

CONTINUE = (
    "Continue toward the goal. If you have already reached it, reply only GOAL REACHED."
)
COMPACT_ALONE = "refused: call compact alone, with no other tool in the same answer"
ONE_ACT = (
    "refused, nothing was played: only one act in an answer. Look at the result of the act "
    "before it first."
)
UNSURE = (
    "The game server's answer was lost: the next piece of this act may have played too, "
    "without being counted here. The rest was not played."
)
EMPTY_NOTE = "(this note is empty)"
NO_REASON = (
    "refused, nothing was played: give a reason with every act (why you choose it)"
)
SUMMARY_PROMPT = (
    "Your context is almost full. The conversation so far will be taken out of it and "
    f"replaced by the goal, what you write now and the last {KEEP_SCREENS} screens at "
    "most. Reply with the summary only. State what would change your current plan and how "
    "soon you need to check. Preserve the last evidence about what is still available, "
    "any unexplained loss or sighting, and the name of any note that will help with the "
    "next decision."
)
SUMMARY_LEAD = (
    "Your summary of the play so far (the conversation before it was taken out):\n\n"
)
NO_SUMMARY = "(There is no summary: the context was too long to write one.)"
SCREENS_LEAD = "The last {n} screens, oldest first. The last one is the screen now."
#: A match that an earlier command began: its conversation is gone, its notes are not.
RESUMED = (
    "The harness was started again in the middle of this match, so the conversation "
    "before is gone."
)
RESUMED_NOTES = " Your notes are still there: read them with `notes`."
RESUMED_SUMMARY = "\n\nYour last summary, from some time before that:\n\n"


def resumed_text(summary: str, *, notes: bool) -> str:
    said = RESUMED + (RESUMED_NOTES if notes else "")
    return said + (RESUMED_SUMMARY + summary if summary else "")


def hit_note(before: float, now: float, played: int, steps: int) -> str:
    """What the model is told when its health fell during an act."""
    said = (
        f"Your health fell from {before:.0%} to {now:.0%} during this act, by its step"
    )
    return f"{said} {played}{_stopped(played, steps)}"


def loud_note(side: str, played: int, steps: int) -> str:
    """What the model is told of a sudden loud sound."""
    where = "on both sides" if side == "both" else f"louder on your {side}"
    said = f"A sudden loud sound, {where} (a shot or steps close by?), came during this act"
    return f"{said}, by its step {played}{_stopped(played, steps)}"


def _stopped(played: int, steps: int) -> str:
    if played >= steps:
        return "."
    left = steps - played
    return f": the act stopped there, and its last {left} steps were not played."


def late_note(late: int, budget_s: float) -> str:
    times = "" if late == 1 else f" {late} times"
    return (
        f"This act came after the game's time for it (about {budget_s:.0f} s): the game "
        f"went on without input{times} before it was played."
    )


def refused_text(why: str) -> str:
    return f"refused, nothing was played: {why}"


def act_text(played: int, notes: list[str], left: float) -> str:
    return "\n".join([f"played {played} steps", *notes, seconds_left(left)])


def fingerprint(rules: Rules) -> str:
    """A hash over this file's texts for ``rules``: what the model is told, but for the
    short answers of the tools ``frames``, ``sound``, ``notes`` and ``compact``."""
    shown = [
        system_prompt(rules),
        goal_text(rules),
        [asdict(t) for t in tool_specs(rules)],
        [CONTINUE, NO_REASON, SUMMARY_PROMPT, SUMMARY_LEAD, NO_SUMMARY, SCREENS_LEAD],
        [resumed_text("", notes=False), resumed_text("s", notes=True)],
        [refused_text("why"), COMPACT_ALONE, ONE_ACT, UNSURE, EMPTY_NOTE],
        [hit_note(1, 0.5, 30, n) for n in (30, 60)],
        [loud_note(s, 30, n) for s in ("left", "both") for n in (30, 60)],
        [late_note(1, 110), late_note(2, 110), act_text(30, ["note"], 95)],
    ]
    return hashlib.sha256(json.dumps(shown).encode()).hexdigest()[:12]
