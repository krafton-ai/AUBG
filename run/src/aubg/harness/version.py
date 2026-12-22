"""The sample harness's version: what its leaderboard rows are split by.

Each leaderboard row is one model, harness and harness version, so a harness
that changes what the model sees must report a new version, or games of the
old and the new harness share a row. The sample harness reports a name that
people read, and a test keeps that name honest:

* the name is ``harness-<N>`` (:data:`HARNESS_VERSION`, "harness N" in the
  patch notes), then the style when it is not the default zero-shot
  one (``json``, ``rt``; ``rt-tools`` for the zero-shot tools in the realtime
  setting), then each setting that differs from that style's
  default (``nosound``, ``soundfile``, ``sound``, ``sheet``, ``nosheet``, ``frames``, ``lessons``), for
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

The prompt and schemas are rendered for :data:`REFERENCE_RULES`, a fixed rule
set, so the version names the harness, not the server: the server's own rule
values are part of the env version, which every row shows beside it.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from typing import Any

from aubg.wire.keys import BUTTONS, KEYS
from aubg.wire.models import MediaRules, Opponents, Rules
from aubg.wire.version import ACTION_SPACE

#: The sample harness's own version, "harness N". Raise it by one in the change
#: that alters what the harness sends, shows the model or does with its answer,
#: and pin the new :data:`FINGERPRINTS` with it.
HARNESS_VERSION = 11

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
FINGERPRINTS: dict[str, str] = {
    "harness-11": "3e6202e6d4d6",
    "harness-11-nosound": "73a9ae8d17ab",
    "harness-11-sheet": "451de6524439",
    "harness-11-frames": "2092214691dc",
    "harness-11-soundfile": "4f97f76e5eb7",
    "harness-11-lessons": "737c27002100",
    "harness-11-nosound-lessons": "4071016c5681",
    "harness-11-soundfile-codexskill": "19c117ec800b",
    "harness-11-soundfile-codexskill-lean": "e703723fa211",
    "harness-11-soundfile-ccskill": "34fd98e1aeb0",
    "harness-11-soundfile-agymsg": "3b9c44a9669c",
    "harness-11-soundfile-frames-codexskill": "51177b50ac31",
    "harness-11-soundfile-frames-codexskill-lean": "b77206d085e7",
    "harness-11-soundfile-frames-ccskill": "fd1e65dee081",
    "harness-11-soundfile-frames-agymsg": "5ea776f4c81a",
    "harness-11-json": "b4e7cc024b96",
    "harness-11-json-nosheet": "db02827c7f7b",
    "harness-11-json-sound": "21393a2745f5",
    "harness-11-rt": "5c7199ba5630",
    "harness-11-rt-sound": "e455e66d7394",
    "harness-11-rt-tools-codexskill": "4172bbf23f7a",
    "harness-11-rt-tools-codexskill-lean": "09e3d8e1e272",
    "harness-11-rt-tools-ccskill": "5af030b4af59",
    "harness-11-rt-tools-agymsg": "c6980f20ab60",
    "harness-11-rt-sound-pcmchunks": "3eb16fd386b2",
    "harness-11-rt-tools-sound-pcmchunks": "5acf0760bad4",
    "harness-11-rt-tools-soundfile-pcmchunks": "26e393116df7",
    "harness-11-rt-tools-soundfile-pcmchunks-codexskill": "f264887ac1c3",
    "harness-11-rt-tools-soundfile-pcmchunks-codexskill-lean": "cee169124702",
    "harness-11-rt-tools-soundfile-pcmchunks-ccskill": "2358f30e507c",
    "harness-11-rt-tools-soundfile-pcmchunks-agymsg": "dc08770d2716",
    "harness-11-rt-tools-frames-codexskill": "db900a6563c6",
    "harness-11-rt-tools-soundfile-pcmchunks-frames-codexskill": "68b2c1a376da",
    "harness-11-rt-tools-frames-codexskill-lean": "7aea37cc3ffe",
    "harness-11-rt-tools-soundfile-pcmchunks-frames-codexskill-lean": "f961d26aaf88",
    "harness-11-rt-tools-frames-ccskill": "d2f81af68876",
    "harness-11-rt-tools-soundfile-pcmchunks-frames-ccskill": "e0f3dee285d9",
    "harness-11-rt-tools-frames-agymsg": "716fa4fbc5b5",
    "harness-11-rt-tools-soundfile-pcmchunks-frames-agymsg": "d8d64581bbd9",
}


def fingerprint(payload: dict[str, Any]) -> str:
    """The first 12 hex digits of the SHA-256 of ``payload`` (canonical JSON)."""
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:HASH_DIGITS]


def version_name(
    style: str | None, flags: Iterable[str], custom: str | None = None
) -> str:
    """``harness-<N>[-<style>][-<flag>...][-custom-<fingerprint[:6]>]``."""
    parts = [f"harness-{HARNESS_VERSION}"]
    if style:
        parts.append(style)
    parts.extend(flags)
    if custom:
        parts.append(f"custom-{custom[:CUSTOM_DIGITS]}")
    return "-".join(parts)
