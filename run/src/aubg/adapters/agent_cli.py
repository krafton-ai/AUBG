"""Shared parts of the adapters that drive an agent CLI with the harness's tools
as an MCP server (``claude-code``, ``antigravity``).

Each such adapter runs one agent process per game and serves ``act`` and
``frames`` as the MCP server ``aubg``: the agent starts
:mod:`aubg.adapters.mcp_relay`, which relays the protocol over a Unix socket in
the game's folder to :class:`McpBridge` in this process, so a tool call waits
for the harness's answer. Python on Windows has no such socket: there it is a port
that only this computer can reach and that takes only a relay with the game's
secret. This module holds what the adapters share: the bridge, the trace log with
images left out, the private login copies, the environment scrub and the ``bwrap``
sandbox around the agent.
"""

from __future__ import annotations

import base64
import contextlib
import errno
import hashlib
import hmac
import json
import ntpath
import os
import queue
import secrets
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import IO, Any

from aubg.adapters import isolation, mcp_relay
from aubg.adapters.base import AdapterError, ToolResult
from aubg.network import env_setting

#: Names another folder for the games' folders, for a home folder whose path is too long
#: for the socket of the game tools (:mod:`aubg.adapters.tool_socket`).
GAMES_SETTING = "AUBG_GAMES_DIR"
#: The MCP server the harness's tools are on.
MCP_SERVER = "aubg"
#: The version an agent program is told for the tool server and for this client. It is
#: fixed, not the client's own: the program may pass it on to the model, and a new
#: release must not change what the model is given. The server of AUBG gets the true one.
SHOWN_VERSION = "0.1.0.dev0"
#: In each game's folder (Linux and macOS): held by the game until ``close``, and
#: dropped by the kernel when the game's process dies, so a folder is finished by
#: a later game only when its own game has stopped. Its first line is the agent's name:
#: under ``AUBG_AGENT_ISOLATION=required`` all agents share one games folder, and
#: each finishes only its own. An empty one is Codex's, the first agent to have it.
#: Its second line is the computer's name: a disk that several computers share can keep
#: a lock on the one that took it, and the others see it free while the game runs.
GAME_ALIVE = "alive.lock"
#: In each game's folder (``claude-code``, ``antigravity``): the login folder the
#: login came from and when that login expires, nothing of the login itself, so a
#: game killed before ``close`` can be finished.
LOGIN_START = "login-start.json"


def _windows() -> Any:
    """What a game needs on Windows alone; elsewhere its ``ctypes`` is not loaded."""
    from aubg.adapters import windows  # noqa: PLC0415

    return windows


def _omitted(data: str) -> str:
    try:
        raw = base64.b64decode(data, validate=False)
    except ValueError:
        raw = data.encode()
    return f"omitted,bytes={len(raw)},sha256={hashlib.sha256(raw).hexdigest()}"


def redact_images(obj: Any) -> Any:
    """``obj`` with every base64 image replaced by its size and SHA-256 (for the
    trace log): an MCP or ACP image (``data`` beside ``mimeType``) and an image
    source of the Messages format (``data`` beside ``media_type``)."""
    if isinstance(obj, list):
        return [redact_images(v) for v in obj]
    if not isinstance(obj, dict):
        return obj
    out = {k: redact_images(v) for k, v in obj.items()}
    data = obj.get("data")
    if isinstance(data, str) and ("mimeType" in obj or "media_type" in obj):
        out["data"] = _omitted(data)
    return out


def write_private(dst: Path, text: str) -> None:
    """Write ``dst`` with mode 0600, replacing it in one step."""
    fd, name = tempfile.mkstemp(prefix=dst.name + ".", suffix=".tmp", dir=dst.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            if sys.platform != "win32":  # its folder's rights hold there
                os.fchmod(f.fileno(), 0o600)
            f.write(text)
        _replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)


#: How long Windows is asked again to replace a file another program has open.
REPLACE_TRIES, REPLACE_WAIT_S = 20, 0.1


def _replace(new: Path, dst: Path) -> None:
    """``new`` becomes ``dst`` whole, or not at all (OSError)."""
    for left in range(REPLACE_TRIES, -1, -1):
        try:
            new.replace(dst)
            return
        except PermissionError:
            if sys.platform != "win32" or not left:
                raise
        time.sleep(REPLACE_WAIT_S)


#: Login files are a few kilobytes; anything larger is not one.
PRIVATE_READ_LIMIT = 1 << 20


def open_private(path: Path, root: Path) -> int:
    """A read-only descriptor of ``path``, a file below ``root`` that an agent
    could write (its game home). No component below ``root`` is followed
    through a link, and only a regular file with one link is opened, so a link
    the agent planted to a host file or ``/proc`` raises OSError instead of
    being read by this trusted process."""
    parts = path.relative_to(root).parts
    if not parts or any(p in (".", "..") for p in parts):
        raise OSError(errno.EINVAL, "not a file below its game folder", str(path))
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    cloexec = getattr(os, "O_CLOEXEC", 0)
    walk = bool(nofollow) and os.open in os.supports_dir_fd
    if walk:
        dflags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | nofollow | cloexec
        dir_fd = os.open(root, dflags)
        try:
            for part in parts[:-1]:
                inner = os.open(part, dflags, dir_fd=dir_fd)
                os.close(dir_fd)
                dir_fd = inner
            fflags = os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0) | cloexec
            fd = os.open(parts[-1], fflags, dir_fd=dir_fd)
        finally:
            os.close(dir_fd)
    else:  # no descriptor-relative open (Windows): links checked by name
        here = root
        for part in parts:
            here = here / part
            if here.is_symlink() or (
                sys.platform == "win32" and _windows().is_link(here)
            ):
                raise OSError(errno.ELOOP, "a link in a game folder", str(here))
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        os.close(fd)
        raise OSError(errno.EPERM, "not a private regular file", str(path))
    return fd


