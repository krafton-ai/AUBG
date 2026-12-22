"""The first errors a new participant meets say what to do next."""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import httpx
import pytest

from aubg import cli
from aubg.api import KEY_INVALID_HINT, AubgClient, AubgError
from aubg.mcp import server

KEY = "aubg_live_fixture_key_0123456789"

EXAMPLES = Path(__file__).parents[1] / "examples"


def _missing(base: str) -> AubgError:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"code": "not_found", "detail": "not found"})

    http = httpx.Client(transport=httpx.MockTransport(handle))
    with pytest.raises(AubgError) as err:
        AubgClient(base, KEY, http=http, sleep=lambda s: None).me()
    return err.value


@pytest.mark.parametrize("base", ["https://api.example", "https://api.example/api/"])
def test_a_404_from_an_address_without_its_path_says_so(base):
    out = _missing(base).public()
    assert (out["status"], out["code"]) == (404, "not_found")
    assert "/v0" in out["hint"] and "whole address" in out["hint"]


@pytest.mark.parametrize("base", ["https://api.example/v0", "https://a.example/x/v0/"])
def test_a_404_from_a_whole_address_gets_no_hint(base):
    assert "hint" not in _missing(base).public()


def test_the_key_hint_shows_the_option_where_the_command_takes_it():
    assert "aubg --base-url <address> me" in KEY_INVALID_HINT
    args = cli.build_parser().parse_args(["--base-url", "https://a.example/v0", "me"])
    assert args.base_url == "https://a.example/v0"


def test_doctor_with_nothing_set_says_the_next_step(monkeypatch, capsys):
    monkeypatch.delenv("AUBG_BASE_URL", raising=False)
    monkeypatch.delenv("AUBG_API_KEY", raising=False)
    assert cli.main(["doctor"]) == 1
    steps = json.loads(capsys.readouterr().out)["next"]
    assert any("AUBG_BASE_URL" in s for s in steps)
    assert any("AUBG_API_KEY" in s for s in steps)
    monkeypatch.setenv("AUBG_API_KEY", KEY)
    assert cli.main(["doctor"]) == 1
    [step] = json.loads(capsys.readouterr().out)["next"]
    assert "AUBG_BASE_URL" in step


def test_regions_without_addresses_says_none_are_needed(monkeypatch, capsys):
    monkeypatch.delenv("AUBG_PING_URLS", raising=False)
    monkeypatch.delenv("AUBG_REGIONS_FILE", raising=False)
    assert cli.main(["regions"]) == 0
    detail = json.loads(capsys.readouterr().out)["detail"]
    assert "you need none" in detail and "aubg doctor" in detail


def test_the_help_uses_the_tracks_public_names(capsys):
    old = re.compile(r"Track [12]\b|\bPaused\b|\b[Rr]eal-time\b|\bpaused:")
    for command in ("play", "start"):
        with pytest.raises(SystemExit):
            cli.main([command, "--help"])
        text = " ".join(capsys.readouterr().out.split())
        assert "Synchronous" in text and "Asynchronous" in text
        assert old.findall(text) == [], command
    source = Path(server.__file__).read_text("utf-8")
    assert re.findall(r"Track 1 Paused|Track 2 Real-time", source) == []


def test_the_example_stops_at_maintenance_without_a_retry(monkeypatch):
    monkeypatch.setenv("AUBG_BASE_URL", "https://aubg.example/api/bench/v0")
    monkeypatch.setenv("AUBG_API_KEY", KEY)
    spec = importlib.util.spec_from_file_location(
        "minimal_requests", EXAMPLES / "minimal_requests.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sent, slept = [], []

    def request(method, url, **kwargs):
        sent.append(url)
        body = {"code": "maintenance", "detail": f"new games open again later {KEY}"}
        return httpx.Response(503, json=body, headers={"Retry-After": "300"})

    monkeypatch.setattr(mod.httpx, "request", request)
    monkeypatch.setattr(mod.time, "sleep", slept.append)
    with pytest.raises(SystemExit) as err:
        mod.call("POST", "sessions", body=b"{}")
    assert "new games open again later" in str(err.value)
    assert KEY not in str(err.value)
    assert len(sent) == 1 and slept == []
