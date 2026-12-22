from __future__ import annotations

import json
import logging
import traceback

import httpx
import pytest

from aubg import __version__
from aubg.api import (
    KEY_INVALID_HINT,
    AubgClient,
    AubgError,
    ForeignOriginError,
    _path_shape,
    encode_act,
)
from aubg.wire.models import (
    ActReply,
    ActRequest,
    AgentInfo,
    EndReason,
    ErrorCode,
    Observation,
    ObservationEnded,
    ObservationNone,
    SessionState,
    Setting,
)


def _play_to_frame(client, server):
    sid = client.start("m + h", client_token="tok-12345678").session_id
    assert isinstance(client.observe(sid, wait_s=0), ObservationNone)
    obs = client.observe(sid, wait_s=0)
    assert isinstance(obs, Observation)
    return sid, obs


def test_headers_and_me(client, server):
    me = client.me()
    assert me.name == "tester" and me.quota.games_left == 3
    req = server.requests[-1]
    assert req.headers["Authorization"] == "Bearer test-participant-key"
    assert req.headers["User-Agent"] == f"aubg/{__version__}"
    assert client.server_wire_version == "aubg-wire/0.1"


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        ({}, "all"),
        ({"step_frames": None}, "all"),
        ({"step_frames": "all"}, "all"),
        ({"step_frames": "sheet_last"}, "sheet_last"),
    ],
)
@pytest.mark.parametrize("setting", [Setting.standard, Setting.realtime])
def test_start_frame_choice_on_wire(client, server, kwargs, expected, setting):
    client.start("m + h", client_token="tok-frames-default", setting=setting, **kwargs)
    assert json.loads(server.requests[-1].content)["media"] == {"step_frames": expected}


@pytest.mark.parametrize("attach_existing", [True, False])
def test_start_new_then_same_token(client, server, caplog, attach_existing):
    a = client.start(
        "m + h",
        client_token="tok-12345678",
        agent=AgentInfo(model="m", harness="h"),
        attach_existing=attach_existing,
    )
    assert a.state is SessionState.queued
    body = json.loads(server.requests[-1].content)
    assert body["track"] == "t1"
    assert body["agent"] == {"model": "m", "harness": "h"}
    assert body["client"]["name"] == "aubg"
    assert "attach_existing" not in body
    b = client.start(
        "m + h", client_token="tok-12345678", attach_existing=attach_existing
    )
    assert b.session_id == a.session_id
    assert not caplog.records


def test_start_409_session_open_returns_open_session(client, server, caplog):
    a = client.start("m + h", client_token="tok-aaaaaaaa")
    b = client.start("m + h", client_token="tok-bbbbbbbb")
    assert b.session_id == a.session_id
    assert b.state is SessionState.queued
    assert len(caplog.records) == 1
    assert f"Attached to your open game {a.session_id}" in caplog.text
    assert "stop one client" in caplog.text
    assert "not ready: observe again" in caplog.text
    assert "test-participant-key" not in caplog.text


def test_start_can_refuse_implicit_attachment(client, server, caplog):
    sid = client.start("first", client_token="tok-first-client").session_id
    with pytest.raises(AubgError) as exc:
        client.start("second", attach_existing=False)
    assert exc.value.status == 409 and exc.value.code == "session_open"
    assert exc.value.body["session_id"] == sid
    assert not caplog.records
    assert len(server.sessions) == 1


def test_start_against_older_server_sends_only_v0_fields(make_client, server_factory):
    srv = server_factory(wire_version=None)
    c = make_client(srv)
    c.start(
        "m + h", client_token="tok-12345678", agent=AgentInfo(model="m", harness="h")
    )
    body = json.loads(srv.requests[-1].content)
    assert set(body) == {"map", "label", "client_token"}


def test_observe_variants_and_wait_param(client, server):
    sid, obs = _play_to_frame(client, server)
    assert obs.obs_id == "000001"
    assert server.requests[-1].url.params["wait"] == "0"
    client.observe(sid, wait_s=12.5)
    assert server.requests[-1].url.params["wait"] == "12.5"


def test_file_refs_resolve_all_styles(client, server, png):
    sid, obs = _play_to_frame(client, server)
    assert client.file(obs.image) == png  # absolute path
    assert client.file(obs.audio).startswith(b"RIFF")  # relative path
    layout = json.loads(client.file(obs.audio_layout))  # absolute URL
    assert layout["sample_rate"] == 32000
    assert client.resolve("/v0/x") == "http://localhost/v0/x"
    assert client.resolve("sessions/a") == "http://localhost/v0/sessions/a"
    assert client.resolve("https://cdn.example/f.png") == "https://cdn.example/f.png"


