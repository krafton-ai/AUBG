"""How a coding agent hands a match's sound to a model that understands it.

:mod:`aubg.adapters.model_needs` says which models do. Such a model gets the sound of each
act beside the act's picture. Every other model keeps the sound as a WAV file that the
act's result names. ``aubg play --model-hears`` says it for a model that is not listed,
and ``--no-model-hears`` takes it from one that is.
"""

from __future__ import annotations

import base64
import re
from typing import Any

from aubg.adapters.base import ToolResult
from aubg.media import MediaError, make_wav, read_wav

#: Said before the two recordings. It only says what they are: a model that gets both
#: ears in one stereo file hears the sound, but not its side.
LEFT_EAR = (
    "The sound of these ticks, as two recordings of the same moment; a sound from "
    "your left is louder in the LEFT ear, one from your right in the RIGHT ear. "
    "LEFT ear:"
)
RIGHT_EAR = "RIGHT ear:"
ONE_EAR = "The sound of these ticks:"

#: A shorter recording is left out: OpenAI refuses the whole call for one of 1 ms
#: (``audio_too_short``) and takes one of 20 ms (2026-12-30).
SHORTEST_S = 0.05

#: Recordings in the conversation make an answer slower, by more than their tokens say:
#: with 225 s of sound an answer took about 2 s more (Codex 0.177.3, one run each way,
#: 2026-12-30). One second counts as this many input tokens, so that an
#: Asynchronous game goes on in a fresh conversation after about a minute of sound.
SECOND_AS_TOKENS = 300

#: Once a conversation holds this many seconds of sound, its recordings are taken out and
#: everything else stays (:class:`Tail`). A paused game has no fresh
#: conversation; without this its answers grew from about 8 s to about 20 s in 60 acts. An
#: Asynchronous game goes on in a fresh conversation before that.
SHED_AT_S = 90.0

#: A model call that was refused because of its sound.
REFUSED = re.compile(r"\baudio\b|invalid_?audio", re.IGNORECASE)


def ears(wav: bytes) -> list[tuple[str, bytes]]:
    """The recordings of one act, each with the words before it: the two ears of a
    stereo WAV as two mono files, no level changed, so that the difference between them
    stays. Empty when it is no 16-bit WAV or too short: that act goes on without
    sound."""
    try:
        sound = read_wav(wav)
    except MediaError:
        return []
    if sound.sample_width != 2 or sound.channels not in (1, 2):
        return []
    if sound.duration_s < SHORTEST_S:
        return []
    if sound.channels == 1:
        return [(ONE_EAR, wav)]
    both = memoryview(sound.pcm[: sound.frames * 4]).cast("h")
    rate = sound.sample_rate
    return [
        (words, make_wav(both[ear::2].tobytes(), sample_rate=rate, channels=1))
        for words, ear in ((LEFT_EAR, 0), (RIGHT_EAR, 1))
    ]


#: Said when the recordings are taken out while a script of the model still runs.
STOPPED = " The script was stopped after this act: nothing after it ran."


class Tail:
    """The newest part of a conversation: the turns that may hold recordings, with their
    items (Responses API) as the agent program reports them. It reports items that were
    put in by hand too, under no turn of these."""

    CALLS = ("function_call", "custom_tool_call")

    def __init__(self) -> None:
        self.turns: list[str] = []
        self.summed = False  # the program has put a summary in the place of its items
        self._items: list[tuple[str, dict[str, Any]]] = []
        self._answered = 0  # so many items were there when an act was last answered
        self._sent: list[tuple[str, ToolResult]] = []

    def add(self, turn: str, item: dict[str, Any]) -> None:
        self._items.append((turn, item))
        if item.get("role") == "user":
            words = [part.get("text") for part in item.get("content") or []]
            first = [n for n, (text, _) in enumerate(self._sent) if text in words[:1]]
            del self._sent[: first[0] + 1 if first else 0]

    def acted(self) -> None:
        self._answered = len(self._items)

    def sent(self, text: str, result: ToolResult) -> None:
        """A result went into the running turn as a message that begins with ``text``."""
        self._sent = [*self._sent[-7:], (text, result)]

    def not_sent(self, text: str) -> None:
        """The program did not take that message."""
        if self._sent and self._sent[-1][0] == text:
            del self._sent[-1]

    @property
    def unread(self) -> list[ToolResult]:
        """The results sent that the program has not put into the conversation: it holds
        them back while it writes a summary, and a turn that is cut off loses them."""
        return [result for _, result in self._sent]

    def silent(self, result: str) -> list[dict[str, Any]] | None:
        """This part without its recordings, the open tool call answered with ``result``.
        None: it is not one call that is open, or not a new one (one script acts twice),
        so which call the result belongs to, or what was said since, is not known."""
        ours = [(n, i) for n, (turn, i) in enumerate(self._items) if turn in self.turns]
        over = {i["call_id"] for _, i in ours if str(i.get("type")).endswith("_output")}
        calls = [
            (n, i)
            for n, i in ours
            if i.get("type") in self.CALLS and i["call_id"] not in over
        ]
        if len(calls) != 1 or calls[0][0] < self._answered:
            return None
        call = calls[0][1]
        if call.get("name") != "act":
            result += STOPPED
        # The program writes its own instructions again.
        told = [i for _, i in ours if i.get("role") != "developer"]
        answer = {"type": f"{call['type']}_output", "call_id": call["call_id"]}
        return [*map(_silent, told), {**answer, "output": result}]


def _silent(item: dict[str, Any]) -> dict[str, Any]:
    content = item.get("content")
    if item.get("type") != "message" or not isinstance(content, list):
        return item
    kept: list[Any] = []
    for part in content:
        if part.get("type") == "input_audio":
            while kept and kept[-1].get("text") in (LEFT_EAR, RIGHT_EAR, ONE_EAR):
                kept.pop()
        else:
            kept.append(part)
    return {**item, "content": kept}


def seconds(wav: bytes) -> float:
    return read_wav(wav).duration_s


def data_url(wav: bytes) -> str:
    return "data:audio/wav;base64," + base64.b64encode(wav).decode()


def refused(err: Any) -> bool:
    """Whether a failed model call says that its sound was the reason."""
    if not isinstance(err, dict):
        return False
    said = (err.get("codexErrorInfo"), err.get("message"), err.get("additionalDetails"))
    return any(REFUSED.search(str(s)) for s in said if s)