def read_private(path: Path, root: Path) -> str:
    """The text of ``path`` below ``root``, read as :func:`open_private` allows."""
    with os.fdopen(open_private(path, root), "rb") as f:
        data = f.read(PRIVATE_READ_LIMIT + 1)
    if len(data) > PRIVATE_READ_LIMIT:
        raise OSError(errno.EFBIG, "too large for a login file", str(path))
    return data.decode("utf-8")


#: How the name of a key or a password ends. The player's keys of other services have no use in a
#: game, and every command the model runs could read them.
SECRET_ENDS = (
    "_KEY",
    "APIKEY",
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "_PWD",  # not PWD, the folder a shell is in
    "PASSPHRASE",
    "_PAT",
    "_CREDENTIALS",
)


def scrubbed_env(
    drop: tuple[str, ...], exact: Iterable[str] = (), keep: Iterable[str] = ()
) -> dict[str, str]:
    """This process's environment without the variables that start with one of
    ``drop``, are named in ``exact``, or whose name ends like a key's
    (``SECRET_ENDS``). ``keep`` names the ones that stay in spite of their end: what
    the agent program signs in with, and what the player passes on purpose."""
    names, kept = set(exact), set(keep)
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(drop)
        and k not in names
        and (k in kept or not k.upper().endswith(SECRET_ENDS))
    }


def passed_names(
    names: Iterable[str], drop: tuple[str, ...], exact: Iterable[str] = ()
) -> tuple[str, ...]:
    """The variables the player passes to the agent program on purpose (``--pass-env``).
    One that is dropped for another reason than its end is refused: it could bill
    another account, or change how the agent or the game runs."""
    names = tuple(names)
    if sys.platform == "win32":  # it finds a name in any case and lists it in capitals
        names = tuple(name.upper() for name in names)
    if names and isolation.required():
        raise AdapterError(
            f"--pass-env: with {isolation.SWITCH}=required the agent gets no variable "
            "of yours"
        )
    for number, name in enumerate(names, 1):
        if name not in os.environ:  # not shown: a shell puts the value there for $NAME
            raise AdapterError(
                f"--pass-env number {number}: no variable of this name is set. Give the "
                "name alone, without a value or a $"
            )
        if name.startswith(drop) or name in set(exact):
            raise AdapterError(
                f"--pass-env {name}: this variable is never passed on. It could bill "
                "another account, or change how the agent or the game runs"
            )
    return names


def no_sandbox_words(*, writes: bool) -> str:
    """What a player is told when the agent program starts with no sandbox around it.
    ``writes``: nothing else stops its commands from writing either."""
    can = "read and change your files" if writes else "read your files"
    said = (
        f"No sandbox is around the agent's program: commands the model runs can {can}."
    )
    if sys.platform.startswith("linux"):
        said += " Install bwrap (the package bubblewrap) to get one."
    return said


def sandbox_default() -> bool:
    """The sandbox is on by default on Linux with ``bwrap`` installed."""
    return sys.platform.startswith("linux") and shutil.which("bwrap") is not None


def existing(paths: Iterable[Path]) -> list[Path]:
    """``paths`` that exist, each once, in order."""
    out: list[Path] = []
    for p in paths:
        if p not in out and p.exists():
            out.append(p)
    return out


def games_folders(usual: Path, current: Path) -> list[Path]:
    """The games' folders of an agent that a game's commands may not read: another
    game's copy of the sign-in is there. ``usual`` counts too while ``AUBG_GAMES_DIR``
    names ``current``."""
    return [current] if usual == current else [current, usual]


