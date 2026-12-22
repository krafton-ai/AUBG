"""Wire protocol identifiers."""

from __future__ import annotations

import re

WIRE_VERSION = "aubg-wire/0.1"
ACTION_SPACE = "per-step-v1"
WIRE_VERSION_HEADER = "AUBG-Wire-Version"

_WIRE_RE = re.compile(r"^aubg-wire/(\d+)\.(\d+)$")


def parse_wire_version(value: str | None) -> tuple[int, int] | None:
    """Return (major, minor) for an ``aubg-wire/X.Y`` string, else None."""
    if not value:
        return None
    m = _WIRE_RE.match(value.strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def at_least(value: str | None, minimum: str = WIRE_VERSION) -> bool:
    """True if ``value`` names a wire version at or above ``minimum``."""
    have = parse_wire_version(value)
    need = parse_wire_version(minimum)
    if have is None or need is None:
        return False
    return have >= need
