"""A TLS and HTTP authority gate for an isolated agent's CONNECT requests."""

from __future__ import annotations

import ipaddress
import os
import select
import socket
import socketserver
import ssl
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import proxy_bypass_environment

from aubg.adapters.isolation_certs import CertificateAuthority
from aubg.adapters.isolation_http import forward


def destination(authority: str, allowed: frozenset[str]) -> str:
    """Accept only an exact DNS hostname on TLS port 443."""
    host, sep, port = authority.rpartition(":")
    if not sep or port != "443" or host not in allowed:
        raise ValueError("destination denied")
    return host


def connect_public(host: str) -> socket.socket:
    """Resolve once, reject private answers, and connect to that exact address."""
    answers = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not answers or any(
        not ipaddress.ip_address(row[4][0]).is_global for row in answers
    ):
        raise ValueError("non-public destination denied")
    last: OSError | None = None
    for family, kind, proto, _, address in answers:
        conn = socket.socket(family, kind, proto)
        conn.settimeout(15)
        try:
            conn.connect(address)
            return conn
        except OSError as exc:
            conn.close()
            last = exc
    raise OSError("destination unavailable") from last


_BAD_PROXY = "HTTPS_PROXY must be http://host:port without credentials"


def upstream_proxy(environ: Mapping[str, str]) -> tuple[str, int] | None:
    """The launcher's own HTTPS proxy, which the host's egress may require.

    A launcher whose only egress is its ``HTTPS_PROXY`` needs the gate to
    chain through that proxy rather than connect directly. Only a plain
    ``http://host:port`` is accepted; the value is never echoed.
    """
    value = environ.get("https_proxy") or environ.get("HTTPS_PROXY") or ""
    if not value:
        return None
    parts = urlsplit(value)
    if (
        parts.scheme != "http"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path not in {"", "/"}
    ):
        raise ValueError(_BAD_PROXY)
    try:
        port = parts.port
    except ValueError:
        raise ValueError(_BAD_PROXY) from None
    if port == 0:
        raise ValueError(_BAD_PROXY)
    return parts.hostname, port or 80


def bypassed(host: str, environ: Mapping[str, str]) -> bool:
    """Whether ``NO_PROXY``/``no_proxy`` sends ``host`` direct, as the launcher's
    own HTTP clients do."""
    value = environ.get("no_proxy") or environ.get("NO_PROXY") or ""
    return bool(value) and proxy_bypass_environment(host, {"no": value})


def connect_via(proxy: tuple[str, int], host: str) -> socket.socket:
    """Open a tunnel to ``host:443`` through the upstream proxy.

    The proxy resolves the name; the host never connects directly. The reply
    is read a byte at a time so no TLS byte after it is consumed here.
    """
    conn = socket.create_connection(proxy, timeout=15)
    try:
        conn.sendall(
            f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n".encode("ascii")
        )
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            byte = conn.recv(1)
            if not byte or len(head) >= 16384:
                raise OSError("upstream proxy closed the tunnel")
            head += byte
        status = head.split(b"\r\n", 1)[0].split(b" ")
        if (
            len(status) < 2
            or not status[0].startswith(b"HTTP/1.")
            or not status[1].startswith(b"2")
        ):
            raise OSError("upstream proxy refused the destination")
        return conn
    except BaseException:
        conn.close()
        raise


def relay(left: socket.socket, right: socket.socket) -> None:
    """Copy a bounded chunk at a time; neither side gets an unbounded buffer."""
    while True:
        ready = [
            s for s in (left, right) if isinstance(s, ssl.SSLSocket) and s.pending()
        ]
        if not ready:
            ready, _, _ = select.select([left, right], [], [], 300)
        if not ready:
            return
        for source in ready:
            data = source.recv(65536)
            if not data:
                return
            (right if source is left else left).sendall(data)


#: Python on Windows has no Unix sockets and so no such server class. This module must
#: still import there: the harness loads it for every adapter. The isolation itself is
#: Linux only (``isolation.games_root`` refuses elsewhere, and so does EgressProxy).
_UnixServer: Any = getattr(
    socketserver, "ThreadingUnixStreamServer", socketserver.BaseServer
)


