from __future__ import annotations

import io
import json
import sys

import httpx
import pytest

from aubg.api import KEY_INVALID_HINT, AubgError
from aubg.cli import build_parser, main


@pytest.mark.parametrize(
    "args, expected", [([], "all"), (["--step-frames", "sheet_last"], "sheet_last")]
)
def test_play_frame_default_and_opt_out(args, expected):
    assert (
        build_parser().parse_args(["play", "--adapter", "scripted", *args]).step_frames
        == expected
    )


@pytest.mark.parametrize("value", ["1", "10", "1200"])
def test_play_max_acts_takes_a_positive_whole_number(value):
    ns = build_parser().parse_args(
        ["play", "--adapter", "scripted", "--max-acts", value]
    )
    assert ns.max_acts == int(value)


@pytest.mark.parametrize("value", ["0", "-5", "1.5", "ten", ""])
def test_play_max_acts_refuses_zero_negative_and_non_integers(value, capsys):
    with pytest.raises(SystemExit) as info:
        build_parser().parse_args(
            ["play", "--adapter", "scripted", f"--max-acts={value}"]
        )
    assert info.value.code == 2
    assert "a whole number, 1 or more" in capsys.readouterr().err


@pytest.fixture
def run(client, tmp_path, capsys):
    def go(*argv: str) -> tuple[int, dict]:
        code = main(
            ["--runs-dir", str(tmp_path), *argv], client_factory=lambda args: client
        )
        out = capsys.readouterr().out
        return code, json.loads(out) if out.strip() else {}

    return go


@pytest.mark.parametrize("args", [["--help"], ["--adapter", "unknown-adapter"]])
def test_play_lists_only_participant_adapters(args, capsys):
    with pytest.raises(SystemExit) as exit_info:
        build_parser().parse_args(["play", *args])
    assert exit_info.value.code == (0 if args == ["--help"] else 2)
    output = capsys.readouterr()
    listing = output.out + output.err
    assert "scripted" not in listing
    assert "openai" in listing and "antigravity" in listing


def test_parser_has_every_command():
    sub = next(a for a in build_parser()._actions if a.dest == "command")
    assert set(sub.choices) == {
        "me",
        "start",
        "status",
        "observe",
        "act",
        "frames",
        "end",
        "result",
        "play",
        "watch",
        "regions",
        "mcp",
        "doctor",
        "model-view",
    }


def test_cli_session_flow(run, tmp_path):
    code, me = run("me")
    assert code == 0 and me["name"] == "tester"
    code, started = run("start", "--label", "m + h", "--token", "tok-12345678")
    assert started["session_id"] == "sess-1"
    assert (tmp_path / "current").read_text().strip() == "sess-1"
    code, view = run("status")
    assert view["state"] == "queued"
    code, obs = run("observe", "--wait", "0")
    assert obs == {
        "waiting": False,
        "state": "queued",
        "ending": False,
        "machine_start": None,
    }
    code, obs = run("observe", "--wait", "0")
    assert obs["obs_id"] == "000001" and obs["files"]["image"].endswith(".png")
    chunk = tmp_path / "chunk.json"
    chunk.write_text(json.dumps([{"keys": ["w"], "repeat": 10}]))
    code, reply = run(
        "act", "--obs-id", "000001", "--reasoning", "walk", "--chunk", f"@{chunk}"
    )
    assert code == 0 and reply["obs_id"] == "000002"
    code, frames = run("frames", "--which", "both")
    assert len(frames["frames"]) == 2
    code, refused = run(
        "act", "--obs-id", "000002", "--reasoning", "x", "--chunk", '[{"keys":["Q"]}]'
    )
    assert code == 1 and refused["code"] == "unknown_key"
    code, early = run("result")
    assert code == 1 and early["code"] == "not_done"
    code, ended = run("end")
    assert ended["ending"] is True
    code, res = run("result")
    assert code == 0 and res["reason"] == "participant_end"


@pytest.mark.parametrize(
    "base_url, yes, tty, answer, starts",
    [
        ("https://localhost.example/v0", False, False, "y", False),
        ("https://api.example/v0", True, False, "", True),
        ("https://api.example/v0", False, True, "y", True),
        ("https://api.example/v0", False, True, "n", False),
        ("https://api.example/v0", False, True, "", False),
        ("http://localhost:8000/v0", False, False, "", True),
        ("http://127.0.0.1/v0", False, False, "", True),
        ("http://[::1]:8000/v0", False, False, "", True),
    ],
)
def test_scripted_game_confirmation(
    base_url,
    yes,
    tty,
    answer,
    starts,
    server,
    make_client,
    tmp_path,
    monkeypatch,
    capsys,
):
    stdin = io.StringIO(answer)
    monkeypatch.setattr(stdin, "isatty", lambda: tty)
    monkeypatch.setattr(sys, "stdin", stdin)
    argv = ["--runs-dir", str(tmp_path), "play", "--adapter", "scripted"]
    if yes:
        argv.append("--yes")
    code = main(argv, client_factory=lambda _: make_client(server, base_url=base_url))
    assert code == (0 if starts else 1)
    assert len(server.sessions) == int(starts)
    warning = "This starts a real game and uses 1 of your 3 games left (aubg me)."
    output = capsys.readouterr().err
    remote = base_url.startswith("https")
    assert (warning in output) == remote
    assert ("aubg doctor" in output) == remote
    assert ("Start the game?" in output) == (remote and tty and not yes)
    if not starts:
        assert [(r.method, r.url.path) for r in server.requests] == [("GET", "/v0/me")]


