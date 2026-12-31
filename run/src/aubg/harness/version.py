"""The sample harness's version: what its leaderboard rows are split by.

Each leaderboard row is one model, harness and harness version, so a harness
that changes what the model sees must report a new version, or games of the
old and the new harness share a row. The sample harness reports a name that
people read, and a test keeps that name honest:

* the name is ``harness-<N>`` (:data:`HARNESS_VERSION`, "harness N" in the
  patch notes), then the style when it is not the default zero-shot
  one (``json``, ``rt``; ``rt-tools`` for the zero-shot tools in the realtime
  setting), then each setting that differs from that style's
  default (``nosound``, ``soundfile``, ``sound``, ``sheet``, ``nosheet``, ``frames``, ``pictures20``,
  ``lessons``), for
  example ``harness-4`` or ``harness-4-json-nosheet``. A setting the command
  line cannot change, left at a value other than its default, adds
  ``custom-<6 hex digits of the fingerprint>``;
* the fingerprint is the first 12 hex digits of a SHA-256 over everything the
  model is shown and every setting that changes it: the system prompt, the tool
  or answer schema, the message texts and the harness settings.
  :data:`FINGERPRINTS` pins the fingerprint of every name the command line can
  reach, and ``tests/test_harness_version.py`` fails when one moves: a change to
  what the model is shown then raises :data:`HARNESS_VERSION` and pins the new
  fingerprints in the same change.

A prompt somebody edited in their own copy no longer matches its pin, so its
games declare ``-custom-<6 hex digits>`` as well, without a word from the player
(:func:`edited`): they never share a row with the harness as published. The
fingerprint does not see a change to the harness's code; for one, set
:data:`HARNESS_VERSION` to a name of your own, such as ``"12-mine"``.

The prompt and schemas are rendered for :data:`REFERENCE_RULES`, a fixed rule
set, so the version names the harness, not the server: the server's own rule
values are part of the env version, which every row shows beside it.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable
from typing import Any

from aubg.wire.keys import BUTTONS, KEYS
from aubg.wire.models import MediaRules, Opponents, Rules
from aubg.wire.version import ACTION_SPACE

#: The sample harness's own version, "harness N". Raise it by one in the change
#: that alters what the harness sends, shows the model or does with its answer,
#: and pin the new :data:`FINGERPRINTS` with it.
HARNESS_VERSION = 12

#: The fingerprint of what :mod:`aubg.harness.fresh` tells the new conversation and when,
#: pinned as :data:`FINGERPRINTS` are. Only Asynchronous games of ``codex``, ``codex-lean``
#: and ``claude-code`` go on in one; with another number of tokens, or with none, such a
#: game says ``-custom-<6 hex digits>``.
FRESH_FINGERPRINT = "7c002a36afc7"

#: The rule set every fingerprint is computed on. Never change it: a change
#: moves every fingerprint without any change to the harness.
REFERENCE_RULES = Rules(
    map="sanhok",
    opponents=Opponents(count=99, tag="bot"),
    client_language="en",
    action_space=ACTION_SPACE,
    steps_per_act=(1, 200),
    step_nominal_s=0.05,
    max_dx_per_step=512,
    max_dy_per_step=128,
    keys=list(KEYS),
    buttons=list(BUTTONS),
    decision_budget_s=110.0,
    max_misses_in_row=15,
    wall_cap_s=21600,
    game_time_cap_s=2400,
    reasoning_max_bytes=16384,
    # Keep the fixed fingerprint rules unchanged when client defaults change.
    media=MediaRules(step_frames="sheet_last"),
)

HASH_DIGITS = 12
CUSTOM_DIGITS = 6

#: The fingerprint of every name of harness :data:`HARNESS_VERSION` that the
#: command line can reach with one setting changed (``lessons`` among them),
#: ``soundfile`` (an adapter with a ``workdir`` whose provider takes no sound),
#: ``nosound-lessons`` (lessons on a provider that takes no sound),
#: ``soundfile-codexskill`` (``aubg play --adapter codex``: Codex keeps its own
#: instructions and the harness's prompt is a skill),
#: ``soundfile-codexskill-lean`` (``--adapter codex-lean``: the same with
#: Codex's image viewer off and a leaner prompt and tool list),
#: ``soundfile-ccskill`` (``--adapter claude-code``: Claude Code keeps its own
#: system prompt and the harness's prompt is a skill) and
#: ``soundfile-agymsg`` (``--adapter antigravity``: Antigravity keeps its own
#: system prompt and the harness's prompt is the session's first message), and
#: ``rt-tools-<wrapper>`` for each of those agent CLIs in the realtime setting
#: (the zero-shot prompt in its real-time wording, ``aubg.harness.realtime_tools``).
#: Codex with a model that understands sound (``aubg.adapters.model_needs``) gets the sound
#: itself: its names hold no ``soundfile``, and ``sound`` in the realtime setting.
FINGERPRINTS: dict[str, str] = {
    "harness-12": "25a85fc62a90",
    "harness-12-nosound": "9035ec5b7af9",
    "harness-12-sheet": "ea974a793282",
    "harness-12-frames": "ee222a6177b9",
    "harness-12-soundfile": "5f04ee5a2b52",
    "harness-12-lessons": "0d3b9a88a713",
    "harness-12-nosound-lessons": "eeef272893c0",
    "harness-12-soundfile-codexskill": "8c0a8dd03abd",
    "harness-12-soundfile-codexskill-lean": "98f869709c80",
    "harness-12-soundfile-ccskill": "152c1a97b747",
    "harness-12-soundfile-agymsg": "d88e70d17a32",
    "harness-12-nosound-frames-pictures20": "db489918b5af",
    "harness-12-nosound-pictures20": "dca045296671",
    "harness-12-frames-pictures20": "197289051717",
    "harness-12-pictures20": "501e39c7f19f",
    "harness-12-rt-tools-codexskill": "7e352975caa2",
    "harness-12-rt-tools-codexskill-lean": "3269fbc4cd8c",
    "harness-12-rt-tools-ccskill": "a584f6d260ea",
    "harness-12-rt-tools-agymsg": "fd311dba9c7a",
    "harness-12-json": "ea017def9282",
    "harness-12-json-nosheet": "7000323ca9f9",
    "harness-12-json-sound": "ecde3e45d64d",
    "harness-12-rt": "3fbd01502b05",
    "harness-12-rt-sound": "bc65b8f1e889",
    "harness-12-rt-sound-pcmchunks": "a4c90a0d4299",
    "harness-12-rt-tools-sound-pcmchunks": "9c58da1d4eff",
    "harness-12-rt-tools-soundfile-pcmchunks": "04f5ab83c001",
    "harness-12-rt-tools-soundfile-pcmchunks-codexskill": "0ebaeea00f2a",
    "harness-12-rt-tools-soundfile-pcmchunks-codexskill-lean": "5d8dd259228c",
    "harness-12-rt-tools-soundfile-pcmchunks-ccskill": "fc4bd157ef61",
    "harness-12-rt-tools-soundfile-pcmchunks-agymsg": "ffb2b14c0272",
    "harness-12-soundfile-frames-codexskill": "689866e909e2",
    "harness-12-rt-tools-frames-codexskill": "f4dacbfadd43",
    "harness-12-rt-tools-soundfile-pcmchunks-frames-codexskill": "28432a08223a",
    "harness-12-soundfile-frames-codexskill-lean": "4d82cc90ba84",
    "harness-12-rt-tools-frames-codexskill-lean": "4c7f1e9edb67",
    "harness-12-rt-tools-soundfile-pcmchunks-frames-codexskill-lean": "682cec4a0900",
    "harness-12-soundfile-frames-ccskill": "3582cd0b9e84",
    "harness-12-rt-tools-frames-ccskill": "b1b9af091941",
    "harness-12-rt-tools-soundfile-pcmchunks-frames-ccskill": "0d8842cfa8bc",
    "harness-12-soundfile-frames-agymsg": "c75ea4eb577c",
    "harness-12-rt-tools-frames-agymsg": "61791100a8b7",
    "harness-12-rt-tools-soundfile-pcmchunks-frames-agymsg": "9c6099575556",
    "harness-12-codexskill": "2d8e042a8d94",
    "harness-12-frames-codexskill": "a98a75e2625e",
    "harness-12-rt-tools-sound-pcmchunks-codexskill": "eaa9db432063",
    "harness-12-rt-tools-sound-pcmchunks-frames-codexskill": "28c7376bc2c5",
    "harness-12-codexskill-lean": "dc9ca87b198a",
    "harness-12-frames-codexskill-lean": "2659086b6d41",
    "harness-12-rt-tools-sound-pcmchunks-codexskill-lean": "4d02d2c44b9b",
    "harness-12-rt-tools-sound-pcmchunks-frames-codexskill-lean": "1a388dc35221",
}


def fingerprint(payload: dict[str, Any]) -> str:
    """The first 12 hex digits of the SHA-256 of ``payload`` (canonical JSON)."""
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:HASH_DIGITS]


def edited(shown: Iterable[tuple[str, Callable[[], str]]]) -> bool:
    """Whether what the model is shown differs from what was published.

    ``shown`` holds names with the fingerprint each has now: the game's own name,
    and the names with fewer settings that share its texts, because only a name
    with one setting changed has a pin."""
    return any(
        name in FINGERPRINTS and FINGERPRINTS[name] != now() for name, now in shown
    )


def version_name(
    style: str | None, flags: Iterable[str], custom: str | None = None
) -> str:
    """``harness-<N>[-<style>][-<flag>...][-custom-<fingerprint[:6]>]``."""
    parts = [f"harness-{HARNESS_VERSION}"]
    if style:
        parts.append(style)
    parts.extend(flags)
    name = "-".join(parts)
    return custom_name(name, custom) if custom else name


def custom_name(name: str, shown: str) -> str:
    """``name`` with the start of the fingerprint ``shown``."""
    return f"{name}-custom-{shown[:CUSTOM_DIGITS]}"
