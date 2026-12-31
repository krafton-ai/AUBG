"""One question to a model with a picture and a sound in it, outside a game.

A server between the client and the model may drop the picture of a message that also
holds sound, and answer as if nothing was wrong. Such a game counts, played blind.
"""

from __future__ import annotations

import io
import math
import random
import re
import struct
import wave
import zlib
from array import array
from typing import Any

from aubg.adapters.base import (
    AdapterError,
    ConverseInput,
    ImageInput,
    ToolSpec,
    UserTurn,
)

COLOURS = {
    "red": (220, 20, 20),
    "green": (20, 160, 40),
    "blue": (20, 60, 220),
    "yellow": (250, 220, 20),
    "black": (0, 0, 0),
    "white": (255, 255, 255),
}
SIDE = 256
SYSTEM = "You answer one question about a picture."
QUESTION = (
    "The picture has two halves, each in one "
    f"colour of: {', '.join(COLOURS)}. Give the colour of the left half and the colour "
    "of the right half with the answer tool. If no picture came with this message, "
    "answer none for both."
)
_COLOUR = {"type": "string", "enum": [*COLOURS, "none"]}
ANSWER = ToolSpec(
    "answer",
    "The colours of the two halves of the picture.",
    {
        "type": "object",
        "properties": {"left": _COLOUR, "right": _COLOUR},
        "required": ["left", "right"],
    },
)


def two_halves(left: str, right: str) -> bytes:
    """A PNG with one colour on each half."""
    half = SIDE // 2
    row = b"\0" + bytes(COLOURS[left]) * half + bytes(COLOURS[right]) * half

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data)
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    head = struct.pack(">IIBBBBB", SIDE, SIDE, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", head)
        + chunk(b"IDAT", zlib.compress(row * SIDE))
        + chunk(b"IEND", b"")
    )


def short_tone(rate: int = 16_000) -> bytes:
    """Half a second of a quiet tone as WAV."""
    tone = array(
        "h", (int(3000 * math.sin(2764.6 * n / rate)) for n in range(rate // 2))
    )
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(tone.tobytes())
    return out.getvalue()


def _sees(adapter: Any, sound: bytes | None) -> bool:
    """Ask once, with new colours: whether the model named what the picture shows."""
    pair = random.sample(sorted(COLOURS), 2)
    picture = ImageInput(two_halves(*pair), "image/png", "The picture:")
    turn = UserTurn(QUESTION, [picture], sound)
    answer = adapter.converse(ConverseInput(SYSTEM, [ANSWER], [turn])).assistant
    for call in answer.tool_calls:
        said = [str(call.arguments.get(side)).lower() for side in ("left", "right")]
        return said == pair
    # A server without a tool-call parser gives the call as text.
    return re.findall("|".join(COLOURS), answer.text.lower()) == pair


def try_sound(adapter: Any) -> dict[str, Any]:
    """Whether ``adapter``'s model sees the picture of a message with sound: one call,
    and a second without the sound when it does not, to tell the two causes apart."""
    try:
        if _sees(adapter, short_tone()):
            return {"ok": True, "calls": 1}
        said = "it did not name what the picture shows"
    except AdapterError as err:
        said = f"the call failed: {err}"
    try:
        alone = _sees(adapter, None)
    except AdapterError as err:
        detail = f"With a picture and sound {said}. With the picture alone too: {err}"
        return {"ok": False, "calls": 2, "detail": detail}
    if alone:
        detail = (
            f"With a picture and sound {said}. With the picture alone it named it: "
            "play without --send-audio, or the model plays without seeing the game."
        )
    else:
        detail = (
            f"With a picture and sound {said}, and neither with the picture alone: "
            "check that this model and the server in front of it take pictures."
        )
    return {"ok": False, "calls": 2, "detail": detail}