def test_scripted_game_unknown_allowance(
    server, make_client, tmp_path, monkeypatch, capsys
):
    response = server._me().json()
    del response["quota"]["games_left"]
    monkeypatch.setattr(server, "_me", lambda: httpx.Response(200, json=response))
    code = main(
        ["--runs-dir", str(tmp_path), "play", "--adapter", "scripted"],
        client_factory=lambda _: make_client(server, base_url="https://api.example/v0"),
    )
    assert code == 1 and not server.sessions
    assert "uses 1 of your key's games." in capsys.readouterr().err


def test_cli_play_scripted(run):
    code, summary = run("play", "--adapter", "scripted")
    assert code == 0 and summary["acts"] == 3
    assert summary["result"]["reason"] == "died"


@pytest.mark.parametrize("state", ["queued", "starting", "playing"])
def test_play_refuses_implicit_attachment_without_touching_game(
    client, server, tmp_path, capsys, state
):
    sid = client.start("first client", client_token="tok-first-client").session_id
    server.sessions[sid]["state"] = state
    server.requests.clear()
    code = main(
        [
            "--runs-dir",
            str(tmp_path),
            "play",
            "--adapter",
            "scripted",
            "--max-acts",
            "1",
        ],
        client_factory=lambda args: client,
    )
    output = capsys.readouterr()
    assert code == 1
    error = json.loads(output.out)
    assert error["code"] == "session_open" and error["status"] == 409
    assert f"Game {sid} is already open" in error["detail"]
    assert f"--session {sid}" in error["detail"]
    assert "test-participant-key" not in output.out + output.err
    assert not server.act_bodies
    assert not server.ended
    assert server.sessions[sid]["state"] == state
    assert [(r.method, r.url.path) for r in server.requests] == [
        ("POST", "/v0/sessions")
    ]
    assert not (tmp_path / "current").exists()


def test_play_explicit_session_resumes_and_can_end(run, client, server):
    sid = client.start("first client", client_token="tok-first-client").session_id
    server.requests.clear()
    code, summary = run(
        "play", "--adapter", "scripted", "--session", sid, "--max-acts", "1"
    )
    assert code == 0 and summary["session_id"] == sid and summary["acts"] == 1
    assert summary["result"]["reason"] == "participant_end"
    assert server.sessions[sid]["state"] == "done"
    assert any(r.url.path.endswith("/end") for r in server.requests)
    assert not any(
        r.method == "POST" and r.url.path == "/v0/sessions" for r in server.requests
    )


def test_doctor_without_env(monkeypatch, capsys):
    monkeypatch.delenv("AUBG_API_KEY", raising=False)
    monkeypatch.delenv("AUBG_BASE_URL", raising=False)
    code = main(["doctor"])
    report = json.loads(capsys.readouterr().out)
    assert code == 1 and report["api_key_set"] is False
    assert "pillow (extra media)" in report["extras"]


def test_doctor_with_key(monkeypatch, client, capsys):
    monkeypatch.setenv("AUBG_API_KEY", "x")
    monkeypatch.setenv("AUBG_BASE_URL", "http://testserver/v0")
    code = main(["doctor"], client_factory=lambda args: client)
    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert report["me"]["wire_compatible"] is True
    assert report["me"]["games_left"] == 3
    assert "clock_skew_s" in report["me"]


def test_cli_start_sends_harness_version(run, server):
    code, started = run(
        "start",
        "--label",
        "m + h",
        "--model",
        "m",
        "--harness",
        "h",
        "--harness-version",
        "hv1-0123456789ab",
        "--reasoning-budget",
        "xhigh",
    )
    assert code == 0
    agent = server.sessions[started["session_id"]]["body"]["agent"]
    assert agent["harness_version"] == "hv1-0123456789ab"
    assert agent["reasoning_budget"] == "xhigh"


def test_cli_start_refuses_a_long_harness_version(run):
    with pytest.raises(SystemExit):
        run("start", "--label", "m + h", "--harness-version", "x" * 121)


def test_cli_start_ignores_harness_version_without_agent(
    client, server, tmp_path, capsys
):
    code = main(
        ["--runs-dir", str(tmp_path), "start", "--label", "m + h"]
        + ["--harness-version", "hv1-x"],
        client_factory=lambda args: client,
    )
    out, err = capsys.readouterr()
    assert code == 0
    assert "ignored" in err
    started = json.loads(out)
    assert "agent" not in server.sessions[started["session_id"]]["body"]


