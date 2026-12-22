"""HTTP authority enforcement is independent of a provider's CDN routing."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from aubg.adapters import isolation_proxy
from aubg.adapters.isolation_http import forward

WEBSOCKET_REQUEST = (
    b"GET /socket HTTP/1.1\r\nHost: model.example\r\n"
    b"Connection: keep-alive, Upgrade\r\nUpgrade: websocket\r\n"
    b"Sec-WebSocket-Version: 13\r\n"
    b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n"
)
WEBSOCKET_RESPONSE = (
    b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\n"
    b"Upgrade: websocket\r\n"
    b"Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\n\r\n"
)


class Stream:
    def __init__(self, *chunks):
        self.chunks = list(chunks)
        self.sent = bytearray()

    def recv(self, size):
        if not self.chunks:
            return b""
        value = self.chunks.pop(0)
        if len(value) > size:
            self.chunks.insert(0, value[size:])
        return value[:size]

    def sendall(self, data):
        self.sent.extend(data)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


def no_connection(host):
    pytest.fail("must reject before connecting to any upstream")


_BRIDGE = isolation_proxy.BRIDGE_AUTHORITY.encode()
_POST = b"POST /v1/responses HTTP/1.1\r\nHost: " + _BRIDGE + b"\r\n"


@pytest.mark.parametrize(
    "request_head",
    [
        _POST.replace(b"POST", b"GET"),
        _POST.replace(b"POST", b"CONNECT"),
        _POST.replace(b"/v1/responses", b"/v1/models"),
        _POST.replace(b"/v1/responses", b"/v1/responses?target=other"),
        _POST.replace(b"/v1/responses", b"http://other/v1/responses"),
        _POST.replace(_BRIDGE, b"127.0.0.1:8001"),
        _POST.replace(_BRIDGE, _BRIDGE + b":443"),
        _POST.replace(_BRIDGE, b"other.example"),
        _POST + b"Connection: Upgrade\r\nUpgrade: websocket\r\n",
    ],
)
def test_private_bridge_denies_before_dial(request_head):
    client = Stream(request_head + b"\r\n")
    forward(client, _BRIDGE.decode(), no_connection, no_connection, responses_port=8000)
    assert client.sent.startswith(b"HTTP/1.1 403")


def test_private_bridge_dials_only_its_forward_and_sends_one_request(monkeypatch):
    # The agent cannot select a destination through Host, a second request,
    # proxy environment or a redirect in the upstream response.
    monkeypatch.setenv("HTTP_PROXY", "http://ignored.example:8080")
    monkeypatch.setattr(isolation_proxy.socket, "getaddrinfo", no_connection)
    client = Stream(
        _POST
        + b"Content-Length: 2\r\nAuthorization: Bearer sample\r\n\r\n{}"
        + _POST
        + b"\r\n"
    )
    client.settimeout = Mock()
    upstream = Stream(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nda", b"ta")
    upstream.connect = Mock()
    upstream.settimeout = Mock()
    dial = Mock(return_value=upstream)
    monkeypatch.setattr(isolation_proxy.socket, "socket", dial)
    isolation_proxy._Responses(client, None, SimpleNamespace(responses_port=8000))
    dial.assert_called_once_with(
        isolation_proxy.socket.AF_INET, isolation_proxy.socket.SOCK_STREAM
    )
    upstream.connect.assert_called_once_with(("127.0.0.1", 8000))
    assert upstream.sent.count(b"POST /v1/responses") == 1
    assert b"host: 127.0.0.1:8000\r\n" in upstream.sent.lower()
    assert b"authorization: bearer sample\r\n" in upstream.sent.lower()
    assert upstream.sent.endswith(b"\r\n\r\n{}")
    assert client.sent.endswith(b"\r\n\r\ndata")


def test_private_bridge_cannot_also_reach_providers(tmp_path):
    with pytest.raises(ValueError, match="invalid isolated model route"):
        isolation_proxy.EgressProxy(
            tmp_path / "unused", frozenset({"model.example"}), responses_port=8000
        )


@pytest.mark.parametrize(
    "wire",
    [
        b"GET / HTTP/1.1\r\nHost: other.example\r\n\r\n",
        b"GET https://other.example/ HTTP/1.1\r\nHost: model.example\r\n\r\n",
        b"GET //other.example/ HTTP/1.1\r\nHost: model.example\r\n\r\n",
        b"CONNECT other.example:443 HTTP/1.1\r\nHost: model.example\r\n\r\n",
        b"GET / HTTP/1.1\r\nHost: model.example\r\nUpgrade: h2c\r\n\r\n",
        b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n",
    ],
)
def test_encrypted_host_fronting_and_uninspected_protocols_are_denied(wire):
    client = Stream(wire)
    forward(client, "model.example", no_connection, lambda *args: pytest.fail())
    assert client.sent.startswith(b"HTTP/1.1 403 ")


def test_duplicate_authorities_fail_before_upstream_connect():
    client = Stream(
        b"GET / HTTP/1.1\r\nHost: model.example\r\nHost: other.example\r\n\r\n"
    )
    with pytest.raises(ValueError, match="framing"):
        forward(client, "model.example", no_connection, lambda *args: pytest.fail())


@pytest.mark.parametrize(
    "host,path",
    [
        ("www.googleapis.com", "/drive/v3/files"),
        ("www.googleapis.com", "/storage/v1/b"),
        (
            "www.googleapis.com",
            "/oauth2/v2/userinfo/" + "/".join([".."] * 3) + "/drive/v3/files",
        ),
        ("www.googleapis.com", "/oauth2/v2/userinfo%2f..%2f..%2fdrive/v3/files"),
        ("www.googleapis.com", "/oauth2/v2/userinfo;other"),
        ("oauth2.googleapis.com", "/device/code"),
        ("oauth2.googleapis.com", "/drive/v3/files"),
    ],
)
def test_google_shared_hosts_cannot_route_to_unrelated_apis(host, path):
    client = Stream(f"GET {path} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
    forward(client, host, no_connection, lambda *args: pytest.fail())
    assert client.sent.startswith(b"HTTP/1.1 403 ")


@pytest.mark.parametrize(
    "host,path",
    [
        ("www.googleapis.com", "/oauth2/v2/userinfo"),
        ("www.googleapis.com", "/oauth2/v3/tokeninfo?synthetic=1"),
        ("oauth2.googleapis.com", "/token"),
    ],
)
def test_google_login_paths_still_reach_the_same_verified_host(host, path):
    client = Stream(f"GET {path} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
    upstream = Stream(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n")
    forward(client, host, lambda name: upstream, lambda *args: pytest.fail())
    assert client.sent.startswith(b"HTTP/1.1 401 ")
    assert f"GET {path} ".encode() in upstream.sent


def test_streams_post_and_sse_without_forwarding_a_second_pipelined_request():
    client = Stream(
        b"POST /responses HTTP/1.1\r\nHost: model.example:443\r\n",
        b"Authorization: synthetic\r\nContent-Length: 3\r\nConnection: keep-alive\r\n\r\n",
        b"abcGET / HTTP/1.1\r\nHost: other.example\r\n\r\n",
    )
    upstream = Stream(
        b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n",
        b"Transfer-Encoding: chunked\r\n\r\nd\r\ndata: hello\n\n\r\n0\r\n\r\n",
    )
    forward(client, "model.example", lambda host: upstream, lambda *args: pytest.fail())
    assert b"authorization: synthetic" in upstream.sent
    assert b"host: model.example\r\n" in upstream.sent
    assert b"connection: close\r\n" in upstream.sent
    assert upstream.sent.endswith(b"abc")
    assert b"other.example" not in upstream.sent
    assert b"data: hello\n\n" in client.sent
    assert b"connection: close\r\n" in client.sent


def test_chunked_request_is_reserialized_without_ambiguous_content_length():
    client = Stream(
        b"POST / HTTP/1.1\r\nHost: model.example\r\nTransfer-Encoding: chunked\r\n"
        b"Content-Length: 999\r\n\r\n3\r\nabc\r\n0\r\n\r\n"
    )
    upstream = Stream(b"HTTP/1.1 204 No Content\r\n\r\n")
    forward(client, "model.example", lambda host: upstream, lambda *args: pytest.fail())
    assert b"content-length" not in upstream.sent.lower()
    assert upstream.sent.endswith(b"3\r\nabc\r\n0\r\n\r\n")
    assert client.sent.startswith(b"HTTP/1.1 204 ")


def test_early_provider_rejection_survives_failed_body_upload():
    class RejectingStream(Stream):
        timeout = None

        def sendall(self, data):
            if self.sent:
                raise BrokenPipeError("provider rejected the request headers")
            super().sendall(data)

        def settimeout(self, timeout):
            self.timeout = timeout

    client = Stream(
        b"POST / HTTP/1.1\r\nHost: model.example\r\nContent-Length: 3\r\n\r\nabc"
    )
    upstream = RejectingStream(
        b"HTTP/1.1 413 Content Too Large\r\nContent-Length: 3\r\n\r\nbig"
    )
    forward(client, "model.example", lambda host: upstream, lambda *args: pytest.fail())
    assert client.sent.startswith(b"HTTP/1.1 413 ")
    assert client.sent.endswith(b"big")
    assert upstream.timeout == 5


def test_validated_websocket_upgrade_keeps_early_frames_and_same_connection():
    client = Stream(WEBSOCKET_REQUEST + b"client-frame")
    upstream = Stream(WEBSOCKET_RESPONSE + b"server-frame")
    relayed = []
    forward(
        client,
        "model.example",
        lambda host: upstream,
        lambda *pair: relayed.append(pair),
    )
    assert relayed == [(client, upstream)]
    assert upstream.sent.endswith(b"client-frame")
    assert client.sent.endswith(b"server-frame")


@pytest.mark.parametrize(
    "before,after",
    [
        (b"GET /socket", b"POST /socket"),
        (b"keep-alive, Upgrade", b"keep-alive"),
        (b"Sec-WebSocket-Version: 13\r\n", b""),
        (b"Sec-WebSocket-Version: 13", b"Sec-WebSocket-Version: 12"),
        (b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n", b""),
        (b"dGhlIHNhbXBsZSBub25jZQ==", b"not-base64"),
        (b"dGhlIHNhbXBsZSBub25jZQ==", b"c2hvcnQ="),
        # A decoder accepts nonzero padding bits; canonical re-encoding does not.
        (b"dGhlIHNhbXBsZSBub25jZQ==", b"dGhlIHNhbXBsZSBub25jZR=="),
        (
            b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n",
            b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
            b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n",
        ),
    ],
)
def test_invalid_websocket_request_never_connects(before, after):
    client = Stream(WEBSOCKET_REQUEST.replace(before, after))
    with pytest.raises(ValueError, match="WebSocket"):
        forward(client, "model.example", no_connection, lambda *args: pytest.fail())


@pytest.mark.parametrize(
    "before,after",
    [
        (b"Upgrade: websocket", b"Upgrade: h2c"),
        (b"Upgrade: websocket", b"Upgrade:"),
        (b"Upgrade: websocket\r\n", b""),
        (b"Connection: Upgrade", b"Connection: keep-alive"),
        (b"Connection: Upgrade\r\n", b""),
        (b"s3pPLMBiTxaQ9kYGzzhZRbK+xOo=", b"mismatched-accept"),
        (b"Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\n", b""),
        (
            b"Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\n",
            b"Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\n"
            b"Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\n",
        ),
    ],
)
def test_invalid_websocket_response_never_opens_raw_relay(before, after):
    client = Stream(
        WEBSOCKET_REQUEST + b"GET / HTTP/1.1\r\nHost: other.example\r\n\r\n"
    )
    upstream = Stream(WEBSOCKET_RESPONSE.replace(before, after) + b"server-frame")
    with pytest.raises(ValueError, match="WebSocket"):
        forward(
            client,
            "model.example",
            lambda host: upstream,
            lambda *args: pytest.fail("unvalidated upgrade reached raw relay"),
        )
    assert b"other.example" not in upstream.sent
    assert not client.sent