def games_folder(usual: Path) -> Path:
    """Where the games' folders of an agent go: ``usual``, or the folder that
    ``AUBG_GAMES_DIR`` names, which all agents share (``GAME_ALIVE`` tells whose a game
    is). It is made when it is missing. A copy of the sign-in goes below it, so it must
    belong to this user and be closed to every other one."""
    named = env_setting(GAMES_SETTING)
    if not named or isolation.required():  # isolated games have a folder of their own
        return usual
    root = Path(named).expanduser()
    if not root.is_absolute():
        raise AdapterError(f"{GAMES_SETTING} ({named}) must be a full path")
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = root.lstat()
    except OSError as err:
        raise AdapterError(f"{GAMES_SETTING}: no folder {root}: {err}") from err
    if sys.platform != "win32":  # there new_game closes each game's own folder
        if stat.S_ISLNK(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise AdapterError(
                f"{GAMES_SETTING}: {root} must be a folder of your own that no other "
                "user can open, since a copy of your sign-in goes into it. Name a new "
                f"folder, or run: chmod 700 {shlex.quote(str(root))}"
            )
    return root


def private_root(root: Path, *, tighten: bool) -> None:
    """Make the folder the games' folders go in, for its user only. ``tighten``
    (the client's own folder, not one the caller named) also closes one that an
    older client left open to other users; each game's folder is 0700 anyway."""
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if tighten and sys.platform != "win32":
        st = root.stat()
        if st.st_uid == os.getuid() and st.st_mode & 0o077:
            root.chmod(0o700)


def new_game(root: Path, agent: str) -> tuple[Path, Any]:
    """The folder of a new game of ``agent`` in ``root`` and its ``GAME_ALIVE`` lock.
    On Windows a folder made in another one takes over who may open it, so the rights
    are set on the empty folder and read back before a login or a secret goes in."""
    game_dir = Path(tempfile.mkdtemp(prefix="game-", dir=root))
    try:
        if sys.platform != "win32":
            return game_dir, hold_game(game_dir, agent)
        game_dir = Path(os.path.realpath(game_dir))  # no 8.3 name, no link
        try:
            _windows().make_private(game_dir)
        except OSError as exc:
            raise AdapterError(
                f"no game folder in {root} that other users of this computer cannot "
                f"open: {exc}. It holds a copy of your sign-in, so no game starts"
            ) from exc
        return game_dir, hold_game(game_dir, agent)
    except BaseException:
        shutil.rmtree(game_dir, ignore_errors=True)
        raise


def private_dirs(*folders: Path) -> None:
    """Make ``folders`` of a game for its user only."""
    for d in folders:
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        if sys.platform == "win32":
            _windows().check_private(d)


def remove_game(game_dir: Path, alive: Any) -> bool:
    """Remove a finished game's folder, then let its lock (``alive``) go. False (and a
    line on stderr that names the folder) when Windows keeps it."""
    if sys.platform != "win32":
        shutil.rmtree(game_dir, ignore_errors=True)
        if alive is not None:
            alive.close()
        return True
    # An open file can keep its folder there, so the lock file goes last; and a
    # process that was just ended may hold a file a moment longer.
    for left in range(REPLACE_TRIES, -1, -1):
        for name in _names(game_dir):
            path = game_dir / name
            with contextlib.suppress(OSError):
                if name == GAME_ALIVE:
                    continue
                if path.is_dir() and not _windows().is_link(path):
                    _writable(path)
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    path.unlink()
        rest = [n for n in _names(game_dir) if n != GAME_ALIVE]
        if not rest or not left:
            break
        time.sleep(REPLACE_WAIT_S)
    if alive is not None:
        alive.close()
    if not rest:
        shutil.rmtree(game_dir, ignore_errors=True)
    if not game_dir.exists():
        return True
    print(
        f"aubg: could not remove the game folder {game_dir}, which can hold a copy of "
        "your sign-in: remove it by hand, or your next game with this agent does",
        file=sys.stderr,
    )
    return False


def _names(folder: Path) -> list[str]:
    try:
        return os.listdir(folder)
    except OSError:
        return []


def _writable(folder: Path) -> None:
    """Windows does not delete a file marked read-only (git makes such files). What a
    link or a junction in the folder leads to is not the game's: it stays as it is."""

    def link(path: str) -> bool:
        try:
            return _windows().is_link(Path(path))
        except OSError:
            return True  # not to be read, so left alone

    for here, dirs, files in os.walk(folder):
        # os.walk itself goes through a junction.
        dirs[:] = [d for d in dirs if not link(os.path.join(here, d))]
        for path in (os.path.join(here, name) for name in files):
            if not link(path):
                with contextlib.suppress(OSError):
                    os.chmod(path, stat.S_IWRITE)


def hold_game(game_dir: Path, agent: str) -> Any:
    """Make and hold the game folder's ``GAME_ALIVE`` lock until ``close``. The
    file gets its name only once it is locked and names its ``agent`` and this
    computer: another game that starts in between never finds it free or without
    an owner."""
    new = game_dir / (GAME_ALIVE + ".new")
    owner = f"{agent}\n{socket.gethostname()}\n"
    if sys.platform == "win32":
        f = os.fdopen(_windows().new_locked(new), "w", encoding="utf-8")
        f.write(owner)
        f.flush()
        new.rename(game_dir / GAME_ALIVE)
        return f
    import fcntl  # noqa: PLC0415

    f = new.open("x", encoding="utf-8")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:  # nobody else has the new file
        f.close()
        raise no_locks(game_dir.parent, exc) from exc
    f.write(owner)
    f.flush()
    new.rename(game_dir / GAME_ALIVE)
    return f


def no_locks(folder: Path, exc: OSError) -> AdapterError:
    """The error for a disk that takes no file lock at all."""
    return AdapterError(
        f"the disk of {folder} cannot lock files ({exc.strerror}), and a game with an "
        "agent program needs a lock there: no game starts. That folder has to be on a "
        "disk with file locks"
    )


def take_if_stopped(game_dir: Path) -> int | None:
    """A descriptor holding the folder's ``GAME_ALIVE`` lock when its game has
    stopped; None when its game still runs, or when the folder has no such
    regular file (unknown, so left alone). It is never followed as a link."""
    if sys.platform == "win32":
        path = game_dir / GAME_ALIVE
        try:
            if _windows().is_link(path):
                return None
            fd = os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0))
        except OSError:
            return None
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(errno.EINVAL, "not a regular file")
            _windows().lock(fd)
        except OSError:
            os.close(fd)
            return None
        return fd
    import fcntl  # noqa: PLC0415

    try:
        fd = os.open(
            game_dir / GAME_ALIVE,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
        )
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a regular file")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def stopped_games(root: Path, agent: str) -> list[tuple[Path, int]]:
    """The folders in ``root`` whose ``agent`` game was killed before ``close``, each with
    the descriptor that holds its lock (the caller closes it). Only real folders
    named ``game-*`` owned by this user, by their exact path from the listing;
    links are never followed. A folder whose game still runs, that is another
    agent's, that another computer made (its game may run there), or that names no
    computer or has no ``GAME_ALIVE`` file is left alone; the last three kinds are
    said on stderr."""
    left: list[tuple[Path, int]] = []
    elsewhere: list[str] = []
    unknown = 0  # folders without the lock file (an older client's, or cut short)
    on_windows = sys.platform == "win32"  # its ``stat`` names no owner
    uid = None if on_windows else os.getuid()
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                if not entry.name.startswith("game-"):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISDIR(st.st_mode) or uid not in (None, st.st_uid):
                    continue
                path = root / entry.name
                if on_windows:
                    try:
                        if _windows().is_link(path):
                            continue
                        _windows().check_private(path)
                    except OSError:  # another user's, or an older client's
                        unknown += 1
                        continue
                held = take_if_stopped(path)
                if held is not None:
                    left.append((path, held))
                    owner = read_at(held, 512, 0).decode("utf-8", "replace")
                    made_by, computer = [*owner.splitlines(), "", ""][:2]
                    ours = (made_by or "Codex") == agent
                    if ours and computer != socket.gethostname():
                        elsewhere.append(f"{path} ({computer or 'an older client'})")
                        ours = False
                    if not ours:
                        os.close(left.pop()[1])
                elif not os.path.lexists(path / GAME_ALIVE):
                    unknown += 1
        if elsewhere:
            print(
                f"aubg: left {len(elsewhere)} {agent} game folder(s) alone that another "
                "computer, this one under another name, or an older client made: "
                f"{', '.join(elsewhere)}. Each can hold a copy of your sign-in. Once its "
                "game has ended, remove it by hand; sign in again if the agent asks for it",
                file=sys.stderr,
            )
        if unknown:
            print(
                f"aubg: left {unknown} {agent} game folder(s) without {GAME_ALIVE} "
                f"alone in {root} (from an older client or cut short at the start); "
                "remove them by hand once no older client runs",
                file=sys.stderr,
            )
    except BaseException:
        for _path, held in left:
            os.close(held)
        raise
    return left


