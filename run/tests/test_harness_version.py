"""The sample harness's declared names and the fingerprints behind them.

A game declares a name people read (``harness-4``, ``harness-4-json-nosheet``);
``FINGERPRINTS`` pins what each name shows the model. When a wording or a
setting's effect changes, a fingerprint moves and this test fails: raise
``HARNESS_VERSION``, write its patch note and pin the new fingerprints.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import re
from dataclasses import replace
from pathlib import Path

from aubg.harness import prompt
from aubg.harness import zero_shot as zs
from aubg.harness.prompt import (
    json_harness_fingerprint,
    json_harness_version,
    realtime_harness_fingerprint,
    realtime_harness_version,
)
from aubg.harness.version import (
    FINGERPRINTS,
    HARNESS_VERSION,
    REFERENCE_RULES,
    fingerprint,
    version_name,
)

NAME_RE = re.compile(r"^harness-\d+(-[a-z0-9]+)*$")
JSON_DEFAULT = {
    "send_sheet": True,
    "send_audio": False,
    "decision_margin_s": 15.0,
    "max_refusals": 3,
}


def _named() -> dict[str, str]:
    """Every name the command line reaches with one setting changed, and the
    fingerprint behind it as the code computes it now."""
    out: dict[str, str] = {}
    base = zs.ZeroShotSettings()
    for s in (
        base,
        replace(base, send_audio=False),
        replace(base, send_sheet=True),
        replace(base, frames_tool=True),
        # An agent that reads files and takes no sound (not reached from the
        # command line's own adapters, but shown to such agents).
        replace(base, send_audio=False, sound_files=True),
        replace(base, lessons=True),
        # Lessons on a provider that takes no sound (both API adapters): what the
        # RSI run's agents play.
        replace(base, send_audio=False, lessons=True),
        # ``--adapter codex``: Codex reads files and takes no sound, keeps its
        # own instructions and gets the prompt as a skill.
        replace(base, send_audio=False, sound_files=True, wrapper="codexskill"),
        # ``--adapter codex-lean``: the same, with Codex's image viewer off.
        replace(base, send_audio=False, sound_files=True, wrapper="codexskill-lean"),
        # ``--adapter claude-code``: Claude Code reads files and takes no sound,
        # keeps its own system prompt and gets the prompt as a skill.
        replace(base, send_audio=False, sound_files=True, wrapper="ccskill"),
        # ``--adapter antigravity``: Antigravity reads files and takes no sound,
        # keeps its own system prompt and gets the prompt as its first message.
        replace(base, send_audio=False, sound_files=True, wrapper="agymsg"),
        # ``--setting realtime`` with each agent CLI adapter: the real-time tool
        # loop (no sound, sheet, frames tool or lessons).
        *(
            replace(base, send_audio=False, realtime=True, wrapper=w)
            for w in ("codexskill", "codexskill-lean", "ccskill", "agymsg")
        ),
    ):
        out[zs.harness_version(s)] = zs.harness_fingerprint(s)
    for change in ({}, {"send_sheet": False}, {"send_audio": True}):
        kw = {**JSON_DEFAULT, **change}
        out[json_harness_version(**kw)] = json_harness_fingerprint(**kw)
    for sound in (False, True):
        out[realtime_harness_version(send_audio=sound)] = realtime_harness_fingerprint(
            send_audio=sound
        )
    out[realtime_harness_version(send_audio=True, pcm_chunks=True)] = (
        realtime_harness_fingerprint(send_audio=True, pcm_chunks=True)
    )
    for inline, wrapper in [
        (True, ""),
        *[
            (False, w)
            for w in ("", "codexskill", "codexskill-lean", "ccskill", "agymsg")
        ],
    ]:
        pcm = zs.ZeroShotSettings(
            realtime=True,
            pcm_chunks=True,
            send_audio=inline,
            sound_files=not inline,
            wrapper=wrapper,
        )
        out[zs.harness_version(pcm)] = zs.harness_fingerprint(pcm)
    for wrapper in ("codexskill", "codexskill-lean", "ccskill", "agymsg"):
        paused_frames = replace(
            base, send_audio=False, sound_files=True, frames_tool=True, wrapper=wrapper
        )
        out[zs.harness_version(paused_frames)] = zs.harness_fingerprint(paused_frames)
        for sound in (False, True):
            rt_frames = replace(
                base,
                send_audio=False,
                realtime=True,
                wrapper=wrapper,
                frames_tool=True,
                sound_files=sound,
                pcm_chunks=sound,
            )
            out[zs.harness_version(rt_frames)] = zs.harness_fingerprint(rt_frames)
    return out


def test_paused_system_prompts_are_pinned() -> None:
    """Frozen SHA-256s of the paused reference prompts of harness 11.

    Wrappers do not change the paused text. Exercise their combinations too,
    especially all frames with WAV files, absent from the single-flag pins.
    """
    fixture = Path(__file__).parent / "fixtures/paused_prompts_11.json"
    expected = json.loads(fixture.read_text())
    assert (
        hashlib.sha256(prompt.system_prompt(REFERENCE_RULES).encode()).hexdigest()
        == expected[f"harness-{HARNESS_VERSION}-json"]
    )
    wrappers = ("codexskill", "codexskill-lean", "ccskill", "agymsg")
    for audio in ("inline", "file", "off"):
        for sheet, frames, lessons in itertools.product((False, True), repeat=3):
            base = zs.ZeroShotSettings(
                send_audio=audio == "inline",
                sound_files=audio == "file",
                send_sheet=sheet,
                frames_tool=frames,
                lessons=lessons,
            )
            digest = expected[zs.harness_version(base)]
            for wrapper in ("", *wrappers, *(w + "-isolated1" for w in wrappers)):
                settings = replace(base, wrapper=wrapper)
                text = zs.system_prompt(REFERENCE_RULES, settings)
                assert hashlib.sha256(text.encode()).hexdigest() == digest, settings


def test_what_each_name_shows_the_model_is_pinned() -> None:
    now = _named()
    moved = {
        name: (FINGERPRINTS.get(name), fp)
        for name, fp in now.items()
        if FINGERPRINTS.get(name) != fp
    }
    assert not moved and set(now) == set(FINGERPRINTS), (
        "What the sample harness shows the model changed (name: pinned, now): "
        f"{moved}; names no longer reached: {sorted(set(FINGERPRINTS) - set(now))}. "
        "Raise HARNESS_VERSION (aubg/harness/version.py), write its patch note, "
        "and pin the new FINGERPRINTS."
    )


def test_names_read_as_the_version_and_the_changed_settings() -> None:
    n = HARNESS_VERSION
    assert zs.harness_version(zs.ZeroShotSettings()) == f"harness-{n}"
    both = zs.ZeroShotSettings(send_audio=False, frames_tool=True)
    assert zs.harness_version(both) == f"harness-{n}-nosound-frames"
    assert json_harness_version(**JSON_DEFAULT) == f"harness-{n}-json"
    off = {**JSON_DEFAULT, "send_sheet": False, "send_audio": True}
    assert json_harness_version(**off) == f"harness-{n}-json-nosheet-sound"
    assert realtime_harness_version(send_audio=False) == f"harness-{n}-rt"
    rt_tools = zs.ZeroShotSettings(send_audio=False, realtime=True, wrapper="ccskill")
    assert zs.harness_version(rt_tools) == f"harness-{n}-rt-tools-ccskill"
    # A setting the command line cannot change still gets its own name.
    assert zs.harness_version(replace(rt_tools, keep_image_messages=1)).startswith(
        f"harness-{n}-rt-tools-ccskill-custom-"
    )
    for name in _named():
        assert NAME_RE.match(name), name
    # One name per fingerprint: no two settings that show the model different
    # things share a name.
    assert len(set(_named().values())) == len(_named())


def test_a_setting_the_command_line_cannot_change_gets_its_own_name() -> None:
    n = HARNESS_VERSION
    tight = zs.ZeroShotSettings(decision_margin_s=5.0)
    name = zs.harness_version(tight)
    fp = zs.harness_fingerprint(tight)
    assert name == f"harness-{n}-custom-{fp[:6]}"
    assert name != zs.harness_version(zs.ZeroShotSettings(max_refusals=1))
    kw = {**JSON_DEFAULT, "max_refusals": 1}
    assert json_harness_version(**kw).startswith(f"harness-{n}-json-custom-")


def test_the_fingerprint_is_canonical_and_short() -> None:
    assert fingerprint({"b": 1, "a": [2]}) == fingerprint({"a": [2], "b": 1})
    assert re.fullmatch(r"[0-9a-f]{12}", fingerprint({}))
    assert version_name("json", ["nosheet"], "0123456789ab") == (
        f"harness-{HARNESS_VERSION}-json-nosheet-custom-012345"
    )
