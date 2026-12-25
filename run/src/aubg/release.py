"""Whether a newer client is out, from the ``client_latest`` of ``GET /me``.

It only informs: the server refuses no client by its version, and nothing is asked of
or sent to any other address.
"""

from __future__ import annotations

import re

from aubg import __version__

__all__ = ["CHANGES", "HOW_TO_UPDATE", "newer_client"]

#: What each release changed, in the public repository. Without ``https://``: the lines
#: of ``aubg play`` leave every URL out (``aubg.progress``).
CHANGES = "github.com/krafton-ai/AUBG/blob/main/CHANGELOG.md"

#: The README's "Updating", in short.
HOW_TO_UPDATE = (
    "With an editable install, run git pull and then the pip install line again. If you "
    "installed from a git URL, run the same line again with --upgrade; a release named in "
    "it (@v...) must be the new one."
)

_RELEASE = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,6}){1,3}")


def _release(value: str | None) -> tuple[int, ...] | None:
    """``0.1.3`` as numbers; None for anything else, such as a development version."""
    if not value or not _RELEASE.fullmatch(value):
        return None
    parts = [int(part) for part in value.split(".")]
    return tuple(parts + [0] * (4 - len(parts)))


def newer_client(latest: str | None, ours: str = __version__) -> str | None:
    """One line that names both versions when *latest* is newer than *ours*. None when
    it is not, when the server does not say, and when one of them cannot be read."""
    theirs, mine = _release(latest), _release(ours)
    if theirs is None or mine is None or theirs <= mine:
        return None
    return f"aubg {latest} is out; you have {ours}. What changed: {CHANGES}"
