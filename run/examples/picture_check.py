"""Check, without a game, that your model gets the picture through your framework.

Used by ``docs/frameworks.md``. A framework that loses the picture gives no error: the
model plays on without seeing the game, and the game counts. So show the model four
stripes in random colors, over the same path as the frames of a game, and compare its
answer. A guess is right once in 360 times.

``ask(text, png)`` is the one function you write: it sends your model a text and a
picture and returns the text of its answer, or None when it gave none, and the call's
token counts (``token_counts``). Give its client a time limit of 90 seconds.
"""

from __future__ import annotations

import base64
import json
import queue
import random
import re
import struct
import threading
import time
import zlib
from collections.abc import Callable

COLORS = {
    "red": (255, 0, 0),
    "green": (0, 255, 0),
    "blue": (0, 0, 255),
    "yellow": (255, 255, 0),
    "white": (255, 255, 255),
    "black": (0, 0, 0),
}


def test_picture() -> tuple[bytes, list[str]]:
    """A PNG of four stripes, and their colors from left to right."""
    names = random.sample(list(COLORS), 4)
    row = b"\0" + b"".join(bytes(COLORS[name]) * 160 for name in names)

    def part(kind: bytes, data: bytes) -> bytes:
        crc = struct.pack(">I", zlib.crc32(kind + data))
        return struct.pack(">I", len(data)) + kind + data + crc

    size = struct.pack(">IIBBBBB", 640, 360, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + part(b"IHDR", size)
    return png + part(b"IDAT", zlib.compress(row * 360)) + part(b"IEND", b""), names


def compare(answer: str | None, names: list[str]) -> None:
    """End the program when ``answer`` does not name the stripes in their order."""
    said = re.findall(rf"\b({'|'.join(COLORS)})\b", (answer or "").lower())
    if said[:4] != names:
        raise SystemExit(
            f"your model did not see the picture: {names}. It said: {answer!r}"
        )


Ask = Callable[[str, bytes], tuple[str | None, dict]]


def token_counts(
    sent: int | None, answered: int | None, cached: int | None = None
) -> dict:
    """One call for ``CALLS`` of ``minimal_requests.py``: all input tokens, all output
    tokens and, when the provider names them, the cached ones among the input. {} when it
    gave no counts: no call has an empty input."""
    if not sent:
        return {}
    counts = {"input_tokens": sent, "output_tokens": answered}
    counts["cached_input_tokens"] = cached
    return {name: n for name, n in counts.items() if n is not None}


ANSWER_S = 95  # a decision lasts 110 s
GIVE_UP_S = 240  # so long, and three calls, must fail before the program stops
WORK: list[queue.Queue] = []  # the calls for the thread that asks


def _work(calls: queue.Queue) -> None:
    while (call := calls.get()) is not None:
        ask, text, png, answer = call
        try:
            answer.put((ask(text, png), None))
        except BaseException as err:  # a SystemExit too: nobody waits for a dead thread
            answer.put((None, err))


def in_time(ask: Ask, text: str, png: bytes) -> tuple[str | None, dict]:
    """``ask`` with a limit for the whole call. The time limit of a model client is often
    one for the silence between two pieces of an answer, so a provider that sends blank
    lines while it works never meets it. One thread asks every time, since a client can
    belong to it; a thread that is late is left behind."""
    if not WORK:
        WORK.append(queue.Queue())
        threading.Thread(target=_work, args=(WORK[0],), daemon=True).start()
    answer: queue.Queue = queue.Queue()
    WORK[0].put((ask, text, png, answer))
    left = ANSWER_S
    while True:
        try:
            said, err = answer.get(timeout=min(0.5, left))
            break
        except queue.Empty:  # short waits: Windows hears Ctrl-C only between them
            left -= 0.5
        if left <= 0:
            WORK.pop().put(None)
            raise TimeoutError(f"no whole answer within {ANSWER_S} seconds")
    if err is not None:
        raise err
    return said


def check_picture(ask: Ask) -> None:
    """Ask the model about a test picture. This uses no game."""
    png, names = test_picture()
    question = "Name the colors of the four stripes from left to right."
    compare(in_time(ask, question, png)[0], names)


FAILED: list[float] = []  # when the failed calls in a row were


def ask_for_act(
    ask: Ask, png: bytes, rules: dict, refused: str, calls: list[dict]
) -> tuple[str, list[dict]]:
    """``decide`` of ``minimal_requests.py`` with ``ask``. The words are a start: say
    here how your agent plays.

    A decision lasts ``rules["decision_budget_s"]`` (110 s), and too many missed ones in a
    row end the game. So a call that fails is no answer, and the next picture is asked
    for, after a wait that grows to a minute, as a rate limit needs. The program stops
    when the provider refuses the key (401), or when no call worked for ``GIVE_UP_S``: a
    Synchronous game waits about 25 minutes for it. A 403 can be a filter's word about
    one picture, so it is a failed call like others."""
    try:
        answer, counts = in_time(
            ask,
            "You play this game. The picture is the current frame. Rules: "
            + json.dumps(rules)
            + (f" Your last act was refused: {refused}." if refused else "")
            + ' Answer with JSON only, such as {"reasoning": "what you see and why you'
            ' act", "chunk": [{"keys": ["w"], "repeat": 20}]}',
            png,
        )
    except BaseException as err:
        calls.append({})  # the provider may bill it, and nobody knows its tokens
        if not isinstance(err, Exception):
            raise  # Ctrl-C
        FAILED.append(time.monotonic())
        print(f"model call failed: {type(err).__name__}: {str(err)[:300]}")
        refused_key = getattr(err, "status_code", None) == 401
        lasted = FAILED[-1] - FAILED[0]
        if refused_key or (len(FAILED) >= 3 and lasted >= GIVE_UP_S):
            raise SystemExit(
                f"your model gives no answer (failed calls: {len(FAILED)}). The game is "
                "still open: "
                "repair the cause and start this program again in this folder within "
                "about 20 minutes"
            ) from err
        time.sleep(min(60, 5 * 2 ** (len(FAILED) - 1)))
        return "", []
    FAILED.clear()
    calls.append(counts)
    answer = answer or ""  # a model can end without a text
    try:
        act = json.loads(answer[answer.index("{") : answer.rindex("}") + 1])
        return str(act["reasoning"]), act["chunk"]
    except (ValueError, KeyError, TypeError):
        return "", []  # the server refuses it, and your model is told why


def data_url(png: bytes) -> str:
    """The picture as Chat Completions and most frameworks take it."""
    return "data:image/png;base64," + base64.b64encode(png).decode()