_ORIGIN_BASE = "https://aubg.example/api/bench/v0"
_ORIGIN_KEY = "test-key"


def _origin_client():
    """A client on a fake https base whose transport records every request."""
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=b"png-bytes")

    http = httpx.Client(transport=httpx.MockTransport(handle))
    return AubgClient(_ORIGIN_BASE, _ORIGIN_KEY, http=http, sleep=lambda s: None), seen


@pytest.mark.parametrize(
    "ref",
    [
        "https://media.other.example/sessions/s1/files/a.png",  # other host
        "//media.other.example/sessions/s1/files/a.png",  # protocol-relative
        "https://aubg.example:8443/sessions/s1/files/a.png",  # same host, other port
        "http://aubg.example/sessions/s1/files/a.png",  # same host, other scheme
        "https://aubg.example@media.other.example/a.png",  # userinfo, other host
        "file:///etc/hosts",  # not http at all
    ],
)
def test_file_refuses_foreign_origin_without_sending(ref):
    c, seen = _origin_client()
    with pytest.raises(ForeignOriginError) as exc:
        c.file(ref)
    assert seen == []  # nothing left the client, so the key went nowhere
    err = exc.value
    assert isinstance(err, AubgError)
    assert err.status == 0 and err.code == "foreign_origin"
    assert "https://aubg.example" in err.detail
    assert _ORIGIN_KEY not in err.detail and _ORIGIN_KEY not in str(err)


@pytest.mark.parametrize(
    ("ref", "url"),
    [
        (
            "https://aubg.example/api/bench/v0/sessions/s1/files/a.png",
            "https://aubg.example/api/bench/v0/sessions/s1/files/a.png",
        ),  # same-origin absolute URL
        (
            "HTTPS://AUBG.EXAMPLE:443/api/bench/v0/sessions/s1/files/a.png",
            "https://aubg.example/api/bench/v0/sessions/s1/files/a.png",
        ),  # same origin, spelled with case and the default port
        (
            "sessions/s1/files/a.png",
            "https://aubg.example/api/bench/v0/sessions/s1/files/a.png",
        ),  # relative path
        (
            "/api/bench/v0/sessions/s1/files/a.png",
            "https://aubg.example/api/bench/v0/sessions/s1/files/a.png",
        ),  # absolute path
    ],
)
def test_file_sends_key_on_same_origin(ref, url):
    c, seen = _origin_client()
    assert c.file(ref) == b"png-bytes"
    assert len(seen) == 1
    assert str(seen[0].url) == url
    assert seen[0].headers["Authorization"] == f"Bearer {_ORIGIN_KEY}"


def _redirecting_client(base: str, location: str, *, statuses=(302,)):
    """A client whose injected httpx client follows redirects (as a caller's
    might): each status in *statuses* is answered in turn, a 3xx pointing at
    *location*; anything after them is a 200."""
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if len(seen) <= len(statuses):
            status = statuses[len(seen) - 1]
            headers = {"Location": location} if 300 <= status < 400 else {}
            return httpx.Response(status, headers=headers)
        return httpx.Response(200, content=b"png-bytes")

    http = httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=True)
    return AubgClient(base, _ORIGIN_KEY, http=http, sleep=lambda s: None), seen


@pytest.mark.parametrize(
    ("base", "location"),
    [
        (_ORIGIN_BASE, "https://media.other.example/a.png"),  # other host
        # httpx keeps Authorization on an http:80 -> https:443 same-host upgrade.
        ("http://aubg.example/api/bench/v0", "https://aubg.example/a.png"),
        (_ORIGIN_BASE, "https://aubg.example/api/bench/v0/b.png"),  # same origin
    ],
)
def test_keyed_requests_never_follow_redirects(base, location):
    """Even a caller's client that follows redirects makes one request per try:
    a 3xx is an error, so the key never reaches the Location."""
    c, seen = _redirecting_client(base, location)
    with pytest.raises(AubgError) as exc:
        c.file("sessions/s1/files/a.png")
    assert exc.value.status == 302
    assert len(seen) == 1
    assert seen[0].url.host == "aubg.example"


