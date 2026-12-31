"""Local checks and fix-ups of an act against the session's ``Rules``.

:func:`prepare_act` mirrors the server's refusals so a harness can catch them
before spending a round trip, and can split a mouse turn that exceeds the
per-step caps over more steps instead of failing.
"""

from __future__ import annotations

from typing import Any

from aubg.wire.keys import system_combo, system_key
from aubg.wire.models import (
    OPTIONAL_ACT_FIELDS,
    ActRequest,
    ErrorCode,
    Rules,
    StepInput,
)

TRUNCATION_MARK = " [truncated]"


class ActValidationError(ValueError):
    """An act the server would refuse. ``code`` is the wire ``ErrorCode``."""

    def __init__(self, code: ErrorCode, detail: str) -> None:
        super().__init__(f"{code.value}: {detail}")
        self.code = code
        self.detail = detail


def utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def whole_text(value: Any) -> Any:
    """``value`` (a text, or JSON data) with U+FFFD for each half of a character. JSON
    may name half an emoji (``\\ud83d``), and no UTF-8 text can hold one: neither an
    act nor the next model call could be sent with it."""
    if isinstance(value, str):
        # The two halves of one character, written one by one, are the character.
        return value.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    if isinstance(value, dict):
        return {whole_text(k): whole_text(v) for k, v in value.items()}
    if isinstance(value, list):
        return [whole_text(v) for v in value]
    return value


def truncate_utf8(text: str, max_bytes: int, mark: str = TRUNCATION_MARK) -> str:
    """Cut ``text`` to at most ``max_bytes`` UTF-8 bytes, ending with ``mark``."""
    text = whole_text(text)
    if utf8_len(text) <= max_bytes:
        return text
    budget = max(0, max_bytes - utf8_len(mark))
    cut = text.encode("utf-8")[:budget].decode("utf-8", errors="ignore")
    return cut + mark


def chunk_steps(chunk: list[StepInput]) -> int:
    return sum(e.repeat for e in chunk)


def _check_reasoning(req: ActRequest, rules: Rules) -> None:
    # The reasoning is the participant's to give or not (env 3): only its size.
    limit = rules.reasoning_max_bytes
    if utf8_len(req.reasoning) > limit:
        raise ActValidationError(
            ErrorCode.reasoning_too_long, f"reasoning is over {limit} UTF-8 bytes"
        )
    if (
        req.reasoning_compacted is not None
        and utf8_len(req.reasoning_compacted) > limit
    ):
        raise ActValidationError(
            ErrorCode.reasoning_too_long,
            f"reasoning_compacted is over {limit} UTF-8 bytes",
        )


#: What the server does with an act that has a system key or shortcut. A model reads it.
_SYSTEM_RULE = (
    "so this act was not sent. The server ends the game as security_violation and "
    "revokes the key at the second such act that it receives"
)


def _check_system_key(i: int, e: StepInput) -> None:
    named = system_key(e.keys)
    if named is not None:
        raise ActValidationError(
            ErrorCode.system_input,
            f"chunk[{i}]: {named!r} is a system key, {_SYSTEM_RULE}",
        )


def _check_system_combo(i: int, e: StepInput) -> None:
    combo = system_combo(e.keys)
    if combo is not None:
        raise ActValidationError(
            ErrorCode.system_input,
            f"chunk[{i}]: {combo} is a system shortcut, {_SYSTEM_RULE}",
        )


def check_system_input(chunk: list[StepInput]) -> None:
    """Raise when a step names a system key or holds a system shortcut. The one
    check of :func:`prepare_act` that needs no ``Rules``: the server counts each
    arrival of such an act, so it must never be sent, and never sent twice."""
    for i, e in enumerate(chunk):
        _check_system_key(i, e)
        _check_system_combo(i, e)


def _check_entry(i: int, e: StepInput, rules: Rules) -> None:
    _check_system_key(i, e)
    allowed = set(rules.keys)
    for k in e.keys:
        if k not in allowed:
            raise ActValidationError(
                ErrorCode.unknown_key,
                f"chunk[{i}]: key {k!r} is not in rules.keys (names are case-sensitive)",
            )
    if len(set(e.keys)) != len(e.keys):
        raise ActValidationError(
            ErrorCode.duplicate_input, f"chunk[{i}]: a key is named twice"
        )
    _check_system_combo(i, e)
    buttons = set(rules.buttons)
    for b in e.buttons:
        if b not in buttons:
            raise ActValidationError(
                ErrorCode.unknown_key,
                f"chunk[{i}]: button {b!r} is not in rules.buttons",
            )
    if len(set(e.buttons)) != len(e.buttons):
        raise ActValidationError(
            ErrorCode.duplicate_input, f"chunk[{i}]: a button is named twice"
        )


