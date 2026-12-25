"""Private per-game evidence. Only identifiers and digests leave the client."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aubg.public_names import public_model

SCHEMA = "aubg-session-receipt/1"
_BIN = {
    "codex": "_codex",
    "codex-lean": "_codex",
    "claude-code": "_claude",
    "antigravity": "_agy",
}
# A launcher may supply the path and version it actually checked for this run.
checked_cli: ContextVar[tuple[str, str] | None] = ContextVar(
    "checked_cli", default=None
)


def client_tree_sha256(pkg_dir: Path) -> str:
    """Hash Python files by UTF-8 path, including the package directory name."""
    files = {
        p.relative_to(pkg_dir.parent).as_posix(): p
        for p in pkg_dir.rglob("*.py")
        if "__pycache__" not in p.parts
    }
    digest = hashlib.sha256()
    for rel in sorted(files, key=str.encode):
        sha = hashlib.sha256(files[rel].read_bytes()).hexdigest()
        digest.update(f"{rel}\0{sha}\n".encode())
    return digest.hexdigest()


def _cli(adapter: Any) -> tuple[str | None, str | None]:
    attr = _BIN.get(adapter.name)
    command = getattr(adapter, attr, None) if attr else None
    if not command:
        return None, None
    path = shutil.which(command)
    checked = checked_cli.get()
    release = getattr(adapter, "cli_release", None)
    if checked and path == checked[0]:
        release = checked[1]
    if not path:
        return release, None
    try:
        with open(path, "rb") as stream:
            return release, hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError:
        return release, None


def _accepted(adapter: Any) -> tuple[str | None, str | None]:
    """Acknowledgements, never defaults or command-line arguments."""
    if adapter.name in ("codex", "codex-lean"):
        if getattr(adapter, "turn_start_refused", False):
            return None, "turn refused"
        efforts = set(getattr(adapter, "accepted_efforts", {}))
    elif adapter.name == "antigravity":
        if getattr(adapter, "selection_refused", False):
            return None, "selection refused"
        selections = getattr(adapter, "selections", ())
        if len(selections) != getattr(adapter, "sessions_started", 0):
            return None, "incomplete selection acknowledgements"
        efforts = {effort for _, effort in selections}
    else:
        return None, "effort acceptance not reported"
    if len(efforts) > 1:
        return None, "mixed effort acknowledgements"
    if not efforts or None in efforts:
        return None, "no effort acknowledgement"
    return efforts.pop(), None


@dataclass
class Launch:
    adapter: str
    model: str
    effort: str | None
    release: str | None
    sha256: str | None
    tree: str | None
    mode: str | None
    suffix: str | None
    session_id: str | None = None

    @classmethod
    def capture(cls, adapter: Any, switch: str) -> Launch:
        """Measure before play, while the selected executable is still in place."""
        release, sha = _cli(adapter)
        try:
            tree = client_tree_sha256(Path(__file__).resolve().parent)
        except OSError:
            tree = None
        wrapper = getattr(adapter, "harness_wrapper", "")
        base = getattr(type(adapter), "harness_wrapper", "")
        suffix = (
            wrapper.removeprefix(base) if base and wrapper.startswith(base) else None
        )
        return cls(
            adapter.name,
            adapter.model,
            getattr(adapter, "effort", None),
            release,
            sha,
            tree,
            os.environ.get(switch) or None,
            suffix,
        )

    def receipt(self, adapter: Any, track_id: str, version: str) -> dict[str, Any]:
        # Only Claude's init reports a model in use. A selection or a thread
        # default does not say which model answered a turn.
        applied = (
            getattr(adapter, "reported_model", None)
            if self.adapter == "claude-code"
            else None
        )
        if not isinstance(applied, str) or not re.fullmatch(
            r"[a-zA-Z0-9_.:/+-]{1,120}", applied
        ):
            applied = None
        accepted, reason = _accepted(adapter)
        why = [reason] if reason else []
        for value, missing in (
            (applied, "applied model not reported"),
            (self.release, "CLI release not observed"),
            (self.sha256, "CLI file not observed"),
            (self.tree, "client files unreadable"),
            (self.effort, "no effort requested"),
            (self.mode, "isolation unset"),
            (self.suffix, "no wrapper observed"),
        ):
            if value is None:
                why.append(missing)
        return {
            "schema": SCHEMA,
            "session_id": self.session_id,
            "track_id": track_id,
            "adapter": self.adapter,
            "model": {
                "requested": public_model(self.model),  # as the start declared it
                "applied": public_model(applied) if applied else None,
            },
            "cli": {"release": self.release, "sha256": self.sha256},
            "client": {"version": version, "tree_sha256": self.tree},
            "effort": {
                "requested": self.effort,
                "accepted": accepted,
                "why": ", ".join(why) or None,
            },
            "isolation": {"mode": self.mode, "wrapper_suffix": self.suffix},
        }
