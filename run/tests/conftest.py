"""Shared fixtures: a scripted in-memory AUBG server behind httpx.MockTransport."""

from __future__ import annotations

import json
import struct
import tempfile
import zlib
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from aubg.api import AubgClient
from aubg.media import make_wav
from aubg.wire.keys import KEYS
from aubg.wire.models import ActRequest, Rules
from aubg.wire.version import ACTION_SPACE, WIRE_VERSION

BASE = "http://localhost/v0"
KEY = "test-participant-key"


def make_png(width: int = 8, height: int = 4, rgb: tuple[int, int, int] = (40, 90, 30)):
    raw = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def rules_dict(**over: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "wire_version": WIRE_VERSION,
        "release": "0.1.0.dev0",
        "release_label": "AUBG v0.1",
        "track": "t1",
        "setting": "standard",
        "map": "sanhok",
        "opponents": {"count": 99, "kind": "bot", "tag": "aubg-bots-1"},
        "client_language": "en",
        "action_space": ACTION_SPACE,
        "steps_per_act": [5, 200],
        "step_nominal_s": 0.05,
        "max_dx_per_step": 512,
        "max_dy_per_step": 128,
        "keys": list(KEYS),
        "buttons": ["0", "1", "2"],
        "decision_budget_s": 110.0,
        "max_misses_in_row": 15,
        "wall_cap_s": 21600,
        "game_time_cap_s": 2400,
        "reasoning_max_bytes": 16384,
        "observation_max_wait_s": 120.0,
        "act_wait_s": 300.0,
        "optional_act_fields": [
            "reasoning",
            "reasoning_kind",
            "reasoning_compacted",
            "usage",
        ],
        "media": {
            "frame_width": 1024,
            "frame_height": 576,
            "step_frames": "sheet_last",
        },
    }
    d.update(over)
    return d


@pytest.fixture
def socket_tmp_path():
    """Keep the CLI tool socket short even with a deeply nested pytest base."""
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="aubg-") as folder:
        yield Path(folder)


@pytest.fixture
def run_adapter_game(tmp_path):
    """A missed action cannot advance the scripted server's current frame."""
    from aubg.adapters.base import AdapterError
    from aubg.harness import HarnessConfig
    from aubg.harness.tool_loop import ZeroShotHarness

    class ScriptedGame(ZeroShotHarness):
        failure: AdapterError | None = None

        def _model_failed(self, err: AdapterError) -> None:
            self.failure = err
            super()._model_failed(err)

    def run(client, adapter, label, *, max_acts=None):
        config = HarnessConfig(
            label=label,
            runs_root=tmp_path / "runs",
            max_acts=max_acts,
            max_idle_polls=2,
        )
        game = ScriptedGame(client, adapter, config)
        summary = game.run()
        if game.failure is not None:
            raise game.failure
        assert not summary.errors, summary.errors

    return run


@pytest.fixture(autouse=True)
def trace_dir(tmp_path_factory, monkeypatch):
    """The agent CLIs' per-game traces go to a test folder, never the home."""
    from aubg.adapters import agent_trace

    folder = tmp_path_factory.mktemp("traces")
    monkeypatch.setattr(agent_trace, "TRACE_DIR", folder)
    monkeypatch.delenv(agent_trace.TRACE_ENV, raising=False)
    monkeypatch.delenv(agent_trace.KEEP_LOG_ENV, raising=False)
    return folder


@pytest.fixture(autouse=True)
def runtime_dir(tmp_path_factory, monkeypatch):
    """The Codex adapter's per-user game lock (Linux) goes to a test folder,
    never the real home; the runtime folder and DOCKER_HOST (what the read
    deny hides) point at a test folder and nothing."""
    from aubg.adapters import codex as codex_mod

    folder = tmp_path_factory.mktemp("run-user")
    monkeypatch.setattr(
        codex_mod, "_account_lock_path", lambda: folder / codex_mod.ACCOUNT_LOCK
    )
    # Tests run the same inside Codex's Linux sandbox as outside it.
    monkeypatch.setattr("aubg.cli.FIRST_PROCESS", folder / "no-first-process")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(folder))
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("AUBG_AGENT_ISOLATION", raising=False)
    return folder


