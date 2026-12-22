from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from aubg import cli
from aubg.adapters.scripted import ScriptedAdapter
from aubg.api import KEY_INVALID_HINT, AubgError
from aubg.cli import build_parser, main
from aubg.harness.loop import RunSummary, resume_words
from aubg.harness.version import REFERENCE_RULES
from aubg.wire.models import Setting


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
    still = "running" if state == "playing" else "waiting to start"
    assert error["detail"].startswith(
        f"Your game is still {still}. Resume with: aubg play --session {sid} "
    )
    assert "did not attach" in error["detail"]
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


def _stop_at(monkeypatch, client, call, error):
    def stop(*args, **kwargs):
        raise error

    monkeypatch.setattr(client, call, stop)


@pytest.mark.parametrize("resumed", [False, True])
def test_play_interrupted_says_how_to_resume(run, client, server, monkeypatch, resumed):
    extra = []
    if resumed:
        sid = client.start("first", client_token="tok-first-client").session_id
        extra = ["--session", sid]
    _stop_at(monkeypatch, client, "act", KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt) as stopped:
        run("play", "--adapter", "scripted", *extra)
    (sid,) = server.sessions
    assert server.sessions[sid]["state"] == "playing" and not server.ended
    assert stopped.value.__notes__ == [
        f"Your game is still running. Resume with: aubg play --session {sid}"
        " (add the --adapter and options you used). Resume within about 25 minutes,"
        " or the game ends as agent_timeout."
    ]


@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_play_terminated_closes_the_adapter_and_says_how_to_resume(
    run, client, server, monkeypatch, capsys, name
):
    number = getattr(signal, name, None)
    if number is None:
        pytest.skip(f"this system has no {name}")
    before = signal.getsignal(number)
    closed = []
    monkeypatch.setattr(
        ScriptedAdapter, "close", lambda self: closed.append(self), raising=False
    )

    def terminated(*args, **kwargs):
        signal.raise_signal(number)

    monkeypatch.setattr(client, "act", terminated)
    with pytest.raises(SystemExit) as stopped:
        run("play", "--adapter", "scripted")
    assert stopped.value.code == 128 + number
    (sid,) = server.sessions
    assert server.sessions[sid]["state"] == "playing" and not server.ended
    assert (
        f"aubg: Your game is still running. Resume with: aubg play --session {sid}"
        in (capsys.readouterr().err)
    )
    assert len(closed) == 1 and signal.getsignal(number) is before


@pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="no SIGHUP here")
def test_play_under_nohup_goes_on_after_a_hang_up(run, client, monkeypatch):
    before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    act = client.act

    def hung_up(*args, **kwargs):
        signal.raise_signal(signal.SIGHUP)
        return act(*args, **kwargs)

    monkeypatch.setattr(client, "act", hung_up)
    try:
        code, summary = run("play", "--adapter", "scripted")
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, before)
    assert code == 0 and summary["result"]["reason"] == "died"


@pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="no SIGHUP here")
def test_play_whose_terminal_is_gone_still_leaves_as_a_hang_up(
    run, client, monkeypatch
):
    class Gone:
        def write(self, text):
            raise OSError(5, "Input/output error")

        def flush(self):
            raise OSError(5, "Input/output error")

    def closed(*args, **kwargs):
        monkeypatch.setattr("sys.stderr", Gone())
        signal.raise_signal(signal.SIGHUP)

    def second(sid):  # a closing terminal often sends two
        signal.raise_signal(signal.SIGHUP)
        raise httpx.ConnectError("no network")

    monkeypatch.setattr(client, "act", closed)
    monkeypatch.setattr(client, "peek", second)
    with pytest.raises(SystemExit) as stopped:
        run("play", "--adapter", "scripted")
    assert stopped.value.code == 128 + signal.SIGHUP


def test_play_names_its_game_at_the_start(client, server, tmp_path, capsys):
    argv = ["--runs-dir", str(tmp_path), "play", "--adapter", "scripted"]
    assert main(argv, client_factory=lambda args: client) == 0
    (sid,) = server.sessions
    lines = capsys.readouterr().err.splitlines()
    (at,) = [n for n, line in enumerate(lines) if f"--session {sid}" in line]
    assert lines[at].endswith(
        f"Your game is {sid}. If this command stops, the game goes on without you."
        f" Continue with: aubg play --session {sid} and the same options."
        " Resume within about 25 minutes, or the game ends as agent_timeout."
    )
    assert at < next(n for n, line in enumerate(lines) if "act 1" in line)


