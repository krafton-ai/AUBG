"""Shared parts of the adapters that drive an agent CLI with the harness's tools
as an MCP server (``claude-code``, ``antigravity``).

Each such adapter runs one agent process per game and serves ``act`` and
``frames`` as the MCP server ``aubg``: the agent starts
:mod:`aubg.adapters.mcp_relay`, which relays the protocol over a Unix socket in
the game's folder to :class:`McpBridge` in this process, so a tool call waits
for the harness's answer. This module holds what the adapters share: the
bridge, the trace log with images left out, the private login copies, the
environment scrub and the ``bwrap`` sandbox around the agent.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import queue
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import IO, Any

from aubg import __version__
from aubg.adapters import isolation, mcp_relay
from aubg.adapters.base import AdapterError, ToolResult

#: The MCP server the harness's tools are on.
MCP_SERVER = "aubg"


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
            os.fchmod(f.fileno(), 0o600)
            f.write(text)
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)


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
            if here.is_symlink():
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


def scrubbed_env(drop: tuple[str, ...], exact: Iterable[str] = ()) -> dict[str, str]:
    """This process's environment without the variables that start with one of
    ``drop`` or are named in ``exact``."""
    names = set(exact)
    return {
        k: v for k, v in os.environ.items() if not k.startswith(drop) and k not in names
    }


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


def private_root(root: Path, *, tighten: bool) -> None:
    """Make the folder the games' folders go in, for its user only. ``tighten``
    (the client's own folder, not one the caller named) also closes one that an
    older client left open to other users; each game's folder is 0700 anyway."""
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if tighten and sys.platform != "win32":
        st = root.stat()
        if st.st_uid == os.getuid() and st.st_mode & 0o077:
            root.chmod(0o700)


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
    turn ended: on 2026-12-10 (trial rows r14 and r14b) agy died by SIGKILL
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
    if isolation.required():
        kwargs["env"] = isolation.clean_env(
            kwargs.get("env", {}),
            Path(kwargs["cwd"]).parent / "home",
            lean_route=lean_route,
        )
    thread = spawner_thread()
    if threading.current_thread() is thread:
        return subprocess.Popen(args, **kwargs)
    box: list[tuple[bool, Any]] = []
    done = threading.Event()
    _spawn_jobs.put((lambda: subprocess.Popen(args, **kwargs), box, done))
    done.wait()
    ok, value = box[0]
    if not ok:
        raise value
    return value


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
            self.file.write(f"{time.strftime('%H:%M:%S')} {way} {text}\n")
            self.file.flush()

    def close(self) -> None:
        if self.file is not None:
            self.file.close()
            self.file = None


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


class McpBridge:
    """The harness's tools as an MCP server on a Unix socket.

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

    def command(self) -> tuple[str, list[str]]:
        """The relay's command and arguments, for the agent's MCP config."""
        if isolation.required():
            return "/opt/python/bin/" + Path(sys.executable).resolve().name, [
                "-I",
                "/opt/mcp_relay.py",
                str(self.socket_path),
            ]
        return sys.executable, ["-I", mcp_relay.__file__, str(self.socket_path)]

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

    def _accept(self, server: socket.socket) -> None:
        while True:
            try:
                sock, _ = server.accept()
            except OSError:
                return
            conn = McpConn(sock)
            self._conns.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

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
                        "serverInfo": {"name": MCP_SERVER, "version": __version__},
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