def _ceil_div(a: int, b: int) -> int:
    return -(-a // b)


def _spread(total: int, n: int) -> list[int]:
    """Split integer ``total`` into ``n`` near-equal integers with the same sign."""
    sign = -1 if total < 0 else 1
    q, r = divmod(abs(total), n)
    return [sign * (q + (1 if i < r else 0)) for i in range(n)]


def split_entry(e: StepInput, max_dx: int, max_dy: int) -> list[StepInput]:
    """Spread an over-cap mouse movement over more steps.

    The total movement (``dx * repeat``, ``dy * repeat``) is kept. Keys, buttons
    and scroll stay held for the original ``repeat`` steps only; the extra steps
    carry movement alone. Returns ``[e]`` when the entry is within the caps.
    """
    if abs(e.dx) <= max_dx and abs(e.dy) <= max_dy:
        return [e]
    tx, ty = e.dx * e.repeat, e.dy * e.repeat
    n = max(e.repeat, _ceil_div(abs(tx), max_dx), _ceil_div(abs(ty), max_dy))
    xs, ys = _spread(tx, n), _spread(ty, n)
    steps: list[dict[str, Any]] = []
    for i in range(n):
        held = i < e.repeat
        steps.append(
            {
                "keys": list(e.keys) if held else [],
                "buttons": list(e.buttons) if held else [],
                "dx": xs[i],
                "dy": ys[i],
                "scroll": e.scroll if held else 0,
            }
        )
    out: list[StepInput] = []
    for s in steps:
        if out and out[-1].model_dump(exclude={"repeat"}) == s:
            out[-1] = out[-1].model_copy(update={"repeat": out[-1].repeat + 1})
        else:
            out.append(StepInput(**s, repeat=1))
    return out


def prepare_act(
    req: ActRequest,
    rules: Rules,
    *,
    split_mouse: bool = True,
    pad_to_min: bool = False,
) -> ActRequest:
    """Return a copy of ``req`` that the server should accept, or raise.

    * drops optional fields the server does not list in
      ``rules.optional_act_fields``;
    * replaces half an emoji in the reasoning (``whole_text``);
    * checks reasoning (byte limit only; it may be empty), key and button names, duplicates,
      and system keys and shortcuts (``aubg.wire.keys.SYSTEM_COMBOS``);
    * splits over-cap mouse movement across steps (``split_mouse``), else raises
      ``mouse_cap``;
    * checks the total step count is within ``rules.steps_per_act``; with
      ``pad_to_min`` a short act gets a trailing no-input entry instead.
    """
    announced = set(rules.optional_act_fields)
    update: dict[str, Any] = {
        name: None for name in OPTIONAL_ACT_FIELDS if name not in announced
    }
    for name in ("reasoning", "reasoning_compacted"):
        update.setdefault(name, whole_text(getattr(req, name)))
    req = req.model_copy(update=update)
    _check_reasoning(req, rules)

    chunk: list[StepInput] = []
    for i, e in enumerate(req.chunk):
        _check_entry(i, e, rules)
        over = abs(e.dx) > rules.max_dx_per_step or abs(e.dy) > rules.max_dy_per_step
        if over and not split_mouse:
            raise ActValidationError(
                ErrorCode.mouse_cap,
                f"chunk[{i}]: |dx| must be <= {rules.max_dx_per_step} and |dy| <= "
                f"{rules.max_dy_per_step} per step",
            )
        chunk.extend(split_entry(e, rules.max_dx_per_step, rules.max_dy_per_step))

    lo, hi = rules.steps_per_act
    total = chunk_steps(chunk)
    if total < lo and pad_to_min:
        chunk.append(StepInput(repeat=lo - total))
        total = lo
    if not lo <= total <= hi:
        raise ActValidationError(
            ErrorCode.steps_out_of_range,
            f"the act lasts {total} steps; the sum of repeat must be {lo}..{hi}",
        )
    if not 1 <= len(chunk) <= 200:
        raise ActValidationError(
            ErrorCode.bad_chunk, f"chunk has {len(chunk)} entries; 1..200 allowed"
        )
    return req.model_copy(update={"chunk": chunk})


def neutral_act(
    obs_id: str, rules: Rules, reasoning: str = "no decision in time; no input"
) -> ActRequest:
    """The shortest no-input act (used as a harness fallback)."""
    return ActRequest(
        obs_id=obs_id,
        reasoning=reasoning,
        chunk=[StepInput(repeat=rules.steps_per_act[0])],
    )


def chunk_json_schema(rules: Rules) -> dict[str, Any]:
    """JSON Schema of a ``chunk`` array for this session's rules."""
    lo, hi = rules.steps_per_act
    return {
        "type": "array",
        "minItems": 1,
        "maxItems": 200,
        "description": f"Steps of {rules.step_nominal_s * 1000:.0f} ms; the sum of "
        f"repeat must be {lo}..{hi}.",
        "items": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "keys": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(rules.keys)},
                    "uniqueItems": True,
                },
                "buttons": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(rules.buttons)},
                    "uniqueItems": True,
                },
                "dx": {
                    "type": "integer",
                    "minimum": -rules.max_dx_per_step,
                    "maximum": rules.max_dx_per_step,
                },
                "dy": {
                    "type": "integer",
                    "minimum": -rules.max_dy_per_step,
                    "maximum": rules.max_dy_per_step,
                },
                "scroll": {"type": "integer", "enum": [-1, 0, 1]},
                "repeat": {"type": "integer", "minimum": 1, "maximum": hi},
            },
        },
    }
