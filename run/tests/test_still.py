"""A computer that slept, or a paused program (``aubg.still``)."""

from __future__ import annotations

import json
import shlex

import httpx
import pytest

from aubg import cli, still
from aubg.api import AubgError
from aubg.cli import main
from aubg.wire.models import EndReason


class Clock:
    """The computer's steady clock, moved by the test."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(still, "steady_now", fake)
    return fake


class SleepyServer:
    """The computer sleeps inside one request to ``at``, after ``after`` answered ones;
    ``ended`` is why the game was over when it woke, None for a game that goes on."""

    def __init__(self, server, clock, *, at, after, minutes, ended) -> None:
        self.server, self.clock = server, clock
        self.at, self.after, self.minutes, self.ended = at, after, minutes, ended
        self.starts = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/sessions"):
            self.starts += 1
        if request.url.path.endswith(self.at):
            self.after -= 1
            if self.after == -1:
                self.clock.now += self.minutes * 60
                if self.ended:
                    s = self.server.sessions["sess-1"]
                    s["state"], s["reason"] = "done", self.ended
        return self.server.handle(request)


def play(client, tmp_path, *more: str) -> int:
    argv = ["--runs-dir", str(tmp_path), "play", "--adapter", "scripted", *more]
    return main(argv, client_factory=lambda _: client)


@pytest.mark.parametrize("at, after, acts", [("/observation", 0, 0), ("/act", 1, 1)])
def test_a_game_lost_in_a_sleep_stops_the_next_start(
    server, make_client, clock, tmp_path, capsys, at, after, acts
):
    sleepy = SleepyServer(
        server, clock, at=at, after=after, minutes=9, ended="agent_timeout"
    )
    client = make_client(sleepy)
    assert play(client, tmp_path) == 1
    got = capsys.readouterr()
    out = json.loads(got.out)
    assert out["acts"] == acts and "about 9 minutes" in out["lost"]
    assert "The game went on without you" in got.err
    assert f"aubg --runs-dir {shlex.quote(str(tmp_path))} doctor" in got.err

    # The next command of a script asks for nothing.
    assert play(client, tmp_path) == 1
    refused = json.loads(capsys.readouterr().out)
    assert refused["code"] == "check_before_next_game"
    assert "No game was asked for" in refused["detail"]
    assert sleepy.starts == 1


@pytest.mark.parametrize("ended", ["wall_cap", "infra_failure", "died", None])
def test_no_game_starts_by_itself_after_a_sleep_however_the_last_one_ended(
    server, make_client, clock, tmp_path, ended
):
    sleepy = SleepyServer(server, clock, at="/act", after=1, minutes=5, ended=ended)
    client = make_client(sleepy)
    play(client, tmp_path)
    assert play(client, tmp_path) == 1
    assert sleepy.starts == 1


def test_a_short_gap_is_no_sleep(server, make_client, clock, tmp_path):
    sleepy = SleepyServer(server, clock, at="/act", after=1, minutes=0.9, ended=None)
    assert play(make_client(sleepy), tmp_path) == 0
    assert still.read_mark(tmp_path) is None


def test_doctor_shows_the_last_play_and_allows_the_next_game(
    client, tmp_path, capsys, monkeypatch
):
    still._mark(tmp_path, "this computer slept")
    doctor = ["--runs-dir", str(tmp_path), "doctor"]
    monkeypatch.delenv("AUBG_API_KEY", raising=False)
    assert main(doctor, client_factory=lambda _: client) == 1
    assert still.read_mark(tmp_path)  # a failed check allows nothing
    monkeypatch.setenv("AUBG_API_KEY", "set")
    monkeypatch.setenv("AUBG_BASE_URL", "http://test/v0")
    capsys.readouterr()
    assert main(doctor, client_factory=lambda _: client) == 0
    assert json.loads(capsys.readouterr().out)["last_play"] == "this computer slept"
    assert play(client, tmp_path) == 0


def test_an_open_game_may_always_be_continued(server, client, tmp_path):
    client.start(label="t")
    still._mark(tmp_path, "this computer slept")
    assert play(client, tmp_path, "--session", "sess-1") == 0


def test_detach_refuses_too_and_starts_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.subprocess, "Popen", None)
    still._mark(tmp_path, "this computer slept")
    assert play(None, tmp_path, "--detach") == 1
    assert "No game was asked for" in capsys.readouterr().out


@pytest.mark.parametrize(
    "reason, acts, resumed, lost",
    [
        (EndReason.agent_timeout, 0, False, True),
        (EndReason.wall_cap, 0, False, True),
        (EndReason.agent_timeout, 4, False, False),
        (EndReason.agent_timeout, 0, True, False),
        (EndReason.participant_end, 0, False, False),
        (EndReason.operator_stop, 0, False, False),
        (EndReason.infra_failure, 0, False, False),
    ],
)
def test_a_game_without_an_act_stops_the_next_one(
    tmp_path, reason, acts, resumed, lost
):
    why = still.note_end(tmp_path, "sess-1", reason, acts, resumed=resumed, still_s=0)
    assert bool(why) is lost and still.read_mark(tmp_path) == why
    if lost:
        with pytest.raises(AubgError, match="without one act"):
            still.refuse_start(tmp_path)


def test_an_isolated_server_run_is_never_stopped(tmp_path, monkeypatch):
    still._mark(tmp_path, "this computer slept")
    monkeypatch.setenv("AUBG_AGENT_ISOLATION", "required")
    still.refuse_start(tmp_path)
    still.clear_mark(tmp_path)
    for still_s in (0, 600):
        assert not still.note_end(
            tmp_path,
            "sess-1",
            EndReason.agent_timeout,
            0,
            resumed=False,
            still_s=still_s,
        )
    still._mark(tmp_path, "this computer slept")
    assert still.read_mark(tmp_path) is None


@pytest.mark.parametrize("text", ["", "[]", "{", '{"why": 3}'])
def test_a_broken_mark_stops_nothing(tmp_path, text):
    (tmp_path / still.MARK).write_text(text)
    still.refuse_start(tmp_path)


def test_macos_is_asked_to_stay_awake_while_a_game_runs(monkeypatch):
    calls: list = []

    class Helper:
        def __init__(self, argv, **_):
            calls.append(argv)

        def terminate(self):
            calls.append("terminate")

        def wait(self):
            calls.append("wait")

    monkeypatch.setattr(still.sys, "platform", "darwin")
    monkeypatch.setattr(still.subprocess, "Popen", Helper)
    with still.keep_awake():
        assert calls == [["/usr/bin/caffeinate", "-i", "-w", str(still.os.getpid())]]
    assert calls[1:] == ["terminate", "wait"]


@pytest.mark.parametrize(
    "first, inside",
    [
        (b"/x/codex-linux-sandbox\0--sandbox-policy-cwd\0/w", True),
        (b"/sbin/init\0splash", False),
        (b"", False),
        (None, False),
    ],
)
def test_detach_is_refused_inside_codex_s_linux_sandbox(
    tmp_path, monkeypatch, capsys, first, inside
):
    file = tmp_path / "cmdline"
    if first is not None:
        file.write_bytes(first)
    monkeypatch.setattr(cli, "FIRST_PROCESS", file)
    assert cli._in_codex_sandbox() is inside
    if inside:
        monkeypatch.setattr(cli.subprocess, "Popen", None)
        assert play(None, tmp_path, "--detach") == 1
        assert json.loads(capsys.readouterr().out)["code"] == "codex_sandbox"
