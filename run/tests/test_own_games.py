"""``aubg result --all`` and ``aubg result <id> <id>``: your own games so far."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from aubg.cli import main
from aubg.own_games import NOTE, game_points
from aubg.store import RunStore


@pytest.fixture
def games(server, client, tmp_path, capsys, monkeypatch):
    """Local run folders with server results, and the command over them."""

    class Games:
        results: dict[str, dict[str, Any]] = {}
        asked: list[str] = []

        def add(self, sid: str, *, model: str | None = "m-1", **over: Any) -> None:
            store = RunStore(sid, tmp_path)
            store.path("acts.jsonl").touch()
            if model:
                store.log_usage({"obs_id": "000001", "model": model})
            self.results[sid] = {
                "session_id": sid,
                "state": "done",
                "reason": "died",
                "env_version": 13,
                "outcome": {"available": True, "placement": 10, "kills": 2},
                **over,
            }

        def run(self, *argv: str) -> tuple[int, dict[str, Any], str]:
            code = main(
                ["--runs-dir", str(tmp_path), "result", *argv],
                client_factory=lambda args: client,
            )
            got = capsys.readouterr()
            return code, json.loads(got.out), got.err

    g = Games()
    g.results, g.asked = {}, []

    def result(sid: str) -> httpx.Response:
        g.asked.append(sid)
        body = g.results.get(sid)
        if body is None:
            return httpx.Response(404, json={"code": "not_found", "detail": "none"})
        if body["state"] not in ("done", "failed"):
            return httpx.Response(409, json={"code": "not_done", "detail": "open"})
        return httpx.Response(200, json=body)

    handle = server.handle

    def routed(request: httpx.Request) -> httpx.Response:
        parts = request.url.path.split("/")
        if parts[-1] == "result" and not server.inject:
            return result(parts[-2])
        return handle(request)

    monkeypatch.setattr(client._http, "_transport", httpx.MockTransport(routed))
    return g


def test_no_folders(games):
    code, out, err = games.run("--all")
    assert code == 0
    assert out["entries"] == [] and out["not_counted"] == []
    assert "no game folders in" in err and "No counted games" in err
    assert games.asked == []


def test_three_games_average_per_entry(games, tmp_path):
    games.add("s-1", outcome={"available": True, "placement": 1, "kills": 5})
    games.add("s-2", outcome={"available": True, "placement": 60, "kills": 0})
    games.add("s-3", reason="agent_timeout")
    (tmp_path / "current").write_text("s-3\n")
    (tmp_path / "not a session").mkdir()
    code, out, err = games.run("--all")
    assert code == 0 and games.asked == ["s-1", "s-2", "s-3"]
    [entry] = out["entries"]
    assert (entry["model"], entry["env_version"]) == ("m-1", 13)
    assert (entry["games"], entry["games_needed"]) == (3, 10)
    assert entry["mean_place"] == 23.67
    assert entry["mean_kills"] == 2.33
    assert entry["mean_points"] == 7.67  # (15 + 0 + 8) / 3
    assert out["note"] == NOTE and NOTE in err
    assert "3 of 10" in err and "7.67" in err
    assert not (tmp_path / "s-1" / "result.json").exists()  # reads only


def test_models_envs_and_settings_are_kept_apart(games):
    games.add("s-1")
    games.add("s-2", model="m-2")
    games.add("s-3", env_version=14)
    games.add("s-4", setting="realtime")
    games.add("s-5", model=None)
    _, out, err = games.run("--all")
    assert [e["games"] for e in out["entries"]] == [1, 1, 1, 1, 1]
    assert "(model not recorded)" in err


def test_open_foreign_and_uncounted_games_are_shown_apart(games):
    games.add("s-ok")
    games.add("s-open", state="playing")
    games.add("s-infra", state="failed", reason="infra_failure", rerun_eligible=True)
    games.add("s-late", outcome={"available": False})
    games.add("s-other")
    del games.results["s-other"]
    code, out, err = games.run("--all")
    assert code == 0
    assert [e["games"] for e in out["entries"]] == [1]
    assert {g["session_id"]: g["why"] for g in out["not_counted"]} == {
        "s-open": "not ended yet",
        "s-infra": "failed on our side",
        "s-late": "no final place and kill count yet",
        "s-other": "not a game of this key",
    }
    assert "s-infra: failed on our side" in err


@pytest.mark.parametrize(("quota", "left"), [(1, 0), (10, 9), (40, 39)])
def test_the_key_line_counts_only_what_it_knows(
    games, client, monkeypatch, quota, left
):
    """A key can be given fewer or more than 10 games, and no reply says how many:
    the line names the games left and never a total or a number missing."""
    me = client.me()
    me = me.model_copy(
        update={"quota": me.quota.model_copy(update={"games_left": left})}
    )
    monkeypatch.setattr(client, "me", lambda: me)
    games.add("s-1")
    _, out, err = games.run("--all")
    assert out["key_games"] == {"left": left, "used_listed_here": 1}
    assert f"This list has 1 of the games your key has used; {left} left." in err
    assert "default" not in err


def test_an_open_game_is_one_the_key_has_used(games):
    games.add("s-1")
    games.add("s-open", state="playing")
    _, out, _ = games.run("--all")
    assert out["key_games"] == {"left": 3, "used_listed_here": 2}


def test_more_than_ten_games_of_a_model_show_the_plain_count(games):
    for n in range(11):
        games.add(f"s-{n:02}")
    _, out, err = games.run("--all")
    assert out["entries"][0]["games"] == 11
    row = next(line for line in err.splitlines() if "m-1" in line)
    assert row.split()[3] == "11" and "of 10" not in row


def test_ids_without_all_and_no_doubles(games):
    games.add("s-1")
    games.add("s-2")
    games.add("s-3")
    _, out, _ = games.run("s-1", "s-2", "s-1")
    assert games.asked == ["s-1", "s-2"]
    assert out["entries"][0]["games"] == 2


def test_one_id_still_prints_that_result(games):
    games.add("s-1")
    code, out, _ = games.run("s-1")
    assert code == 0 and out["session_id"] == "s-1" and "entries" not in out


def test_a_bad_id_is_refused_before_any_request(games):
    with pytest.raises(SystemExit, match="not a session id"):
        games.run("s-1", "../x")
    assert games.asked == []


def test_a_rate_limit_is_waited_out(games, server, sleeps):
    games.add("s-1")
    server.inject = [429, 429]
    code, out, _ = games.run("--all")
    assert code == 0 and out["entries"][0]["games"] == 1
    assert len(sleeps) >= 2


def test_one_unreadable_game_does_not_stop_the_rest(games):
    games.add("s-1")
    games.add("s-2", state="unknown-state")
    games.results["s-2"]["state"] = "failed"
    games.results["s-2"]["reason"] = "not-a-reason"
    code, out, _ = games.run("--all")
    assert code == 0 and out["entries"][0]["games"] == 1
    [bad] = out["not_counted"]
    assert bad["session_id"] == "s-2" and "could not be read" in bad["why"]


@pytest.mark.parametrize(
    "place, kills, points",
    [(1, 0, 10), (2, 3, 13), (10, 2, 8), (53, 0, 1), (54, 0, 0), (100, 4, 4)],
)
def test_game_points(place, kills, points):
    assert game_points(place, kills) == points
