"""Accepted external ends finish with the real result, without another action."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from aubg.adapters.scripted import ScriptedAdapter
from aubg.api import AubgError
from aubg.cli import main
from aubg.harness.loop import HarnessConfig, SampleHarness
from aubg.harness.realtime import RealtimeHarness
from aubg.store import RunStore
from aubg.wire.models import ActRequest, Me, ObservationNone, SessionView
from aubg.wire.stream import MEDIA_VIDEO, StreamActRefused, pack_media


class EndingServer:
    def __init__(self, server, *, trigger="act", state="done", result_error=None):
        self.server = server
        self.trigger = trigger
        self.state = state
        self.result_error = result_error
        self.ending = False
        self.polls = 0
        self.acts = []
        self.requests = []

    def finish(self):
        s = self.server.sessions["sess-1"]
        s["state"] = self.state
        s["reason"] = "participant_end" if self.state == "done" else "infra_failure"

    def handle(self, request):
        self.requests.append(request)
        path = request.url.path
        if path.endswith("/act"):
            self.acts.append(request.content)
            self.ending = True
            return httpx.Response(
                409,
                json={
                    "code": "not_playing",
                    "detail": "the game is ending (end accepted at 20:56:09)",
                },
            )
        if path == "/v0/sessions/sess-1":
            if self.trigger in ("session", "terminal"):
                self.ending = True
            if self.trigger == "terminal":
                self.finish()
            view = self.server.view("sess-1")
            return httpx.Response(200, json={**view, "ending": self.ending})
        if path.endswith("/observation"):
            if self.trigger == "observation":
                self.ending = True
            if self.ending:
                self.polls += 1
                if self.polls == 1:
                    return httpx.Response(
                        200, json={"waiting": False, "state": "playing", "ending": True}
                    )
                if self.polls == 2:
                    # A stale frame after the accepted end must never be acted on.
                    return httpx.Response(200, json=self.server._put_frame("sess-1", 9))
                self.finish()
                return httpx.Response(200, json={"done": True, "state": self.state})
        if path.endswith("/result") and self.result_error is not None:
            return httpx.Response(
                self.result_error,
                json={
                    "code": "not_done" if self.result_error == 409 else "unavailable",
                    "detail": "result is unavailable",
                },
            )
        return self.server.handle(request)


def cli_play(client, tmp_path):
    return main(
        [
            "--runs-dir",
            str(tmp_path),
            "play",
            "--adapter",
            "scripted",
            "--max-acts",
            "1",
        ],
        client_factory=lambda _: client,
    )


@pytest.mark.parametrize("trigger", ["act", "session", "observation", "terminal"])
@pytest.mark.parametrize("state", ["done", "failed"])
def test_external_end_stops_actions_and_persists_real_result(
    server, make_client, tmp_path, capsys, trigger, state
):
    ending = EndingServer(server, trigger=trigger, state=state)
    assert cli_play(make_client(ending), tmp_path) == 0
    output = capsys.readouterr()
    summary = json.loads(output.out)
    assert summary["result"]["state"] == state
    assert summary["result"]["reason"] == (
        "participant_end" if state == "done" else "infra_failure"
    )
    assert summary["acts"] == 0
    assert len(ending.acts) == (1 if trigger == "act" else 0)
    ends = [i for i, r in enumerate(ending.requests) if r.url.path.endswith("/end")]
    if trigger == "act":
        # The refused act's calls reached no record: one end reports them, after
        # the result is in, so it never ends the game itself.
        (end,) = ends
        results = [
            i for i, r in enumerate(ending.requests) if r.url.path.endswith("/result")
        ]
        assert results and results[0] < end
        assert "usage" in json.loads(ending.requests[end].content)
    else:
        assert ends == []
    saved = json.loads((tmp_path / "sess-1" / "result.json").read_text())
    assert saved == summary["result"]
    if trigger != "terminal":
        assert "game to end" in output.err
    if trigger == "act":
        rows = RunStore("sess-1", tmp_path).read_jsonl("acts.jsonl")
        assert len(rows) == 1 and rows[0]["error"] == "not_playing"
        assert "20:56:09" in rows[0]["detail"]


@pytest.mark.parametrize("result_error", [409, 503])
def test_result_failure_is_not_a_successful_summary(
    server, make_client, tmp_path, capsys, result_error
):
    ending = EndingServer(server, result_error=result_error)
    assert cli_play(make_client(ending, max_retries=2), tmp_path) == 1
    error = json.loads(capsys.readouterr().out)
    assert error["ok"] is False and error["status"] == result_error
    assert not (tmp_path / "sess-1" / "result.json").exists()
    assert len(ending.acts) == 1
    assert (
        RunStore("sess-1", tmp_path).read_jsonl("acts.jsonl")[0]["error"]
        == "not_playing"
    )
    assert not any(r.url.path.endswith("/end") for r in ending.requests)


@pytest.mark.parametrize("code", [None, "obs_stale", "some_other_conflict"])
def test_unrelated_409_keeps_legacy_retry_and_does_not_finish_cleanly(
    server, make_client, tmp_path, capsys, monkeypatch, code
):
    original = server.handle
    acts = []

    def handle(request):
        if request.url.path.endswith("/act"):
            acts.append(request.content)
            if len(acts) == 1:
                body = {"detail": "not the waiting observation"}
                if code is not None:
                    body["code"] = code
                return httpx.Response(409, json=body)
            return httpx.Response(
                400, json={"code": "bad_request", "detail": "stop test"}
            )
        # A fatal observe response after the second act proves the 409 was not
        # mistaken for terminal completion; it also bounds the scripted test.
        if request.url.path.endswith("/observation") and len(acts) >= 2:
            return httpx.Response(
                401, json={"code": "key_invalid", "detail": "stop test"}
            )
        return original(request)

    monkeypatch.setattr(server, "handle", handle)
    assert cli_play(make_client(server), tmp_path) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "key_invalid"
    assert len(acts) >= 2
    assert not (tmp_path / "sess-1" / "result.json").exists()


def test_neutral_fallback_not_playing_also_stops(server, make_client, tmp_path):
    ending = EndingServer(server)
    original = ending.handle
    first = True

    def handle(request):
        nonlocal first
        if request.url.path.endswith("/act") and first:
            first = False
            return httpx.Response(
                422, json={"code": "invalid_act", "detail": "refused"}
            )
        return original(request)

    ending.handle = handle
    summary = SampleHarness(
        make_client(ending),
        ScriptedAdapter(),
        HarnessConfig(label="fallback", runs_root=tmp_path, max_refusals=1),
    ).run()
    assert summary.result.state == "done" and summary.acts == 0
    assert [
        r["error"] for r in RunStore("sess-1", tmp_path).read_jsonl("acts.jsonl")
    ] == ["invalid_act", "not_playing"]
    assert len(ending.acts) == 1


def test_sdk_act_still_raises_without_waiting_for_result(server, make_client):
    ending = EndingServer(server)
    client = make_client(ending)
    sid = client.start("SDK").session_id
    with pytest.raises(AubgError) as error:
        client.act(
            sid, ActRequest(obs_id="000001", reasoning="test", chunk=[{"repeat": 5}])
        )
    assert error.value.status == 409 and error.value.code == "not_playing"
    assert len(ending.acts) == 1
    assert not any(r.url.path.endswith(("/result", "/end")) for r in ending.requests)


def test_503_act_keeps_transport_retry_even_with_not_playing_code(
    server, make_client, tmp_path, capsys, monkeypatch
):
    original = server.handle
    acts = []

    def handle(request):
        if request.url.path.endswith("/act"):
            acts.append(request.content)
            return httpx.Response(
                503, json={"code": "not_playing", "detail": "retry later"}
            )
        return original(request)

    monkeypatch.setattr(server, "handle", handle)
    assert cli_play(make_client(server, max_retries=2), tmp_path) == 1
    assert json.loads(capsys.readouterr().out)["status"] == 503
    assert len(acts) == 2 and acts[0] == acts[1]
    assert not (tmp_path / "sess-1" / "result.json").exists()


def test_ending_response_fields_are_additive(server, client):
    sid = client.start("models").session_id
    old_view = SessionView.model_validate(server.view(sid))
    assert old_view.ending is False
    view = old_view.model_copy(update={"ending": True})
    me = Me(name="x", quota=client.me().quota, session=view, sessions=[view])
    assert me.session.ending and me.sessions[0].ending
    assert ObservationNone(state="playing").ending is False
    assert ObservationNone(state="playing", ending=True).ending is True


def test_ending_wait_is_not_a_missing_frame_timeout(server, make_client, tmp_path):
    ending = EndingServer(server, trigger="observation")
    summary = SampleHarness(
        make_client(ending),
        ScriptedAdapter(),
        HarnessConfig(label="ending", runs_root=tmp_path, max_idle_polls=1),
    ).run()
    assert summary.result.state == "done" and summary.errors == []
    assert not ending.acts


async def no_sleep(_):
    pass


@pytest.fixture
def realtime_media():
    pytest.importorskip("av")
    pytest.importorskip("PIL")


@pytest.mark.parametrize("result_error", [False, True])
def test_realtime_closed_reader_retains_ending_refusal(
    server, make_client, tmp_path, monkeypatch, result_error, realtime_media
):
    server.rules = {
        **server.rules,
        "setting": "realtime",
        "realtime": {"video_codec": "jpeg"},
    }
    original_view = server.view
    views = 0

    def view(sid):
        nonlocal views
        views += 1
        server.sessions[sid].update(
            state="playing" if views == 1 else "done", reason="participant_end"
        )
        return {**original_view(sid), "setting": "realtime"}

    server.view = view
    client = make_client(server)
    ended = []

    class ClosedReader:
        # The reader consumed a refusal, then CLOSE_ENDED without StreamEnded.
        done = True
        ended = None
        stats = None
        acks = {
            "act1": StreamActRefused(act_id="act1", code="not_playing", detail="ending")
        }

        async def run(self):
            return None

        async def wait_done(self, **kw):
            return True

        async def close(self):
            pass

        async def end(self):
            ended.append(True)

    monkeypatch.setattr(client, "stream", lambda *a, **kw: ClosedReader())
    if result_error:

        def fail_result(sid):
            raise AubgError(503, "unavailable", "result not available")

        monkeypatch.setattr(client, "result", fail_result)
    harness = RealtimeHarness(
        client,
        ScriptedAdapter(),
        HarnessConfig(label="closed reader", setting="realtime", runs_root=tmp_path),
        sleep=no_sleep,
    )
    if result_error:
        with pytest.raises(AubgError, match="result not available"):
            asyncio.run(harness.run_async())
        assert not (tmp_path / "sess-1" / "result.json").exists()
    else:
        summary = asyncio.run(harness.run_async())
        assert summary.result.state == "done" and summary.refusals == 1
        assert (tmp_path / "sess-1" / "result.json").exists()
    assert not ended and not server.act_bodies
    assert not any(r.url.path.endswith("/end") for r in server.requests)


@pytest.mark.parametrize("state", ["done", "failed"])
@pytest.mark.parametrize("result_error", [None, 503])
def test_realtime_initial_ending_waits_without_opening_stream(
    server, make_client, tmp_path, state, result_error, realtime_media
):
    ending = EndingServer(
        server, trigger="session", state=state, result_error=result_error
    )
    original = ending.handle
    views = 0

    def handle(request):
        nonlocal views
        if request.url.path == "/v0/sessions/sess-1":
            views += 1
            if views >= 3:
                ending.finish()
        return original(request)

    ending.handle = handle
    harness = RealtimeHarness(
        make_client(ending, max_retries=2),
        ScriptedAdapter(),
        HarnessConfig(label="ending", setting="realtime", runs_root=tmp_path),
        sleep=no_sleep,
    )
    if result_error:
        with pytest.raises(AubgError):
            asyncio.run(harness.run_async())
        assert not (tmp_path / "sess-1" / "result.json").exists()
    else:
        summary = asyncio.run(harness.run_async())
        assert summary.result.state == state
        assert (
            json.loads((tmp_path / "sess-1" / "result.json").read_text())["state"]
            == state
        )
    assert not ending.acts
    assert not any(r.url.path.endswith("/end") for r in ending.requests)


def test_realtime_not_playing_refusal_stops_before_next_action(
    server, make_client, tmp_path, realtime_media
):
    server.rules = {
        **server.rules,
        "setting": "realtime",
        "realtime": {"video_codec": "jpeg"},
    }
    original = server.view
    refused = False
    views_after_refusal = 0
    sent = []

    def view(sid):
        nonlocal views_after_refusal
        server.sessions[sid]["state"] = "playing"
        if refused:
            views_after_refusal += 1
            if views_after_refusal >= 2:
                server.sessions[sid].update(state="done", reason="participant_end")
        return {**original(sid), "setting": "realtime", "ending": refused}

    server.view = view

    class Socket:
        def __init__(self):
            self.messages = asyncio.Queue()
            self.messages.put_nowait(
                json.dumps(
                    {
                        "type": "hello",
                        "session_id": "sess-1",
                        "server_time": "2026-11-19T00:00:00Z",
                        "start_tick": 0,
                        "rules": server.rules,
                    }
                )
            )
            self.messages.put_nowait(pack_media(MEDIA_VIDEO, 1, b"fake-jpeg"))

        async def recv(self):
            msg = await self.messages.get()
            if isinstance(msg, Exception):
                raise msg
            return msg

        async def send(self, raw):
            nonlocal refused
            msg = json.loads(raw)
            sent.append(msg)
            assert msg["type"] != "end", "must not end a game whose end was accepted"
            if msg["type"] == "act":
                refused = True
                self.messages.put_nowait(
                    json.dumps(
                        {
                            "type": "act_refused",
                            "act_id": msg["act_id"],
                            "code": "not_playing",
                            "detail": "the game is ending",
                        }
                    )
                )
                self.messages.put_nowait(pack_media(MEDIA_VIDEO, 2, b"stale-jpeg"))

        async def close(self):
            self.messages.put_nowait(OSError("closed"))

    async def connect(*_):
        return Socket()

    harness = RealtimeHarness(
        make_client(server),
        ScriptedAdapter(),
        HarnessConfig(
            label="stream end", setting="realtime", runs_root=tmp_path, max_acts=2
        ),
        sleep=no_sleep,
        connect=connect,
    )
    summary = asyncio.run(harness.run_async())
    assert len(sent) == 1 and sent[0]["type"] == "act"
    assert summary.result.reason == "participant_end" and summary.refusals == 1
    rows = RunStore("sess-1", tmp_path).read_jsonl("acts.jsonl")
    assert any(r.get("type") == "refused" and r["code"] == "not_playing" for r in rows)
    assert (tmp_path / "sess-1" / "result.json").exists()


class CappedServer:
    """An act in flight when the game reaches its 6 h wall cap: the server
    answers it 503 ``unavailable`` until the resends run out. ``capped`` False is
    a plain outage instead: the game is still playing."""

    def __init__(self, server, *, capped=True):
        self.server = server
        self.capped = capped
        self.acts = []

    def handle(self, request):
        if request.url.path.endswith("/act"):
            self.acts.append(request.content)
            if self.capped:
                s = self.server.sessions["sess-1"]
                s["state"], s["reason"] = "done", "wall_cap"
            return httpx.Response(
                503,
                json={
                    "code": "unavailable",
                    "detail": "the service is restarting or in maintenance: retry",
                },
            )
        return self.server.handle(request)


def cli_play_style(client, tmp_path, style):
    return main(
        [
            "--runs-dir",
            str(tmp_path),
            "play",
            "--adapter",
            "scripted",
            "--harness-style",
            style,
            "--max-acts",
            "1",
        ],
        client_factory=lambda _: client,
    )


@pytest.mark.parametrize("style", ["zero-shot", "json"])
def test_an_act_answered_503_after_the_wall_cap_reads_the_end(
    server, make_client, tmp_path, capsys, style
):
    capped = CappedServer(server)
    # A game without one act is no played game: exit 1, and the output says why.
    assert cli_play_style(make_client(capped, max_retries=2), tmp_path, style) == 1
    summary = json.loads(capsys.readouterr().out)
    assert "ended (wall_cap) without one act" in summary["lost"]
    assert summary["result"]["state"] == "done"
    assert summary["result"]["reason"] == "wall_cap"
    assert summary["acts"] == 0
    saved = json.loads((tmp_path / "sess-1" / "result.json").read_text())
    assert saved == summary["result"]
    rows = RunStore("sess-1", tmp_path).read_jsonl("acts.jsonl")
    assert rows[0]["error"] == "unavailable"


@pytest.mark.parametrize("style", ["zero-shot", "json"])
def test_an_act_answered_503_while_the_game_plays_stays_an_error(
    server, make_client, tmp_path, capsys, style
):
    capped = CappedServer(server, capped=False)
    seen = []
    original = capped.handle

    def handle(request):
        seen.append(request)
        return original(request)

    capped.handle = handle
    assert cli_play_style(make_client(capped, max_retries=2), tmp_path, style) == 1
    out = capsys.readouterr()
    # Still an error (exit 1), and the game is not left running: the
    # client ends it with a crash report naming the 503 the server answered.
    crash = json.loads(out.out)["crash"]
    assert crash.startswith("Your client crashed at act 0: AubgError: 503 unavailable")
    (end,) = [r for r in seen if r.url.path.endswith("/end")]
    report = json.loads(end.content)["crash"]
    assert report["error"] == "AubgError" and report["act"] == 0
    assert report["message"].startswith("503 unavailable")
    assert server.sessions["sess-1"]["reason"] == "participant_end"
