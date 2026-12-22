from __future__ import annotations

import pytest

from aubg.act import (
    ActValidationError,
    chunk_json_schema,
    chunk_steps,
    neutral_act,
    prepare_act,
    split_entry,
    truncate_utf8,
)
from aubg.wire.models import ActRequest, ErrorCode, Rules, StepInput, Usage


def _req(chunk, **kw):
    return ActRequest(
        obs_id="000001", reasoning=kw.pop("reasoning", "plan"), chunk=chunk, **kw
    )


def test_drops_unannounced_optional_fields(rules):
    req = _req(
        [{"keys": ["w"], "repeat": 10}],
        reasoning_kind="summary",
        reasoning_compacted="short",
        usage=Usage(input_tokens=1),
    )
    kept = prepare_act(req, rules)
    assert kept.reasoning_kind == "summary" and kept.usage is not None
    bare = rules.model_copy(update={"optional_act_fields": []})
    dropped = prepare_act(req, bare)
    assert dropped.reasoning_kind is None
    assert dropped.reasoning_compacted is None
    assert dropped.usage is None


@pytest.mark.parametrize("announced", [[], ["reasoning"]])
def test_reasoning_is_never_dropped(rules, announced):
    # A base field an act may leave out (env 3): listed or not, it is sent.
    req = _req([{"keys": ["w"], "repeat": 10}], reasoning="north")
    listed = rules.model_copy(update={"optional_act_fields": announced})
    assert prepare_act(req, listed).reasoning == "north"


@pytest.mark.parametrize(
    ("chunk", "code"),
    [
        ([{"keys": ["W"], "repeat": 10}], ErrorCode.unknown_key),
        ([{"keys": ["w", "w"], "repeat": 10}], ErrorCode.duplicate_input),
        ([{"buttons": ["0", "0"], "repeat": 10}], ErrorCode.duplicate_input),
        ([{"keys": ["w"], "repeat": 4}], ErrorCode.steps_out_of_range),
        ([{"keys": ["w"], "repeat": 201}], ErrorCode.steps_out_of_range),
    ],
)
def test_refusals(rules, chunk, code):
    with pytest.raises(ActValidationError) as exc:
        prepare_act(_req(chunk), rules)
    assert exc.value.code is code


def test_reasoning_checks(rules):
    # Optional since env 3: an empty or blank reasoning is sent as it is.
    for text in ("", "   "):
        assert (
            prepare_act(_req([{"repeat": 5}], reasoning=text), rules).reasoning == text
        )
    assert ActRequest(obs_id="000001", chunk=[{"repeat": 5}]).reasoning == ""
    small = rules.model_copy(update={"reasoning_max_bytes": 10})
    with pytest.raises(ActValidationError) as exc:
        prepare_act(_req([{"repeat": 5}], reasoning="é" * 6), small)
    assert exc.value.code is ErrorCode.reasoning_too_long
    with pytest.raises(ActValidationError):
        prepare_act(_req([{"repeat": 5}], reasoning_compacted="x" * 11), small)


def test_mouse_cap_without_split(rules):
    with pytest.raises(ActValidationError) as exc:
        prepare_act(_req([{"dx": 600, "repeat": 5}]), rules, split_mouse=False)
    assert exc.value.code is ErrorCode.mouse_cap


def test_split_keeps_total_motion_and_key_hold(rules):
    e = StepInput(keys=["w"], dx=2000, dy=-300, repeat=2)
    parts = split_entry(e, 512, 128)
    assert sum(p.dx * p.repeat for p in parts) == 4000
    assert sum(p.dy * p.repeat for p in parts) == -600
    assert all(abs(p.dx) <= 512 and abs(p.dy) <= 128 for p in parts)
    held = sum(p.repeat for p in parts if p.keys == ["w"])
    assert held == 2
    assert chunk_steps(parts) == 8  # ceil(4000 / 512)


def test_split_within_caps_is_identity():
    e = StepInput(dx=10, repeat=3)
    assert split_entry(e, 512, 128) == [e]


def test_prepare_splits_and_checks_bounds(rules):
    out = prepare_act(_req([{"dx": 1024, "repeat": 5}]), rules)
    assert chunk_steps(out.chunk) == 10
    assert all(abs(e.dx) <= rules.max_dx_per_step for e in out.chunk)


def test_pad_to_min(rules):
    out = prepare_act(_req([{"keys": ["w"], "repeat": 2}]), rules, pad_to_min=True)
    assert chunk_steps(out.chunk) == rules.steps_per_act[0]
    assert out.chunk[-1].keys == []


def test_neutral_act(rules: Rules):
    act = neutral_act("000009", rules)
    assert prepare_act(act, rules).chunk == [StepInput(repeat=5)]


def test_truncate_utf8():
    assert truncate_utf8("short", 100) == "short"
    cut = truncate_utf8("é" * 100, 50)
    assert len(cut.encode()) <= 50
    assert cut.endswith("[truncated]")


def test_chunk_schema(rules):
    s = chunk_json_schema(rules)
    item = s["items"]["properties"]
    assert item["dx"]["maximum"] == 512 and item["dy"]["minimum"] == -128
    assert item["keys"]["items"]["enum"][0] == "Space"
    assert s["maxItems"] == 200
