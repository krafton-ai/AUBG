"""The per-game agent trace of the agent-CLI adapters (``codex``, ``codex-lean``,
``claude-code``, ``antigravity``).

Each of these adapters gives the agent a game folder of its own and deletes it
when the game ends, because it holds a copy of the participant's login; the
agent's own transcript goes with it. So the adapter keeps a short trace of its
own, read from the messages the agent sends it during the game (never by
copying the game folder): ``~/.cache/aubg/traces/<session_id>.jsonl``, one JSON
object per line. The sample harness binds the reader to its shared session
trace (see :mod:`aubg.trace`). Standalone adapter records each carry ``t`` (UTC time) and ``kind``:

* ``start``: the session, adapter, model, effort, harness version and client
  version (written again when a game is resumed);
* ``message``: text the agent wrote;
* ``tool_call``: a tool the agent called, with its ``name`` and ``arguments``;
  ``source`` is ``harness`` for the game's own tools (``act``, ``frames``) and
  ``agent`` for the agent's built-in tools (commands, file reads and writes);
* ``web_search``: a web search or page open, with what the CLI exposes of it
  (``query``, ``action``, ``results`` as titles and URLs);
* ``web_search_result``: the titles and URLs a search returned, when the CLI
  reports them after the call.

Logins, tokens and keys are never written. Every value is screened for the
shape of a credential (cloud, model and AUBG keys, bearer, basic and OAuth
tokens, credentials in a URL, ``*_TOKEN`` and ``*_KEY`` names, passwords, login
file names) and a field that matches is left out; the record then lists the
dropped fields' paths in ``dropped`` (a key that itself looks like a credential
is listed as ``<redacted>``).
Long text is cut to :data:`MAX_TEXT` characters.

The trace is on by default. ``aubg play --no-trace`` or ``AUBG_TRACE=off``
turns it off. Trace files older than :data:`KEEP_DAYS` days are removed when
``aubg play`` starts (:func:`prune`). Nothing is uploaded: the trace stays on
the participant's machine. When the adapter runs the agent in its sandbox
(Linux with ``bwrap``), the sandbox hides the trace folder, so an agent cannot
read earlier games' traces.

The agent's whole session can be kept too, off by default: ``aubg play
--keep-harness-log`` or ``AUBG_KEEP_HARNESS_LOG=on``. The adapter then writes
every message it exchanges with the CLI (images as size and hash) to a file in
a pending folder under the trace folder, out of the agent's reach, and when the
game ends copies it, with any log the CLI itself writes in the game folder
(Antigravity's transcript), to ``~/.cache/aubg/traces/<session_id>/harness/``
(:meth:`AgentTrace.keep_harness_log`) with a manifest ``kept.json``. Nothing the
agent sees or can open changes: Claude Code still runs without session
persistence and Codex threads stay ephemeral. The message log is written only when the
sandbox hides the trace folder (bwrap, or Codex's ``--read-deny``). Files are
gzip-compressed, never cut for size; a link or a login file is never copied;
this game's login values and key become ``<redacted>``. A kept game's folder and
trace are never pruned by the client, and the client uploads nothing.
"""

from __future__ import annotations

import gzip
import json
import os
import re
import secrets
import shutil
import stat
import sys
import threading
import time
from collections.abc import Callable, Collection, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aubg import __version__
from aubg.network import env_setting, proxy_secrets

#: The trace folder; one file per game, named after its session.
TRACE_DIR = Path("~/.cache/aubg/traces").expanduser()
#: The environment variable that turns the trace off (``off``, ``0``, ``false``,
#: ``no``) when ``--trace`` / ``--no-trace`` is not given.
TRACE_ENV = "AUBG_TRACE"
#: Trace files older than this are removed when ``aubg play`` starts.
KEEP_DAYS = 30
#: Longer text is cut to this many characters.
MAX_TEXT = 4000
#: Longer lists are cut to this many items.
MAX_ITEMS = 300
#: Records kept in memory before the game's session is known.
MAX_PENDING = 1000

#: The environment variable that turns keeping the agent's own session log on
#: (``on``, ``1``, ``true``, ``yes``) when ``--keep-harness-log`` is not given.
KEEP_LOG_ENV = "AUBG_KEEP_HARNESS_LOG"
#: A pending message log older than this is a game that died before its end
#: (killed, or an adapter that failed to start): :func:`prune` removes it.
PENDING_KEEP_S = 86400
#: The adapter's message log while a kept game runs (moved under the session
#: at its end): ``<trace folder>/.pending/<random>/MESSAGE_LOG``.
PENDING_DIR = ".pending"
MESSAGE_LOG = "adapter-messages.log"
#: Login files a session log copy never takes, whatever the pattern says.
_LOGIN_NAMES = re.compile(
    r"auth\.json|\.credentials\.json|.*oauth-token.*|\.netrc|.*\.key", re.IGNORECASE
)

