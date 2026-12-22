"""A start from an agent's tool call answers within the tool's limit.

The MCP ``start_match`` and ``aubg start`` ask the server to hold a start for a
waking game machine at most 45 s, return ``waking`` at once, and send the same client
token on the next call, so the machine kept for it is the one that gets the game.
"""

from __future__ import annotations

import json

import httpx
import pytest

from aubg.api import AubgClient, AubgError, is_waking
from aubg.cli import EXIT_WAKING, main
from aubg.mcp import server as mcp
from aubg.store import PENDING_START_S, pending_start_token, save_pending_start
from aubg.tool_start import TOOL_START_WAIT_S, start_from_tool

WAKING = {
    "detail": "your game machine is starting (a few minutes): send the same start "
    "again",
    "code": "unavailable",
    "waking": True,
}


class Server:
    """Answers *waking* starts with the waking 503, then 202; records each start."""

    def __init__(
        self, waking: int, extra: dict | None = None, rules: dict | None = None
    ) -> None:
        self.waking = waking
        self.rules = rules or {}
        self.body = WAKING if extra is None else {**WAKING, **extra}
        self.posts: list[httpx.Request] = []
        self.sleeps: list[float] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.endswith("/me"):
            return httpx.Response(
                200,
                json={"name": "x", "quota": {"sessions_at_once": 1, "wall_cap_s": 1}},
            )
        if request.method == "GET" and "/sessions/" in path:
            return httpx.Response(
                200,
                json={
                    "session_id": "sess-1",
                    "label": "m + h",
                    "map": "sanhok",
                    "track": "t1",
                    "state": "starting",
                    "created": "2026-11-20T10:30:24Z",
                    "step": 0,
                    "acts_used": 0,
                    "wall_s": 0.0,
                    "wall_cap_s": 21600,
                    "rules": self.rules,
                },
            )
        self.posts.append(request)
        if len(self.posts) <= self.waking:
            return httpx.Response(503, json=self.body, headers={"Retry-After": "20"})
        return httpx.Response(202, json={"session_id": "sess-1", "state": "starting"})

    def tokens(self) -> list[str]:
        return [json.loads(r.content)["client_token"] for r in self.posts]

    def client(self) -> AubgClient:
        return AubgClient(
            "http://h/v0",
            "test-key",
            http=httpx.Client(transport=httpx.MockTransport(self.handler)),
            sleep=self.sleeps.append,
        )


def test_a_short_start_asks_for_its_hold_and_raises_waking_at_once():
    gw = Server(waking=100)
    with pytest.raises(AubgError) as exc:
        gw.client().start("m + h", client_token="tok-12345678", waking_wait_s=45)
    assert is_waking(exc.value)
    assert len(gw.posts) == 1 and gw.sleeps == []
    assert gw.posts[0].url.params["wait"] == "45"


def test_a_start_without_a_short_wait_sends_no_wait_and_keeps_waiting():
    gw = Server(waking=3)
    created = gw.client().start("m + h", client_token="tok-12345678")
    assert created.session_id == "sess-1" and len(gw.posts) == 4
    assert all("wait" not in r.url.params for r in gw.posts)


def test_a_short_start_keeps_the_try_count_for_other_503s():
    gw = Server(waking=100, extra={"waking": False})
    with pytest.raises(AubgError) as exc:
        gw.client().start("m + h", client_token="tok-12345678", waking_wait_s=45)
    assert not is_waking(exc.value) and len(gw.posts) == 5  # max_retries, as before


def test_the_next_start_sends_the_token_its_machine_is_kept_for(tmp_path):
    gw = Server(waking=2)
    client = gw.client()
    for _ in range(2):
        with pytest.raises(AubgError):
            start_from_tool(client, "m + h", runs_root=tmp_path)
    created = start_from_tool(client, "m + h", runs_root=tmp_path)
    assert created.session_id == "sess-1"
    assert len(set(gw.tokens())) == 1
    assert gw.posts[0].url.params["wait"] == str(int(TOOL_START_WAIT_S))
    # The game exists: the next start is a new one with a new token.
    assert pending_start_token("m + h", tmp_path) is None


def test_another_label_or_an_old_pending_start_gets_a_new_token(tmp_path):
    save_pending_start("m + h", "tok-old-00000", tmp_path, now=1000.0)
    assert pending_start_token("m + h", tmp_path, now=1000.0 + 60) == "tok-old-00000"
    assert pending_start_token("other", tmp_path, now=1000.0 + 60) is None
    later = 1000.0 + PENDING_START_S + 1
    assert pending_start_token("m + h", tmp_path, now=later) is None


def test_mcp_start_match_returns_waking_in_time_then_the_same_start_plays(
    tmp_path, rules_dict_factory
):
    gw = Server(waking=1, rules=rules_dict_factory())
    ctx = mcp.ToolContext(gw.client(), runs_root=tmp_path, spawn=lambda job: None)
    first = mcp.tool_start_match(ctx, "m + h", model="m", harness="h")
    data = first.data
    assert data["ok"] is False and data["waking"] is True
    assert data["client_token"] == gw.tokens()[0]
    assert "call the same start again" in data["detail"].lower()
    second = mcp.tool_start_match(ctx, "m + h", model="m", harness="h")
    assert second.data["session_id"] == "sess-1"
    assert gw.tokens()[0] == gw.tokens()[1]


def test_aubg_start_exits_waking_then_the_same_command_plays(tmp_path, capsys):
    gw = Server(waking=1)
    client = gw.client()
    argv = ["--runs-dir", str(tmp_path), "start", "--label", "m + h"]
    assert main(argv, client_factory=lambda args: client) == EXIT_WAKING
    out = json.loads(capsys.readouterr().out)
    assert out["waking"] is True and out["retry_after_s"] == 20
    assert main(argv, client_factory=lambda args: client) == 0
    assert json.loads(capsys.readouterr().out)["session_id"] == "sess-1"
    assert gw.tokens()[0] == gw.tokens()[1]
