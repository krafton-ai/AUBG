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
        stream.json            realtime: the losses of the stream, and how long the
                               agent was without it (:mod:`aubg.stream_record`)
        timing.json            the anchor of the per-act ``timing`` stamps
        usage.jsonl            one line per act with model usage
        last_reply.json        the latest act reply
        result.json            the result; an empty answer never replaces one with numbers
        declared.json          the model, harness and effort the start declared
        play.lock              held by the ``aubg play`` that has the game
        notes.txt              the sample harness's notes file

``AUBG_RUNS_DIR`` overrides the root.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from aubg import __version__
from aubg.api import AubgError
from aubg.network import env_setting
from aubg.progress import report
from aubg.wire.models import ActReply, Result

DEFAULT_ROOT = "aubg-runs"
#: The folder ``aubg play --detach`` keeps its log files in, beside the run folders.
PLAY_LOGS = "play-logs"
#: The lock file in a run folder, held by the ``aubg play`` that plays the game.
PLAY_LOCK = "play.lock"
#: The sound of an Asynchronous game's stream, unpacked.
AUDIO = "audio/stream.s16le"
#: A game's result, as the server gave it.
RESULT = "result.json"
#: What a start declared, for the game's summary (:func:`note_declared`).
DECLARED = "declared.json"
_SAFE = re.compile(r"[^A-Za-z0-9._-]+")
#: File suffix of a streamed video frame, by ``RealtimeRules.video_codec``.
FRAME_SUFFIX = {"jpeg": ".jpg", "h264": ".h264"}
_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png")
#: How long a start answered "your game machine is starting" keeps its client token
#: for the next start (the server keeps the waking machine for it about 15 min).
PENDING_START_S = 15 * 60.0
#: Windows refuses to replace a file while another program (``aubg watch``, a virus
#: scanner) reads it. The replace is tried again for a fifth of a second; then the
#: file is written in place, which a reader allows.
REPLACE_TRIES = 11
REPLACE_WAIT_S = 0.02
#: A folder and a file in it as long as a game's: a session id has 21 characters, and
#: the longest names in ``obs`` and ``frames`` have under 32. No session id has a dot.
TRIED_FOLDER = ".aubg-folder-"  # and 8 characters of tempfile's own
TRIED_FILE = "frames", "f" * 32


def runs_root(root: str | Path | None = None) -> Path:
    if root is not None:
        return Path(root)
    return Path(env_setting("AUBG_RUNS_DIR") or DEFAULT_ROOT)


def _shown_whole(text: str) -> bool:
    """Whether stderr, where the commands are printed, can show every sign of *text*."""
    try:
        text.encode(getattr(sys.stderr, "encoding", None) or "utf-8")
    except UnicodeEncodeError:
        return False
    return True


def folder_option(root: str | Path | None) -> str:
    """``--runs-dir`` with the whole path of *root*, for a command that must find these
    files from any folder. Quoted for the shell of this system."""
    path = str(runs_root(root).absolute())
    if os.name != "nt" and not _shown_whole(path):
        # In ASCII, as the bytes the shell puts back together.
        path = "".join(
            chr(b) if 32 <= b < 127 and b not in b"\\'" else f"\\{b:03o}"
            for b in os.fsencode(path)
        )
        return f"--runs-dir $'{path}'"
    quoted = subprocess.list2cmdline([path]) if os.name == "nt" else shlex.quote(path)
    return f"--runs-dir {quoted}"


def local_name(ref: str, fallback: str = "file") -> str:
    """A safe local file name for a server file reference."""
    path = urlparse(ref).path or ref
    base = path.rstrip("/").rsplit("/", 1)[-1]
    name = _SAFE.sub("_", base).strip("._")
    return name[:120] or fallback