@pytest.mark.parametrize(
    ("argv", "want"),
    [
        ([], {}),
        (
            ["--compat-billing", "api"],
            {"self_hosted": False, "provider": "openai-compat"},
        ),
    ],
)
def test_compat_billing_says_whether_the_usage_is_priced(run, monkeypatch, argv, want):
    import aubg.adapters

    seen: dict = {}

    class Stop(Exception):
        pass

    def capture(name, **kwargs):
        seen.update(kwargs)
        raise Stop

    monkeypatch.setattr(aubg.adapters, "get_adapter", capture)
    with pytest.raises(Stop):
        run(
            "play",
            "--adapter",
            "openai-compat",
            "--compat-base-url",
            "http://x/v1",
            *argv,
        )
    assert {k: seen[k] for k in want} == want
    assert want or "self_hosted" not in seen  # the adapter's own default: self-hosted


# ------------------------------------------------------------ a revoked key's 401

REVOKED = {
    "code": "key_revoked",
    "detail": (
        "the participant key was revoked after a security violation in game s-7: "
        "a new window opened on the game machine (security event "
        "sec-20261121T055640Z-ea0f42). Do not apply for a new key; if it looks like "
        "a false positive, report it with the security event id"
    ),
    "security_event_id": "sec-20261121T055640Z-ea0f42",
    "session_id": "s-7",
}


class _Refusing:
    """A server that answers every call with one 401 body."""

    def __init__(self, body: dict) -> None:
        self.body = body

    def handle(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json=self.body)


@pytest.mark.parametrize(
    "argv", [("me",), ("play", "--adapter", "scripted", "--max-acts", "1")]
)
def test_a_key_revoked_for_a_violation_prints_the_cause_and_the_event(
    argv, make_client, tmp_path, capsys
):
    client = make_client(_Refusing(REVOKED))
    code = main(
        ["--runs-dir", str(tmp_path), *argv], client_factory=lambda args: client
    )
    assert code == 1
    assert json.loads(capsys.readouterr().out) == {
        "ok": False,
        "status": 401,
        **REVOKED,
    }


def test_the_error_object_carries_the_security_event(make_client):
    client = make_client(_Refusing(REVOKED))
    with pytest.raises(AubgError) as raised:
        client.me()
    err = raised.value
    assert err.code == "key_revoked" and err.detail == REVOKED["detail"]
    assert err.security_event_id == "sec-20261121T055640Z-ea0f42"
    assert err.public()["session_id"] == "s-7"


def test_doctor_shows_why_a_key_was_revoked(monkeypatch, make_client, capsys):
    monkeypatch.setenv("AUBG_API_KEY", "x")
    monkeypatch.setenv("AUBG_BASE_URL", "http://testserver/v0")
    client = make_client(_Refusing(REVOKED))
    assert main(["doctor"], client_factory=lambda args: client) == 1
    me = json.loads(capsys.readouterr().out)["me"]
    assert me == {"ok": False, **REVOKED}


def test_a_key_invalid_refusal_prints_the_address_hint(make_client, tmp_path, capsys):
    # aubg #323: a key works only at the address that issued it.
    body = {"code": "key_invalid", "detail": "the participant key is not valid"}
    client = make_client(_Refusing(body))
    code = main(["--runs-dir", str(tmp_path), "me"], client_factory=lambda args: client)
    assert code == 1
    assert json.loads(capsys.readouterr().out) == {
        "ok": False,
        "status": 401,
        "code": "key_invalid",
        "detail": body["detail"],
        "hint": KEY_INVALID_HINT,
    }


def test_other_key_refusals_print_as_before(make_client, tmp_path, capsys):
    # An operator's revocation has no event: nothing is added.
    body = {"code": "key_revoked", "detail": "revoked", "session_id": "s-7"}
    client = make_client(_Refusing(body))
    code = main(["--runs-dir", str(tmp_path), "me"], client_factory=lambda args: client)
    assert code == 1
    assert json.loads(capsys.readouterr().out) == {
        "ok": False,
        "status": 401,
        "code": body["code"],
        "detail": body["detail"],
    }


@pytest.mark.parametrize("command", [["doctor"], ["me"]])
@pytest.mark.parametrize("base", ["aubg.example/v0", "https://aubg.example:0/v0"])
def test_cli_names_a_bad_base_url_without_a_traceback(monkeypatch, command, base):
    monkeypatch.setenv("AUBG_BASE_URL", base)
    monkeypatch.setenv("AUBG_API_KEY", "test-key")
    with pytest.raises(SystemExit) as exc:
        main(command)
    assert "base_url must be an http(s) URL" in str(exc.value.code)
    assert "test-key" not in str(exc.value.code)


def test_mcp_server_names_a_bad_base_url(monkeypatch, capsys):
    from aubg.mcp import server as mcp_server

    monkeypatch.setenv("AUBG_BASE_URL", "aubg.example/v0")
    monkeypatch.setenv("AUBG_API_KEY", "test-key")
    assert mcp_server.main([]) == 2
    assert "base_url must be an http(s) URL" in capsys.readouterr().err
