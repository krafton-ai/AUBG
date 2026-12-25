"""The sample harness's notes file: the model's only memory between decisions.

The model may return a ``notes`` field; it replaces the whole file. The text is
capped so the prompt stays small.
"""

from __future__ import annotations

from pathlib import Path

from aubg.act import truncate_utf8

DEFAULT_MAX_BYTES = 4096


class NotesFile:
    def __init__(self, path: str | Path, *, max_bytes: int = DEFAULT_MAX_BYTES) -> None:
        self.path = Path(path)
        self.max_bytes = max_bytes
        #: The notes a full disk did not take: the model still gets them.
        self._unwritten: str | None = None

    def read(self) -> str:
        if self._unwritten is not None:
            return self._unwritten
        try:
            return self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""

    def write(self, text: str) -> str:
        text = truncate_utf8(text.strip(), self.max_bytes)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(text + ("\n" if text else ""), encoding="utf-8")
            self._unwritten = None
        except OSError:
            self._unwritten = text
        return text

    def update(self, new_text: str | None) -> bool:
        """Replace the notes when ``new_text`` is given; return True if changed."""
        if new_text is None:
            return False
        before = self.read().strip()
        after = self.write(new_text)
        return after != before