def check_writable(
    root: str | Path | None, so_far: str = "no game was asked for"
) -> None:
    """Raise ``OSError`` when the runs folder cannot be written: asked before a game
    is requested or resumed, since a started game counts even when nothing can be kept
    of it. ``so_far`` says in the error what became of the game."""
    base = runs_root(root)
    try:
        base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=base):
            pass
        too_long = _too_long(base)
    except OSError as err:
        raise OSError(
            f"cannot write to {base} ({err.strerror or err}); {so_far}. "
            "Use a folder you can write to: --runs-dir DIR or AUBG_RUNS_DIR"
        ) from err
    if too_long:
        raise OSError(
            f"cannot use {base}: its path is too long for the files of a game "
            f"({len(str(base.absolute()))} characters); {so_far}. "
            "Use a folder with a shorter path: --runs-dir DIR or AUBG_RUNS_DIR"
        )


def _too_long(base: Path) -> bool:
    """Whether this system refuses the path of a game's files in ``base``, though it
    takes the folder's own: Windows ends a path at 259 characters, unless it was set to
    take long ones. Tried, not counted, so the system says it."""
    tried = file = None
    try:
        tried = Path(tempfile.mkdtemp(dir=base, prefix=TRIED_FOLDER))
        file = tried.joinpath(*TRIED_FILE)
        file.parent.mkdir()
        file.touch()
    except OSError as err:  # Windows says "not found" to a path that is too long
        if err.errno in (errno.ENAMETOOLONG, errno.ENOENT):
            return True
        raise
    finally:
        # A virus scanner may hold the new file for a moment: an empty folder that stays
        # is no reason to refuse the game.
        if tried is not None and file is not None:
            for remove in (file.unlink, file.parent.rmdir, tried.rmdir):
                with contextlib.suppress(OSError):
                    remove()
    return False


def _beside(p: Path) -> tuple[Path, Path]:
    """Where the content of ``p`` waits until ``p`` holds it, and where it stays when
    Windows refuses ``p``."""
    return p.with_name(f".{p.name}.tmp"), p.with_name(f"{p.stem}-new{p.suffix}")


