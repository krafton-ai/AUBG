"""The model's own notes in AUBG Harness: small text files in the game's run folder."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from aubg.harness.aubg_harness.prompt import NOTE_CHARS, NOTE_FILES

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


class Notes:
    """The ``notes`` tool. A name can never leave the folder."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder

    def call(self, args: dict[str, Any]) -> tuple[str, bool]:
        """What the tool answers, and whether that is an error."""
        try:
            return self._do(args), False
        except ValueError as err:
            return f"refused: {err}", True
        except OSError as err:
            return f"the notes could not be used: {err.strerror}", True

    def _files(self) -> list[Path]:
        if not self.folder.is_dir():
            return []
        found = (p for p in self.folder.iterdir() if NAME.fullmatch(p.name))
        return sorted(p for p in found if p.is_file())

    def _do(self, args: dict[str, Any]) -> str:
        action, name, text = args.get("action"), args.get("name"), args.get("text")
        if action == "list":
            said = [
                f"{p.name} ({len(p.read_text('utf-8'))} characters)"
                for p in self._files()
            ]
            return "\n".join(said) or "no notes yet"
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ValueError(
                "give a name of letters, digits, '.', '_' and '-' (64 at most)"
            )
        path = self.folder / name
        old = path.read_text("utf-8") if path.is_file() else None
        if action == "read":
            if old is None:
                raise ValueError(f"there is no note {name}")
            return old
        if action not in ("write", "append"):
            raise ValueError("action is one of list, read, write, append")
        if not isinstance(text, str):
            raise ValueError("write and append need text")
        new = (old or "") + text if action == "append" else text
        if len(new) > NOTE_CHARS:
            raise ValueError(
                f"a note holds at most {NOTE_CHARS} characters; this would be {len(new)}"
            )
        if old is None and len(self._files()) >= NOTE_FILES:
            raise ValueError(f"there are {NOTE_FILES} notes already")
        self.folder.mkdir(parents=True, exist_ok=True)
        tmp = self.folder / f".{name}.tmp"
        tmp.write_text(new, "utf-8")
        tmp.replace(path)
        return f"{name}: {len(new)} characters"
