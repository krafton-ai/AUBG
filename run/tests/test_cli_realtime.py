"""The realtime flag on the CLI and the API client; ``aubg regions``."""

from __future__ import annotations

import argparse
import itertools
import json

import httpx
import pytest

from aubg.api import AubgError
from aubg.cli import build_parser, cmd_regions, main
from aubg.harness.loop import RunSummary
from aubg.realtime import RealtimeUnavailable
from aubg.regions import (
    RegionConfigError,
    measure,
    nearest,
    ping_urls,
    rtt_hints,
)
from aubg.wire.models import Setting


@pytest.fixture(autouse=True)
def _no_region_env(monkeypatch):
    monkeypatch.delenv("AUBG_PING_URLS", raising=False)
    monkeypatch.delenv("AUBG_REGIONS_FILE", raising=False)


@pytest.fixture
def run(client, tmp_path, capsys):
    def go(*argv: str) -> tuple[int, dict]:
        code = main(
            ["--runs-dir", str(tmp_path), *argv], client_factory=lambda args: client
        )
        out = capsys.readouterr().out
        return code, json.loads(out) if out.strip() else {}

    return go


# ------------------------------------------------------------------- API body


def test_paused_start_body_requests_all_frames(client, server):
    sid = client.start("m + h", client_token="tok-12345678").session_id
    body = server.sessions[sid]["body"]
    assert set(body) == {"map", "label", "client_token", "track", "client", "media"}
    assert body["media"] == {"step_frames": "all"}


def test_realtime_start_body(client, server):
    sid = client.start(
        "m + h",
        client_token="tok-12345678",
        setting=Setting.realtime,
        region="oregon",
        rtt_hint_ms={"seoul": 30.0, "oregon": 140.0},
    ).session_id
    body = server.sessions[sid]["body"]
    assert body["setting"] == "realtime" and body["region"] == "oregon"
    assert body["rtt_hint_ms"] == {"seoul": 30.0, "oregon": 140.0}


def test_realtime_refused_on_an_older_server(server_factory, make_client):
    old = make_client(server_factory(wire_version=None))
    with pytest.raises(AubgError) as info:
        old.start("m", client_token="tok-12345678", setting=Setting.realtime)
    assert info.value.code == "setting_not_permitted"


# ------------------------------------------------------------------------ CLI


def test_play_defaults_to_paused():
    args = build_parser().parse_args(["play", "--adapter", "scripted"])
    assert args.setting == "standard" and args.region == "auto"


def test_start_with_setting_and_region(run, server):
    code, out = run(
        "start",
        "--label",
        "m + h",
        "--token",
        "tok-12345678",
        "--setting",
        "realtime",
        "--region",
        "seoul",
    )
    body = server.sessions[out["session_id"]]["body"]
    assert code == 0 and body["setting"] == "realtime" and body["region"] == "seoul"
    assert "rtt_hint_ms" not in body  # an explicit region needs no hints


def test_play_realtime_uses_the_realtime_loop(run, monkeypatch):
    seen = {}

    def fake(client, adapter, cfg, **kw):
        seen["cfg"] = cfg
        return RunSummary(session_id="sess-9", acts=4, setting=Setting.realtime)

    monkeypatch.setattr("aubg.harness.realtime.run_realtime_session", fake)
    code, out = run(
        "play",
        "--adapter",
        "scripted",
        "--setting",
        "realtime",
        "--model-timeout",
        "4",
    )
    assert code == 0 and out["setting"] == "realtime" and out["acts"] == 4
    assert out["latency"] is None
    assert seen["cfg"].setting == "realtime"
    assert seen["cfg"].realtime_model_timeout_s == 4.0


def test_play_paused_still_plays(run):
    code, out = run("play", "--adapter", "scripted")
    assert code == 0 and out["setting"] == "standard" and out["acts"] == 3
    assert "latency" not in out