@pytest.fixture
def trace_lines(trace_dir):
    """The one trace file in ``trace_dir``, parsed."""

    def read() -> list[dict[str, Any]]:
        files = sorted(trace_dir.glob("*.jsonl"))
        assert len(files) == 1, files
        return [json.loads(x) for x in files[0].read_text("utf-8").splitlines()]

    return read


@pytest.fixture
def rules_dict_factory():
    """``rules_dict`` itself, for tests that build variants of the rules."""
    return rules_dict


@pytest.fixture
def rules() -> Rules:
    return Rules.model_validate(rules_dict())


def _resp(status: int, body: dict[str, Any], **headers: str) -> httpx.Response:
    h = {"AUBG-Wire-Version": WIRE_VERSION, **headers}
    return httpx.Response(status, json=body, headers=h)


def _err(status: int, code: str, detail: str, **extra: Any) -> httpx.Response:
    return _resp(status, {"detail": detail, "code": code, **extra})


class FakeServer:
    """A scripted game: ``frames`` decisions, then the agent dies.

    Knobs: ``queued_polls`` empty polls before the first frame; ``pending``
    202 answers before each act plays; ``inject`` a list of statuses or
    ``"connect"`` consumed one per request before routing; ``wire_version`` of
    ``/me`` (None imitates an older server); ``step_frames`` adds per-step
    frame URLs to act replies; ``act_end_reason`` is the ``reason`` of the act
    reply the game ends in (None: the server answers before it knows how the game
    ended, interfaces.md §3.2; observe and the result still say ``died``).
    """

    def __init__(
        self,
        *,
        frames: int = 3,
        queued_polls: int = 1,
        pending: int = 0,
        wire_version: str | None = WIRE_VERSION,
        step_frames: bool = False,
        rules: dict[str, Any] | None = None,
        act_end_reason: str | None = "died",
        miss_unanswered: bool = False,
    ) -> None:
        #: Imitates the server moving on when a frame's decision time runs out:
        #: observing a frame a second time without an act shows the next one.
        self.base_url = BASE
        self.miss_unanswered = miss_unanswered
        self.misses = 0
        self.frames = frames
        self.act_end_reason = act_end_reason
        self.queued_polls = queued_polls
        self.pending = pending
        self.wire_version = wire_version
        self.step_frames = step_frames
        self.rules = rules or rules_dict()
        self.inject: list[int | str] = []
        self.requests: list[httpx.Request] = []
        self.act_bodies: list[bytes] = []
        self.sessions: dict[str, dict[str, Any]] = {}
        self.tokens: dict[str, str] = {}
        self.files: dict[str, tuple[bytes, str]] = {}
        self.ended = False

    # -------------------------------------------------------------- helpers

    def _sid(self) -> str | None:
        for sid, s in self.sessions.items():
            if s["state"] not in ("done", "failed"):
                return sid
        return None

    def _put_frame(self, sid: str, n: int) -> dict[str, Any]:
        oid = f"{n:06d}"
        self.files[f"obs-{oid}.png"] = (make_png(), "image/png")
        self.files[f"obs-{oid}.wav"] = (
            make_wav(b"\x01\x00\x02\x00" * 3200),
            "audio/wav",
        )
        layout = {
            "sample_rate": 32000,
            "channels": 2,
            "steps": [
                {"step": n * 10, "first_sample": 0, "samples": 1600},
                {"step": n * 10 + 1, "first_sample": 1600, "samples": 1600},
            ],
        }
        self.files[f"obs-{oid}.json"] = (
            json.dumps(layout).encode(),
            "application/json",
        )
        return {
            "obs_id": oid,
            "step": n * 10,
            # three reference styles: absolute path, relative path, absolute URL
            "image": f"/v0/sessions/{sid}/files/obs-{oid}.png",
            "audio": f"sessions/{sid}/files/obs-{oid}.wav",
            "audio_layout": f"{self.base_url}/sessions/{sid}/files/obs-{oid}.json",
            "decision_seconds_left": 110.0,
        }

    def view(self, sid: str) -> dict[str, Any]:
        s = self.sessions[sid]
        return {
            "session_id": sid,
            "label": s["label"],
            "map": "sanhok",
            "track": "t1",
            "state": s["state"],
            "reason": s.get("reason"),
            "created": "2026-11-18T00:00:00Z",
            "queue_position": 1 if s["state"] == "queued" else None,
            "step": s["frame"] * 10,
            "acts_used": s["acts"],
            "wall_s": 1.0,
            "wall_cap_s": 21600,
            "decision_seconds_left": 110.0 if s["state"] == "playing" else None,
            "rules": self.rules,
        }

    # -------------------------------------------------------------- routing

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.inject:
            what = self.inject.pop(0)
            if what == "connect":
                raise httpx.ConnectError("connection refused", request=request)
            return _err(int(what), "unavailable", "try again")
        if request.headers.get("Authorization") != f"Bearer {KEY}":
            return _err(401, "key_invalid", "unknown key")
        path = request.url.path
        if not path.startswith("/v0/"):
            return _err(404, "not_found", "not found")
        parts = path[len("/v0/") :].split("/")
        m = request.method
        if parts == ["me"] and m == "GET":
            return self._me()
        if parts == ["sessions"] and m == "POST":
            return self._create(json.loads(request.content))
        if len(parts) >= 2 and parts[0] == "sessions":
            sid = parts[1]
            if sid not in self.sessions:
                return _err(404, "not_found", "session not found")
            rest = parts[2:]
            if not rest and m == "GET":
                return _resp(200, self.view(sid))
            if rest == ["observation"] and m == "GET":
                return self._observe(sid)
            if len(rest) == 2 and rest[0] == "files" and m == "GET":
                f = self.files.get(rest[1])
                if f is None:
                    return _err(404, "not_found", "file not found")
                return httpx.Response(200, content=f[0], headers={"Content-Type": f[1]})
            if rest == ["act"] and m == "POST":
                return self._act(sid, request.content)
            if rest == ["receipt"] and m == "POST":
                return httpx.Response(204)
            if rest == ["end"] and m == "POST":
                return self._end(sid)
            if rest == ["result"] and m == "GET":
                return self._result(sid)
        return _err(404, "not_found", "not found")

    def _me(self) -> httpx.Response:
        sid = self._sid()
        body: dict[str, Any] = {
            "name": "tester",
            "key_id": "gk-se-test",
            "quota": {"sessions_at_once": 1, "wall_cap_s": 21600, "games_left": 3},
            "session": self.view(sid) if sid else None,
            "server_time": "2026-11-18T00:00:00Z",
        }
        if self.wire_version:
            body["wire_version"] = self.wire_version
        return _resp(200, body)

    def _create(self, body: dict[str, Any]) -> httpx.Response:
        if self.wire_version is None:
            extra = set(body) - {"map", "label", "client_token"}
            if extra:
                return _err(422, "unknown_field", f"unknown field {sorted(extra)[0]}")
        token = body["client_token"]
        if token in self.tokens:
            sid = self.tokens[token]
            return _resp(200, {"session_id": sid, "state": self.sessions[sid]["state"]})
        open_sid = self._sid()
        if open_sid:
            return _err(
                409,
                "session_open",
                "another session is open",
                session_id=open_sid,
                state=self.sessions[open_sid]["state"],
            )
        sid = f"sess-{len(self.sessions) + 1}"
        self.sessions[sid] = {
            "label": body["label"],
            "state": "queued",
            "frame": 0,
            "acts": 0,
            "polls": 0,
            "body": body,
        }
        self.tokens[token] = sid
        return _resp(202, {"session_id": sid, "state": "queued"})

    def _observe(self, sid: str) -> httpx.Response:
        s = self.sessions[sid]
        if s["state"] in ("done", "failed"):
            return _resp(
                200, {"done": True, "state": s["state"], "reason": s.get("reason")}
            )
        if s["polls"] < self.queued_polls:
            s["polls"] += 1
            return _resp(200, {"waiting": False, "state": s["state"]})
        if s["state"] != "playing":
            s["state"] = "playing"
            s["frame"] = 1
        elif self.miss_unanswered and s.get("shown") == s["frame"]:
            self.misses += 1
            s["frame"] += 1
            if s["frame"] > self.frames:
                s["state"], s["reason"] = "done", "died"
                return _resp(200, {"done": True, "state": "done", "reason": "died"})
        s["shown"] = s["frame"]
        return _resp(
            200, {**self._put_frame(sid, s["frame"]), "done": False, "reason": None}
        )

    def _act(self, sid: str, content: bytes) -> httpx.Response:
        s = self.sessions[sid]
        self.act_bodies.append(content)
        if s["state"] != "playing":
            return _err(409, "not_playing", "the session is not playing")
        try:
            req = ActRequest.model_validate_json(content)
        except ValidationError:
            return _err(
                422, "unknown_field", "the act body has an unknown or bad field"
            )
        if req.obs_id != f"{s['frame']:06d}":
            return _err(409, "obs_stale", "that frame is no longer waiting")
        if s.setdefault("pending_left", self.pending) > 0:
            s["pending_left"] -= 1
            return _resp(
                202, {"pending": True, "obs_id": req.obs_id, "detail": "still playing"}
            )
        s.pop("pending_left")
        s["acts"] += 1
        played = sum(e.repeat for e in req.chunk)
        first = s["frame"] * 10
        act_name = f"act-{s['acts']:06d}"
        self.files[f"{act_name}-sheet.png"] = (make_png(16, 8), "image/png")
        self.files[f"{act_name}-last.png"] = (make_png(8, 4, (200, 0, 0)), "image/png")
        frames = []
        if self.step_frames:
            # The frames before the decision frame, as the server lists them.
            for st in range(first + 1, first + played):
                self.files[f"{act_name}-s{st}.png"] = (make_png(), "image/png")
                frames.append(
                    {
                        "step": st,
                        "url": f"/v0/sessions/{sid}/files/{act_name}-s{st}.png",
                    }
                )
        act_frames = {
            "count": played - 1,
            "steps": [first + 1, first + played],
            "sheet": f"/v0/sessions/{sid}/files/{act_name}-sheet.png",
            "sheet_steps": [first + 1, first + played],
            "last": f"/v0/sessions/{sid}/files/{act_name}-last.png",
            "frames": frames,
        }
        if s["frame"] >= self.frames:
            s["state"], s["reason"] = "done", "died"
            return _resp(
                200,
                {
                    "ok": True,
                    "nominal_time_s": (first + played) * 0.05,
                    "done": True,
                    "reason": self.act_end_reason,
                    "act_frames": act_frames,
                },
            )
        s["frame"] += 1
        nxt = self._put_frame(sid, s["frame"])
        return _resp(
            200,
            {
                "ok": True,
                "nominal_time_s": (first + played) * 0.05,
                "done": False,
                "reason": None,
                "act_frames": act_frames,
                **nxt,
            },
        )

    def _end(self, sid: str) -> httpx.Response:
        s = self.sessions[sid]
        if s["state"] in ("done", "failed"):
            return _resp(200, {"state": s["state"], "reason": s.get("reason")})
        s["state"], s["reason"] = "done", "participant_end"
        return _resp(202, {"state": "playing", "reason": None, "ending": True})

    def _result(self, sid: str) -> httpx.Response:
        s = self.sessions[sid]
        if s["state"] not in ("done", "failed"):
            return _err(409, "not_done", "the session has not ended")
        return _resp(
            200,
            {
                "session_id": sid,
                "state": s["state"],
                "reason": s.get("reason"),
                "rerun_eligible": False,
                "outcome": {
                    "available": True,
                    "won": False,
                    "placement": 41,
                    "kills": 0,
                },
                "metric_set": "aubg-metrics/0.1",
            },
        )


@pytest.fixture
def server() -> FakeServer:
    return FakeServer()


@pytest.fixture
def sleeps() -> list[float]:
    return []


@pytest.fixture
def make_client(sleeps: list[float]):
    def factory(srv: FakeServer, *, base_url: str = BASE, **kw: Any) -> AubgClient:
        srv.base_url = base_url
        http = httpx.Client(transport=httpx.MockTransport(srv.handle))
        return AubgClient(base_url, KEY, http=http, sleep=sleeps.append, **kw)

    return factory


@pytest.fixture
def client(server: FakeServer, make_client) -> AubgClient:
    return make_client(server)


@pytest.fixture
def server_factory() -> type[FakeServer]:
    return FakeServer


@pytest.fixture
def png() -> bytes:
    return make_png()
