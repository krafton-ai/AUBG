"""``aubg model-view``: upload a game's model view to the board host.

What matters: the key never leaves (only this game's proof does), a folder is packed
with only ``trajectory.json`` and ``img/``, the command waits while the game's record
is not on the board host yet, and the host's refusals come back as they are.
"""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from aubg import cli
from aubg.model_view import (
    PROOF_HEADER,
    BoardClient,
    ModelViewError,
    bundle_bytes,
    proof_for,
)

KEY = "aubg_live_fixture_key_0123456789"
SID = "s-se-da6520237e07b740"
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 32


def _folder(tmp_path: Path) -> Path:
    folder = tmp_path / "view"
    (folder / "img").mkdir(parents=True)
    (folder / "trajectory.json").write_text(
        json.dumps({"schema": "aubg-trajectory/0.1"})
    )
    (folder / "img" / "frame-000000.jpg").write_bytes(JPEG)
    (folder / "notes.md").write_text("mine")  # not part of a bundle
    return folder


def test_the_proof_is_made_from_the_key_and_the_session() -> None:
    key_sha = hashlib.sha256(KEY.encode()).hexdigest()
    expected = hashlib.sha256(
        f"aubg-model-view/1\n{SID}\n{key_sha}".encode()
    ).hexdigest()
    assert proof_for(KEY, SID) == expected
    assert proof_for(KEY, "s-se-other") != expected


def test_a_folder_is_packed_with_the_document_and_images_only(tmp_path) -> None:
    folder = _folder(tmp_path)
    data, kind = bundle_bytes(folder)
    assert kind == "application/gzip"
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        assert sorted(tar.getnames()) == ["img/frame-000000.jpg", "trajectory.json"]
    tar_file = tmp_path / "view.tar"
    with tarfile.open(tar_file, "w") as tar:
        tar.add(folder / "trajectory.json", arcname="trajectory.json")
    assert bundle_bytes(tar_file) == (tar_file.read_bytes(), "application/x-tar")
    with pytest.raises(ModelViewError, match="no trajectory.json"):
        bundle_bytes(tmp_path / "view" / "img")


class Board:
    """A fake board host: answers ``not_ready`` ``waits`` times, then 201."""

    def __init__(self, waits: int = 0, final: tuple[int, dict[str, Any]] | None = None):
        self.waits, self.final, self.requests = waits, final, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.waits:
            self.waits -= 1
            return httpx.Response(
                404, json={"error": {"code": "not_ready", "message": "not yet"}}
            )
        if self.final is not None:
            return httpx.Response(self.final[0], json=self.final[1])
        return httpx.Response(201, json={"session_id": "game-1", "images": 1})


def _client(board: Board, slept: list[float]) -> BoardClient:
    clock = iter(range(0, 10_000, 20))
    return BoardClient(
        "https://board.example/",
        KEY,
        http=httpx.Client(transport=httpx.MockTransport(board)),
        sleep=slept.append,
        clock=lambda: float(next(clock)),
    )


def test_it_waits_while_the_game_is_not_ready_and_never_sends_the_key(tmp_path) -> None:
    board, slept = Board(waits=2), []
    got = _client(board, slept).upload(SID, _folder(tmp_path), wait_s=600)
    assert got == {"session_id": "game-1", "images": 1}
    assert len(board.requests) == 3 and slept == [20.0, 20.0]
    for req in board.requests:
        assert req.method == "PUT"
        assert str(req.url) == f"https://board.example/v0/model-view/{SID}"
        assert req.headers[PROOF_HEADER] == proof_for(KEY, SID)
        assert KEY not in str(req.headers) and KEY.encode() not in req.content
        assert "authorization" not in req.headers


def test_it_stops_waiting_at_the_deadline(tmp_path) -> None:
    board, slept = Board(waits=100), []
    with pytest.raises(ModelViewError) as err:
        _client(board, slept).upload(SID, _folder(tmp_path), wait_s=60)
    assert err.value.code == "not_ready" and err.value.status == 404
    assert len(slept) <= 3


def test_a_refusal_comes_back_at_once(tmp_path) -> None:
    refusal = (422, {"error": {"code": "bad_bundle", "message": "images never named"}})
    board, slept = Board(final=refusal), []
    with pytest.raises(ModelViewError) as err:
        _client(board, slept).upload(SID, _folder(tmp_path))
    assert (err.value.code, err.value.status) == ("bad_bundle", 422)
    assert "never named" in err.value.detail and slept == []


def test_the_command_uploads_for_the_current_session(
    tmp_path, monkeypatch, capsys
) -> None:
    board = Board()
    monkeypatch.setenv("AUBG_API_KEY", KEY)
    monkeypatch.setenv("AUBG_BOARD_URL", "https://board.example")
    monkeypatch.setattr(cli, "current_session", lambda runs_dir: SID)
    real = httpx.Client

    def fake_client(*a: Any, **kw: Any) -> httpx.Client:
        return real(transport=httpx.MockTransport(board))

    monkeypatch.setattr(httpx, "Client", fake_client)
    code = cli.main(["model-view", "upload", str(_folder(tmp_path))])
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["session_id"] == "game-1"
    assert board.requests[0].url.path == f"/v0/model-view/{SID}"
    board.final = (404, {"error": {"code": "no_upload", "message": "none"}})
    assert cli.main(["model-view", "delete", "--session", "s-se-x"]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "no_upload"
    assert board.requests[-1].method == "DELETE"


def test_the_command_needs_the_board_address_and_the_key(monkeypatch) -> None:
    monkeypatch.delenv("AUBG_BOARD_URL", raising=False)
    monkeypatch.setenv("AUBG_API_KEY", KEY)
    with pytest.raises(SystemExit, match="AUBG_BOARD_URL"):
        cli.main(["model-view", "delete", "--session", SID])
    monkeypatch.setenv("AUBG_BOARD_URL", "https://board.example")
    monkeypatch.delenv("AUBG_API_KEY", raising=False)
    with pytest.raises(SystemExit, match="AUBG_API_KEY"):
        cli.main(["model-view", "delete", "--session", SID])


def test_it_waits_while_another_upload_of_the_key_runs(tmp_path) -> None:
    class Busy(Board):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if len(self.requests) == 1:
                return httpx.Response(
                    429, json={"error": {"code": "busy", "message": "one at a time"}}
                )
            return httpx.Response(201, json={"session_id": "game-1"})

    board, slept = Busy(), []
    assert (
        _client(board, slept).upload(SID, _folder(tmp_path))["session_id"] == "game-1"
    )
    assert slept == [20.0]


def test_a_404_that_is_not_not_ready_is_final(tmp_path) -> None:
    class Wrong(Board):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(404, json={"detail": "Not Found"})

    board, slept = Wrong(), []
    with pytest.raises(ModelViewError) as err:
        _client(board, slept).upload(SID, _folder(tmp_path), wait_s=600)
    assert err.value.status == 404 and slept == [] and len(board.requests) == 1