def test_regions_without_config_says_so(capsys):
    code = main(["regions"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["regions"] == {}
    assert "no region ping URLs configured" in out["detail"]


def test_regions_measures_each_url(capsys):
    hits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append(request.url.host)
        return httpx.Response(204)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    args = argparse.Namespace(
        ping_url=["seoul=https://s.example/ping", "oregon=https://o.example/ping"],
        samples=3,
    )
    assert cmd_regions(args, http=http) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["regions"]["seoul"]["samples"] == 3
    assert out["nearest"] in ("seoul", "oregon")
    assert hits.count("s.example") == 4  # one warm-up + three timed


# --------------------------------------------------------------------- regions


def test_ping_urls_sources(tmp_path):
    assert ping_urls(["Seoul=https://a/p"], env={}) == {"seoul": "https://a/p"}
    env = {"AUBG_PING_URLS": "seoul=https://a/p, oregon=https://b/p"}
    assert ping_urls(None, env=env) == {"seoul": "https://a/p", "oregon": "https://b/p"}
    f = tmp_path / "regions.json"
    f.write_text(json.dumps({"oregon": "https://b/p"}))
    assert ping_urls(None, env={"AUBG_REGIONS_FILE": str(f)}) == {
        "oregon": "https://b/p"
    }
    assert ping_urls(None, env={}) == {}
    with pytest.raises(RegionConfigError):
        ping_urls(["seoul"], env={})


def test_measure_with_an_injected_clock():
    # Warm-up, then three timed requests of 10, 30 and 20 ms; then the failing
    # region only reads the clock before each attempt.
    ticks = itertools.chain(
        [0.0, 0.5, 1.0, 1.010, 2.0, 2.030, 3.0, 3.020], itertools.repeat(9.0)
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "down.example":
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    res = measure(
        {"seoul": "https://up.example/p", "oregon": "https://down.example/p"},
        samples=3,
        http=http,
        clock=lambda: next(ticks),
    )
    assert res["seoul"]["rtt_ms_p50"] == 20.0 and res["seoul"]["rtt_ms_min"] == 10.0
    assert res["oregon"]["samples"] == 0 and res["oregon"]["rtt_ms_p50"] is None
    assert rtt_hints(res) == {"seoul": 20.0} and nearest(res) == "seoul"


# ------------------------------------------------------------- play's exit code


def test_play_without_the_realtime_extra_is_one_line_not_a_traceback(run, monkeypatch):
    def missing(*args, **kwargs):
        raise RealtimeUnavailable("the realtime setting needs the websockets package")

    monkeypatch.setattr("aubg.harness.run_session", missing)
    code, out = run("play", "--adapter", "scripted", "--setting", "realtime")
    assert code == 1
    assert out["code"] == "realtime_unavailable" and "websockets" in out["detail"]


def test_play_exits_nonzero_when_nothing_was_played(run, monkeypatch):
    def wrong_setting(client, adapter, cfg):
        return RunSummary(
            session_id="s-1",
            setting=Setting.realtime,
            errors=["this session is not realtime; it was ended"],
        )

    monkeypatch.setattr("aubg.harness.run_session", wrong_setting)
    code, out = run("play", "--adapter", "scripted", "--setting", "realtime")
    assert code == 1 and out["acts"] == 0 and out["errors"]


def test_doctor_lists_the_realtime_extra(run):
    _, out = run("doctor")
    assert "websockets (extra realtime)" in out["extras"]


def test_play_realtime_with_an_adapter_without_decide_is_one_line(
    run, server, monkeypatch
):
    class ZeroShotOnly:
        name = "codex"
        provider = "openai"
        model = "m"
        plays_decide = False

    monkeypatch.setattr("aubg.adapters.get_adapter", lambda name, **kw: ZeroShotOnly())
    code, out = run(
        "play", "--adapter", "codex", "--model", "m", "--setting", "realtime"
    )
    assert code == 1 and out["code"] == "adapter_error"
    assert "cannot play the realtime setting" in out["detail"]
    assert server.sessions == {}


@pytest.mark.parametrize("name", ["codex", "claude-code", "antigravity"])
def test_play_realtime_with_a_tools_only_adapter_plays_it(run, monkeypatch, name):
    """An agent CLI adapter (no ``decide``, a ``converse``) plays the realtime
    setting, on either track value, through the real-time tool loop."""

    class ToolsOnly:
        provider = "x"
        model = "m"
        plays_decide = False

        def __init__(self) -> None:
            self.name = name
            self.closed = False

        def converse(self, inp: object) -> object:
            raise AssertionError("no model is called here")

        def close(self) -> None:
            self.closed = True

    adapter = ToolsOnly()
    monkeypatch.setattr("aubg.adapters.get_adapter", lambda name, **kw: adapter)
    played: list[object] = []

    def fake_run_session(client, adapter, cfg):
        played.append(cfg)
        return RunSummary(session_id="s-1", setting=Setting.realtime, acts=2)

    monkeypatch.setattr("aubg.harness.run_session", fake_run_session)
    code, out = run(
        "play",
        "--adapter",
        name,
        "--model",
        "m",
        "--track",
        "t2",
        "--setting",
        "realtime",
        "--model-timeout",
        "120",
    )
    assert code == 0 and out["acts"] == 2 and adapter.closed
    (cfg,) = played
    assert cfg.setting == Setting.realtime and cfg.track == "t2"
    assert cfg.realtime_turn_timeout_s == 120 and cfg.realtime_model_timeout_s == 120


def test_play_json_style_with_an_adapter_without_decide_is_refused_first(
    run, server, monkeypatch
):
    class ZeroShotOnly:
        name = "claude-code"
        provider = "anthropic"
        model = "m"
        plays_decide = False

    monkeypatch.setattr("aubg.adapters.get_adapter", lambda name, **kw: ZeroShotOnly())
    probed: list[object] = []
    monkeypatch.setattr("aubg.cli._rtt_hints", lambda args: probed.append(args))
    code, out = run(
        "play", "--adapter", "claude-code", "--model", "m", "--harness-style", "json"
    )
    assert code == 1 and out["code"] == "adapter_error"
    assert "cannot play the json harness style" in out["detail"]
    assert probed == [] and server.sessions == {}