@pytest.mark.parametrize(
    "location", ["https://xn--.example/a.png", "https://[", "https://aubg.example:x/"]
)
def test_malformed_redirect_location_stays_an_aubg_error(location):
    """httpx builds the next request from Location even when it does not follow
    it. A Location it cannot parse is an AubgError (``bad_response`` for an
    invalid IDNA host; httpx's own protocol error, retried on the same URL, for
    the others), never a ValueError, and every request stays on the API."""
    c, seen = _redirecting_client(_ORIGIN_BASE, location, statuses=(302,) * 9)
    with pytest.raises(AubgError) as exc:
        c.file("sessions/s1/files/a.png")
    if "xn--" in location:
        assert exc.value.code == "bad_response" and len(seen) == 1
    for r in seen:
        assert str(r.url) == f"{_ORIGIN_BASE}/sessions/s1/files/a.png"


def test_redirect_after_a_retry_is_not_followed():
    c, seen = _redirecting_client(
        _ORIGIN_BASE, "http://aubg.example/a.png", statuses=(503, 302)
    )
    with pytest.raises(AubgError) as exc:
        c.file("sessions/s1/files/a.png")
    assert exc.value.status == 302
    assert [(str(r.url), r.headers["Authorization"]) for r in seen] == [
        (f"{_ORIGIN_BASE}/sessions/s1/files/a.png", f"Bearer {_ORIGIN_KEY}")
    ] * 2


_ON_API = "on the API's origin"


def _record_all(base: str, ref: str):
    """Fetch *ref*; return the error (or None) and every request sent."""
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=b"png-bytes")

    http = httpx.Client(transport=httpx.MockTransport(handle))
    c = AubgClient(base, _ORIGIN_KEY, http=http, sleep=lambda s: None)
    try:
        c.file(ref)
    except AubgError as err:
        return err, seen
    return None, seen


@pytest.mark.parametrize(
    ("base", "ref", "sent_to"),
    [
        # Fetched on the API's origin.
        (
            _ORIGIN_BASE + "/",
            "../frame.png",
            "https://aubg.example/api/bench/frame.png",
        ),
        (
            "http://aubg.example/v0",
            "http://aubg.example:80/v0/a.png",
            "http://aubg.example/v0/a.png",
        ),
        (
            "https://[2001:db8::1]/v0",
            "https://[2001:0db8::1]/v0/a.png",
            "https://[2001:0db8::1]/v0/a.png",
        ),
        (
            "https://faß.example/v0",
            "https://xn--fa-hia.example/v0/a.png",
            "https://xn--fa-hia.example/v0/a.png",
        ),
        # Backslashes are path characters to urljoin and httpx: the API's host.
        (_ORIGIN_BASE, r"https:\\media.other.example\a.png", _ON_API),
        (_ORIGIN_BASE, r"\\media.other.example/a.png", _ON_API),
        # Refused: nothing is sent.
        (_ORIGIN_BASE, "https://aubg.example./a.png", None),  # trailing dot
        (_ORIGIN_BASE, "https://media%2Eother.example/a.png", None),
        (_ORIGIN_BASE, " https://media.other.example/a.png", None),
        (_ORIGIN_BASE, "\nhttps://media.other.example/a.png", None),
        (_ORIGIN_BASE, "https://media.other\t.example/a.png", None),
        (_ORIGIN_BASE, "data:image/png;base64,AAAA", None),
        ("https://faß.example/v0", "https://fass.example/v0/a.png", None),
        (_ORIGIN_BASE, "https://[", None),  # unparsable
        (_ORIGIN_BASE, "https://xn--.example/a.png", None),  # bad A-label
        ("http://[2001:db8::1]/v0", "http://[2001:db8::1%25eth0]/v0/a.png", None),
        ("http://[2001:db8::1]/v0", "http://[2001:db8::1%25Eth0]/v0/a.png", None),
    ],
)
def test_every_request_stays_on_the_api_origin(base, ref, sent_to):
    err, seen = _record_all(base, ref)
    if sent_to is None:
        assert isinstance(err, ForeignOriginError), err
        assert seen == []
    else:
        assert err is None
        assert len(seen) == 1
        if sent_to == _ON_API:
            assert (seen[0].url.scheme, seen[0].url.host) == ("https", "aubg.example")
            assert seen[0].url.port is None
        else:
            assert str(seen[0].url) == sent_to
    for r in seen:
        assert r.headers["Authorization"] == f"Bearer {_ORIGIN_KEY}"