_OFF = ("off", "0", "false", "no")
_ON = ("on", "1", "true", "yes")
#: The session ids a trace file is named after (the run folder's own rule).
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")

#: Values shaped like a credential: the field holding one is dropped.
_SECRET_VALUE = re.compile(
    r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"  # cloud access key ids
    r"|\b(?:sk|gk)-[A-Za-z0-9_-]{16,}"  # model and gateway keys
    r"|(?<![A-Za-z0-9])(?:agk|acl|bnk)_[A-Za-z0-9_-]{6,}"  # AUBG keys, claims
    r"|\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"
    r"|\bbasic\s+[A-Za-z0-9+/]{16,}"
    r"|\b(?:authorization|cookie|set-cookie)\s*[:=]"
    r"|://[^/\s:@]+:[^/\s@]+@"  # user:password@host
    r"|\s-u\s*\S+:\S"  # curl -u user:password
    r"|\b1//[0-9A-Za-z_-]{20,}"  # OAuth refresh tokens
    r"|\w_(?:TOKEN|KEY)S?\b"  # AUBG_API_KEY, access_token, ...
    r"|passw(?:or)?d"
    r"|\bgh[opsur]_[A-Za-z0-9]{20,}"
    r"|\bglpat-[A-Za-z0-9_-]{16,}"
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,}"
    r"|\bAIza[0-9A-Za-z_-]{30,}"
    r"|\bya29\.[0-9A-Za-z_-]{10,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}"  # signed tokens
    r"|auth\.json|\.credentials\.json|oauth-token|\.netrc",  # login files
    re.IGNORECASE,
)
#: A :data:`_SECRET_VALUE` match that is only a field label (``api_key``).
_LABEL = re.compile(r"(?i)(?:\w_(?:key|token)s?|password)")
#: When a record arrived: wall clock (seconds) and monotonic (milliseconds).
_Stamp = tuple[float, int]
#: Field names that hold a credential: the field is dropped whatever it holds.
_SECRET_NAME = re.compile(
    r"token|secret|passw(?:or)?d|api_?key|_key$|^key$|authorization|cookie"
    r"|credential",
    re.IGNORECASE,
)


def enabled(flag: bool | None = None) -> bool:
    """Whether to keep the trace: ``flag`` when given, else ``AUBG_TRACE``
    (on unless it says off)."""
    if flag is not None:
        return flag
    return env_setting(TRACE_ENV).strip().lower() not in _OFF


def keep_log_enabled(flag: bool | None = None) -> bool:
    """Whether to keep the agent's own session log: ``flag`` when given, else
    ``AUBG_KEEP_HARNESS_LOG`` (off unless it says on)."""
    if flag is not None:
        return flag
    return env_setting(KEEP_LOG_ENV).strip().lower() in _ON