def read_at(fd: int, size: int, start: int) -> bytes:
    """Up to ``size`` bytes of ``fd`` from ``start`` on."""
    if sys.platform != "win32":
        return os.pread(fd, size, start)
    os.lseek(fd, start, os.SEEK_SET)
    return os.read(fd, size)


def note_login(game_dir: Path, login_home: Path, expires: float) -> None:
    """Write the game's ``LOGIN_START`` record."""
    record = {"login_home": str(login_home.resolve()), "expires": expires}
    write_private(game_dir / LOGIN_START, json.dumps(record))


def finish_left_games(
    root: Path,
    agent: str,
    login_copy: str,
    copy_login_back: Callable[[Path, Path, float], bool],
) -> None:
    """Finish this user's games of ``agent`` that were killed before ``close``.
    A login one of them refreshed goes back to the login folder it came from,
    which may not be the new game's, and only while that folder still has the
    login the game began with: a later sign-in, perhaps to another account, is
    never replaced (``copy_login_back`` with the game's folder, that login folder
    and when the login copied in expires). The copy written last (``login_copy``,
    its path in a game's folder) goes first. Each folder, which holds a copy of
    the login, is removed."""

    def written(left: tuple[Path, int]) -> int:
        try:
            return (left[0] / login_copy).lstat().st_mtime_ns
        except OSError:
            return 0

    left = stopped_games(root, agent)
    try:
        left.sort(key=written, reverse=True)
        while left:
            path, held = left[0]
            why = "no newer login in it, or its login folder has another one by now"
            try:
                start = json.loads((path / LOGIN_START).read_text("utf-8"))
                home, expires = Path(start["login_home"]), float(start["expires"])
                if copy_login_back(path, home, expires):
                    why = f"its refreshed login was copied back to {home}"
            except (OSError, ValueError, TypeError, KeyError) as e:
                why = f"its login was not copied back: {type(e).__name__}"
            del left[0]
            if remove_game(path, os.fdopen(held, "rb")):
                print(
                    f"aubg: removed the {agent} game folder {path}, left by a stopped "
                    f"game ({why})",
                    file=sys.stderr,
                )
    finally:
        for _path, held in left:
            os.close(held)


def require_program(binary: str, name: str, env: str) -> None:
    """Fail when the agent's program cannot be found, before a game is asked for."""
    if shutil.which(binary) is None:
        raise AdapterError(
            f"the {name} program ({binary}) was not found: install it, or set "
            f"{env} to its path"
        )


def install_root(binary: str, hidden: list[Path]) -> Path | None:
    """The folder of the CLI's install when it lies in a hidden folder (for
    example ``~/.claude/local``), so the sandbox can show it again."""
    found = shutil.which(binary)
    if not found:
        return None
    for path in (Path(found), Path(found).resolve()):
        for h in hidden:
            if h.is_dir() and path.is_relative_to(h) and path != h:
                return h / path.relative_to(h).parts[0]
    return None


#: Jobs for the spawner thread: a call, the box its result goes in, its event.
_spawn_jobs: queue.SimpleQueue[
    tuple[Callable[[], Any], list[tuple[bool, Any]], threading.Event]
] = queue.SimpleQueue()
_spawn_lock = threading.Lock()
_spawn_thread: threading.Thread | None = None


def _spawn_loop() -> None:
    while True:
        fn, box, done = _spawn_jobs.get()
        try:
            box.append((True, fn()))
        except BaseException as exc:  # raised again in the caller's thread
            box.append((False, exc))
        done.set()


def spawner_thread() -> threading.Thread:
    """The one thread that starts every agent process; it lives as long as
    this process."""
    global _spawn_thread
    with _spawn_lock:
        if _spawn_thread is None or not _spawn_thread.is_alive():
            _spawn_thread = threading.Thread(
                target=_spawn_loop, name="aubg-agent-spawn", daemon=True
            )
            _spawn_thread.start()
        return _spawn_thread