def test_the_time_to_resume_follows_the_game_and_its_rules():
    assert "resume now" in resume_words("s", "playing", Setting.realtime)
    assert resume_words("s", None, Setting.standard) == (
        "Your game may still be running. Resume with: aubg play --session s"
        " (add the --adapter and options you used). Resume within about 25 minutes,"
        " or the game ends as agent_timeout."
    )
    for budget_s, misses, words in [
        (60.0, 3, "3 minutes"),
        (30.0, 1, "1 minute,"),
        (60.0, 19, "15 minutes"),  # rounded down: never past the end
    ]:
        rules = REFERENCE_RULES.model_copy(
            update={"decision_budget_s": budget_s, "max_misses_in_row": misses}
        )
        assert f"about {words}" in resume_words("s", "playing", Setting.standard, rules)


def test_play_interrupted_in_the_queue_says_so(run, client, monkeypatch):
    _stop_at(monkeypatch, client, "observe", KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt) as stopped:
        run("play", "--adapter", "scripted")
    assert "Your game is still waiting to start. Resume" in stopped.value.__notes__[0]
    assert "within" not in stopped.value.__notes__[0]  # nothing is missed yet


def test_play_interrupted_after_the_game_says_nothing(run, client, monkeypatch):
    _stop_at(monkeypatch, client, "result", KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt) as stopped:
        run("play", "--adapter", "scripted")
    assert not hasattr(stopped.value, "__notes__")


def test_play_interrupted_offline_asks_once(run, client, server, monkeypatch):
    asked = []

    def offline(method, url, **kwargs):
        asked.append((method, kwargs["timeout"]))
        raise httpx.ConnectError("no network")

    def stop(*args, **kwargs):
        monkeypatch.setattr(client._http, "request", offline)
        raise KeyboardInterrupt

    monkeypatch.setattr(client, "act", stop)
    with pytest.raises(KeyboardInterrupt) as stopped:
        run("play", "--adapter", "scripted")
    assert "Your game may still be running. Resume" in stopped.value.__notes__[0]
    assert asked.count(("GET", 3.0)) == 1


def test_play_that_loses_an_open_game_says_how_to_resume(
    client, server, tmp_path, monkeypatch, capsys
):
    """An error the client does not end the game for, and a stream that closed
    without a result: both name the open game on stderr, JSON stays on stdout."""
    refused = AubgError(403, "forbidden", "refused")
    argv = ["--runs-dir", str(tmp_path), "play", "--adapter", "scripted"]
    with monkeypatch.context() as patch:
        _stop_at(patch, client, "act", refused)
        assert main(argv, client_factory=lambda args: client) == 1
    (sid,) = server.sessions
    output = capsys.readouterr()
    assert json.loads(output.out)["code"] == "forbidden"
    assert (
        f"aubg: Your game is still running. Resume with: aubg play --session {sid}"
        in (output.err)
    )
    monkeypatch.setattr(
        "aubg.harness.run_session", lambda *a: RunSummary(session_id=sid)
    )
    assert main(argv, client_factory=lambda args: client) == 0
    output = capsys.readouterr()
    assert json.loads(output.out)["result"] is None
    assert f"--session {sid}" in output.err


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
    assert report["me"]["key_id"] == "gk-se-test"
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
    # A key works only at the address that issued it.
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


def test_play_checks_the_adapter_before_it_asks_for_a_game(run, server, monkeypatch):
    from aubg.adapters.base import AdapterError

    class Unready:
        name = "codex"
        provider = "openai"
        model = "m"
        closed = False

        def preflight(self) -> None:
            raise AdapterError("no Codex login")

        def converse(self, inp: object) -> object:
            raise AssertionError("no game, no model call")

        def close(self) -> None:
            self.closed = True

    adapter = Unready()
    monkeypatch.setattr("aubg.adapters.get_adapter", lambda name, **kw: adapter)
    code, out = run("play", "--adapter", "codex", "--model", "m")
    assert code == 1 and out["code"] == "adapter_error"
    assert out["detail"] == "no Codex login"
    assert server.sessions == {} and adapter.closed

    monkeypatch.setenv("AUBG_API_KEY", "x")
    monkeypatch.setenv("AUBG_BASE_URL", "http://testserver/v0")
    code, out = run("doctor", "--adapter", "codex")
    assert code == 1 and out["me"]["ok"] is True
    assert out["adapter"] == {"ok": False, "name": "codex", "detail": "no Codex login"}
    monkeypatch.setattr(Unready, "preflight", lambda self: None)
    code, out = run("doctor", "--adapter", "codex")
    assert code == 0 and out["adapter"] == {"ok": True, "name": "codex"}
    assert server.sessions == {}


