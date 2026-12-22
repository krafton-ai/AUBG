"""Fitting a model's actions and frames to steps of another length."""

from __future__ import annotations

import math

import pytest

from aubg.act import prepare_act
from aubg.resample import frame_steps, pick_frames, to_steps
from aubg.wire.models import ActRequest, StepFrame, StepInput


def dump(chunk: list[StepInput]) -> list[dict]:
    return [s.model_dump(exclude_defaults=True) for s in chunk]


def test_six_33ms_actions_fill_four_50ms_steps_with_the_nearest() -> None:
    six = [StepInput(keys=["w"], dx=40)] * 3
    six += [StepInput(keys=["w", "r"], dx=40), StepInput(dx=40), StepInput(dx=40)]
    assert dump(to_steps(six, action_ms=1000 / 30)) == [
        {"keys": ["w"], "dx": 80},
        {"keys": ["w"], "dx": 40},
        {"keys": ["w", "r"], "dx": 80},
        {"dx": 40},
    ]


def test_a_20hz_model_is_unchanged() -> None:
    chunk = [
        StepInput(keys=["w"], dx=30),
        StepInput(keys=["w", "Space"], dy=4),
        StepInput(buttons=["0"]),
        StepInput(),
        StepInput(keys=["r"], scroll=1),
    ]
    assert to_steps(chunk, action_ms=50) == chunk


def test_equal_steps_join_with_repeat() -> None:
    assert dump(to_steps([StepInput(keys=["w"])] * 12, action_ms=1000 / 30)) == [
        {"keys": ["w"], "repeat": 8}
    ]


def test_a_short_tap_is_kept_in_the_step_it_overlaps_most() -> None:
    # action 1 (33-67 ms) is never the nearest action of a step; its tap is kept
    six = [StepInput(), StepInput(buttons=["0"])] + [StepInput()] * 4
    out = to_steps(six, action_ms=1000 / 30)
    assert dump(out) == [{"buttons": ["0"]}, {"repeat": 3}]  # tie: the earlier step


def test_the_mouse_total_is_kept() -> None:
    sixty_hz = [StepInput(dx=7, dy=-3)] * 30  # 60 Hz, 0.5 s
    out = to_steps(sixty_hz, action_ms=1000 / 60)
    assert sum(s.dx * s.repeat for s in out) == 210
    assert sum(s.dy * s.repeat for s in out) == -90
    assert sum(s.repeat for s in out) == 10


def test_a_slower_model_holds_its_action_over_several_steps() -> None:
    out = to_steps([StepInput(keys=["w"], dx=100), StepInput()], action_ms=100)
    assert dump(out) == [{"keys": ["w"], "dx": 50, "repeat": 2}, {"repeat": 2}]


def test_the_result_is_a_valid_per_step_act(rules) -> None:
    six = [StepInput(keys=["w"], dx=40)] * 12
    req = ActRequest(obs_id="000001", reasoning="go", chunk=to_steps(six, 1000 / 30))
    assert sum(e.repeat for e in prepare_act(req, rules).chunk) == 8


@pytest.mark.parametrize(("actions", "ms"), [([], 33.3), ([StepInput()], 0)])
def test_bad_input_is_refused(actions, ms) -> None:
    with pytest.raises(ValueError):
        to_steps(actions, action_ms=ms)


# ---------------------------------------------------------- 1/30 s steps

STEP_30 = 1000 / 30  # a 1/30 s step as a session's rules give it
RULES_STEP_30 = (1 / 30) * 1000  # rules.step_nominal_s * 1000, a float


def total(chunk: list[StepInput], field: str) -> int:
    return sum(getattr(s, field) * s.repeat for s in chunk)


def flat(chunk: list[StepInput]) -> list[StepInput]:
    return [s.model_copy(update={"repeat": 1}) for s in chunk for _ in range(s.repeat)]


@pytest.mark.parametrize("step_ms", [STEP_30, RULES_STEP_30])
def test_a_bc_hold_of_four_20hz_actions_is_exactly_six_33ms_steps(step_ms) -> None:
    four = [
        StepInput(keys=["w"], dx=40, dy=-6),
        StepInput(keys=["w", "LeftShift"], dx=40, dy=-6),
        StepInput(keys=["a"], dx=40, dy=-6),
        StepInput(buttons=["0"], dx=40, dy=-6),
    ]
    out = to_steps(four, action_ms=50, step_ms=step_ms)
    assert sum(s.repeat for s in out) == 6  # 200 ms, the act's edges exact
    steps = flat(out)
    # each step plays the action at its middle (16.7, 50, 83.3, 116.7, 150,
    # 183.3 ms): the 50 and 150 ms edges move by 16.7 ms, the 100 ms one is exact
    assert [(s.keys, s.buttons) for s in steps] == [
        (["w"], []),
        (["w", "LeftShift"], []),
        (["w", "LeftShift"], []),
        (["a"], []),
        ([], ["0"]),
        ([], ["0"]),
    ]
    # the mouse is spread by overlap, rounded on the running total
    assert [s.dx for s in steps] == [27, 26, 27, 27, 26, 27]
    assert [s.dy for s in steps] == [-4, -4, -4, -4, -4, -4]
    assert total(out, "dx") == 160 and total(out, "dy") == -24


def test_a_slower_action_s_mouse_is_split_by_overlap_not_dropped_on_one_step() -> None:
    # action 1 covers 50-100 ms: half of step 1 (33-67) and all of step 2 (67-100)
    four = [StepInput(), StepInput(dx=40, dy=-9), StepInput(), StepInput()]
    steps = flat(to_steps(four, action_ms=50, step_ms=STEP_30))
    assert [s.dx for s in steps] == [0, 13, 27, 0, 0, 0]
    assert [s.dy for s in steps] == [0, -3, -6, 0, 0, 0]