def _inside(path: Path, top: Path) -> bool:
    """``path`` is a regular file under ``top`` reached through no link."""
    rel = path.relative_to(top)
    cur = top
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return False
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def copy_session_log(
    sources: Sequence[tuple[Path, Sequence[str]]],
    dest: Path,
    *,
    redact: Collection[str] = (),
) -> dict[str, Any]:
    """For each ``(home, patterns)`` in ``sources``, copy the files under
    ``home`` that match ``patterns`` (``Path.glob`` patterns, relative to
    ``home``) to ``dest`` gzip-compressed (``<path>.gz``), keeping their relative
    paths, and write ``dest/kept.json`` listing what was kept (each file's
    ``bytes`` before and ``gz_bytes`` after compression) and what was skipped and
    why. A part kept earlier into ``dest`` (a resumed game) is kept: each copy is
    appended as one more gzip member, which ``gzip -d`` reads as one stream, and
    ``kept.json`` adds this part to the earlier ones (``parts``). Nothing is cut for size. Links, files reached through a link and login
    files are skipped; each value in ``redact`` becomes ``<redacted>`` in the
    copies. The manifest is returned."""
    kept: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    total = 0
    seen: set[Path] = set()
    # Login and participant values are length-filtered at collection. An
    # explicitly supplied credential must be removed even if it is shorter.
    values = sorted({v.encode() for v in redact if v}, key=len, reverse=True)
    found: list[tuple[Path, Path]] = []
    for home, patterns in sources:
        for pattern in patterns:
            try:
                found += [(home, f) for f in sorted(home.glob(pattern))]
            except (OSError, ValueError):
                continue
    for home, src in found:
        if src in seen:
            continue
        seen.add(src)
        rel = src.relative_to(home).as_posix()
        if _LOGIN_NAMES.fullmatch(src.name):
            skipped.append({"path": rel, "why": "login file"})
            continue
        if not _inside(src, home):
            skipped.append({"path": rel, "why": "link or not a regular file"})
            continue
        out = dest / f"{rel}.gz"
        out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        size = 0
        try:
            fd = os.open(src, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            wfd = os.open(
                out,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            with os.fdopen(fd, "rb") as f, os.fdopen(wfd, "wb") as raw:
                with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as w:
                    for line in f:  # a value never spans a line
                        size += len(line)
                        for v in values:
                            line = line.replace(v, b"<redacted>")
                        w.write(line)
        except OSError as exc:
            skipped.append({"path": rel, "why": f"unreadable: {exc.strerror}"})
            out.unlink(missing_ok=True)
            continue
        total += size
        kept.append({"path": rel, "bytes": size, "gz_bytes": out.stat().st_size})
    before = _read_manifest(dest / "kept.json")
    manifest = {
        **before,
        "kept": [*before.get("kept", []), *kept],
        "skipped": [*before.get("skipped", []), *skipped],
        "bytes": int(before.get("bytes", 0)) + total,
        "parts": int(before.get("parts", 0)) + 1,
    }
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    (dest / "kept.json").write_text(json.dumps(manifest, indent=1) + "\n")
    os.chmod(dest / "kept.json", 0o600)
    return manifest


def _read_manifest(path: Path) -> dict[str, Any]:
    """An earlier part's ``kept.json`` (a resumed game keeps into the same
    folder), or an empty one."""
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def prune(
    root: Path | None = None, *, keep_days: int = KEEP_DAYS, now: float | None = None
) -> int:
    """Remove trace files last written more than ``keep_days`` days ago, and
    pending message logs of games that died more than a day ago; the number
    removed. A kept game's trace (one with a ``<session_id>/`` folder beside it)
    is never removed here.
    A missing folder removes nothing."""
    folder = root or TRACE_DIR
    if not _own_folder(folder):
        return 0
    cutoff = (time.time() if now is None else now) - keep_days * 86400
    removed = 0
    try:
        files = list(folder.glob("*.jsonl"))
    except OSError:
        return 0
    for f in files:
        try:
            if f.is_symlink() or not f.is_file() or f.stat().st_mtime >= cutoff:
                continue
            if (folder / f.stem).is_dir():
                continue
            f.unlink()
            removed += 1
        except OSError:
            continue
    pending = folder / PENDING_DIR
    if _own_folder(pending) and pending.is_dir():
        stale = (time.time() if now is None else now) - PENDING_KEEP_S
        for d in pending.iterdir():
            try:
                if d.is_symlink() or not d.is_dir() or d.stat().st_mtime >= stale:
                    continue
                if any(f.stat().st_mtime >= stale for f in d.iterdir()):
                    continue
                shutil.rmtree(d)
                removed += 1
            except OSError:
                continue
    return removed


def _cut(text: str) -> str:
    if len(text) <= MAX_TEXT:
        return text
    return f"{text[:MAX_TEXT]}...[{len(text) - MAX_TEXT} more characters]"


def screen(
    value: Any,
    path: str,
    dropped: list[str],
    known: frozenset[str] = frozenset(),
    *,
    cut: bool = True,
) -> Any:
    """``value`` with every field that holds or names a credential left out
    (its path added to ``dropped``) and long text cut. ``known`` holds this
    game's own login values (:func:`login_values`): a field containing one is
    left out whatever its shape. A string that matches is returned as None, for
    the caller to drop. With cut=False scan the entire string and defer the
    length limit until after the contact mask."""
    if isinstance(value, str):
        if _SECRET_VALUE.search(value, 0, MAX_TEXT + 200 if cut else len(value)) or any(
            k in value for k in known
        ):
            dropped.append(path)
            return None
        return _cut(value) if cut else value
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            name = str(k)
            sub = f"{path}.{name}" if path else name
            # Keep field labels such as api_key, but never echo a credential
            # embedded in a key back through the list of dropped paths.
            # Every match must be a label: the first one alone may be a label
            # followed by the credential ("api_key:sk-...").
            secret = _SECRET_VALUE.search(name)
            if any(k in name for k in known) or any(
                not _LABEL.fullmatch(m[0]) for m in _SECRET_VALUE.finditer(name)
            ):
                dropped.append(f"{path}.<redacted>" if path else "<redacted>")
                continue
            if secret or _SECRET_NAME.search(name):
                dropped.append(sub)
                continue
            kept = screen(v, sub, dropped, known, cut=cut)
            if kept is None and v is not None:
                continue
            out[name] = kept
        return out
    if isinstance(value, (list, tuple)):
        items: list[Any] = []
        for i, v in enumerate(value[:MAX_ITEMS]):
            kept = screen(v, f"{path}[{i}]", dropped, known, cut=cut)
            if kept is None and v is not None:
                continue
            items.append(kept)
        if len(value) > MAX_ITEMS:
            items.append(f"...[{len(value) - MAX_ITEMS} more items]")
        return items
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return screen(str(value), path, dropped, known, cut=cut)


#: Login values shorter than this, or that are only a date and time, are not
#: matched (a login's ``token_type`` or ``auth_method`` is an ordinary word).
_MIN_SECRET = 16
_TIMESTAMP = re.compile(r"[0-9T:Z.+ -]+")


def login_values(path: Path) -> frozenset[str]:
    """The text values in a login file (JSON, or else its whole text) that a
    trace must never hold: every string of :data:`_MIN_SECRET` characters or
    more that is not a date and time. An unreadable file gives none."""
    try:
        text = path.read_text("utf-8")
    except (OSError, ValueError):
        return frozenset()
    try:
        data: Any = json.loads(text)
    except ValueError:
        data = text.strip()
    found: set[str] = set()

    def walk(o: Any) -> None:
        if isinstance(o, dict):
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
        elif isinstance(o, str):
            if len(o) >= _MIN_SECRET and not _TIMESTAMP.fullmatch(o):
                found.add(o)

    walk(data)
    return frozenset(found)


def _own_folder(folder: Path) -> bool:
    """The trace folder is used only when it is a real folder (not a link to
    somewhere else) owned by this user, or does not exist yet."""
    try:
        st = folder.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    owner = getattr(os, "getuid", None)
    return stat.S_ISDIR(st.st_mode) and (owner is None or st.st_uid == owner())


def links(obj: Any, limit: int = 20) -> list[dict[str, str]]:
    """The titles and URLs found in a search result, whatever its nesting: every
    object with a ``url`` (or ``uri``) text, with its ``title`` (or ``name``)."""
    found: list[dict[str, str]] = []

    def walk(o: Any) -> None:
        if len(found) >= limit:
            return
        if isinstance(o, dict):
            url = o.get("url") or o.get("uri")
            if isinstance(url, str) and url:
                item = {"url": url}
                title = o.get("title") or o.get("name")
                if isinstance(title, str) and title:
                    item["title"] = title
                found.append(item)
                return
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
        elif isinstance(o, str) and o[:1] in "[{":
            try:
                walk(json.loads(o))
            except ValueError:
                pass

    walk(obj)
    return found


Record = dict[str, Any]


class TraceReader:
    """Turns one message from the agent into trace records. Each adapter has
    its own; :meth:`flush` returns what a reader still holds (text in parts)."""

    def __call__(self, msg: dict[str, Any]) -> list[Record]:
        return []

    def flush(self) -> list[Record]:
        return []


def _event(record: Record) -> Record | None:
    """Only the call crosses from an agent reader. The harness logs its own tools."""
    if "stream" in record:
        return record
    if record["kind"] == "message":
        return {"stream": "model_output", "kind": "message", "text": record["text"]}
    if record["kind"] == "web_search":
        return {
            "stream": "model_output",
            "kind": "tool_call",
            "tool": "web_search",
            "arguments": {"query": record.get("query")},
        }
    if record["kind"] != "tool_call" or record.get("source") == "harness":
        return None
    name, args = record["name"], record.get("arguments")
    if name == "commandExecution" and isinstance(args, dict):
        args = {k: args[k] for k in ("command", "cwd") if k in args}
    if name == "fileChange" and isinstance(args, dict):
        args = {"changes": args.get("changes", [])}
    return {
        "stream": "model_output",
        "kind": "tool_call",
        "tool": name,
        "arguments": args,
    }


class AgentTrace:
    """One game's trace. Records seen before the game's session is known (see
    :meth:`bind`) are held in memory and written when it is. Tracing never
    stops the game: any failure turns the trace off with one line on stderr.

    One lock covers the reader's state and the file, so the reader thread
    (:meth:`observe`) and the thread ending the game (:meth:`close`) never
    interleave; a message that arrives after :meth:`close` is not traced."""

    def __init__(
        self,
        *,
        adapter: str,
        model: str,
        effort: str | None,
        reader: TraceReader,
        on: bool | None = None,
        root: Path | None = None,
        login_files: Sequence[Path] = (),
        redact: Collection[str] = (),
        clock: Callable[[], float] = time.time,
        keep_log: bool | None = None,
    ) -> None:
        self.on = enabled(on)
        #: Keep the agent's own session log (``keep_log``: None follows
        #: ``AUBG_KEEP_HARNESS_LOG``); the adapter then writes its own message
        #: log (:meth:`message_log_path`).
        self.keep_log = keep_log_enabled(keep_log)
        self.root = root or TRACE_DIR
        self._session_id: str | None = None
        self._pending_dir: Path | None = None
        #: Why there is no message log, for ``kept.json`` (None: one is kept).
        self._message_log_missing: str | None = "never opened"
        #: This part's logs were kept: an adapter closed twice has no more.
        self._log_kept = False
        self._adapter = adapter
        self._model = model
        self._effort = effort
        self._reader = reader
        self._clock = clock
        # Held records with the wall and monotonic times they arrived at.
        self._pending: list[tuple[_Stamp, Record]] = []
        self._track_id: str | None = None
        self._seq = 0
        self._fd: int | None = None
        self._lock = threading.Lock()
        #: This game's login files, re-read when they change (a refreshed
        #: login), the participant key and a proxy's password: no trace field may
        #: contain them.
        self._login_files = {Path(f): -1.0 for f in login_files}
        key = env_setting("AUBG_API_KEY")
        self._env_values = (
            frozenset([key] if len(key) >= 8 else [])
            | frozenset(redact)
            | proxy_secrets()
        )
        self._known = self._env_values

    def hide(self, files: Sequence[Path]) -> None:
        """More files whose values no trace field may contain."""
        with self._lock:
            self._login_files.update({Path(f): -1.0 for f in files})

    def _refresh_known(self) -> None:
        changed = False
        for f, seen in self._login_files.items():
            try:
                mtime = f.stat().st_mtime
            except OSError:
                mtime = -2.0
            if mtime != seen:
                self._login_files[f] = mtime
                changed = True
        if changed:
            values = set(self._env_values)
            for f in self._login_files:
                values |= login_values(f)
            self._known = frozenset(values)

    def bind(
        self,
        session_id: str,
        harness_version: str | None = None,
        *,
        track_id: str | None = None,
    ) -> None:
        """Open ``<root>/<session_id>.jsonl`` (appending when the game is
        resumed), write the ``start`` record and what was held. A session id
        the run folder would refuse turns the trace off."""
        with self._lock:
            if _SESSION_ID.fullmatch(session_id):
                self._session_id = session_id
            if not self.on or self._fd is not None:
                return
            try:
                if not _SESSION_ID.fullmatch(session_id):
                    raise ValueError(f"bad session id {session_id!r}")
                if not _own_folder(self.root):
                    raise ValueError(f"{self.root} is a link or not this user's")
                self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
                self._refresh_known()
                self._track_id = track_id
                self._fd = os.open(
                    self.root / f"{session_id}.jsonl",
                    os.O_RDWR | os.O_CREAT | os.O_APPEND
                    | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0),
                    0o600,
                )  # fmt: skip
                held, self._pending = self._pending, []
                if track_id:
                    self._seq = self._resume_seq(session_id, track_id)
                    start = {"kind": "start", "stream": "harness"}
                else:
                    start = {
                        "kind": "start",
                        "session_id": session_id,
                        "adapter": self._adapter,
                        "model": self._model,
                        "effort": self._effort,
                        "harness_version": harness_version,
                        "client_version": __version__,
                    }
                self._add(
                    [start, *(r for _, r in held)],
                    [self._stamp(), *(t for t, _ in held)],
                )
            except Exception as exc:  # noqa: BLE001 - never stop the game
                self._fail(exc)

    def _resume_seq(self, sid: str, track: str) -> int:
        """Refuse a different format or a torn tail instead of mixing rows."""
        from aubg.trace import SCHEMA

        assert self._fd is not None
        seq = 0
        with os.fdopen(os.dup(self._fd), "rb") as previous:
            for seq, line in enumerate(previous, 1):
                row = json.loads(line)
                if not line.endswith(b"\n") or (
                    row.get("schema"),
                    row.get("session_id"),
                    row.get("track_id"),
                    row.get("seq"),
                ) != (SCHEMA, sid, track, seq):
                    raise ValueError("incompatible earlier trace")
        return seq

    def emit(self, stream: str, kind: str, **fields: Any) -> None:
        """Serialize harness events and agent notifications under one lock."""
        with self._lock:
            if self.on and self._track_id and self._fd is not None:
                try:
                    self._add([{"stream": stream, "kind": kind, **fields}])
                except Exception as exc:  # noqa: BLE001 - tracing cannot stop play
                    self._fail(exc)

    def observe(self, msg: dict[str, Any]) -> None:
        """Take one message from the agent (called from the adapter's reader)."""
        with self._lock:
            if not self.on:
                return
            try:
                self._add(self._reader(msg))
            except Exception as exc:  # noqa: BLE001 - never stop the game
                self._fail(exc)

    def close(self) -> None:
        """Write what the reader still holds and close the file; later
        messages are not traced."""
        with self._lock:
            if not self.on:
                return
            try:
                self._add(self._reader.flush())
                if self._track_id:
                    self._add([{"stream": "harness", "kind": "end"}])
            except Exception as exc:  # noqa: BLE001 - never stop the game
                self._fail(exc)
            self.on = False
            if self._fd is not None:
                try:
                    os.close(self._fd)
                except OSError:
                    pass
                self._fd = None
            self._pending = []

    def fail(self, exc: Exception) -> None:
        """Turn the trace off after a caller's own trace step failed."""
        with self._lock:
            if self.on:
                self._fail(exc)

    def _stamp(self) -> _Stamp:
        return self._clock(), time.monotonic_ns() // 1_000_000

    def _add(self, records: list[Record], stamps: list[_Stamp] | None = None) -> None:
        """Write ``records`` or hold them until :meth:`bind`, each stamped with
        the time it arrived (``stamps``, else now)."""
        if not records:
            return
        self._refresh_known()
        if stamps is None:
            stamps = [self._stamp() for _ in records]
        pairs = list(zip(stamps, records, strict=True))
        if self._fd is not None:
            if self._track_id:
                pairs = [(t, e) for t, r in pairs if (e := _event(r)) is not None]
            self._write([self._line(r, t) for t, r in pairs])
            return
        room = MAX_PENDING - len(self._pending)
        self._pending.extend(pairs[: max(0, room)])

    def _line(self, record: Record, at: _Stamp) -> str:
        if self._track_id:
            from aubg.trace import SCHEMA, TraceRow, redact_trace

            row = redact_trace(
                {
                    "schema": SCHEMA,
                    "session_id": self._session_id,
                    "track_id": self._track_id,
                    "seq": self._seq + 1,
                    "t_utc": datetime.fromtimestamp(at[0], UTC).isoformat(
                        timespec="milliseconds"
                    ),
                    "t_mono_ms": at[1],
                    **record,
                },
                self._known,
            )
            TraceRow.model_validate(row, strict=True)
            self._seq += 1
            return json.dumps(row, allow_nan=False, separators=(",", ":"))
        dropped: list[str] = []
        kept = screen(record, "", dropped, self._known)
        stamp = datetime.fromtimestamp(at[0], UTC)
        out = {"t": stamp.isoformat(timespec="milliseconds"), **kept}
        if dropped:
            out["dropped"] = dropped
        # ASCII escapes: text the agent sent with a lone surrogate (half an
        # emoji cut between chunks) still writes.
        return json.dumps(out, ensure_ascii=True)

    def _write(self, lines: list[str]) -> None:
        assert self._fd is not None
        data = "".join(f"{line}\n" for line in lines).encode()
        while data:  # a short write writes the rest
            data = data[os.write(self._fd, data) :]

    def _fail(self, exc: Exception) -> None:
        """Turn the trace off (the lock is held)."""
        self.on = False
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        self._pending = []
        reason = type(exc).__name__ if self._track_id else str(exc)
        print(f"aubg: agent trace off for this game: {reason}", file=sys.stderr)

    def message_log_path(self, *, hidden: bool) -> Path | None:
        """Where the adapter writes every message it exchanges with the CLI
        while a kept game runs: a fresh private folder under the trace folder.
        ``hidden`` says the adapter's sandbox hides the trace folder from the
        agent's commands; without it the log would be a second copy of the
        game the agent could read, so none is written. None when the session
        log is not kept, not hidden, or the folder cannot be made (one line on
        stderr for the last two)."""
        if not self.keep_log:
            return None
        if not hidden:
            self._message_log_missing = (
                "not kept: the agent could read the trace folder"
            )
            print(
                "aubg: agent message log not kept: the agent's commands can read "
                f"{self.root} (no bwrap sandbox, or Codex without --read-deny)",
                file=sys.stderr,
            )
            return None
        try:
            if not _own_folder(self.root):
                raise ValueError(f"{self.root} is a link or not this user's")
            pending = self.root / PENDING_DIR
            if not _own_folder(pending):
                raise ValueError(f"{pending} is a link or not this user's")
            pending.mkdir(mode=0o700, parents=True, exist_ok=True)
            folder = pending / secrets.token_hex(8)
            folder.mkdir(mode=0o700)
            self._pending_dir = folder
            self._message_log_missing = None
            return folder / MESSAGE_LOG
        except Exception as exc:  # noqa: BLE001 - never stop the game
            self._message_log_missing = f"not kept: {exc}"
            print(f"aubg: agent message log not kept: {exc}", file=sys.stderr)
            return None

    def keep_harness_log(self, home: Path, patterns: Sequence[str] = ()) -> None:
        """At the game's end, after the adapter closed its message log and
        before it deletes the game folder ``home``: copy the message log and the
        files under ``home`` matching ``patterns`` (a log the CLI itself writes)
        to ``<root>/<session_id>/harness/`` (see :func:`copy_session_log`), then
        remove the pending folder. Does nothing unless :attr:`keep_log` is on; a
        game whose session never became known keeps nothing. Never stops the
        game."""
        if not self.keep_log or (self._log_kept and self._pending_dir is None):
            return
        pending, self._pending_dir = self._pending_dir, None
        try:
            if self._session_id is None:
                return
            if not _own_folder(self.root):
                raise ValueError(f"{self.root} is a link or not this user's")
            game = self.root / self._session_id
            if not _own_folder(game):
                raise ValueError(f"{game} is a link or not this user's")
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            game.mkdir(mode=0o700, exist_ok=True)
            with self._lock:
                self._refresh_known()
                known = self._known
            dest = game / "harness"
            if dest.is_symlink():
                raise ValueError(f"{dest} is a link")
            sources: list[tuple[Path, Sequence[str]]] = [(home, patterns)]
            if pending is not None:
                sources.insert(0, (pending, (MESSAGE_LOG,)))
            missing = self._message_log_missing
            if pending is not None and not (pending / MESSAGE_LOG).is_file():
                missing = "not kept: the adapter wrote none"
            earlier = len(_read_manifest(dest / "kept.json").get("kept", []))
            manifest = copy_session_log(sources, dest, redact=known)
            copied = any(k["path"] == MESSAGE_LOG for k in manifest["kept"][earlier:])
            if not copied and missing is None:
                missing = "not kept: the copy failed"
            label = "kept" if copied else missing
            if manifest.get("message_log", "kept") != "kept":
                label = manifest["message_log"]  # an earlier part's miss stays
            manifest = {**manifest, "message_log": label}
            (dest / "kept.json").write_text(json.dumps(manifest, indent=1) + "\n")
            self._log_kept = True
        except Exception as exc:  # noqa: BLE001 - never stop the game
            print(f"aubg: agent session log not kept: {exc}", file=sys.stderr)
        finally:
            if pending is not None:
                shutil.rmtree(pending, ignore_errors=True)


class TracedAdapter:
    """For an adapter that keeps :attr:`agent_trace`: the harness names the
    game with :meth:`bind_session` once it is known, and the trace goes to its
    file from then on."""

    agent_trace: AgentTrace

    def bind_session(self, session_id: str, harness_version: str) -> None:
        self.agent_trace.bind(session_id, harness_version)


# ------------------------------------------------------------------ readers

#: Codex items that are not tool calls (or, for ``dynamicToolCall``, that the
#: ``item/tool/call`` request already recorded).
_CODEX_SKIP = {
    "userMessage",
    "hookPrompt",
    "reasoning",
    "functionCallOutput",
    "dynamicToolCall",
    "contextCompaction",
    "enteredReviewMode",
    "exitedReviewMode",
    "plan",
    "sleep",
}
#: Fields of a Codex item that hold output, not the call.
_CODEX_OUTPUT = {
    "id",
    "type",
    "status",
    "aggregatedOutput",
    "output",
    "result",
    "contentItems",
    "durationMs",
    "processId",
    "commandActions",
}


class CodexReader(TraceReader):
    """``codex app-server`` notifications: completed items and the game's tool
    calls (``item/tool/call``)."""

    def __call__(self, msg: dict[str, Any]) -> list[Record]:
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "item/tool/call":
            return [
                {
                    "kind": "tool_call",
                    "source": "harness",
                    "name": params.get("tool"),
                    "arguments": params.get("arguments"),
                }
            ]
        if method != "item/completed":
            return []
        item = params.get("item") or {}
        kind = item.get("type")
        if kind == "agentMessage":
            text = item.get("text")
            return [{"kind": "message", "text": text}] if text else []
        if kind == "webSearch":
            rec: Record = {"kind": "web_search", "query": item.get("query")}
            if item.get("action"):
                rec["action"] = item["action"]
            found = links(item.get("results"))
            if found:
                rec["results"] = found
            return [rec]
        if kind in _CODEX_SKIP or not kind:
            return []
        args = {k: v for k, v in item.items() if k not in _CODEX_OUTPUT}
        if kind == "fileChange":  # the paths, not the diffs
            args["changes"] = [
                {"path": c.get("path"), "kind": c.get("kind")}
                for c in item.get("changes") or []
                if isinstance(c, dict)
            ]
        name = kind
        if kind == "mcpToolCall":
            name = f"{item.get('server')}/{item.get('tool')}"
            args = {"arguments": item.get("arguments")}
        return [
            {"kind": "tool_call", "source": "agent", "name": name, "arguments": args}
        ]


class _ToolAgentReader(TraceReader):
    """What the Claude Code and Antigravity readers share: the game's tools
    carry ``harness_prefix`` (the MCP server's name as the agent shows it), and
    a web search's query is kept until its results arrive."""

    def __init__(self, harness_prefix: str) -> None:
        self._prefix = harness_prefix
        self._searches: dict[str, Any] = {}  # call id -> query

    def _tool_call(self, name: str, args: Any) -> list[Record]:
        harness = name.startswith(self._prefix)
        return [
            {
                "kind": "tool_call",
                "source": "harness" if harness else "agent",
                "name": name[len(self._prefix) :] if harness else name,
                "arguments": args,
            }
        ]

    def _search(self, cid: Any, args: Any) -> list[Record]:
        query = args.get("query", args) if isinstance(args, dict) else args
        if cid:
            self._searches[str(cid)] = query
        return [{"kind": "web_search", "call_id": cid, "query": query}]

    def _search_result(self, cid: str, found: list[dict[str, str]]) -> Record:
        return {
            "kind": "web_search_result",
            "call_id": cid,
            "query": self._searches.pop(cid),
            "results": found,
        }


class ClaudeCodeReader(_ToolAgentReader):
    """Claude Code's stream-json output: the assistant's text and tool uses,
    and the results of its web searches."""

    def __call__(self, msg: dict[str, Any]) -> list[Record]:
        kind = msg.get("type")
        message = msg.get("message")  # a refused tool call's notice has a text here
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            return []
        out: list[Record] = []
        if kind == "assistant":
            for block in content:
                out += self._block(block)
        elif kind == "user":
            extra = msg.get("tool_use_result") or msg.get("toolUseResult")
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                cid = block.get("tool_use_id")
                if cid in self._searches:
                    found = links(extra) or links(block.get("content"))
                    out.append(self._search_result(cid, found))
        return out

    def _block(self, block: Any) -> list[Record]:
        if not isinstance(block, dict):
            return []
        btype = block.get("type")
        if btype == "text" and (block.get("text") or "").strip():
            return [{"kind": "message", "text": block["text"].strip()}]
        if btype == "web_search_tool_result":
            cid = block.get("tool_use_id")
            found = links(block.get("content"))
            if cid in self._searches:
                return [self._search_result(cid, found)]
            return [{"kind": "web_search_result", "call_id": cid, "results": found}]
        if btype not in ("tool_use", "server_tool_use"):
            return []
        name = str(block.get("name") or "")
        if name in ("WebSearch", "web_search"):
            return self._search(block.get("id"), block.get("input"))
        return self._tool_call(name, block.get("input"))


#: Antigravity's web search tool.
_AGY_SEARCH = "search_web"
#: How Antigravity (agy 1.5.26) names a call of an MCP server's tool in ACP:
#: ``name`` is :data:`AGY_MCP_CALL` and the title is ``MCP Tool <tool>``.
AGY_MCP_CALL = "call_mcp_tool"
AGY_MCP_TITLE = "MCP Tool "


def agy_harness_tool(
    call: dict[str, Any], prefix: str, tools: Collection[str]
) -> str | None:
    """The harness tool an Antigravity ACP tool call is, or None: the name
    ``<prefix><tool>``, or (agy 1.5.26) the name :data:`AGY_MCP_CALL` with the
    title exactly ``MCP Tool <tool>``; either only for a tool in ``tools``, the
    game's own list. The adapter's permission gate and the trace both use it."""
    name = str(call.get("name") or "")
    if name.startswith(prefix):
        tool = name[len(prefix) :]
    else:
        title = call.get("title")
        if not (
            name == AGY_MCP_CALL
            and isinstance(title, str)
            and title.startswith(AGY_MCP_TITLE)
        ):
            return None
        tool = title[len(AGY_MCP_TITLE) :]
    return tool if tool in tools else None


class AntigravityReader(_ToolAgentReader):
    """Antigravity's ACP ``session/update`` notifications: the agent's text
    (sent in parts, joined here), its tool calls and the results of its web
    searches."""

    def __init__(
        self,
        harness_prefix: str,
        tools: Callable[[], Collection[str]] = lambda: (),
    ) -> None:
        super().__init__(harness_prefix)
        #: The game's own tool names, read when a call comes (the adapter's).
        self._tools = tools
        self._text: list[str] = []

    def flush(self) -> list[Record]:
        text = "".join(self._text).strip()
        self._text = []
        return [{"kind": "message", "text": text}] if text else []

    def __call__(self, msg: dict[str, Any]) -> list[Record]:
        if msg.get("method") == "session/update":
            update = (msg.get("params") or {}).get("update") or {}
        else:
            update = {}
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content") or {}
            if isinstance(content, dict):
                self._text.append(str(content.get("text") or ""))
            return []
        if kind == "agent_thought_chunk":
            return []
        out = self.flush()
        cid = str(update.get("toolCallId") or "")
        if kind == "tool_call":
            name = str(update.get("name") or update.get("title") or "")
            if name == AGY_MCP_CALL:
                tool = agy_harness_tool(update, self._prefix, self._tools())
                if tool is not None:
                    name = self._prefix + tool
            args = update.get("rawInput")
            if name == _AGY_SEARCH:
                out += self._search(cid, args)
            else:
                out += self._tool_call(name, args)
        elif (
            kind == "tool_call_update"
            and cid in self._searches
            and update.get("status") in ("completed", "failed")
        ):
            found = links(update.get("rawOutput")) or links(update.get("content"))
            out.append(self._search_result(cid, found))
        return out