@pytest.mark.parametrize(
    "base",
    [
        "//aubg.example/v0",
        "aubg.example/v0",
        "ftp://aubg.example/v0",
        "https:///v0",
        "https://aubg.example:0/v0",  # port 0: transports connect to 443
        "http://[2001:db8::1%25eth0]/v0",  # scoped IPv6: zone ids are not compared
    ],
)
def test_base_url_needs_http_scheme_and_host(base):
    with pytest.raises(ValueError):
        AubgClient(base, _ORIGIN_KEY)


def test_key_is_redacted_from_error_text():
    def handle(request: httpx.Request) -> httpx.Response:
        detail = f"key {request.headers['Authorization']} is not valid"
        return httpx.Response(401, json={"code": "key_invalid", "detail": detail})

    http = httpx.Client(transport=httpx.MockTransport(handle))
    c = AubgClient(_ORIGIN_BASE, _ORIGIN_KEY, http=http, sleep=lambda s: None)
    with pytest.raises(AubgError) as exc:
        c.me()
    err = exc.value
    assert _ORIGIN_KEY not in str(err)
    assert _ORIGIN_KEY not in json.dumps(err.public())
    assert _ORIGIN_KEY not in json.dumps(err.body)
    assert "[key omitted]" in err.detail


def test_a_key_invalid_answer_says_a_key_works_only_at_its_own_address():
    """aubg #323: one region's key sent to another region's address reads as not
    valid, the same words as a wrong key, so the printed error names the cause."""

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={"code": "key_invalid", "detail": "the participant key is not valid"},
        )

    http = httpx.Client(transport=httpx.MockTransport(handle))
    c = AubgClient(_ORIGIN_BASE, _ORIGIN_KEY, http=http, sleep=lambda s: None)
    with pytest.raises(AubgError) as exc:
        c.me()
    out = exc.value.public()
    assert out["code"] == "key_invalid"
    assert out["hint"] == KEY_INVALID_HINT
    assert "AUBG_BASE_URL" in out["hint"]


def test_other_errors_carry_no_key_hint():
    err = AubgError(403, "quota_exhausted", "no games left")
    assert "hint" not in err.public()


def _end_client(status: int, body: dict) -> tuple[AubgClient, list[httpx.Request]]:
    sent: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(status, json=body)

    http = httpx.Client(transport=httpx.MockTransport(handle))
    return AubgClient(_ORIGIN_BASE, _ORIGIN_KEY, http=http, sleep=lambda s: None), sent


def test_end_only_if_queued_sends_the_query_and_a_plain_end_sends_none():
    c, sent = _end_client(200, {"state": "done", "reason": "participant_end"})
    assert c.end("s-1").state is SessionState.done
    assert c.end("s-1", only_if_queued=True).state is SessionState.done
    assert [r.url.query for r in sent] == [b"", b"only_if=queued"]
    assert [r.url.path.rsplit("/", 2)[-2:] for r in sent] == [["s-1", "end"]] * 2


def test_an_end_naming_agent_timeout_ends_plainly_where_it_is_refused():
    # The missed-decision end names its reason; a server that refuses it (403
    # on a Synchronous game, 422 before the field) gets a plain end, so the
    # game always ends.
    for status in (403, 422):
        sent: list[httpx.Request] = []

        def handle(
            request: httpx.Request,
            status: int = status,
            sent: list[httpx.Request] = sent,
        ) -> httpx.Response:
            sent.append(request)
            if b"reason" in request.content:
                return httpx.Response(
                    status, json={"code": "setting_not_permitted", "detail": "no"}
                )
            return httpx.Response(
                200, json={"state": "done", "reason": "participant_end"}
            )

        http = httpx.Client(transport=httpx.MockTransport(handle))
        c = AubgClient(_ORIGIN_BASE, _ORIGIN_KEY, http=http, sleep=lambda s: None)
        assert c.end("s-1", reason="agent_timeout").state is SessionState.done
        assert [json.loads(r.content or b"{}") for r in sent] == [
            {"reason": "agent_timeout"},
            {},
        ]