def test_play_says_to_keep_the_process_running(client, capsys, tmp_path):
    args = ["--runs-dir", str(tmp_path), "play", "--adapter", "scripted"]
    assert main(args, client_factory=lambda _: client) == 0
    err = capsys.readouterr().err
    assert "The first frame takes minutes, and longer while every" in err
    assert "your place in the queue is shown here. Keep this process running" in err
    assert "keep the computer awake" in err and "aubg play --detach" in err


@pytest.mark.parametrize("exits", [None, 1])
def test_play_detach_starts_its_own_session_with_a_log(
    exits, monkeypatch, capsys, tmp_path
):
    started: dict = {}

    class Proc:
        pid = 4321

        def __init__(self, argv, **kwargs):
            started.update(kwargs, argv=argv)
            kwargs["stdout"].write(b"aubg: no Codex login\n")

        def wait(self, timeout):
            if exits is None:
                raise cli.subprocess.TimeoutExpired("aubg", timeout)
            return exits

    monkeypatch.setattr(cli.subprocess, "Popen", Proc)
    monkeypatch.delenv(cli.DETACHED_ENV, raising=False)
    args = ["--runs-dir", str(tmp_path), "play", "--adapter", "scripted", "--detach"]

    def no_client(_):
        raise AssertionError("the process that detaches asks for nothing")

    code = main(args, client_factory=no_client)
    got = capsys.readouterr()
    assert started["argv"][1:] == ["-m", "aubg.cli", *args]
    assert started["start_new_session"] is True
    assert started["env"][cli.DETACHED_ENV] == "1"
    if exits is None:
        out = json.loads(got.out)
        assert code == 0 and out["pid"] == 4321
        assert Path(out["log"]).read_text() == "aubg: no Codex login\n"
        assert Path(out["log"]).parent == tmp_path / "play-logs"
    else:
        assert code == exits and "no Codex login" in got.err and not got.out


def test_play_detach_keeps_stdout_one_json_object_when_the_process_ends_early(
    monkeypatch, capsys, tmp_path
):
    error = json.dumps({"error": {"code": "not_found"}}, indent=2)

    class Proc:
        pid = 4321

        def __init__(self, argv, **kwargs):
            kwargs["stdout"].write(f"aubg: a note\n{error}\n".encode())

        def wait(self, timeout):
            return 1

    monkeypatch.setattr(cli.subprocess, "Popen", Proc)
    monkeypatch.delenv(cli.DETACHED_ENV, raising=False)
    args = ["--runs-dir", str(tmp_path), "play", "--adapter", "scripted", "--detach"]
    assert main(args, client_factory=lambda _: None) == 1
    got = capsys.readouterr()
    first, said = got.err.split("\n", 1)
    (log,) = (tmp_path / "play-logs").iterdir()
    assert first.startswith("aubg: started in the background (pid ")
    assert first.endswith(f"log: {log}")
    assert said == "aubg: a note\n" and got.out == error + "\n"


def test_play_detach_runs_the_real_client(tmp_path):
    # No stand-in: with no server address the detached client itself ends, saying why.
    kept = {k: v for k, v in os.environ.items() if not k.startswith("AUBG_")}
    # A longer watch than the client's 5 s: a cold start on a busy machine takes long.
    run = (
        "import sys; from aubg import cli; cli.DETACH_WATCH_S = 50.0;"
        " sys.exit(cli.main(sys.argv[1:]))"
    )
    done = subprocess.run(
        [sys.executable, "-c", run, "--runs-dir", str(tmp_path)]
        + ["play", "--adapter", "scripted", "--detach"],
        env={**kept, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    (log,) = (tmp_path / "play-logs").iterdir()
    assert done.returncode == 1 and not done.stdout
    assert "AUBG_BASE_URL" in log.read_text() and "AUBG_BASE_URL" in done.stderr


def test_the_detached_process_plays_the_game_itself(
    client, monkeypatch, capsys, tmp_path
):
    monkeypatch.setenv(cli.DETACHED_ENV, "1")
    args = ["--runs-dir", str(tmp_path), "play", "--adapter", "scripted", "--detach"]
    assert main(args, client_factory=lambda _: client) == 0
    got = capsys.readouterr()
    assert json.loads(got.out)["acts"] == 3
    assert "coding agent" not in got.err