def popen(
    args: list[str], *, lean_route: isolation.LeanRoute | None = None, **kwargs: Any
) -> subprocess.Popen[Any]:
    """``subprocess.Popen(args, **kwargs)``, run on :func:`spawner_thread`.

    ``bwrap --die-with-parent`` sets PR_SET_PDEATHSIG (SIGKILL) on itself, and
    Linux sends that signal when the *thread* that started the process ends,
    not when the process does. The real-time harness runs each agent turn on a
    thread of its own, so an agent started during a turn was killed as that
    turn ended: on 2026-12-10, in two games, agy died by SIGKILL
    0.1 s after its first act, and its restart died the same way one turn
    later. Started from this long-lived thread, the sandbox dies with the play
    process, which is what ``--die-with-parent`` is for. An error from
    ``Popen`` is raised in the caller's thread."""
    if lean_route is not None and not isolation.required():
        raise AdapterError("the private model route requires agent isolation")
    if kwargs.get("text"):
        # The agents write UTF-8. The locale's own encoding (cp949, cp1252 on
        # Windows) fails on a curly quote and ends the thread that reads them.
        kwargs = {"encoding": "utf-8", "errors": "replace", **kwargs}
    if sys.platform == "win32":
        # npm installs a ``.cmd`` file, which only its full name starts.
        args = [shutil.which(args[0]) or args[0], *args[1:]]
        # Without it a game in the background (``--detach``) opens a console window
        # for the agent, and closing that window ends the agent.
        kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW, **kwargs}
    if isolation.required():
        kwargs["env"] = isolation.clean_env(
            kwargs.get("env", {}),
            Path(kwargs["cwd"]).parent / "home",
            lean_route=lean_route,
        )
    start: Any = subprocess.Popen
    if sys.platform == "win32":  # what the agent leaves running ends with the game
        start = _windows().JobPopen
    thread = spawner_thread()
    if threading.current_thread() is thread:
        return start(args, **kwargs)
    box: list[tuple[bool, Any]] = []
    done = threading.Event()
    _spawn_jobs.put((lambda: start(args, **kwargs), box, done))
    try:
        done.wait()
    except BaseException:  # a stop: the caller will never hold this program
        if done.wait(timeout=10) and box[0][0]:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                stop_program(box[0][1])
        raise
    ok, value = box[0]
    if not ok:
        raise value
    return value


#: How long one wait for the agent program lasts. Windows holds Ctrl+C back until such a
#: wait is over (Python 3.13 and older).
WAIT_STEP_S = 0.5


def next_message(inbox: queue.Queue[Any], seconds: float) -> Any:
    """``inbox.get(timeout=seconds)`` in short waits, so that Ctrl+C is heard in
    between. Raises :class:`queue.Empty` when the time is over."""
    end = time.monotonic() + seconds
    while True:
        left = end - time.monotonic()
        try:
            return inbox.get(timeout=max(0.0, min(left, WAIT_STEP_S)))
        except queue.Empty:
            if left <= WAIT_STEP_S:
                raise


class StartGate:
    """Between an adapter's start of its program and its ``close``, which come from two
    threads when an Asynchronous game is stopped: ``close`` waits for a start that is
    under way, and sees its program; after it nothing is started any more."""

    #: A start that hangs does not hold the stop for longer.
    WAIT_S = 10.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._shut = False

    @contextlib.contextmanager
    def starting(self) -> Iterator[None]:
        """Around everything a start does until the adapter holds its program."""
        with self._lock:
            if self._shut:
                raise AdapterError("the game was stopped before its agent started")
            yield

    def shut(self) -> None:
        held = self._lock.acquire(timeout=self.WAIT_S)
        self._shut = True
        if held:
            self._lock.release()


def _stopped(pid: int) -> bool:
    """Whether *pid* is held by SIGSTOP, or has ended."""
    try:
        said = Path(f"/proc/{pid}/stat").read_text("utf-8", "replace")
    except OSError:
        return True
    return said.rpartition(")")[2].split()[0] in "TtZX"


def end_sandbox(proc: subprocess.Popen[Any], *, group: bool = False) -> bool:
    """End ``bwrap`` and the program in it, and wait; False when *proc* is no ``bwrap``.

    ``--die-with-parent`` holds only once ``bwrap``'s child has asked for it, about 13 ms
    after the start. Ended before that, ``bwrap`` leaves its child running: 149 of 311
    programs, stopped 0 to 15 ms after their start (0.6.1, 2026-12-25). So ``bwrap`` is
    held first and starts nothing more, then its children are ended, then itself. The
    program had no time of its own before either: ``bwrap`` ends at SIGTERM, and its
    child gets a SIGKILL. *group*: end its process group too (one started as its own)."""
    args = proc.args
    if (
        sys.platform != "linux"
        or not isinstance(args, list)
        or Path(str(args[0])).name != "bwrap"
    ):
        return False
    if proc.poll() is None:
        proc.send_signal(signal.SIGSTOP)
        try:
            end = time.monotonic() + 1
            while not _stopped(proc.pid) and time.monotonic() < end:
                time.sleep(0.0005)
            children = Path(f"/proc/{proc.pid}/task/{proc.pid}/children")
            with contextlib.suppress(OSError):  # a kernel without this file
                for child in children.read_text("ascii").split():
                    with contextlib.suppress(OSError):
                        os.kill(int(child), signal.SIGKILL)
        finally:  # also when a second Ctrl-C comes: a held one would stay
            if group:
                with contextlib.suppress(OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
            proc.kill()
    elif group:  # it ended by itself: what it started may still be there
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=10)
    return True


def stop_program(proc: subprocess.Popen[Any]) -> None:
    """End an agent's program and wait for it. On Windows an npm install starts it
    through a ``.cmd`` file: ending that process alone leaves the agent running, with
    the game's folder (and its login copy) in use. So there its input is closed first,
    which ends the agent and then the ``.cmd``. Then its job object is closed: that ends
    one that stays and every process it started, also a command left running behind an
    agent that has ended itself."""
    if sys.platform == "win32":
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass  # it has ended already
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5)
        job = getattr(proc, "job", None)
        if job is not None:
            job.close()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=10)
        if proc.poll() is not None:
            return
    if end_sandbox(proc):
        return
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=10)


