"""A server's maintenance: ``Me.maintenance`` reaches ``aubg me``, and a start refused
503 ``maintenance`` raises at once with the server's code, words and Retry-After."""

import argparse
import json

import httpx
import pytest

from aubg.api import AubgClient, AubgError
from aubg.cli import cmd_me
from aubg.wire.models import ErrorBody, ErrorCode, Maintenance, Me

BASE = {
    "name": "sample",
    "quota": {"sessions_at_once": 1, "wall_cap_s": 21600},
    "session": None,
}
ON = {
    "active": True,
    "ends_at": "2030-01-02T01:00:00Z",
    "next_start": "2030-01-02T00:00:00Z",
    "next_end": "2030-01-02T01:00:00Z",
    "daily": "00:00-01:00 UTC every day",
    "note": None,
}
WORDS = "daily maintenance: new games open again at 2030-01-02T01:00:00Z"


@pytest.mark.parametrize(
    "extra, expected",
    # A server that does not report paused settings: ``paused`` reads null.
    [({}, None), ({"maintenance": ON}, {**ON, "paused": None})],
)
def test_maintenance_reaches_aubg_me_and_its_absence_is_unknown(
    capsys, extra, expected
):
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(200, json={**BASE, **extra})
    )
    with httpx.Client(transport=transport) as http:
        client = AubgClient("http://test/v0", "test-key", http=http)
        me = client.me()
        assert me.model_dump(mode="json")["maintenance"] == expected
        assert cmd_me(client, argparse.Namespace()) == 0
    assert json.loads(capsys.readouterr().out)["maintenance"] == expected


def test_the_maintenance_models_tolerate_additions():
    me = Me.model_validate({**BASE, "maintenance": {**ON, "future": 1}})
    assert me.maintenance == Maintenance(**ON)
    body = ErrorBody.model_validate({"code": "maintenance", "detail": WORDS})
    assert body.code is ErrorCode.maintenance


def test_a_start_in_maintenance_raises_at_once_with_its_retry_after():
    sent = []
    waits = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/me"):
            return httpx.Response(200, json={**BASE, "wire_version": "aubg-wire/0.1"})
        sent.append(request.url.path)
        return httpx.Response(
            503,
            json={"code": "maintenance", "detail": WORDS},
            headers={"Retry-After": "3000"},
        )

    with httpx.Client(transport=httpx.MockTransport(answer)) as http:
        client = AubgClient("http://test/v0", "test-key", http=http, sleep=waits.append)
        with pytest.raises(AubgError) as err:
            client.start("model + harness", client_token="tok-00000001")
    assert (err.value.status, err.value.code, err.value.detail) == (
        503,
        "maintenance",
        WORDS,
    )
    assert err.value.retry_after == 3000.0
    assert len(sent) == 1 and waits == []  # no game until it ends: not retried


def test_another_503_is_still_retried():
    sent = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/me"):
            return httpx.Response(200, json={**BASE, "wire_version": "aubg-wire/0.1"})
        sent.append(request.url.path)
        return httpx.Response(503, json={"code": "unavailable", "detail": "retry"})

    with httpx.Client(transport=httpx.MockTransport(answer)) as http:
        client = AubgClient(
            "http://test/v0", "test-key", http=http, sleep=lambda _s: None
        )
        with pytest.raises(AubgError) as err:
            client.start("model + harness", client_token="tok-00000002")
    assert err.value.code == "unavailable" and err.value.retry_after is None
    assert len(sent) == client.max_retries
