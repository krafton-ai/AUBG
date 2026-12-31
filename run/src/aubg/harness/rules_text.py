"""The rules both sample prompts tell, in one wording.

:mod:`aubg.harness.zero_shot` (the default style and the coding agents) and
:mod:`aubg.harness.prompt` (the JSON style, and API adapters in an Asynchronous
game) take these sentences from here, so every model reads the same rules. They
say what the server does (``docs/api.md``, "Game rules" and "act") and give no
strategy. They are part of the harness version (:mod:`aubg.harness.version`).
"""

from __future__ import annotations

from aubg.wire.keys import ALT_KEYS, CONTROL_KEYS, REFUSED_KEYS, SYSTEM_COMBOS
from aubg.wire.models import Rules

#: The Asynchronous decision budget, the same 110 s as the Synchronous track's
#: ``decision_budget_s``.
REALTIME_TURN_BUDGET_S = 110.0

#: Synchronous games only: in an Asynchronous one the inputs are released while
#: the model thinks, or when a chunk runs out.
HELD_BETWEEN_ACTS = (
    "- Nothing is released between two acts: an input held in the last step of one "
    "act and in the first step of the next is one long press. To press it again, "
    "leave it out for at least one step first."
)


def seconds(n: float) -> str:
    return f"{n:,.0f}"


def _wall(n: int) -> str:
    if n % 3600 == 0:
        hours = n // 3600
        return f"{hours} hour" + ("" if hours == 1 else "s")
    return f"{n:,} seconds"


def _join(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " or " + items[-1]


def objective(rules: Rules) -> str:
    opponents = f"{rules.opponents.count} bots" if rules.opponents else "bots"
    return (
        f"You are playing one match of a battle-royale shooter on the "
        f"{rules.map.title()} map against {opponents}. Goal: survive as "
        "long as you can and be the last one alive; eliminations count next."
    )


def budget(budget_s: float, margin_s: float = 0.0) -> str:
    """The time for one decision. ``margin_s``: how long before its end the
    harness stops a model call, to leave time for the act's round trip."""
    text = f"You have {seconds(budget_s)} seconds per decision, round trip included"
    if margin_s > 0:
        text += (
            f"; an answer that has not come when {seconds(margin_s)} seconds are "
            "left is not waited for"
        )
    return text


def missed_and_caps(rules: Rules) -> list[str]:
    """The missed-decision rule and the match caps, the same on both tracks."""
    caps = (
        [f"{seconds(rules.game_time_cap_s)} seconds of game time"]
        if rules.game_time_cap_s
        else []
    )
    caps.append(f"{_wall(rules.wall_cap_s)} of wall time")
    return [
        "- A decision that ends without an act is a missed decision: no input is "
        f"played. More than {rules.max_misses_in_row} missed decisions in a row "
        "end the match.",
        f"- A match ends after at most {' or '.join(caps)}.",
    ]


def refused_lines(rules: Rules) -> list[str]:
    """Which input is refused, and what ends the match."""
    keys = set(rules.keys)
    lines: list[str] = []
    refusable = [k for k in REFUSED_KEYS if k in keys]
    if refusable:
        menu = "Escape opens the game menu. " if "Escape" in keys else ""
        names = _join(refusable).replace(" or ", " and ")
        if menu and refusable == ["Escape"]:
            names = "It"
        lines.append(f"- {menu}{names} may be refused.")
    parts: list[str] = []
    for mods in (ALT_KEYS, CONTROL_KEYS):
        held = sorted(m for m in mods if m in keys)
        combo_keys = [k for m, k in SYSTEM_COMBOS if m == mods and k in keys]
        if held and combo_keys:
            parts.append(f"{' or '.join(held)} with {_join(combo_keys)}")
    if parts:
        shift = (
            " (with or without LeftShift)"
            if "LeftShift" in keys and any("Control" in p for p in parts)
            else ""
        )
        lines.append(
            f"- A step that holds {', or '.join(parts)}{shift}, is refused and not "
            "played. A second such act in the same match ends it as a security "
            "violation."
        )
    lines += [
        "- A key or button name that is not listed here is refused: that act is not "
        "played, and the match goes on.",
        "- Switching to another window or program ends the match at once; it is not "
        "scored.",
    ]
    return lines
