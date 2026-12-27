"""``aubg watch``: a local page for one match, on 127.0.0.1 only.

Routes: ``GET /`` the page, ``GET /api/state`` its data, ``GET /frame`` the
latest frame, ``POST /api/stop`` ends the match (with ``?only_if=queued`` only
while it is still queued). Your key never reaches the browser: this process
calls the API.

Local safety: the server binds the loopback address only; requests must name
it in ``Host``, with any port, since an ssh tunnel may use another one (this blocks
DNS-rebinding pages, which name their own host); ``/api/*`` needs the page's random token in a custom header (a cross-site form or ``fetch`` cannot send it without
a preflight this server never grants) and ``/frame`` needs it in the query.
"""

from __future__ import annotations

import json
import re
import secrets
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from aubg.watch.page import render_page, state_json
from aubg.watch.state import StateSource

LOOPBACK = "127.0.0.1"
DEFAULT_PORT = 8765
TOKEN_HEADER = "X-Aubg-Watch"
_LOOPBACK_HOST = re.compile(r"(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?")
WRONG_HOST = (
    "wrong host: open this page as http://127.0.0.1:<port>/ or http://localhost:<port>/, "
    "also through an ssh tunnel"
)
_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}


class WatchServer(ThreadingHTTPServer):
    """Serves one session's page. There is no host parameter on purpose."""

    daemon_threads = True

    def __init__(self, source: StateSource, port: int = DEFAULT_PORT) -> None:
        self.source = source
        self.token = secrets.token_urlsafe(18)
        super().__init__((LOOPBACK, port), _Handler)

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    @property
    def url(self) -> str:
        return f"http://{LOOPBACK}:{self.port}/"


class _Handler(BaseHTTPRequestHandler):
    server: WatchServer
    server_version = "aubg-watch"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass  # keep the terminal quiet; the page shows what matters

    # -------------------------------------------------------------- helpers

    def _send(
        self,
        status: int,
        body: bytes,
        ctype: str,
        extra: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, obj: Any) -> None:
        self._send(status, json.dumps(obj).encode(), "application/json")

    def _host_ok(self) -> bool:
        return _LOOPBACK_HOST.fullmatch(self.headers.get("Host", "")) is not None

    def _token_ok(self, given: str | None) -> bool:
        return bool(given) and secrets.compare_digest(str(given), self.server.token)

    # --------------------------------------------------------------- routes

    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        if not self._host_ok():
            self._json(HTTPStatus.FORBIDDEN, {"detail": WRONG_HOST})
            return
        parts = urlsplit(self.path)
        if parts.path == "/":
            self._page()
        elif parts.path == "/api/state":
            if not self._token_ok(self.headers.get(TOKEN_HEADER)):
                self._json(HTTPStatus.FORBIDDEN, {"detail": "missing token"})
                return
            self._send(
                HTTPStatus.OK,
                state_json(self.server.source.snapshot()),
                "application/json",
            )
        elif parts.path == "/frame":
            given = parse_qs(parts.query).get("k", [None])[0]
            if not self._token_ok(given):
                self._json(HTTPStatus.FORBIDDEN, {"detail": "missing token"})
                return
            self._frame()
        else:
            self._json(HTTPStatus.NOT_FOUND, {"detail": "not found"})

    def do_POST(self) -> None:  # noqa: N802 - http.server naming
        if not self._host_ok():
            self._json(HTTPStatus.FORBIDDEN, {"detail": WRONG_HOST})
            return
        parts = urlsplit(self.path)
        if parts.path != "/api/stop":
            self._json(HTTPStatus.NOT_FOUND, {"detail": "not found"})
            return
        if not self._token_ok(self.headers.get(TOKEN_HEADER)):
            self._json(HTTPStatus.FORBIDDEN, {"detail": "missing token"})
            return
        if parts.query not in ("", "only_if=queued"):
            self._json(HTTPStatus.BAD_REQUEST, {"detail": "unknown query"})
            return
        out = self.server.source.stop(only_if_queued=bool(parts.query))
        self._json(HTTPStatus.OK if out.get("ok") else HTTPStatus.BAD_GATEWAY, out)

    def _page(self) -> None:
        nonce = secrets.token_urlsafe(12)
        body = render_page(
            self.server.source.snapshot(), token=self.server.token, nonce=nonce
        ).encode("utf-8")
        csp = (
            f"default-src 'none'; script-src 'nonce-{nonce}'; "
            f"style-src 'nonce-{nonce}'; img-src 'self'; connect-src 'self'; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        )
        self._send(
            HTTPStatus.OK,
            body,
            "text/html; charset=utf-8",
            {"Content-Security-Policy": csp, "X-Frame-Options": "DENY"},
        )

    def _frame(self) -> None:
        img = self.server.source.store.latest_image()
        if img is None:
            self._json(HTTPStatus.NOT_FOUND, {"detail": "no frame yet"})
            return
        try:
            data = img.read_bytes()
        except OSError:
            self._json(HTTPStatus.NOT_FOUND, {"detail": "no frame yet"})
            return
        ctype = _MIME.get(img.suffix.lower(), "application/octet-stream")
        self._send(HTTPStatus.OK, data, ctype)