def test_an_end_naming_agent_timeout_sends_it_once_where_it_is_read():
    c, sent = _end_client(200, {"state": "done", "reason": "agent_timeout"})
    assert c.end("s-1", reason="agent_timeout").reason is EndReason.agent_timeout
    assert [json.loads(r.content) for r in sent] == [{"reason": "agent_timeout"}]
    # Any other failure is raised, as for a plain end.
    c, sent = _end_client(404, {"code": "not_found", "detail": "gone"})
    with pytest.raises(AubgError):
        c.end("s-1", reason="agent_timeout")
    assert len(sent) == 1


def test_end_only_if_queued_409_is_not_queued_with_the_sessions_state():
    body = {
        "detail": "the session has left the queue and was not ended",
        "code": "not_queued",
        "session_id": "s-1",
        "state": "starting",
    }
    c, sent = _end_client(409, body)
    with pytest.raises(AubgError) as exc:
        c.end("s-1", only_if_queued=True)
    err = exc.value
    assert (err.status, err.code) == (409, ErrorCode.not_queued)
    assert err.state is SessionState.starting
    assert len(sent) == 1  # a 409 is final, never retried


@pytest.mark.parametrize("state", [None, 7, "warming"])
def test_an_error_without_a_known_state_names_none(state):
    body = {"detail": "x", "code": "not_found"}
    if state is not None:
        body["state"] = state
    assert AubgError(404, "not_found", "x", body).state is None


def test_key_is_redacted_from_transport_errors():
    """Transport errors may quote even a valid header value."""
    key = _ORIGIN_KEY

    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.LocalProtocolError(f"Illegal header value b'Bearer {key!r}'")

    http = httpx.Client(transport=httpx.MockTransport(handle))
    c = AubgClient(_ORIGIN_BASE, key, http=http, sleep=lambda s: None, max_retries=1)
    with pytest.raises(AubgError) as exc:
        c.me()
    assert exc.value.code == "connection_error"
    assert _ORIGIN_KEY not in str(exc.value)


def test_reflected_key_is_scrubbed_from_error_code_and_nested_dictionary_keys():
    body = {
        "code": _ORIGIN_KEY,
        "detail": "denied",
        _ORIGIN_KEY: [{f"Bearer {_ORIGIN_KEY}": _ORIGIN_KEY}],
        "security_event_id": _ORIGIN_KEY,
        "session_id": _ORIGIN_KEY,
    }
    http = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(401, json=body))
    )
    with AubgClient(_ORIGIN_BASE, _ORIGIN_KEY, http=http) as c:
        with pytest.raises(AubgError) as exc:
            c.me()
    err = exc.value
    assert err.code == "[key omitted]"
    assert _ORIGIN_KEY not in json.dumps(err.public())
    assert _ORIGIN_KEY not in json.dumps(err.body)
    assert _ORIGIN_KEY not in "".join(traceback.format_exception(err))
    assert err.body["[key omitted]"] == [{"Bearer [key omitted]": "[key omitted]"}]


@pytest.mark.parametrize("bad_char", [chr(i) for i in range(33)] + ["\x7f", "é"])
def test_invalid_key_is_rejected_before_transport_and_debug_logging(bad_char, caplog):
    caplog.set_level(logging.DEBUG)
    seen = []

    def handle(request):
        seen.append(request)
        logging.getLogger("httpcore.http11").debug(
            "header failure: %s", request.headers["Authorization"]
        )
        raise AssertionError("transport must not see an invalid key")

    http = httpx.Client(transport=httpx.MockTransport(handle))
    with pytest.raises(ValueError) as exc:
        AubgClient(_ORIGIN_BASE, _ORIGIN_KEY + bad_char, http=http)
    assert not seen
    assert _ORIGIN_KEY not in "".join(traceback.format_exception(exc.value))
    assert _ORIGIN_KEY not in caplog.text


def test_empty_key_is_rejected_before_client_construction(monkeypatch):
    def unexpected_client():
        pytest.fail("empty key reached client construction")

    monkeypatch.setattr(httpx, "Client", unexpected_client)
    with pytest.raises(ValueError, match="nonempty ASCII"):
        AubgClient(_ORIGIN_BASE, "")


