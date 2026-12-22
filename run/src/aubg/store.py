"""Local run directory: ``./aubg-runs/<session_id>/``.

Layout::

    aubg-runs/
      current                  id of the last session started from this directory
      pending_start.json       a start still waiting for its game machine: its
                               client token, sent again by the next start
      <session_id>/
        obs/                   decision frames (PNG) and their sound and layouts
        frames/                act frames (contact sheets, last frames, step frames)
          latest.jpg|.h264     realtime: the latest streamed video frame
          latest.json          realtime: that frame's tick and codec
        acts.jsonl             one line per act sent (request, reply summary);
                               realtime adds one line per ack or refusal
        latency.json           realtime: the server's latest latency stats
        timing.json            the anchor of the per-act ``timing`` stamps
        usage.jsonl            one line per act with model usage
        last_reply.json        the latest act reply
        notes.txt              the sample harness's notes file

``AUBG_RUNS_DIR`` overrides the root.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from aubg.wire.models import ActReply

DEFAULT_ROOT = "aubg-runs"
_SAFE = re.compile(r"[^A-Za-z0-9._-]+")
#: File suffix of a streamed video frame, by ``RealtimeRules.video_codec``.
FRAME_SUFFIX = {"jpeg": ".jpg", "h264": ".h264"}
_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png")
#: How long a start answered "your game machine is starting" keeps its client token
#: for the next start (the server keeps the waking machine for it about 15 min).
PENDING_START_S = 15 * 60.0


def runs_root(root: str | Path | None = None) -> Path:
    if root is not None:
        return Path(root)
    return Path(os.environ.get("AUBG_RUNS_DIR") or DEFAULT_ROOT)


def local_name(ref: str, fallback: str = "file") -> str:
    """A safe local file name for a server file reference."""
    path = urlparse(ref).path or ref
    base = path.rstrip("/").rsplit("/", 1)[-1]
    name = _SAFE.sub("_", base).strip("._")
    return name[:120] or fallback


class RunStore:
    def __init__(self, session_id: str, root: str | Path | None = None) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", session_id):
            raise ValueError(f"bad session id {session_id!r}")
        self.root = runs_root(root)
        self.session_id = session_id
        self.dir = self.root / session_id

    # ------------------------------------------------------------------ paths

    def path(self, *parts: str) -> Path:
        p = self.dir.joinpath(*parts)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def notes_path(self) -> Path:
        return self.path("notes.txt")

    # ------------------------------------------------------------------ write

    def save_bytes(self, subdir: str, ref: str, data: bytes) -> Path:
        p = self.path(subdir, local_name(ref))
        p.write_bytes(data)
        return p

    def write_atomic(self, name: str, data: bytes) -> Path:
        """Write a file so a concurrent reader (``aubg watch``) never sees half."""
        p = self.path(name)
        tmp = p.with_name(f".{p.name}.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, p)
        return p

    def write_json(self, name: str, obj: Any) -> Path:
        text = json.dumps(obj, indent=2, ensure_ascii=False) + "\n"
        return self.write_atomic(name, text.encode("utf-8"))

    def append_jsonl(self, name: str, record: dict[str, Any]) -> Path:
        p = self.path(name)
        with p.open("a", encoding="utf-8") as f:
            f.write(
                json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
            )
        return p

    def log_act(self, record: dict[str, Any]) -> Path:
        return self.append_jsonl("acts.jsonl", record)

    def log_usage(self, record: dict[str, Any]) -> Path:
        return self.append_jsonl("usage.jsonl", record)

    def save_last_reply(self, reply: ActReply) -> Path:
        return self.write_json("last_reply.json", reply.model_dump(mode="json"))

    def load_last_reply(self) -> ActReply | None:
        p = self.dir / "last_reply.json"
        if not p.exists():
            return None
        return ActReply.model_validate_json(p.read_text("utf-8"))

    def read_jsonl(self, name: str) -> list[dict[str, Any]]:
        p = self.dir / name
        if not p.exists():
            return []
        out = []
        for line in p.read_text("utf-8").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue  # a line still being written
            if isinstance(rec, dict):
                out.append(rec)
        return out

    # ---------------------------------------------------------------- realtime

    def save_latest_frame(self, data: bytes, codec: str, tick: int) -> Path:
        """Keep only the newest streamed frame (``frames/latest.*``)."""
        suffix = FRAME_SUFFIX.get(codec, ".bin")
        p = self.write_atomic(f"frames/latest{suffix}", data)
        self.write_json(
            "frames/latest.json",
            {"tick": tick, "codec": codec, "file": p.name, "saved_at": time.time()},
        )
        return p

    def latest_image(self) -> Path | None:
        """The newest viewable frame: the streamed one, else the newest saved PNG
        or JPEG under ``obs/`` or ``frames/``."""
        best: tuple[float, Path] | None = None
        for sub in ("frames", "obs"):
            d = self.dir / sub
            if not d.is_dir():
                continue
            for f in d.iterdir():
                if f.suffix.lower() not in _IMAGE_SUFFIXES or f.name.startswith("."):
                    continue
                try:
                    mtime = f.stat().st_mtime
                except OSError:
                    continue
                if best is None or mtime > best[0]:
                    best = (mtime, f)
        return best[1] if best else None

    # ---------------------------------------------------------------- current

    def mark_current(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "current").write_text(self.session_id + "\n", "utf-8")


def current_session(root: str | Path | None = None) -> str | None:
    p = runs_root(root) / "current"
    if not p.exists():
        return None
    sid = p.read_text("utf-8").strip()
    return sid or None


# ------------------------------------------------------------ pending start


def pending_start_token(
    label: str, root: str | Path | None = None, *, now: float | None = None
) -> str | None:
    """The client token of this label's start that is waiting for its game machine,
    so the next start sends the same one: the server keeps the waking machine for
    that token, and a game it already created comes back."""
    p = runs_root(root) / "pending_start.json"
    try:
        data = json.loads(p.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("label") != label:
        return None
    token, at = data.get("client_token"), data.get("at")
    if not isinstance(token, str) or not isinstance(at, (int, float)):
        return None
    if (time.time() if now is None else now) - at > PENDING_START_S:
        return None
    return token


def save_pending_start(
    label: str, token: str, root: str | Path | None = None, *, now: float | None = None
) -> None:
    base = runs_root(root)
    base.mkdir(parents=True, exist_ok=True)
    at = time.time() if now is None else now
    record = {"label": label, "client_token": token, "at": at}
    (base / "pending_start.json").write_text(json.dumps(record) + "\n", "utf-8")


def clear_pending_start(root: str | Path | None = None) -> None:
    (runs_root(root) / "pending_start.json").unlink(missing_ok=True)
