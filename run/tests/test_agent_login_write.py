"""Concurrent game shutdowns publish complete private login files independently."""

import concurrent.futures
import json
import os
import stat
import threading
from pathlib import Path

import pytest

from aubg.adapters.agent_cli import PRIVATE_READ_LIMIT, read_private, write_private


def test_two_writers_stage_before_either_renames(tmp_path, monkeypatch):
    dst = tmp_path / "login.json"
    dst.write_text("original")
    barrier = threading.Barrier(2)
    replace = Path.replace
    staged = []

    def synchronized_replace(source, target):
        if target == dst:
            staged.append(source)
            assert stat.S_IMODE(source.stat().st_mode) == 0o600
            barrier.wait(timeout=5)
        return replace(source, target)

    monkeypatch.setattr(Path, "replace", synchronized_replace)
    payloads = [json.dumps({"synthetic": value * 4096}) for value in ("a", "b")]
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(write_private, dst, payload) for payload in payloads]
        for future in futures:
            future.result(timeout=10)
    assert len(set(staged)) == 2
    assert dst.read_text() in payloads
    assert stat.S_IMODE(dst.stat().st_mode) == 0o600
    assert list(tmp_path.iterdir()) == [dst]


def test_failed_publication_removes_only_its_temp(tmp_path, monkeypatch):
    dst = tmp_path / "login.json"
    dst.write_text("original")

    def fail(source, target):
        raise OSError("synthetic rename failure")

    monkeypatch.setattr(Path, "replace", fail)
    with pytest.raises(OSError, match="synthetic rename"):
        write_private(dst, "replacement")
    assert dst.read_text() == "original"
    assert list(tmp_path.iterdir()) == [dst]


def test_legacy_temp_symlink_is_never_followed(tmp_path):
    dst = tmp_path / "login.json"
    unrelated = tmp_path / "unrelated"
    unrelated.write_text("preserve")
    legacy = dst.with_name(dst.name + ".tmp")
    legacy.symlink_to(unrelated)
    write_private(dst, "replacement")
    assert unrelated.read_text() == "preserve"
    assert legacy.is_symlink()
    assert dst.read_text() == "replacement"


# The trusted adapter reads a game's login back from the game home, which the
# agent can write (review round 10): a link planted there is never followed.


def _game_home(tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "game" / "home"
    (home / "app").mkdir(parents=True)
    host = tmp_path / "host-credentials.json"
    host.write_text('{"secret": "host"}')
    return home, host


def test_read_private_reads_a_regular_login_file(tmp_path):
    home, _host = _game_home(tmp_path)
    (home / "app" / "login.json").write_text('{"token": 1}')
    assert read_private(home / "app" / "login.json", home) == '{"token": 1}'


def test_read_private_never_follows_a_planted_file_link(tmp_path):
    home, host = _game_home(tmp_path)
    (home / "login.json").symlink_to(host)
    with pytest.raises(OSError):
        read_private(home / "login.json", home)
    (home / "proc.json").symlink_to("/proc/self/environ")
    with pytest.raises(OSError):
        read_private(home / "proc.json", home)


def test_read_private_never_follows_a_planted_folder_link(tmp_path):
    home, host = _game_home(tmp_path)
    (home / "elsewhere").symlink_to(host.parent)
    assert (home / "elsewhere" / host.name).read_text() == '{"secret": "host"}'
    with pytest.raises(OSError):
        read_private(home / "elsewhere" / host.name, home)


def test_read_private_refuses_hard_links_and_special_files(tmp_path):
    home, host = _game_home(tmp_path)
    os.link(host, home / "linked.json")
    with pytest.raises(OSError):
        read_private(home / "linked.json", home)
    os.mkfifo(home / "pipe.json")
    with pytest.raises(OSError):  # refused at once, never a blocking read
        read_private(home / "pipe.json", home)
    with pytest.raises(OSError):
        read_private(home / "app", home)


def test_read_private_refuses_an_oversized_file(tmp_path):
    home, _host = _game_home(tmp_path)
    (home / "big.json").write_bytes(b" " * (PRIVATE_READ_LIMIT + 1))
    with pytest.raises(OSError):
        read_private(home / "big.json", home)