@pytest.mark.parametrize(
    "endpoint,status,body",
    [
        ("me", 200, {"name": "demo", "quota": _ORIGIN_KEY}),
        ("session", 200, {"state": _ORIGIN_KEY}),
        ("result", 200, {"session_id": _ORIGIN_KEY}),
        ("start", 200, {"state": _ORIGIN_KEY}),
        ("start", 202, {"state": _ORIGIN_KEY}),
        ("start", 409, {"session_id": "s1", "state": _ORIGIN_KEY}),
        ("observe", 200, {"obs_id": _ORIGIN_KEY}),
        ("send_act", 200, {"ok": _ORIGIN_KEY}),
        ("send_act", 202, {"pending": _ORIGIN_KEY}),
        ("end", 200, {"state": _ORIGIN_KEY}),
    ],
)
def test_malformed_typed_response_does_not_quote_server_input(endpoint, status, body):
    http = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(status, json=body))
    )
    c = AubgClient(_ORIGIN_BASE, _ORIGIN_KEY, http=http)
    c._me_checked = True
    c._me_wire_version = "aubg-wire/0.1"
    args = () if endpoint == "me" else ("s1",)
    if endpoint == "send_act":
        args = ("s1", b"{}")
    with pytest.raises(AubgError) as exc:
        getattr(c, endpoint)(*args)
    assert exc.value.code == "bad_response"
    assert exc.value.status == status
    assert _ORIGIN_KEY not in json.dumps(exc.value.public())
    assert _ORIGIN_KEY not in "".join(traceback.format_exception(exc.value))


def test_redirect_not_followed_by_default():
    """A client the API client makes itself follows no redirect: a 3xx is an
    error, and no second request is sent."""
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(302, headers={"Location": "https://media.other.example/"})

    http = httpx.Client(transport=httpx.MockTransport(handle))  # httpx default
    c = AubgClient(_ORIGIN_BASE, _ORIGIN_KEY, http=http, sleep=lambda s: None)
    with pytest.raises(AubgError) as exc:
        c.file("sessions/s1/files/a.png")
    assert exc.value.status == 302
    assert [r.url.host for r in seen] == ["aubg.example"]


def test_act_202_loop_resends_identical_bytes(make_client, server_factory):
    srv = server_factory(pending=2)
    c = make_client(srv)
    sid, obs = _play_to_frame(c, srv)
    req = ActRequest(
        obs_id=obs.obs_id,
        reasoning="walk",
        chunk=[{"keys": ["w"], "repeat": 20}],
        reasoning_kind="self_report",
    )
    pendings = []
    reply = c.act(sid, req, on_pending=pendings.append)
    assert isinstance(reply, ActReply) and reply.ok
    assert len(srv.act_bodies) == 3 and len(pendings) == 2
    assert len(set(srv.act_bodies)) == 1
    assert srv.act_bodies[0] == encode_act(req)
    assert "reasoning_compacted" not in json.loads(srv.act_bodies[0])


def test_send_act_single_round_returns_pending(make_client, server_factory):
    srv = server_factory(pending=1)
    c = make_client(srv)
    sid, obs = _play_to_frame(c, srv)
    req = ActRequest(obs_id=obs.obs_id, reasoning="r", chunk=[{"repeat": 5}])
    out = c.send_act(sid, req, wait_s=5)
    assert out.pending and out.obs_id == obs.obs_id
    assert srv.requests[-1].url.params["wait"] == "5"


def test_retries_transport_errors_and_503(client, server, sleeps):
    server.inject = ["connect", 503, 502]
    me = client.me()
    assert me.name == "tester"
    assert len(server.requests) == 4
    assert sleeps == [1.0, 2.0, 4.0]


def test_retry_budget_exhausted(make_client, server, sleeps):
    c = make_client(server, max_retries=2)
    server.inject = [503, 503, 503]
    with pytest.raises(AubgError) as exc:
        c.me()
    assert exc.value.status == 503 and exc.value.code == "unavailable"
    server.inject = ["connect", "connect"]
    with pytest.raises(AubgError) as exc:
        c.me()
    assert exc.value.status == 0 and exc.value.code == "connection_error"


def test_a_retried_call_is_counted_and_logged_without_ids(
    make_client, server_factory, sleeps, caplog
):
    srv = server_factory()
    c = make_client(srv)
    sid, _obs = _play_to_frame(c, srv)
    before = c.retries
    srv.inject = ["connect", 503]
    with caplog.at_level(logging.WARNING, logger="aubg.api"):
        c.observe(sid)
    assert c.retries - before == 2
    assert c.last_retry == {"status": 503, "attempt": 3, "delay_s": 2.0}
    lines = [r.getMessage() for r in caplog.records if r.name == "aubg.api"]
    assert lines == [
        "GET /sessions/{id}/observation failed (connection failed); sending it "
        "again (attempt 2) in 1 s.",
        "GET /sessions/{id}/observation failed (HTTP 503); sending it again "
        "(attempt 3) in 2 s.",
    ]
    assert all(sid not in line for line in lines)


