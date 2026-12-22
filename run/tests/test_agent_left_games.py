"""A killed game's folder, which holds a copy of the login, is finished by the next
game of the same agent (``claude-code``, ``antigravity``)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from aubg.adapters import agent_cli
from aubg.adapters import codex as codex_mod
from aubg.adapters.antigravity import AntigravityAdapter
from aubg.adapters.claude_code import ClaudeCodeAdapter

# The game folder's lock is POSIX only (agent_cli.has_flock); ``os.mkfifo`` is read below
# when the module loads, so a skip mark would come too late.
pytest.importorskip("fcntl")


class _Claude:
    name = "claude-code"
    login = "login/.credentials.json"
    copy = "home/.credentials.json"

    @staticmethod
    def text(token: str, day: int) -> str:
        sign_in = {"accessToken": token, "expiresAt": 1_800_000_000_000 + day}
        return json.dumps({"claudeAiOauth": sign_in})

    @staticmethod
    def start(tmp: Path, login: str = "login") -> Any:
        return ClaudeCodeAdapter(
            "claude-test",
            effort="high",
            sandbox=False,
            login_home=tmp / login,
            games_dir=tmp / "games",
        )


class _Antigravity:
    name = "antigravity"
    login = "login/antigravity-cli/antigravity-oauth-token"
    copy = "home/.gemini/antigravity-cli/antigravity-oauth-token"

    @staticmethod
    def text(token: str, day: int) -> str:
        expiry = f"2026-12-{day:02d}T20:00:00Z"
        return json.dumps(
            {
                "token": {"access_token": token, "expiry": expiry},
                "auth_method": "consumer",
            }
        )

    @staticmethod
    def start(tmp: Path, login: str = "login") -> Any:
        return AntigravityAdapter(
            "gemini-4-neon",
            effort="high",
            sandbox=False,
            login_home=tmp / login,
            games_dir=tmp / "games",
        )


class _Codex:
    name = "Codex"
    login = f"login/{codex_mod.LOGIN_FILE}"
    copy = f"home/{codex_mod.LOGIN_FILE}"

    @staticmethod
    def text(token: str, day: int) -> str:
        return json.dumps({"last_refresh": f"2026-12-{day:02d}T00:00:00Z", "t": token})

    @staticmethod
    def start(tmp: Path, login: str = "login") -> Any:
        return codex_mod.CodexAdapter(
            "gpt-test",
            effort="high",
            sandbox=False,
            codex_bin="codex",
            login_home=tmp / login,
            games_dir=tmp / "games",
        )


@pytest.fixture(params=[_Claude, _Antigravity])
def agent(request, tmp_path):
    login = tmp_path / request.param.login
    login.parent.mkdir(parents=True)
    login.write_text(request.param.text("first", 1))
    return request.param


def _kill(game: Any) -> Path:
    game._alive.close()  # the process is gone: the system frees its locks
    if getattr(game, "_lock", None) is not None:
        game._lock.close()
    return game._dir


def test_the_next_game_removes_a_killed_one_and_leaves_a_running_one(
    agent, tmp_path, capsys
):
    running = agent.start(tmp_path)
    killed = _kill(agent.start(tmp_path))
    try:
        agent.start(tmp_path).close()
        assert running._dir.exists() and not killed.exists()
        said = capsys.readouterr().err
        assert f"removed the {agent.name} game folder {killed}" in said
        assert "no newer login in it" in said
        assert (tmp_path / agent.login).read_text() == agent.text("first", 1)
    finally:
        running.close()
    assert list((tmp_path / "games").glob("game-*")) == []


def test_a_login_the_killed_game_refreshed_goes_back_and_is_the_one_played(
    agent, tmp_path, capsys
):
    killed = _kill(agent.start(tmp_path))
    (killed / agent.copy).write_text(agent.text("refreshed", 3))
    game = agent.start(tmp_path)
    try:
        assert "refreshed login was copied back" in capsys.readouterr().err
        assert not killed.exists()
        for path in (tmp_path / agent.login, game._dir / agent.copy):
            assert json.loads(path.read_text()) == json.loads(
                agent.text("refreshed", 3)
            )
    finally:
        game.close()


@pytest.mark.parametrize("main_day", [2, 5])
def test_an_older_login_never_replaces_a_newer_one(agent, tmp_path, main_day):
    # The user signed in again after the kill; the game's own copy is the first.
    killed = _kill(agent.start(tmp_path))
    if main_day == 5:  # the game had refreshed it too, but earlier
        (killed / agent.copy).write_text(agent.text("refreshed", 3))
    (tmp_path / agent.login).write_text(agent.text("signed in again", main_day))
    agent.start(tmp_path).close()
    assert not killed.exists()
    assert (tmp_path / agent.login).read_text() == agent.text(
        "signed in again", main_day
    )


def test_an_unrefreshed_copy_never_replaces_another_login(agent, tmp_path):
    # Another sign-in that expires sooner: the copy is the one the game began with.
    (tmp_path / agent.login).write_text(agent.text("long", 9))
    killed = _kill(agent.start(tmp_path))
    (tmp_path / agent.login).write_text(agent.text("other account", 4))
    agent.start(tmp_path).close()
    assert not killed.exists()
    assert (tmp_path / agent.login).read_text() == agent.text("other account", 4)


def test_a_link_in_place_of_the_login_is_never_followed(agent, tmp_path):
    killed = _kill(agent.start(tmp_path))
    other = tmp_path / "elsewhere"
    other.write_text(agent.text("planted", 9))
    (killed / agent.copy).unlink()
    (killed / agent.copy).symlink_to(other)
    agent.start(tmp_path).close()
    assert not killed.exists() and other.exists()
    assert (tmp_path / agent.login).read_text() == agent.text("first", 1)


def test_a_folder_without_the_lock_or_the_start_record(agent, tmp_path, capsys):
    games = tmp_path / "games"
    old = games / "game-older-client"
    old.mkdir(parents=True)
    killed = _kill(agent.start(tmp_path))
    (killed / agent.copy).write_text(agent.text("refreshed", 3))
    (killed / agent_cli.LOGIN_START).unlink()
    agent.start(tmp_path).close()
    said = capsys.readouterr().err
    assert f"left 1 {agent.name} game folder(s) without alive.lock" in said
    assert old.exists() and not killed.exists()
    assert (tmp_path / agent.login).read_text() == agent.text("first", 1)


def test_a_refreshed_login_goes_back_to_its_own_folder_only(agent, tmp_path, capsys):
    # Two accounts, each with its own login folder, share the games folder.
    second = tmp_path / agent.login.replace("login/", "second/", 1)
    second.parent.mkdir(parents=True)
    second.write_text(agent.text("account B", 2))
    killed = _kill(agent.start(tmp_path))
    (killed / agent.copy).write_text(agent.text("A refreshed", 9))
    game = agent.start(tmp_path, "second")
    try:
        assert f"copied back to {tmp_path / 'login'}" in capsys.readouterr().err
        assert second.read_text() == agent.text("account B", 2)
        played = json.loads((game._dir / agent.copy).read_text())
        assert played == json.loads(agent.text("account B", 2))
        back = json.loads((tmp_path / agent.login).read_text())
        assert back == json.loads(agent.text("A refreshed", 9))
    finally:
        game.close()


def test_a_later_sign_in_to_another_account_is_never_replaced(agent, tmp_path):
    # The killed game's login was refreshed to expire later than the new sign-in.
    killed = _kill(agent.start(tmp_path))
    (killed / agent.copy).write_text(agent.text("A refreshed", 9))
    (tmp_path / agent.login).write_text(agent.text("account B", 4))
    agent.start(tmp_path).close()
    assert not killed.exists()
    assert (tmp_path / agent.login).read_text() == agent.text("account B", 4)


@pytest.mark.parametrize("came_from", ["login folder", "game"])
def test_a_login_shared_during_the_game_is_the_one_a_later_refresh_replaces(
    came_from, tmp_path
):
    # Claude Code's login moves both ways at each decision, not only at the start.
    login = tmp_path / _Claude.login
    login.parent.mkdir(parents=True)
    login.write_text(_Claude.text("first", 1))
    game = _Claude.start(tmp_path)
    copy = game._dir / _Claude.copy
    (login if came_from == "login folder" else copy).write_text(_Claude.text("2nd", 3))
    game._sync_login()
    assert json.loads(login.read_text()) == json.loads(copy.read_text())
    copy.write_text(_Claude.text("3rd", 5))
    _kill(game)
    _Claude.start(tmp_path).close()
    assert json.loads(login.read_text()) == json.loads(_Claude.text("3rd", 5))


@pytest.mark.parametrize("make", [os.mkdir, os.mkfifo], ids=["folder", "fifo"])
def test_a_lock_that_is_no_regular_file_leaves_its_folder_alone(agent, make, tmp_path):
    odd = tmp_path / "games" / "game-odd"
    odd.mkdir(parents=True)
    make(odd / agent_cli.GAME_ALIVE)
    agent.start(tmp_path).close()
    assert odd.exists()


def test_of_two_killed_games_the_login_written_last_goes_back(agent, tmp_path):
    games = [agent.start(tmp_path) for _ in range(3)]
    killed = [_kill(game) for game in games]
    for i, day in enumerate((3, 5, 4)):
        copy = killed[i] / agent.copy
        copy.write_text(agent.text(f"refreshed {day}", day))
        os.utime(copy, (1_800_000_000 + day, 1_800_000_000 + day))
    agent.start(tmp_path).close()
    assert not any(path.exists() for path in killed)
    back = json.loads((tmp_path / agent.login).read_text())
    assert back == json.loads(agent.text("refreshed 5", 5))


_AGENTS = (_Claude, _Antigravity, _Codex)


@pytest.mark.parametrize(
    ("first", "other"),
    [(a, b) for a in _AGENTS for b in _AGENTS if a is not b],
    ids=lambda agent: agent.name,
)
def test_agents_that_share_a_games_folder_finish_only_their_own(
    first, other, tmp_path, capsys
):
    # As under AUBG_AGENT_ISOLATION=required: one games folder for all agents.
    for agent in (first, other):
        (tmp_path / agent.login).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / agent.login).write_text(agent.text("first", 1))
    killed = _kill(first.start(tmp_path))
    (killed / first.copy).write_text(first.text("refreshed", 3))
    other.start(tmp_path).close()
    assert killed.exists() and "game folder" not in capsys.readouterr().err
    assert (tmp_path / other.login).read_text() == other.text("first", 1)
    first.start(tmp_path).close()
    assert not killed.exists()
    back = json.loads((tmp_path / first.login).read_text())
    assert back == json.loads(first.text("refreshed", 3))


def test_a_lock_file_without_a_name_is_codexs(agent, tmp_path):
    # The first client with the lock file had it for Codex only, and empty.
    (tmp_path / _Codex.login).write_text(_Codex.text("first", 1))
    killed = _kill(_Codex.start(tmp_path))
    (killed / agent_cli.GAME_ALIVE).write_text("")
    agent.start(tmp_path).close()
    assert killed.exists()
    _Codex.start(tmp_path).close()
    assert not killed.exists()
