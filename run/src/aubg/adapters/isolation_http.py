"""One validated HTTP request per private TLS tunnel, with streaming bodies.

The trusted proxy terminates TLS solely to enforce the HTTP authority. h11
parses and serializes both sides; no payload or authentication value is logged.
HTTP/2 and arbitrary protocol upgrades are not negotiated. A validated WebSocket
upgrade remains attached to the same upstream provider connection.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import socket
from collections.abc import Callable

import h11

CHUNK = 65536
_WEBSOCKET_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
# Google multiplexes unrelated APIs on these names. Only the login endpoints
# used by the qualified CLI are reachable; Drive, Storage, etc. are not model APIs.
_LOGIN_PATHS = {
    "www.googleapis.com": frozenset({b"/oauth2/v2/userinfo", b"/oauth2/v3/tokeninfo"}),
    "oauth2.googleapis.com": frozenset({b"/token"}),
}


def _values(headers, name: bytes) -> list[bytes]:
    return [value for key, value in headers if key == name]


def _connection_upgrade(headers) -> bool:
    return b"upgrade" in {
        token.strip().lower()
        for value in _values(headers, b"connection")
        for token in value.split(b",")
    }


def _websocket_accept(request: h11.Request) -> bytes:
    """Accept only an RFC 6455 opening handshake, never a generic tunnel."""
    keys = _values(request.headers, b"sec-websocket-key")
    if (
        request.method != b"GET"
        or not _connection_upgrade(request.headers)
        or _values(request.headers, b"sec-websocket-version") != [b"13"]
        or len(keys) != 1
    ):
        raise ValueError("invalid WebSocket request")
    key = keys[0]
    try:
        decoded = base64.b64decode(key, validate=True)
    except binascii.Error as exc:
        raise ValueError("invalid WebSocket key") from exc
    if len(decoded) != 16 or base64.b64encode(decoded) != key:
        raise ValueError("invalid WebSocket key")
    return base64.b64encode(hashlib.sha1(key + _WEBSOCKET_GUID).digest())


def _check_websocket_response(event: h11.InformationalResponse, accept: bytes) -> None:
    if (
        [value.lower() for value in _values(event.headers, b"upgrade")]
        != [b"websocket"]
        or not _connection_upgrade(event.headers)
        or _values(event.headers, b"sec-websocket-accept") != [accept]
    ):
        raise ValueError("invalid WebSocket response")


def _event(protocol: h11.Connection, stream: socket.socket):
    while True:
        event = protocol.next_event()
        if event is h11.NEED_DATA:
            protocol.receive_data(stream.recv(CHUNK))
        elif event is h11.PAUSED or isinstance(event, h11.ConnectionClosed):
            raise ValueError("incomplete HTTP exchange")
        else:
            return event


def _send(protocol: h11.Connection, stream: socket.socket, event) -> None:
    data = protocol.send(event)
    if data:
        stream.sendall(data)


def _deny(protocol: h11.Connection, client: socket.socket) -> None:
    _send(
        protocol,
        client,
        h11.Response(
            status_code=403,
            headers=[(b"content-length", b"0"), (b"connection", b"close")],
        ),
    )
    _send(protocol, client, h11.EndOfMessage())


def _upload(protocol: h11.Connection, upstream: socket.socket, event) -> bool:
    try:
        _send(protocol, upstream, event)
        return True
    except OSError:
        # Providers can reject headers before accepting a large image body.
        # Preserve an already available 401/413/429 rather than hiding it behind
        # the failed write. Bound the read when no response actually exists.
        upstream.settimeout(5)
        return False


def forward(
    client: socket.socket,
    host: str,
    connect: Callable[[str], socket.socket],
    relay: Callable[[socket.socket, socket.socket], None],
    *,
    responses_port: int | None = None,
) -> None:
    """Validate the authority before opening a connection. A private Responses
    bridge has a different authority upstream and permits just one operation."""
    incoming = h11.Connection(h11.SERVER, max_incomplete_event_size=16384)
    outgoing = h11.Connection(h11.CLIENT, max_incomplete_event_size=65536)
    try:
        request = _event(incoming, client)
        if not isinstance(request, h11.Request):
            raise ValueError("expected HTTP request")
        headers = list(request.headers)
        authority = [value for key, value in headers if key == b"host"]
        upgrades = [value.lower() for key, value in headers if key == b"upgrade"]
        name = host.encode("ascii")
        if responses_port is not None:
            if (
                authority != [name]
                or request.method != b"POST"
                or request.target != b"/v1/responses"
                or upgrades
                or _connection_upgrade(headers)
            ):
                _deny(incoming, client)
                return
        if (
            authority not in ([name], [name + b":443"])
            or request.http_version != b"1.1"
            or request.method == b"CONNECT"
            or not request.target.startswith(b"/")
            or request.target.startswith(b"//")
            or (upgrades and upgrades != [b"websocket"])
            or (
                host in _LOGIN_PATHS
                and request.target.split(b"?", 1)[0] not in _LOGIN_PATHS[host]
            )
        ):
            _deny(incoming, client)
            return
        websocket = upgrades == [b"websocket"]
        accept = _websocket_accept(request) if websocket else None
        # Normalize hop-by-hop routing and framing before sending to the provider.
        removed = {
            b"host",
            b"connection",
            b"proxy-connection",
            b"proxy-authorization",
            b"expect",
        }
        if any(key == b"transfer-encoding" for key, _ in headers):
            removed.add(b"content-length")
        forwarded = [(key, value) for key, value in headers if key not in removed]
        if responses_port is not None:
            name = f"127.0.0.1:{responses_port}".encode("ascii")
        forwarded += [
            (b"host", name),
            (b"connection", b"upgrade" if websocket else b"close"),
        ]
        if any(key == b"expect" for key, _ in headers):
            _send(
                incoming, client, h11.InformationalResponse(status_code=100, headers=[])
            )
        with connect(host) as upstream:
            uploading = _upload(
                outgoing,
                upstream,
                h11.Request(
                    method=request.method, target=request.target, headers=forwarded
                ),
            )
            while uploading:
                event = _event(incoming, client)
                if isinstance(event, h11.EndOfMessage):
                    if event.headers:
                        raise ValueError("request trailers are not accepted")
                    _upload(outgoing, upstream, event)
                    break
                if not isinstance(event, h11.Data):
                    raise ValueError("unexpected HTTP request event")
                uploading = _upload(outgoing, upstream, event)
            while True:
                event = _event(outgoing, upstream)
                if (
                    isinstance(event, h11.InformationalResponse)
                    and event.status_code == 101
                ):
                    if accept is None:
                        raise ValueError("unsolicited protocol upgrade")
                    _check_websocket_response(event, accept)
                    _send(incoming, client, event)
                    # h11 may already hold bytes following either upgrade header.
                    if incoming.trailing_data[0]:
                        upstream.sendall(incoming.trailing_data[0])
                    if outgoing.trailing_data[0]:
                        client.sendall(outgoing.trailing_data[0])
                    relay(client, upstream)
                    return
                if isinstance(event, h11.Response):
                    response_headers = [
                        (key, value)
                        for key, value in event.headers
                        if key != b"connection"
                    ]
                    event = h11.Response(
                        status_code=event.status_code,
                        reason=event.reason,
                        headers=response_headers + [(b"connection", b"close")],
                    )
                _send(incoming, client, event)
                if isinstance(event, h11.EndOfMessage):
                    return  # never forward a pipelined second authority
    except h11.ProtocolError as exc:
        raise ValueError("invalid HTTP framing") from exc