def test_a_call_without_retries_leaves_the_counter(client, server, sleeps):
    client.me()
    assert client.retries == 0 and client.last_retry is None


def test_path_shape_hides_ids():
    base = "https://aubg.example/v0"
    assert _path_shape(f"{base}/sessions", base) == "/sessions"
    assert (
        _path_shape(f"{base}/sessions/s-se-7df6d6d3f8a3b92f/act?wait=5", base)
        == "/sessions/{id}/act"
    )
    assert (
        _path_shape("https://other.example/x/files/f.png", base) == "/{id}/files/{id}"
    )


class _Wake:
    """A start answered ``waking`` 503s for *waking* tries, then 202; a fake clock
    that each retry pause moves on."""

    def __init__(self, waking: int, extra: dict | None = None) -> None:
        self.waking = waking
        self.extra = extra if extra is not None else {"waking": True}
        self.now = 0.0
        self.starts = 0
        self.sleeps: list[float] = []

    def handler(self, request):
        if request.method != "POST":  # the client's version check (GET /me)
            return httpx.Response(
                200,
                json={"name": "x", "quota": {"sessions_at_once": 1, "wall_cap_s": 1}},
            )
        self.starts += 1
        self.now += 130.0  # the server holds each try about 130 s
        if self.starts <= self.waking:
            return httpx.Response(
                503,
                json={
                    "detail": "your game machine is starting (a few minutes): send "
                    "the same start again",
                    "code": "unavailable",
                    **self.extra,
                },
                headers={"Retry-After": "20"},
            )
        return httpx.Response(202, json={"session_id": "sess-1", "state": "queued"})

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.now += s

    def client(self) -> AubgClient:
        return AubgClient(
            "http://h/v0",
            _ORIGIN_KEY,
            http=httpx.Client(transport=httpx.MockTransport(self.handler)),
            sleep=self.sleep,
            clock=lambda: self.now,
        )


def test_a_start_waits_for_its_waking_machine_past_the_try_count():
    # A start made while the machine was stopping opened on try 5 of 5; a slower
    # wake must not end the start in error.
    wake = _Wake(waking=7)  # 7 waking answers, about 17.5 min
    view = wake.client().start("m + h", client_token="tok-12345678")
    assert view.session_id == "sess-1" and wake.starts == 8
    assert wake.sleeps == [20.0] * 7


def test_a_waking_start_gives_up_after_its_time_budget():
    wake = _Wake(waking=100)
    with pytest.raises(AubgError) as exc:
        wake.client().start("m + h", client_token="tok-12345678")
    assert exc.value.status == 503 and exc.value.body.get("waking") is True
    # 150 s a try: the try at 20 min since the first waking answer is the last.
    assert wake.starts == 9 and wake.now >= 20 * 60


def test_a_start_not_marked_waking_keeps_the_try_count():
    wake = _Wake(waking=100, extra={})
    with pytest.raises(AubgError):
        wake.client().start("m + h", client_token="tok-12345678")
    assert wake.starts == 5  # max_retries, as before


class _RegionServer:
    """Answers every start with one refusal; a GET (the client's version check)
    gets ``/me``."""

    def __init__(self, status: int, code: str, retry_after: str | None = None):
        self.status, self.code, self.retry_after = status, code, retry_after
        self.starts = 0
        self.sleeps: list[float] = []

    def handler(self, request):
        if request.method != "POST":
            return httpx.Response(
                200,
                json={"name": "x", "quota": {"sessions_at_once": 1, "wall_cap_s": 1}},
            )
        self.starts += 1
        headers = {"Retry-After": self.retry_after} if self.retry_after else None
        detail = "this key plays in seoul only: send region auto or seoul"
        return httpx.Response(
            self.status, json={"detail": detail, "code": self.code}, headers=headers
        )

    def client(self) -> AubgClient:
        return AubgClient(
            "http://h/v0",
            "k",
            http=httpx.Client(transport=httpx.MockTransport(self.handler)),
            sleep=self.sleeps.append,
        )


