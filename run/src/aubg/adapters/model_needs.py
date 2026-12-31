"""What a model needs from the sample harness, in one place.

The harness plays every model the same way, except where a model can take more, or cannot
play that way at all. Each such model has one line in :data:`MODELS`, and the code asks
:func:`needs` where it branches. A model that is not here plays the common way.

To add a line: try the model in the agent program first, with real calls. The pair is
the adapter's ``name`` and the model as the player writes it, because the agent program
has to pass a thing on too (``codex-lean`` is Codex).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Needs:
    #: It understands sound: it gets each act's sound itself, beside the act's picture,
    #: in place of a file's name (:mod:`aubg.adapters.hearing`).
    sound: bool = False
    #: It cannot play through the harness's own loop and needs a program between the
    #: game and itself. A place kept for later: no model has it, and no code reads it.
    bridge: str | None = None


#: What a model that is not in the list needs.
COMMON = Needs()

#: What a model can take in, and nothing else. ``aubg play --model-hears`` says it for the
#: model of one game.
MODELS: dict[tuple[str, str], Needs] = {
    # Told the side of made-up bangs right 70 of 70 times (Codex 0.177.3, 2026-12-30).
    ("codex", "gpt-6.3-astra"): Needs(sound=True),
}


def needs(agent: str, model: str) -> Needs:
    return MODELS.get((agent, model), COMMON)