def _private(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def has_numbers(result: Result) -> bool:
    o = result.outcome
    if o is None or not o.available:
        return False
    return o.placement is not None or o.kills is not None


class RunStore:
    def __init__(self, session_id: str, root: str | Path | None = None) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", session_id):
            raise ValueError(f"bad session id {session_id!r}")
        self.root = runs_root(root)
        self.session_id = session_id
        self.dir = self.root / session_id
        self._refused: set[Path] = set()

    # ------------------------------------------------------------------ paths

    def path(self, *parts: str) -> Path:
        p = self.dir.joinpath(*parts)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def notes_path(self) -> Path:
        return self.path("notes.txt")

    def played_here(self) -> bool:
        """Whether a command played this game with this folder: it holds the game's
        acts or its notes. A resume from another folder finds neither."""
        return any((self.dir / name).exists() for name in ("acts.jsonl", "notes.txt"))

    # ------------------------------------------------------------------ write

    def save_bytes(self, subdir: str, ref: str, data: bytes) -> Path:
        p = self.path(subdir, local_name(ref))
        p.write_bytes(data)
        return p

    def write_atomic(self, name: str, data: bytes) -> Path:
        """Write a file so a concurrent reader (``aubg watch``) never sees half. Only
        on Windows, under a reader that hardly lets go of it, it can. Where Windows
        refuses that too, the content stays under the returned other name."""
        p = self.path(name)
        tmp = _beside(p)[0]
        tmp.write_bytes(data)
        for left in reversed(range(REPLACE_TRIES)):
            try:
                os.replace(tmp, p)
                return self._written(p)
            except PermissionError:
                if sys.platform != "win32":
                    raise
                if left:
                    time.sleep(REPLACE_WAIT_S)
        try:
            p.write_bytes(data)
            whole = p.read_bytes() == data
        except PermissionError:
            whole = False
        if not whole:
            return self._keep_beside(p, tmp)
        with contextlib.suppress(PermissionError):
            tmp.unlink(missing_ok=True)
        return self._written(p)

    def _written(self, p: Path) -> Path:
        """``p`` holds its newest content: a copy kept beside it is out of date."""
        if sys.platform == "win32":
            self._refused.discard(p)
            with contextlib.suppress(PermissionError):
                _beside(p)[1].unlink(missing_ok=True)
        return p

    def _keep_beside(self, p: Path, tmp: Path) -> Path:
        """Another program holds ``p`` closed to every write: no reason to lose the
        content or to end the game. Said once, until ``p`` is written again."""
        kept = _beside(p)[1]
        try:
            os.replace(tmp, kept)
        except PermissionError:
            kept = tmp
        if p not in self._refused:
            self._refused.add(p)
            report(
                "Windows does not let this program write %s: another program holds it. "
                "Its new content is in %s.",
                p,
                kept,
            )
        return kept

    def write_json(self, name: str, obj: Any) -> Path:
        text = json.dumps(obj, indent=2, ensure_ascii=False) + "\n"
        return self.write_atomic(name, text.encode("utf-8"))

    def append_jsonl(self, name: str, record: dict[str, Any]) -> Path:
        p = self.path(name)
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        # The reasoning is in it: a new file is for this user only, as the trace is.
        with open(p, "a+b", opener=_private) as f:
            if f.seek(0, os.SEEK_END):
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":  # a line a full disk cut: it spoils no other
                    line = "\n" + line
            f.write(line.encode())
        return p

    def log_act(self, record: dict[str, Any]) -> Path:
        return self.append_jsonl("acts.jsonl", record)

    def log_usage(self, record: dict[str, Any]) -> Path:
        return self.append_jsonl("usage.jsonl", record)

    def append_bytes(self, name: str, data: bytes) -> int | None:
        """Append to a binary record; where in the file it starts."""
        with self.path(name).open("ab") as f:
            offset = f.tell()
            f.write(data)
        return offset

    def save_result(self, result: Result) -> Result | None:
        """Keep the server's *result*. When the server no longer has the numbers and
        the saved result does, nothing is written, and the answer is *result* with the
        saved numbers: its state and reason stay the server's."""
        if not has_numbers(result) and (kept := self.saved_result()) is not None:
            return result.model_copy(update={"outcome": kept.outcome})
        self.write_json(RESULT, result.model_dump(mode="json"))
        return None

    def saved_result(self) -> Result | None:
        """This game's saved result, when it has the numbers."""
        try:
            kept = Result.model_validate_json((self.dir / RESULT).read_bytes())
        except (OSError, ValueError):
            return None
        return (
            kept if kept.session_id == self.session_id and has_numbers(kept) else None
        )

    def save_last_reply(self, reply: ActReply) -> Path:
        return self.write_json("last_reply.json", reply.model_dump(mode="json"))

    def load_last_reply(self) -> ActReply | None:
        """The newest whole one: on Windows a stop in the middle of a write in place
        leaves half a file, with the whole content beside it. An older one is not
        opened, since another program may still hold it."""
        p = self.dir / "last_reply.json"
        found: list[tuple[float, Path]] = []
        for f in (p, *_beside(p)):
            with contextlib.suppress(FileNotFoundError):
                found.append((f.stat().st_mtime, f))
        broken: ValueError | None = None
        for _, f in sorted(found, key=lambda one: one[0], reverse=True):
            try:
                return ActReply.model_validate_json(f.read_bytes())
            except FileNotFoundError:
                continue
            except ValueError as err:
                broken = broken or err
        if broken is not None:
            raise broken
        return None

    def read_jsonl(self, name: str) -> list[dict[str, Any]]:
        p = self.dir / name
        if not p.exists():
            return []
        out = []
        for line in p.read_text("utf-8", errors="replace").splitlines():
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


# --------------------------------------------------------------- one play a game


@contextlib.contextmanager
def play_lock(run: RunStore) -> Iterator[None]:
    """Hold *run* for one ``aubg play``, until the block or the process ends. Raises
    :class:`AubgError` while another one on this computer has it: both would pay for
    model calls, and the acts of one would be late for the other's frames. A folder
    that takes no lock stops no game."""
    try:
        fd = os.open(run.path(PLAY_LOCK), os.O_RDWR | os.O_CREAT, 0o666)
    except OSError:
        yield
        return
    try:
        try:
            if sys.platform == "win32":
                from aubg.adapters.windows import lock

                lock(fd)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as err:
            if err.errno in (errno.EAGAIN, errno.EACCES, errno.EDEADLK):
                raise _already_playing(run.session_id, os.read(fd, 20)) from None
        else:
            with contextlib.suppress(OSError):  # a full disk: held all the same
                os.ftruncate(fd, 0)
                os.write(fd, str(os.getpid()).encode())
        yield
    finally:
        os.close(fd)


def _already_playing(sid: str, owner: bytes) -> AubgError:
    pid = owner.decode("ascii", "ignore").strip()
    who, stop = "Another aubg play", "Stop it first"
    if pid.isdigit():
        who += f" (process {pid})"
        stop += f" ({stop_command(int(pid))})"
    return AubgError(
        0,
        "already_playing",
        f"{who} on this computer plays game {sid} already, so this one did not start. "
        f"{stop} if you want to go on with this command.",
    )


def stop_command(pid: int) -> str:
    """How to stop a process in this system's own shell."""
    return f"taskkill /F /PID {pid}" if sys.platform == "win32" else f"kill {pid}"


# ----------------------------------------------------------------- what was declared


def note_declared(
    session_id: str,
    model: str | None,
    root: str | Path | None = None,
    *,
    harness: str | None = None,
    reasoning_budget: str | None = None,
    style: str | None = None,
    plays: str | None = None,
) -> None:
    """Keep the model a start declared, for ``aubg result --all``, with a *harness* the
    names for :func:`declared_names`, and from ``aubg play`` its ``--harness-style`` as
    *style* and the harness's name and version as *plays*, for :func:`declared`.
    A game keeps the names of its first start: a later one that only comes back to it
    changes nothing on the server. The game has started: a folder that cannot be written
    changes nothing."""
    if not model or declared(RunStore(session_id, root), "model"):
        return
    names = {
        "model": model,
        "harness": harness,
        "reasoning_budget": reasoning_budget,
        "style": style,
        "plays": plays,
        "client": __version__ if plays else None,
    }
    record = json.dumps({k: v for k, v in names.items() if v}) + "\n"
    with contextlib.suppress(OSError):
        RunStore(session_id, root).write_atomic(DECLARED, record.encode())


def declared(run: RunStore, key: str) -> str | None:
    """What :func:`note_declared` kept as *key*; None when this folder does not say it:
    an older client's game, or one started elsewhere."""
    try:
        value = json.loads((run.dir / DECLARED).read_text("utf-8"))[key]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return value if isinstance(value, str) and value else None


def style_option(style: str | None) -> str:
    """The option that names this ``--harness-style``; empty for the default one."""
    return f"--harness-style {style}" if style not in (None, "zero-shot") else ""


def declared_model(run: RunStore) -> str | None:
    return declared(run, "model")


def entry_name(name: str) -> str:
    """*name* as the leaderboard compares it: case and spacing do not count."""
    return " ".join(unicodedata.normalize("NFKC", name).split()).casefold()


def declared_names(root: str | Path | None = None) -> list[dict[str, str]]:
    """The ``model``, ``harness`` and, where one was given, ``reasoning_budget`` that
    each start in this runs directory declared, newest first. A game whose record has
    no harness (an older one, or ``aubg play``) is left out."""
    found: list[tuple[float, dict[str, str]]] = []
    for path in runs_root(root).glob(f"*/{DECLARED}"):
        try:
            record = json.loads(path.read_text("utf-8"))
            names = {
                k: record[k]
                for k in ("model", "harness", "reasoning_budget")
                if record.get(k)
            }
            written = path.stat().st_mtime
        except (OSError, ValueError, AttributeError):
            continue
        if {"model", "harness"} <= names.keys() and all(
            isinstance(v, str) for v in names.values()
        ):
            found.append((written, names))
    return [names for _, names in sorted(found, key=lambda f: f[0], reverse=True)]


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