def test_a_start_in_the_wrong_region_is_final_and_never_retried():
    # The other region's answer cannot change, so it is a final 403
    # region_not_allowed, never retried.
    server = _RegionServer(403, "region_not_allowed")
    with pytest.raises(AubgError) as exc:
        server.client().start("m + h", client_token="tok-12345678", region="oregon")
    assert exc.value.status == 403
    assert ErrorCode(exc.value.code) is ErrorCode.region_not_allowed
    assert "seoul only" in exc.value.detail
    assert server.starts == 1 and server.sleeps == []


def test_a_full_region_is_still_retried():
    # 503 region_unavailable means only that no game machine is free there.
    server = _RegionServer(503, "region_unavailable", retry_after="3")
    with pytest.raises(AubgError) as exc:
        server.client().start("m + h", client_token="tok-12345678", region="seoul")
    assert exc.value.status == 503 and exc.value.code == "region_unavailable"
    assert server.starts == 5 and server.sleeps == [3.0] * 4


def test_429_honours_retry_after(sleeps):
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(
                429,
                json={"detail": "slow", "code": "rate_limited"},
                headers={"Retry-After": "7"},
            )
        return httpx.Response(
            200, json={"name": "x", "quota": {"sessions_at_once": 1, "wall_cap_s": 1}}
        )

    c = AubgClient(
        "http://h/v0",
        "k",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=sleeps.append,
    )
    assert c.me().name == "x"
    assert sleeps == [7.0]


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_never_retries_client_errors(sleeps, status):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status, json={"detail": "no", "code": "bad_request"})

    c = AubgClient(
        "http://h/v0",
        "k",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=sleeps.append,
    )
    with pytest.raises(AubgError) as exc:
        c.me()
    assert exc.value.status == status and exc.value.detail == "no"
    assert len(calls) == 1 and sleeps == []


def test_error_without_code_gets_fallback(sleeps):
    def handler(request):
        return httpx.Response(404, json={"detail": "Not Found"})

    c = AubgClient(
        "http://h/v0", "k", http=httpx.Client(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(AubgError) as exc:
        c.session("sess-9")
    assert exc.value.code == "not_found"


def test_wrapped_error_body_is_unwrapped():
    def handler(request):
        body = {
            "detail": {
                "detail": "open",
                "code": "session_open",
                "session_id": "sess-7",
                "state": "playing",
            }
        }
        return httpx.Response(409, json=body)

    c = AubgClient(
        "http://h/v0", "k", http=httpx.Client(transport=httpx.MockTransport(handler))
    )
    c._me_checked = True  # skip /me for this test
    created = c.start("m + h", client_token="tok-12345678")
    assert created.session_id == "sess-7"


def test_act_errors_surface_detail(client, server):
    sid, obs = _play_to_frame(client, server)
    stale = ActRequest(obs_id="000099", reasoning="r", chunk=[{"repeat": 5}])
    with pytest.raises(AubgError) as exc:
        client.act(sid, stale)
    assert exc.value.status == 409 and exc.value.code == "obs_stale"
    assert exc.value.detail == "that frame is no longer waiting"


def test_full_game_end_and_result(client, server):
    sid, obs = _play_to_frame(client, server)
    with pytest.raises(AubgError) as exc:
        client.result(sid)
    assert exc.value.code == "not_done"
    while True:
        r = client.act(
            sid, ActRequest(obs_id=obs.obs_id, reasoning="r", chunk=[{"repeat": 5}])
        )
        if r.done:
            break
        obs = r.next_observation()
    assert isinstance(client.observe(sid, 0), ObservationEnded)
    res = client.result(sid)
    assert res.reason == "died" and res.outcome.placement == 41
    assert client.end(sid).state is SessionState.done


def test_requires_base_url():
    with pytest.raises(ValueError):
        AubgClient("", "k")


def _last_end_body(server):
    (req,) = [r for r in server.requests if r.url.path.endswith("/end")][-1:]
    return json.loads(req.content) if req.content else None


def test_end_sends_the_calls_no_act_carried_and_no_body_without_them(client, server):
    from aubg.wire.models import Usage

    sid, _obs = _play_to_frame(client, server)
    client.end(sid)
    assert _last_end_body(server) is None  # the plain end, byte for byte
    # On the ended game the end only reports the usage.
    client.end(sid, usage=Usage(provider="openai", calls=1, input_tokens=900))
    assert _last_end_body(server) == {
        "usage": {"provider": "openai", "calls": 1, "input_tokens": 900}
    }