class _Server(_UnixServer):
    daemon_threads = True
    block_on_close = False
    allowed: frozenset[str]
    certificates: CertificateAuthority
    upstream: tuple[str, int] | None = None
    direct: frozenset[str] = frozenset()
    responses_port: int


# The same namespace-local listener as the TLS proxy. A box has exactly
# one of the two handlers. The request never selects a destination.
BRIDGE_AUTHORITY = "127.0.0.1:43117"


class _Responses(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        port = self.server.responses_port

        def connect(_authority: str) -> socket.socket:
            # Numeric IPv4 only. No DNS, redirects, proxy or ambient credentials.
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.settimeout(15)
                sock.connect(("127.0.0.1", port))
                sock.settimeout(300)
                return sock
            except BaseException:
                sock.close()
                raise

        try:
            self.request.settimeout(300)
            forward(self.request, BRIDGE_AUTHORITY, connect, relay, responses_port=port)
        except (OSError, ValueError):
            return  # Close on malformed framing or a missing server. Never log payloads.


def connect_tls(host: str, upstream: tuple[str, int] | None = None) -> ssl.SSLSocket:
    """Connect to a checked public IP, or through the upstream proxy when one
    is set, and verify the actual provider certificate."""
    raw = connect_public(host) if upstream is None else connect_via(upstream, host)
    try:
        context = ssl.create_default_context()
        context.set_alpn_protocols(["http/1.1"])
        stream = context.wrap_socket(raw, server_hostname=host)
        stream.settimeout(300)
        return stream
    except BaseException:
        raw.close()
        raise


class _Connect(socketserver.StreamRequestHandler):
    # Never prefetch TLS bytes that the later socket relay cannot see.
    rbufsize = 0

    def handle(self) -> None:
        self.request.settimeout(15)
        established = False
        try:
            line = self.rfile.readline(4097)
            if len(line) > 4096:
                raise ValueError("request too large")
            method, authority, version = line.decode("ascii").strip().split(" ")
            if method != "CONNECT" or version not in {"HTTP/1.0", "HTTP/1.1"}:
                raise ValueError("CONNECT required")
            host = destination(authority, self.server.allowed)
            size = len(line)
            while True:
                line = self.rfile.readline(4097)
                size += len(line)
                if not line or size > 16384:
                    raise ValueError("invalid headers")
                if line == b"\r\n":
                    break
            context = self.server.certificates.context(host)
            self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            self.wfile.flush()
            established = True
            with context.wrap_socket(self.request, server_side=True) as client:
                client.settimeout(300)
                upstream = getattr(self.server, "upstream", None)
                if host in getattr(self.server, "direct", frozenset()):
                    upstream = None  # NO_PROXY: direct, with the public-IP check
                forward(client, host, lambda h: connect_tls(h, upstream), relay)
        except (OSError, ValueError, UnicodeError):
            if established:
                return  # close the TLS stream; never inject an HTTP error into it
            try:
                self.wfile.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
            except OSError:
                pass


class EgressProxy:
    def __init__(
        self, path: Path, allowed: frozenset[str], *, responses_port: int | None = None
    ) -> None:
        if not hasattr(socket, "AF_UNIX"):
            raise OSError("agent isolation needs Unix sockets, which are missing here")
        self.path = path
        self.bundle: Path | None = None
        if responses_port is not None:
            if (
                allowed
                or type(responses_port) is not int
                or not 1024 <= responses_port <= 65535
            ):
                raise ValueError("invalid isolated model route")
            self.server = _Server(str(path), _Responses)
            self.server.responses_port = responses_port
        else:
            upstream = upstream_proxy(os.environ)
            direct = frozenset(h for h in allowed if bypassed(h, os.environ))
            certificates = CertificateAuthority(path.parent)
            self.bundle = certificates.bundle
            self.server = _Server(str(path), _Connect)
            self.server.allowed = allowed
            self.server.certificates = certificates
            self.server.upstream = upstream
            self.server.direct = direct
        path.chmod(0o600)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.path.unlink(missing_ok=True)
