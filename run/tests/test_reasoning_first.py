"""The default harness asks for no reasoning order (harness 9).

Harness 8 opened the act tool's arguments with one line, "Output reasoning
first: in every act call, write the reasoning argument before the chunk."
Harness 9 drops it: the zero-shot prompt every agent CLI adapter plays, paused
and real-time, is back to harness 7's act section. The act tool and its schema
are unchanged: ``reasoning`` stays the optional argument after ``chunk``.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from aubg.harness import zero_shot as zs
from aubg.harness.prompt import system_prompt as json_prompt
from aubg.harness.version import REFERENCE_RULES

WRAPPERS = ("", "codexskill", "codexskill-lean", "ccskill", "agymsg")
#: Harness 8's line, word for word.
HARNESS_8_LINE = (
    "- Output reasoning first: in every act call, write the reasoning argument "
    "before the chunk."
)


def _prompt(realtime: bool, wrapper: str) -> str:
    settings = replace(
        zs.ZeroShotSettings(),
        send_audio=False,
        sound_files=True,
        realtime=realtime,
        wrapper=wrapper,
    )
    return zs.system_prompt(REFERENCE_RULES, settings)


@pytest.mark.parametrize("wrapper", WRAPPERS)
@pytest.mark.parametrize("realtime", [False, True], ids=["paused", "realtime"])
def test_the_default_harness_asks_for_no_reasoning_order(
    realtime: bool, wrapper: str
) -> None:
    text = _prompt(realtime, wrapper)
    assert HARNESS_8_LINE not in text
    assert "reasoning first" not in text.lower()
    # The act tool's arguments open with the chunk again, reasoning after it.
    lines = text.splitlines()
    at = lines.index("Act tool arguments")
    assert lines[at + 1].startswith("- chunk (required)")
    assert lines[at + 2].startswith("- reasoning (optional)")


def test_the_json_prompt_has_no_line_either() -> None:
    assert "reasoning first" not in json_prompt(REFERENCE_RULES).lower()
