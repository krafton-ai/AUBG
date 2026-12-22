"""Fit a model whose rate differs from the step to an act chunk, and its frames.

The game advances in steps of ``rules.step_nominal_s`` of game time (50 ms on
env 11), with one frame per step; every act is a chunk of such steps. A model
that runs at another rate fits itself to the steps on its own side:

- :func:`to_steps` turns its actions (one per ``action_ms``) into steps of
  ``step_ms``. Pass ``step_ms=rules.step_nominal_s * 1000``; the default 50 is
  kept for callers written for 50 ms steps.
- :func:`frame_steps` says which step's frame the model should read at each of
  its own ticks, and :func:`pick_frames` finds those frames in an act reply's
  ``act_frames.frames``.

How :func:`to_steps` fills each step:

- keys and buttons: those of the action in play at the middle of the step,
  which is the action covering most of it. A press that no step keeps that way
  (a short tap, only possible when actions are shorter than steps) is held in
  the step it overlaps most, the earlier on a tie, so no press is dropped; two
  presses that land in adjacent steps can merge;
- mouse moves: when actions are no longer than steps, added into the step in
  which their action starts; when actions are longer (a slower model), spread
  over the steps the action overlaps, in proportion to the overlap, with
  cumulative rounding: the integer total is exact, each step carries its share
  of the movement (never one step all of it and the next none), and no step
  moves more than the largest single action. Either way the total movement is
  kept;
- wheel notches: added into the step in which their action starts (at most one
  notch per step).

Using these helpers is optional; any fitting of your own is fine as long as the
act is in steps of ``rules.step_nominal_s``.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from fractions import Fraction

from aubg.wire.models import StepFrame, StepInput

_HALF = Fraction(1, 2)


def _ms(value: float) -> Fraction:
    return Fraction(value).limit_denominator(1000)


def _round(x: Fraction) -> int:
    """Nearest integer, halves away from zero (so a mirrored input mirrors)."""
    return math.floor(x + _HALF) if x >= 0 else -math.floor(-x + _HALF)


def _spread(values: list[int], a: Fraction, s: Fraction, steps: int) -> list[int]:
    """Each action's value spread over the steps it overlaps, by overlap.

    The running total at each step's end is rounded, so the steps add up to the
    exact total and every partial sum stays within half a count of the exact
    one.
    """

    def total_at(t: Fraction) -> Fraction:
        done = min(len(values), math.floor(t / a))
        part = sum(values[:done], Fraction(0))
        if done < len(values):
            part += values[done] * (t - done * a) / a
        return part

    marks = [_round(total_at(j * s)) for j in range(steps + 1)]
    return [marks[j + 1] - marks[j] for j in range(steps)]


def to_steps(
    actions: Sequence[StepInput], action_ms: float, *, step_ms: float = 50
) -> list[StepInput]:
    """``actions`` (one per ``action_ms``, ``repeat`` ignored) as steps of ``step_ms``.

    ``step_ms`` is the session's step, ``rules.step_nominal_s * 1000`` (50 on
    env 11, the default). The result covers the actions' time rounded up to
    whole steps; equal neighbouring steps are joined with ``repeat``.
    ``action_ms == step_ms`` returns the same inputs.
    """
    if not actions:
        raise ValueError("no actions to resample")
    if action_ms <= 0 or step_ms <= 0:
        raise ValueError("action_ms and step_ms must be positive")
    a, s = _ms(action_ms), _ms(step_ms)
    n = len(actions)
    steps = max(1, math.ceil(n * a / s))

    def tokens(i: int) -> list[str]:
        act = actions[i]
        return [f"k:{k}" for k in act.keys] + [f"b:{b}" for b in act.buttons]

    held: list[list[str]] = []
    for j in range(steps):
        nearest = min(n - 1, math.floor((j + _HALF) * s / a))
        held.append(tokens(nearest))
    # Rescue presses that no step kept: the step overlapping the press most.
    runs: list[tuple[str, int, int]] = []
    open_at: dict[str, int] = {}
    for i in range(n + 1):
        now = set(tokens(i)) if i < n else set()
        for t in [t for t in open_at if t not in now]:
            runs.append((t, open_at.pop(t), i))
        for t in tokens(i) if i < n else []:
            open_at.setdefault(t, i)
    for t, first, end in runs:
        lo, hi = first * a, end * a
        overlap = [
            max(Fraction(0), min(hi, (j + 1) * s) - max(lo, j * s))
            for j in range(steps)
        ]
        touched = [j for j in range(steps) if overlap[j] > 0]
        if not any(t in held[j] for j in touched):
            best = max(touched, key=lambda j: (overlap[j], -j))
            held[best].append(t)
    wheel = [0] * steps
    for i, act in enumerate(actions):
        wheel[min(steps - 1, math.floor(i * a / s))] += act.scroll
    if a > s:
        dx = _spread([act.dx for act in actions], a, s, steps)
        dy = _spread([act.dy for act in actions], a, s, steps)
    else:
        dx, dy = [0] * steps, [0] * steps
        for i, act in enumerate(actions):
            j = min(steps - 1, math.floor(i * a / s))
            dx[j] += act.dx
            dy[j] += act.dy
    out: list[StepInput] = []
    for j in range(steps):
        step = StepInput(
            keys=[t[2:] for t in held[j] if t.startswith("k:")],
            buttons=[t[2:] for t in held[j] if t.startswith("b:")],  # type: ignore[misc]
            dx=dx[j],
            dy=dy[j],
            scroll=max(-1, min(1, wheel[j])),  # type: ignore[arg-type]
        )
        if out and out[-1].model_copy(update={"repeat": 1}) == step:
            out[-1] = out[-1].model_copy(update={"repeat": out[-1].repeat + 1})
        else:
            out.append(step)
    return out


def frame_steps(
    count: int, model_ms: float, *, step_ms: float, start: int = 0
) -> list[int]:
    """The step whose frame a model reads at each of its next ``count`` ticks.

    Tick ``k`` is at model time ``k * model_ms`` after the frame of step
    ``start`` (for example the decision frame's ``step``); the frame of step
    ``start + j`` is at ``j * step_ms``. Each tick gets the step whose frame is
    nearest; on a tie the earlier one, so a tie never reads a frame from after
    the tick's own time (a later frame is always less than half a step later).
    ``step_ms`` is ``rules.step_nominal_s * 1000``.

    A 20 Hz model on 1/30 s steps (``model_ms=50, step_ms=1000/30``) reads
    steps 0, 1, 3, 4, 6, ...: the gaps alternate 1 and 2 steps. A model as fast
    as the steps reads every step; a faster one reads some steps twice.
    """
    if count < 0:
        raise ValueError("count must not be negative")
    if model_ms <= 0 or step_ms <= 0:
        raise ValueError("model_ms and step_ms must be positive")
    m, s = _ms(model_ms), _ms(step_ms)
    return [start + math.ceil(k * m / s - _HALF) for k in range(count)]


def pick_frames(
    frames: Sequence[StepFrame], steps: Iterable[int]
) -> list[StepFrame | None]:
    """The frame of each step in ``steps`` from ``frames``, None where missing.

    ``frames`` is an act reply's ``act_frames.frames`` (filled when the
    session's ``media.step_frames`` is ``all``): the frames the act played.
    The decision frame and the reply's next frame come as the observations'
    own images and may be missing from it.
    """
    by_step = {f.step: f for f in frames}
    return [by_step.get(j) for j in steps]
