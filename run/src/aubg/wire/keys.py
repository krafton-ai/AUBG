"""Key and button names of the ``per-step-v1`` action space.

``Rules.keys`` from the server is authoritative; this module is the reference
list for wire version 0.1 and the plain-language hints used by the sample
prompt. Hints describe what a key does in the game with default controls.
"""

from __future__ import annotations

KEYS: tuple[str, ...] = (
    "Space",
    "1",
    "2",
    "3",
    "4",
    "a",
    "d",
    "e",
    "f",
    "q",
    "w",
    "s",
    "z",
    "DownArrow",
    "UpArrow",
    "LeftArrow",
    "RightArrow",
    "LeftShift",
    "RightShift",
    "LeftControl",
    "LeftAlt",
    "c",
    "x",
    "r",
    "g",
    "v",
    "Tab",
    "5",
    "0",
    "6",
    "7",
    "8",
    "9",
    "m",
    "b",
    "t",
    "GraveAccent",
    "Semicolon",
    "Apostrophe",
    "Escape",
    "Minus",
    "Equal",
    "CapsLock",
    "i",
    "h",
)

#: Names in :data:`KEYS` that a server may refuse (422 ``unknown_key``): it then
#: leaves them out of ``Rules.keys``. ``KEYS`` stays the full reference list;
#: ``Rules.keys`` is what a session accepts. Since env 13 ``GraveAccent``,
#: ``Semicolon`` and ``Apostrophe`` are ordinary keys.
REFUSED_KEYS: tuple[str, ...] = ("Escape",)

BUTTONS: tuple[str, ...] = ("0", "1", "2")
BUTTON_NAMES: dict[str, str] = {"0": "left", "1": "right", "2": "middle"}

#: Modifier keys that turn another key into an operating-system shortcut.
ALT_KEYS: frozenset[str] = frozenset({"LeftAlt", "RightAlt"})
CONTROL_KEYS: frozenset[str] = frozenset({"LeftControl", "RightControl"})

#: Key combinations the operating system acts on instead of the game: switch or
#: cycle windows, open the window menu, close the window, open the Start menu or
#: the task manager. Every name in the first four is in :data:`KEYS`, so a name
#: check alone does not stop them. A step whose held keys include one is refused
#: with 422 ``system_input``. ``(modifiers, key)``: any one modifier with the key.
SYSTEM_COMBOS: tuple[tuple[frozenset[str], str], ...] = (
    (ALT_KEYS, "Tab"),
    (ALT_KEYS, "Escape"),
    (ALT_KEYS, "Space"),
    (ALT_KEYS, "F4"),
    (CONTROL_KEYS, "Escape"),
)

#: Names of system keys (the Windows and menu keys). None is in :data:`KEYS`; a
#: step naming one is refused with 422 ``system_input``, in any letter case.
SYSTEM_KEYS: frozenset[str] = frozenset(
    {
        "LeftMeta",
        "RightMeta",
        "LeftWin",
        "RightWin",
        "LWin",
        "RWin",
        "Win",
        "Windows",
        "Meta",
        "Super",
        "Apps",
    }
)
_SYSTEM_KEYS_FOLDED = frozenset(name.casefold() for name in SYSTEM_KEYS)


def system_key(names: list[str] | tuple[str, ...]) -> str | None:
    """The first name in ``names`` that is a system key (any case), or None."""
    for name in names:
        if name.casefold() in _SYSTEM_KEYS_FOLDED:
            return name
    return None


def system_combo(names: list[str] | tuple[str, ...]) -> str | None:
    """The system combination ``names`` (one step's held keys) forms, as
    ``"LeftAlt+Tab"``, or None. Ctrl+Shift+Escape reads ``LeftControl+Escape``."""
    held = set(names)
    for modifiers, key in SYSTEM_COMBOS:
        if key in held:
            down = sorted(held & modifiers)
            if down:
                return f"{down[0]}+{key}"
    return None


KEY_HINTS: dict[str, str] = {
    "w": "move forward",
    "a": "move left",
    "s": "move back",
    "d": "move right",
    "LeftShift": "sprint (hold with a move key)",
    "LeftControl": "walk slowly (never together with Escape)",
    "Space": "jump / vault",
    "c": "crouch",
    "z": "go prone",
    "q": "lean left",
    "e": "lean right",
    "LeftAlt": "free look (hold; never together with Tab, Escape or Space)",
    "f": "interact, pick up, open doors, enter vehicles, jump out of the plane",
    "r": "reload",
    "1": "primary weapon 1",
    "2": "primary weapon 2",
    "3": "pistol",
    "4": "melee",
    "5": "throwable",
    "x": "holster weapon",
    "b": "change fire mode",
    "v": "switch first/third person view",
    "g": "throwable selection",
    "m": "map",
    "Tab": "inventory",
    "GraveAccent": "heal (consumables) wheel while held",
    "Escape": "game menu (avoid; may be refused)",
    "Semicolon": "avoid",
}

MOUSE_HINT = (
    "dx/dy are mouse counts per step; positive dx turns right, positive dy looks "
    "down; roughly 2,000 counts of dx turn the view 90 degrees."
)
