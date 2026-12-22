"""System keys and shortcuts: the public table and the local refusal."""

from __future__ import annotations

import pytest

from aubg.act import ActValidationError, prepare_act
from aubg.wire.keys import KEYS, SYSTEM_KEYS, system_combo, system_key
from aubg.wire.models import ActRequest, ErrorCode, Rules, StepInput


@pytest.mark.parametrize(
    ("keys", "combo"),
    [
        (["LeftAlt", "Tab"], "LeftAlt+Tab"),
        (["Tab", "w", "LeftAlt"], "LeftAlt+Tab"),
        (["LeftAlt", "Escape"], "LeftAlt+Escape"),
        (["LeftAlt", "Space"], "LeftAlt+Space"),
        (["RightAlt", "F4"], "RightAlt+F4"),
        (["LeftControl", "Escape"], "LeftControl+Escape"),
        (["LeftControl", "LeftShift", "Escape"], "LeftControl+Escape"),
    ],
)
def test_system_combos(keys: list[str], combo: str) -> None:
    assert system_combo(keys) == combo


@pytest.mark.parametrize(
    "keys",
    [
        ["Tab"],
        ["Escape"],
        ["LeftAlt"],
        ["LeftAlt", "w", "LeftShift"],
        ["LeftControl", "c"],
    ],
)
def test_game_input_is_not_a_system_combo(keys: list[str]) -> None:
    assert system_combo(keys) is None


def test_system_keys_are_named_in_any_case_and_never_published() -> None:
    assert system_key(["w", "lwin"]) == "lwin"
    assert system_key(["WINDOWS"]) == "WINDOWS"
    assert system_key(["w", "LeftAlt"]) is None
    assert not set(SYSTEM_KEYS) & set(KEYS)


@pytest.mark.parametrize(
    "keys", [["LeftAlt", "Tab"], ["LeftControl", "LeftShift", "Escape"], ["LWin", "r"]]
)
def test_prepare_act_refuses_system_input_locally(
    keys: list[str], rules: Rules
) -> None:
    req = ActRequest(obs_id="000001", reasoning="r", chunk=[StepInput(keys=keys)])
    with pytest.raises(ActValidationError) as refused:
        prepare_act(req, rules)
    assert refused.value.code is ErrorCode.system_input


def test_prepare_act_passes_game_input(rules: Rules) -> None:
    chunk = [
        StepInput(keys=["LeftAlt", "w"], repeat=5),
        StepInput(keys=["Tab"], repeat=5),
    ]
    req = ActRequest(obs_id="000001", reasoning="r", chunk=chunk)
    assert prepare_act(req, rules).chunk == chunk