def test_spread_mouse_totals_are_exact_and_within_the_per_step_caps(rules) -> None:
    moves = [(512, -128), (-300, 7), (1, 1), (0, -1), (511, 128), (-512, -128), (3, 0)]
    acts = [StepInput(dx=dx, dy=dy) for dx, dy in moves]
    out = to_steps(acts, action_ms=50, step_ms=STEP_30)
    assert total(out, "dx") == sum(dx for dx, _ in moves)
    assert total(out, "dy") == sum(dy for _, dy in moves)
    assert sum(s.repeat for s in out) == math.ceil(7 * 50 / STEP_30)
    assert all(abs(s.dx) <= 512 and abs(s.dy) <= 128 for s in out)
    req = ActRequest(obs_id="000001", reasoning="go", chunk=out)
    assert prepare_act(req, rules).chunk == out  # nothing split or refused


def test_a_mirrored_move_spreads_mirrored() -> None:
    right = flat(to_steps([StepInput(dx=7)] * 4, action_ms=50, step_ms=STEP_30))
    left = flat(to_steps([StepInput(dx=-7)] * 4, action_ms=50, step_ms=STEP_30))
    assert [s.dx for s in left] == [-s.dx for s in right]


def test_upsampled_scroll_stays_one_notch_in_the_step_its_action_starts() -> None:
    four = [StepInput(), StepInput(scroll=1), StepInput(), StepInput(scroll=-1)]
    steps = flat(to_steps(four, action_ms=50, step_ms=STEP_30))
    # action 1 starts at 50 ms (step 1, 33-67 ms); action 3 at 150 ms (step 4)
    assert [s.scroll for s in steps] == [0, 1, 0, 0, -1, 0]


def test_a_30hz_model_on_33ms_steps_is_unchanged() -> None:
    chunk = [
        StepInput(keys=["w"], dx=30),
        StepInput(keys=["w", "Space"], dy=4),
        StepInput(buttons=["0"], dx=-512),
        StepInput(),
        StepInput(keys=["r"], scroll=1),
    ]
    assert to_steps(chunk, action_ms=STEP_30, step_ms=RULES_STEP_30) == chunk


def test_a_60hz_model_on_33ms_steps_adds_two_actions_per_step() -> None:
    six = [
        StepInput(keys=["w"], dx=1),
        StepInput(keys=["w"], dx=2),
        StepInput(keys=["w", "c"], dx=3),
        StepInput(keys=["c"], dx=4),
        StepInput(dx=5, scroll=1),
        StepInput(dx=6),
    ]
    out = to_steps(six, action_ms=1000 / 60, step_ms=STEP_30)
    assert dump(out) == [
        {"keys": ["w"], "dx": 3},
        {"keys": ["c"], "dx": 7},
        {"dx": 11, "scroll": 1},
    ]


# ------------------------------------------------------------- frame picker


@pytest.mark.parametrize("step_ms", [STEP_30, RULES_STEP_30])
def test_a_20hz_model_reads_30fps_frames_with_gaps_of_one_and_two(step_ms) -> None:
    picked = frame_steps(9, 50, step_ms=step_ms)
    assert picked == [0, 1, 3, 4, 6, 7, 9, 10, 12]
    assert [b - a for a, b in zip(picked, picked[1:], strict=False)] == [
        1,
        2,
        1,
        2,
        1,
        2,
        1,
        2,
    ]


def test_a_tie_takes_the_earlier_frame() -> None:
    # 50 ms is 1.5 steps of 33.3 ms: steps 1 (33.3 ms) and 2 (66.7 ms) tie
    assert frame_steps(2, 50, step_ms=STEP_30) == [0, 1]
    # 25 ms on 50 ms steps ties between 0 and 1 at every odd tick
    assert frame_steps(4, 25, step_ms=50) == [0, 0, 1, 1]


def test_no_tie_takes_the_nearest_frame_even_when_later() -> None:
    # 40 ms ticks on 50 ms steps: 0, 0.8, 1.6, 2.4 steps
    assert frame_steps(4, 40, step_ms=50) == [0, 1, 2, 2]


def test_frame_steps_count_from_start() -> None:
    assert frame_steps(5, 50, step_ms=STEP_30, start=110) == [110, 111, 113, 114, 116]
    assert frame_steps(0, 50, step_ms=STEP_30) == []


def test_a_model_at_the_step_rate_reads_every_frame() -> None:
    assert frame_steps(6, STEP_30, step_ms=RULES_STEP_30, start=3) == list(range(3, 9))
    assert frame_steps(4, 50, step_ms=50) == [0, 1, 2, 3]


@pytest.mark.parametrize(
    ("count", "model_ms", "step_ms"), [(-1, 50, 50), (1, 0, 50), (1, 50, -1)]
)
def test_bad_picker_input_is_refused(count, model_ms, step_ms) -> None:
    with pytest.raises(ValueError):
        frame_steps(count, model_ms, step_ms=step_ms)


def test_pick_frames_finds_each_step_and_marks_the_missing() -> None:
    frames = [StepFrame(step=n, url=f"f/{n}.png") for n in range(111, 117)]
    picked = pick_frames(frames, frame_steps(5, 50, step_ms=STEP_30, start=110))
    assert [f.url if f else None for f in picked] == [
        None,  # step 110 is the decision frame, not a played one
        "f/111.png",
        "f/113.png",
        "f/114.png",
        "f/116.png",
    ]