def own_tmp() -> list[str]:
    """``bwrap`` options for a ``TMPDIR`` of this computer (some shared ones set it):
    in the sandbox only its own ``/tmp`` is there to write to."""
    named = [n for n in ("TMPDIR", "TMP", "TEMP") if n in os.environ]
    return [part for name in named for part in ("--setenv", name, "/tmp")]


def bwrap(
    cmd: list[str],
    *,
    hidden: list[Path],
    show: Path | None,
    writable: Iterable[Path],
    read_only: Iterable[Path],
    chdir: Path,
) -> list[str]:
    """``cmd`` inside a ``bwrap`` sandbox: ``/`` read-only, a private ``/tmp``,
    an empty folder over each hidden folder (an empty file over each hidden
    file), ``show`` bound back read-only, then ``writable`` and ``read_only``
    bound as they are. The network stays: the agent needs its model."""
    box = [
        "bwrap",
        "--die-with-parent",
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
        "/tmp",
        *own_tmp(),
    ]
    for path in hidden:
        box += (
            ["--tmpfs", str(path)]
            if path.is_dir()
            else ["--ro-bind", "/dev/null", str(path)]
        )
    if show is not None:
        box += ["--ro-bind", str(show), str(show)]
    for d in writable:
        box += ["--bind", str(d), str(d)]
    for d in read_only:
        box += ["--ro-bind", str(d), str(d)]
    box += ["--chdir", str(chdir)]
    return box + cmd


#: How long the sandbox may take to start a program that does nothing.
SANDBOX_TRY_S = 20.0
#: What :func:`try_sandbox` runs in the sandbox.
SANDBOX_TRY = ["true"]
#: How long the agent's program may take to say its version in the isolated sandbox.
VERSION_TRY_S = 60.0


#: What a program's own command line ends with when it does not know an option.
USAGE_ERROR = 2


