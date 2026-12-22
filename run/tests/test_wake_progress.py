"""Optional preparation progress survives the typed API and aubg me output."""

import argparse
import json

import httpx
import pytest

from aubg.api import AubgClient
from aubg.cli import cmd_me
from aubg.wire.models import Me

BASE = {
    "name": "sample",
    "quota": {"sessions_at_once": 1, "wall_cap_s": 21600},
    "session": None,
}
PROGRESS = {"phase": "warming", "since": "2026-11-19T12:00:00+00:00", "elapsed_s": 60}


@pytest.mark.parametrize(
    "extra, expected",
    [
        ({}, None),
        ({"pending_starts": None}, None),
        ({"pending_starts": []}, []),
        ({"pending_starts": [PROGRESS]}, [PROGRESS]),
    ],
)
def test_old_absence_is_unknown_and_reported_progress_reaches_aubg_me(
    capsys, extra, expected
):
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(200, json={**BASE, **extra})
    )
    with httpx.Client(transport=transport) as http:
        client = AubgClient("http://test/v0", "test-key", http=http)
        assert client.me().model_dump(mode="json")["pending_starts"] == expected
        assert cmd_me(client, argparse.Namespace()) == 0
    assert json.loads(capsys.readouterr().out)["pending_starts"] == expected


def test_response_additions_remain_tolerated():
    value = Me.model_validate(
        {**BASE, "future": True, "pending_starts": [{**PROGRESS, "future": True}]}
    )
    assert value.model_dump(mode="json")["pending_starts"] == [PROGRESS]