def _try(
    argv: list[str],
    seconds: float,
    env: dict[str, str] | None,
    *,
    cwd: Path | None = None,
    unknown: int | None = None,
) -> str | None:
    """Run ``argv`` once. None when it ended well, else what went wrong. A program that
    ends with ``unknown`` does not know this command: nothing was tried, so None."""
    try:
        done = subprocess.run(
            argv,
            env=env,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"it did not start within {seconds:g} seconds"
    except OSError as err:
        return str(err)
    if done.returncode in (0, unknown):
        return None
    lines = done.stderr.decode("utf-8", "replace").strip().splitlines()
    return lines[-1][:300] if lines else f"it ended with code {done.returncode}"


def try_sandbox(argv: list[str]) -> None:
    """Start the sandbox once, before a game is asked for. ``bwrap`` can be installed
    and still not be allowed to start (Ubuntu 24.04 stops a normal user's
    one), and then the game would end without an act. The agent is never started
    without the sandbox instead: that is the person's choice, not the client's."""
    said = _try(argv, SANDBOX_TRY_S, None)
    if said is None:
        return
    raise AdapterError(
        "the sandbox around the agent program (bwrap) is installed but does not "
        f"start here: {said}. A game would end without an act. Ubuntu 24.04 and "
        "most containers do not let a normal user start it until an "
        "administrator allows it: see 'When the sandbox does not start' in "
        "docs/harness.md, then run aubg doctor again with --adapter"
    )


def try_own_sandbox(argv: list[str], env: dict[str, str], cwd: Path) -> None:
    """The same for Codex's own sandbox, which ``--read-deny`` uses on Linux in place of
    ours. It is a ``bwrap`` too, the system's or the one Codex brings along, and Codex
    answers no decision when it cannot start. A Codex too old for this command is let
    through."""
    said = _try(argv, SANDBOX_TRY_S, env, cwd=cwd, unknown=USAGE_ERROR)
    if said is None:
        return
    raise AdapterError(
        "Codex's own sandbox, which --read-deny uses, does not start here: "
        f"{said}. A game would end without an act. Ubuntu 24.04 and most containers "
        "do not let a normal user start it until bubblewrap is installed and an "
        "administrator allows it: see 'When the sandbox does not start' in "
        "docs/harness.md"
    )


def try_isolated(
    provider: str,
    binary: str,
    name: str,
    env: str,
    root: Path,
    *,
    responses_port: int | None = None,
) -> None:
    """Under ``AUBG_AGENT_ISOLATION=required``, before a game is asked for: build the
    isolated sandbox as the game does, start ``true`` in it, then the agent's program
    with ``--version``. No model is called. It has a game folder of its own in
    ``root``, without a login, so nothing of the try is left in the game's folder."""
    require_program(binary, name, env)
    try:
        game_dir, alive = new_game(root, name)
    except OSError as err:  # a full disk, for example
        raise AdapterError(f"the isolated sandbox cannot be built: {err}") from err
    home, work = game_dir / "home", game_dir / "work"
    box = isolation.AgentBox(provider, game_dir, home, responses_port=responses_port)
    try:
        private_dirs(home, work)
        argv = box.argv(
            [binary, "--version"], writable=(home, work), read_only=(), cwd=work
        )
        clean = isolation.clean_env({}, home)
        said = _try([*argv[:-2], "/usr/bin/true"], SANDBOX_TRY_S, clean)
        if said is not None:
            raise AdapterError(f"the isolated sandbox does not start here: {said}")
        said = _try(argv, VERSION_TRY_S, clean)
        if said is not None:
            raise AdapterError(
                f"the {name} program ({binary}) does not start in the isolated "
                f"sandbox: {said}. With {isolation.SWITCH}=required it must be one "
                "program file, not a script that starts another file (as npm "
                f"installs): set {env} to the program itself"
            )
    except OSError as err:
        raise AdapterError(f"the isolated sandbox cannot be built: {err}") from err
    finally:
        box.close()
        remove_game(game_dir, alive)


def log_line(file: IO[str], line: str) -> IO[str] | None:
    """Add ``line`` to an adapter's message log. A log that cannot be written any more
    (a full disk) never stops the game: it is said once, and None comes back in place
    of the file."""
    try:
        file.write(line)
        file.flush()
        return file
    except (OSError, ValueError) as err:  # ValueError: closed by the other thread
        print(f"aubg: agent message log stopped: {err}", file=sys.stderr)
        close_log(file)
        return None


def close_log(file: IO[str]) -> None:
    """Close a message log. What is still unwritten may fail once more."""
    with contextlib.suppress(OSError):
        file.close()


class TraceLog:
    """The adapter's trace log: every message whole, an image's base64 replaced
    by its size and hash. No file, no log."""

    def __init__(self, path: Path | None) -> None:
        self.file: IO[str] | None = path.open("a", encoding="utf-8") if path else None
        self._lock = threading.Lock()

    def write(self, way: str, msg: dict[str, Any]) -> None:
        if self.file is None:
            return
        text = json.dumps(redact_images(msg))
        with self._lock:
            if self.file is not None:
                line = f"{time.strftime('%H:%M:%S')} {way} {text}\n"
                self.file = log_line(self.file, line)

    def close(self) -> None:
        with self._lock:
            if self.file is not None:
                close_log(self.file)
                self.file = None


def rule_path(path: Path) -> str:
    """``path`` as Claude Code's permission rules name it: on Windows a folder on
    drive C starts with ``/c/`` there, with ``/`` between the names."""
    if sys.platform != "win32":
        return str(path)
    drive, rest = os.path.splitdrive(str(path))
    return (
        "/" + drive[0].lower() if drive[1:] == ":" else drive.replace("\\", "/")
    ) + (rest.replace("\\", "/"))


def names_elsewhere(path: str) -> bool:
    """Whether a Windows ``path`` leads out of a folder by its form alone: another
    computer or a device (two slashes), a hidden stream of a file (``a.txt:b``), or a
    drive without a root (``C:a.txt``: wherever the writing program stands there)."""
    drive, rest = ntpath.splitdrive(path)
    return (
        ":" in rest
        or path[:2].replace("/", "\\") == "\\\\"
        or bool(drive and rest[:1] not in ("\\", "/"))
    )


def inside(folder: Path, path: str) -> bool:
    """Whether a write to ``path`` (relative to ``folder``, or whole) stays in it. On
    Windows, where no sandbox stands behind this check, links, junctions and short names
    are followed first, and a name that :func:`names_elsewhere` knows is refused
    without a look at the place."""
    if sys.platform != "win32":
        return Path(os.path.normpath(folder / path)).is_relative_to(folder)
    if names_elsewhere(path):
        return False
    try:
        target = Path(os.path.realpath(folder / path))
    except (OSError, ValueError):
        return False
    return target.is_relative_to(os.path.realpath(folder))


#: What ``cmd.exe`` reads as its own on the command line of a ``.cmd`` file.
CMD_READS = '&|<>^%!"\r\n'


def check_command(binary: str, args: Iterable[str], name: str, env: str) -> None:
    """On Windows a ``.cmd`` file (what npm installs) is run by ``cmd.exe``, which reads
    some characters of its arguments itself: refuse those, never pass them on."""
    program = shutil.which(binary) or binary
    if sys.platform != "win32" or not program.lower().endswith((".cmd", ".bat")):
        return
    bad = next((a for a in args if any(c in a for c in CMD_READS)), None)
    if bad is not None:
        raise AdapterError(
            f"{program} is a .cmd file, which cannot take {bad!r}: set {env} to the "
            f"{name} program itself (.exe)"
        )


class McpConn:
    """One MCP connection from the agent (through the relay)."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self._lock = threading.Lock()

    def send(self, msg: dict[str, Any]) -> None:
        data = (json.dumps(msg) + "\n").encode()
        with self._lock:
            try:
                self.sock.sendall(data)
            except OSError:
                pass


def mcp_content(r: ToolResult) -> list[dict[str, Any]]:
    """A tool result as MCP content: its text, then each image after its label."""
    content: list[dict[str, Any]] = [{"type": "text", "text": r.text}]
    for img in r.images:
        content.append({"type": "text", "text": img.label})
        content.append(
            {
                "type": "image",
                "data": base64.b64encode(img.data).decode(),
                "mimeType": img.mime,
            }
        )
    return content


#: On Windows: how long a connection has to say the game's secret, and how many may be
#: about to. One that is wrong or slow is closed without an answer, and so is the one that
#: waited longest when there are more: idle ones cannot keep the relay out.
SECRET_WAIT_S, SECRET_WAITING = 5.0, 4


def secret_files(socket_path: Path) -> list[Path]:
    """The files of a tool link whose secret no trace may hold (Windows only)."""
    return [socket_path] if sys.platform == "win32" else []


class McpBridge:
    """The harness's tools as an MCP server on a Unix socket.

    On Windows it is a port of this computer alone (127.0.0.1). ``socket_path`` is then a
    file with the port and a secret of this game, which the relay sends first.

    The protocol is answered here; a tool call goes into ``inbox`` as
    ``("call", (conn, request id, params))`` and a cancelled request as
    ``("cancelled", (conn, request id))``, for the adapter to hand the call to
    the harness and answer it later with :meth:`answer`.
    """

    def __init__(
        self,
        socket_path: Path,
        inbox: queue.Queue[Any],
        trace: TraceLog,
    ) -> None:
        self.socket_path = socket_path
        self._inbox = inbox
        self._trace = trace
        self.tools: list[dict[str, Any]] = []
        #: Set once the agent has listed the tools (its MCP client connected).
        self.listed = threading.Event()
        self._server: socket.socket | None = None
        self._conns: list[McpConn] = []
        self._secret = (
            secrets.token_hex(32).encode() if sys.platform == "win32" else b""
        )
        self._waiting: list[socket.socket] = []
        self._waiting_lock = threading.Lock()

    def command(self) -> tuple[str, list[str]]:
        """The relay's command and arguments, for the agent's MCP config."""
        if isolation.required():
            return "/opt/python/bin/" + Path(sys.executable).resolve().name, [
                "-I",
                "/opt/mcp_relay.py",
                str(self.socket_path),
            ]
        port = [mcp_relay.PORT_FILE] if self._secret else []
        return sys.executable, [
            "-I",
            mcp_relay.__file__,
            *port,
            str(self.socket_path),
        ]

    def set_tools(self, specs: Iterable[Any]) -> None:
        self.tools = [
            {
                "name": t.name,
                "description": t.description,
                "inputSchema": t.input_schema,
            }
            for t in specs
        ]

    def listen(self) -> None:
        if self._secret:
            self._listen_on_a_port()
            return
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(str(self.socket_path))
        except OSError as exc:
            server.close()
            raise AdapterError(
                f"cannot open the tool socket {self.socket_path}: {exc}"
            ) from exc
        server.listen(4)
        self._server = server
        threading.Thread(target=self._accept, args=(server,), daemon=True).start()

    def _listen_on_a_port(self) -> None:
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            # Without it another program could take the same port over.
            alone = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            if alone is not None:
                server.setsockopt(socket.SOL_SOCKET, alone, 1)
            server.bind(("127.0.0.1", 0))
            server.listen(SECRET_WAITING)
            where = {"port": server.getsockname()[1], "secret": self._secret.decode()}
            write_private(self.socket_path, json.dumps(where))
        except OSError as exc:
            server.close()
            raise AdapterError(
                f"cannot open the port of the game tools: {exc}"
            ) from exc
        self._server = server
        threading.Thread(target=self._accept, args=(server,), daemon=True).start()

    def _accept(self, server: socket.socket) -> None:
        while True:
            try:
                sock, _ = server.accept()
            except ConnectionError:
                continue  # that caller hung up first; the next one is let in
            except OSError:
                return
            if self._secret:
                with self._waiting_lock:
                    self._waiting.append(sock)
                    if len(self._waiting) > SECRET_WAITING:
                        with contextlib.suppress(OSError):
                            self._waiting.pop(0).shutdown(socket.SHUT_RDWR)
                threading.Thread(target=self._meet, args=(sock,), daemon=True).start()
                continue
            conn = McpConn(sock)
            self._conns.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _meet(self, sock: socket.socket) -> None:
        """Serve a connection on the port once it has said the game's secret."""
        known = self._says_the_secret(sock)
        with self._waiting_lock:
            if sock in self._waiting:
                self._waiting.remove(sock)
        if not known or self._server is None:
            sock.close()
            return
        sock.settimeout(None)
        conn = McpConn(sock)
        self._conns.append(conn)
        with contextlib.suppress(OSError):  # Windows: the relay was ended
            self._serve(conn)

    def _says_the_secret(self, sock: socket.socket) -> bool:
        want, got = self._secret + b"\n", b""
        end = time.monotonic() + SECRET_WAIT_S
        try:
            while len(got) < len(want):
                sock.settimeout(max(0.001, end - time.monotonic()))
                data = sock.recv(len(want) - len(got))
                if not data:
                    return False
                got += data
        except OSError:  # too slow, or gone
            return False
        return hmac.compare_digest(got, want)

    def _serve(self, conn: McpConn) -> None:
        """Answer the MCP protocol; a tool call goes to the harness."""
        with conn.sock.makefile("rb") as lines:
            for line in lines:
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                self._trace.write("mcp<", msg)
                method, rid = msg.get("method"), msg.get("id")
                params = msg.get("params") or {}
                if rid is None:  # a notification
                    if method == "notifications/cancelled":
                        self._inbox.put(("cancelled", (conn, params.get("requestId"))))
                    continue
                if method == "tools/call":
                    self._inbox.put(("call", (conn, rid, params)))
                    continue
                if method == "initialize":
                    version = params.get("protocolVersion") or "2025-06-18"
                    result: dict[str, Any] = {
                        "protocolVersion": version,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": MCP_SERVER, "version": SHOWN_VERSION},
                    }
                elif method == "tools/list":
                    result = {"tools": self.tools}
                    self.listed.set()
                elif method == "ping":
                    result = {}
                else:
                    self.reply(
                        conn,
                        {
                            "jsonrpc": "2.0",
                            "id": rid,
                            "error": {"code": -32601, "message": "method not found"},
                        },
                    )
                    continue
                self.reply(conn, {"jsonrpc": "2.0", "id": rid, "result": result})
        conn.sock.close()

    def reply(self, conn: McpConn, msg: dict[str, Any]) -> None:
        self._trace.write("mcp>", msg)
        conn.send(msg)

    def tool_answer(
        self, conn: McpConn, rid: Any, content: list[dict[str, Any]], is_error: bool
    ) -> None:
        self.reply(
            conn,
            {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"content": content, "isError": is_error},
            },
        )

    def refuse(self, conn: McpConn, rid: Any, text: str) -> None:
        self.tool_answer(conn, rid, [{"type": "text", "text": text}], True)

    def answer(self, conn: McpConn, rid: Any, result: ToolResult) -> None:
        self.tool_answer(conn, rid, mcp_content(result), result.is_error)

    def close(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
        for conn in self._conns:  # the relay exits when its socket closes
            try:
                conn.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.sock.close()
        self._conns.clear()
