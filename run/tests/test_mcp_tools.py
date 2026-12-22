from __future__ import annotations

import json

import pytest

from aubg.api import AubgError
from aubg.mcp import server as mcp
from aubg.store import RunStore
from aubg.timing import SessionClock
from aubg.wire.models import ActReply


@pytest.fixture
def spawned():
    return []


def _ctx(client, tmp_path, spawned, **kw):
    # Background work is collected and run by the test, synchronously.
    return mcp.ToolContext(client, runs_root=tmp_path, spawn=spawned.append, **kw)


def _start(ctx):
    out = mcp.tool_start_match(ctx, "m + h", client_token="tok-12345678", model="m")
    return out.data["session_id"]


def _frame(ctx, sid):
    out = mcp.tool_observe(ctx, sid, max_wait_s=0)
    assert out.data == {"waiting": True}
    out = mcp.tool_observe(ctx, sid, max_wait_s=50)
    assert out.data["obs_id"] == "000001"
    return out


def test_seven_tools_have_descriptions():
    assert list(mcp.TOOLS) == [
        "start_match",
        "status",
        "observe",
        "act",
        "get_frames",
        "end",
        "result",
    ]
    assert set(mcp.TOOL_DESCRIPTIONS) == set(mcp.TOOLS)


def test_mcp_start_still_attaches_to_open_session(client, server, tmp_path, spawned):
    sid = client.start("first", client_token="tok-first-request").session_id
    out = mcp.tool_start_match(_ctx(client, tmp_path, spawned), "attach", model="m")
    assert out.data["session_id"] == sid
    assert len(server.sessions) == 1
    assert not server.act_bodies and not server.ended


def test_start_and_status(client, server, tmp_path, spawned):
    ctx = _ctx(client, tmp_path, spawned)
    out = mcp.tool_start_match(ctx, "m + h", client_token="tok-12345678")
    assert out.data["state"] == "queued" and out.data["queue_position"] == 1
    st = mcp.tool_status(ctx)  # no session id: uses the key's open session
    assert st.data["session"]["session_id"] == out.data["session_id"]
    assert st.data["rules"]["map"] == "sanhok"
    assert st.data["chunk_schema"]["type"] == "array"
    assert st.data["quota"]["games_left"] == 3


@pytest.mark.parametrize(
    "declared",
    [{}, {"model": "m"}, {"harness": "h"}, {"model": "m", "harness": "h"}],
)
def test_start_warns_only_when_both_agent_fields_are_omitted(
    client, server, tmp_path, spawned, declared
):
    out = mcp.tool_start_match(
        _ctx(client, tmp_path, spawned), "a label is not agent metadata", **declared
    )
    assert json.loads(out.text) == out.data
    if declared:
        assert "warning" not in out.data
    else:
        assert "Model and harness were not declared" in out.data["warning"]
        assert "Pass model and harness" in out.data["warning"]
        assert "leaderboard rows" in out.data["warning"]
        assert "agent" not in server.sessions[out.data["session_id"]]["body"]


@pytest.mark.parametrize("failure", ["create", "read", "failed_state"])
def test_failed_start_has_no_missing_agent_warning(
    client, server, tmp_path, spawned, monkeypatch, failure
):
    def unavailable(*args, **kwargs):
        raise AubgError(503, "unavailable", "try later")

    if failure in {"create", "read"}:
        monkeypatch.setattr(
            client, "start" if failure == "create" else "session", unavailable
        )
    else:
        original = server.view

        def failed_view(sid):
            return {**original(sid), "state": "failed", "reason": "infra_failure"}

        monkeypatch.setattr(server, "view", failed_view)
    out = mcp.tool_start_match(_ctx(client, tmp_path, spawned), "m + h")
    assert json.loads(out.text) == out.data
    assert "warning" not in out.data
    if failure != "failed_state":
        assert out.data["ok"] is False


def test_declared_agent_keeps_older_server_compatibility(
    make_client, server_factory, tmp_path, spawned
):
    server = server_factory(wire_version=None)
    out = mcp.tool_start_match(
        _ctx(make_client(server), tmp_path, spawned), "m + h", model="m", harness="h"
    )
    assert out.data["state"] == "queued" and "warning" not in out.data
    assert "agent" not in server.sessions[out.data["session_id"]]["body"]


def test_observe_returns_image_and_paths(client, server, tmp_path, spawned):
    ctx = _ctx(client, tmp_path, spawned)
    sid = _start(ctx)
    out = _frame(ctx, sid)
    assert len(out.images) == 1 and out.images[0].mime in ("image/jpeg", "image/png")
    files = out.data["files"]
    assert files["image"].endswith("obs-000001.png")
    assert set(files) == {"image", "audio", "audio_layout"}
    assert "000001" in out.text


def test_observe_wait_is_bounded(client, server, tmp_path, spawned):
    ctx = _ctx(client, tmp_path, spawned)
    sid = _start(ctx)
    mcp.tool_observe(ctx, sid, max_wait_s=500)
    waits = [
        float(r.url.params["wait"])
        for r in server.requests
        if r.url.path.endswith("/observation")
    ]
    assert len(waits) == 2 and all(0 < w <= 25 for w in waits)


def test_act_accepted_and_frames(client, server, tmp_path, spawned):
    ctx = _ctx(client, tmp_path, spawned)
    sid = _start(ctx)
    _frame(ctx, sid)
    out = mcp.tool_act(
        ctx, sid, "000001", "walk to the trees", [{"keys": ["w"], "repeat": 20}]
    )
    assert out.data["accepted"] is True and out.data["next_obs_id"] == "000002"
    assert server.requests[-1].url.params["wait"] == "5"
    sheet = mcp.tool_get_frames(ctx, sid, "sheet")
    assert len(sheet.images) == 1 and sheet.data["frames"][0]["label"] == "sheet"
    last = mcp.tool_get_frames(ctx, sid, "last")
    assert last.data["frames"][0]["path"].endswith("last.png")
    steps = mcp.tool_get_frames(ctx, sid, "steps")
    assert steps.data["frames"] == [] and "sheet" in steps.text


def test_get_frames_steps_when_served(make_client, server_factory, tmp_path, spawned):
    srv = server_factory(step_frames=True)
    ctx = _ctx(make_client(srv), tmp_path, spawned)
    sid = _start(ctx)
    _frame(ctx, sid)
    mcp.tool_act(ctx, sid, "000001", "r", [{"repeat": 5}])
    out = mcp.tool_get_frames(ctx, sid, "steps", steps=[12])
    assert [f["label"] for f in out.data["frames"]] == ["step 12"]


def test_act_refusals_return_at_once(client, server, tmp_path, spawned):
    ctx = _ctx(client, tmp_path, spawned)
    sid = _start(ctx)
    _frame(ctx, sid)
    local = mcp.tool_act(ctx, sid, "000001", "r", [{"keys": ["Jump"], "repeat": 5}])
    assert local.data == {
        "accepted": False,
        "code": "unknown_key",
        "detail": local.data["detail"],
    }
    shape = mcp.tool_act(ctx, sid, "000001", "r", [{"hold": 5}])
    assert shape.data["code"] == "bad_chunk"
    stale = mcp.tool_act(ctx, sid, "000777", "r", [{"repeat": 5}])
    assert stale.data["code"] == "obs_stale"
    assert stale.data["detail"] == "that frame is no longer waiting"


def test_act_pending_finishes_in_background(
    make_client, server_factory, tmp_path, spawned
):
    srv = server_factory(pending=2)
    ctx = _ctx(make_client(srv), tmp_path, spawned)
    sid = _start(ctx)
    _frame(ctx, sid)
    out = mcp.tool_act(ctx, sid, "000001", "r", [{"keys": ["w"], "repeat": 10}])
    assert out.data["pending"] is True and len(spawned) == 1
    spawned.pop()()  # run the background resend loop
    assert len(set(srv.act_bodies)) == 1 and len(srv.act_bodies) == 3
    assert isinstance(ctx.get_reply(sid), ActReply)
    nxt = mcp.tool_observe(ctx, sid)
    assert nxt.data["obs_id"] == "000002"


class _Tick:
    """A clock that moves one second every time it is read."""

    def __init__(self):
        self.t = 100.0

    def __call__(self):
        self.t += 1.0
        return self.t


def _run_files(tmp_path, sid):
    store = RunStore(sid, tmp_path)
    return store, store.read_jsonl("acts.jsonl"), store.read_jsonl("usage.jsonl")


def test_act_keeps_the_run_record(client, server, tmp_path, spawned):
    ctx = _ctx(client, tmp_path, spawned, clock=_Tick())
    sid = _start(ctx)
    step = _frame(ctx, sid).data["step"]
    usage = {"model": "m", "input_tokens": 1200, "output_tokens": 40}
    mcp.tool_act(
        ctx,
        sid,
        "000001",
        "walk to the trees",
        [{"keys": ["w"], "repeat": 20}],
        reasoning_kind="summary",
        usage=usage,
    )
    store, acts, usages = _run_files(tmp_path, sid)
    (line,) = acts
    assert line["obs_id"] == "000001" and line["step"] == step
    assert line["reasoning"] == "walk to the trees"
    assert line["reasoning_kind"] == "summary"
    assert line["chunk"] == [{"keys": ["w"], "repeat": 20}]
    assert line["reply_step"] == ctx.get_reply(sid).step
    assert line["done"] is False and line["reason"] is None
    assert line["tokens"] == {"input_tokens": 1200, "output_tokens": 40}
    stamps = line["timing"]
    assert set(stamps) == {"obs_received_s", "act_sent_s", "reply_s"}
    assert stamps["obs_received_s"] < stamps["act_sent_s"] < stamps["reply_s"]
    assert line["elapsed_s"] == stamps["reply_s"] - stamps["obs_received_s"]
    assert usages == [{"obs_id": "000001", **usage}]
    anchor = json.loads((store.dir / "timing.json").read_text("utf-8"))
    assert anchor["version"] == "aubg-act-timing/1"

    # A second act of the same game goes on the same anchor, as a second line.
    mcp.tool_observe(ctx, sid)
    mcp.tool_act(ctx, sid, "000002", "r", [{"repeat": 5}])
    _, acts, usages = _run_files(tmp_path, sid)
    assert [a["obs_id"] for a in acts] == ["000001", "000002"]
    assert acts[1]["timing"]["act_sent_s"] > stamps["reply_s"]
    assert "tokens" not in acts[1] and len(usages) == 1
    assert json.loads((store.dir / "timing.json").read_text("utf-8")) == anchor


def test_refused_acts_in_the_run_record(client, server, tmp_path, spawned):
    ctx = _ctx(client, tmp_path, spawned)
    sid = _start(ctx)
    _frame(ctx, sid)
    # Refused by the local check: never sent, so it leaves no line.
    mcp.tool_act(ctx, sid, "000001", "r", [{"keys": ["Jump"], "repeat": 5}])
    assert _run_files(tmp_path, sid)[1] == []
    # Refused by the server: a line with the code, and no step for a frame
    # this process never handed out.
    mcp.tool_act(ctx, sid, "000777", "r", [{"repeat": 5}])
    (line,) = _run_files(tmp_path, sid)[1]
    assert line["obs_id"] == "000777" and line["error"] == "obs_stale"
    assert line["detail"] == "that frame is no longer waiting"
    assert set(line["timing"]) == {"act_sent_s", "reply_s"} and "step" not in line


def test_pending_act_is_recorded_once_it_has_played(
    make_client, server_factory, tmp_path, spawned
):
    srv = server_factory(pending=2)
    ctx = _ctx(make_client(srv), tmp_path, spawned)
    sid = _start(ctx)
    step = _frame(ctx, sid).data["step"]
    mcp.tool_act(ctx, sid, "000001", "r", [{"keys": ["w"], "repeat": 10}])
    assert _run_files(tmp_path, sid)[1] == []  # still playing: no reply yet
    spawned.pop()()
    (line,) = _run_files(tmp_path, sid)[1]
    assert line["obs_id"] == "000001" and line["step"] == step
    assert line["reply_step"] == ctx.get_reply(sid).step
    assert "reply_s" in line["timing"]


def test_a_second_process_keeps_the_runs_time_anchor(tmp_path):
    store = RunStore("bs-anchor", tmp_path)
    first = SessionClock.for_run(store, clock=lambda: 50.0, wall=lambda: 1000.0)
    assert first.rel(53.0) == 3.0
    held = (store.dir / "timing.json").read_text("utf-8")
    # Started 20 s later with another monotonic clock: stamps stay on the scale.
    second = SessionClock.for_run(store, clock=lambda: 7.0, wall=lambda: 1020.0)
    assert second.rel(7.0) == 20.0 and second.anchor_wall == 1000.0
    assert (store.dir / "timing.json").read_text("utf-8") == held
    # An unreadable anchor is replaced, never trusted.
    (store.dir / "timing.json").write_text("{", "utf-8")
    third = SessionClock.for_run(store, clock=lambda: 9.0, wall=lambda: 1030.0)
    assert third.rel(9.0) == 0.0
    assert (
        json.loads((store.dir / "timing.json").read_text("utf-8"))["anchor_wall_unix"]
        == 1030.0
    )


def test_late_refusal_reported_on_next_observe(client, server, tmp_path, spawned):
    ctx = _ctx(client, tmp_path, spawned)
    sid = _start(ctx)
    _frame(ctx, sid)
    ctx.note_late(sid, "act 000001: obs_expired: decision time ran out")
    out = mcp.tool_observe(ctx, sid)
    assert "obs_expired" in out.text
    assert ctx.take_late(sid) == []


def test_end_and_result(client, server, tmp_path, spawned):
    ctx = _ctx(client, tmp_path, spawned)
    sid = _start(ctx)
    _frame(ctx, sid)
    early = mcp.tool_result(ctx, sid)
    assert early.data["code"] == "not_done"
    assert mcp.tool_end(ctx, sid).data["ending"] is True
    ended = mcp.tool_observe(ctx, sid)
    assert ended.data["done"] is True
    res = mcp.tool_result(ctx, sid)
    assert res.data["reason"] == "participant_end"
    assert (tmp_path / sid / "result.json").exists()


def test_build_server_registers_tools(client, server, tmp_path, spawned):
    pytest.importorskip("mcp.server.mcpserver")
    import asyncio

    srv = mcp.build_server(_ctx(client, tmp_path, spawned))
    tools = {t.name: t for t in srv._tool_manager.list_tools()}
    assert set(tools) == set(mcp.TOOLS)
    assert "chunk" in tools["act"].parameters["properties"]
    for name, tool in tools.items():
        assert tool.description == mcp.TOOL_DESCRIPTIONS[name]

    async def play():
        await srv.call_tool(
            "start_match", {"label": "m + h", "client_token": "tok-12345678"}
        )
        await srv.call_tool("observe", {"session_id": "sess-1", "max_wait_s": 0})
        return await srv.call_tool("observe", {"session_id": "sess-1"})

    result = asyncio.run(play())
    kinds = [c.type for c in result.content]
    assert kinds == ["text", "image"]
    assert '"obs_id": "000001"' in result.content[0].text


def test_an_act_that_ends_without_a_reason_then_observe_and_result_say_how(
    client, server, tmp_path, spawned
):
    # The act reply the game ended in may name no reason yet.
    server.frames = 1
    server.act_end_reason = None
    ctx = _ctx(client, tmp_path, spawned)
    sid = _start(ctx)
    _frame(ctx, sid)
    out = mcp.tool_act(ctx, sid, "000001", "walk", [{"keys": ["w"], "repeat": 5}])
    assert (out.data["done"], out.data["reason"]) == (True, None)
    ended = mcp.tool_observe(ctx, sid)
    assert (ended.data["done"], ended.data["reason"]) == (True, "died")
    assert mcp.tool_result(ctx, sid).data["reason"] == "died"


def test_start_sends_harness_version_and_reasoning_budget(
    client, server, tmp_path, spawned
):
    out = mcp.tool_start_match(
        _ctx(client, tmp_path, spawned),
        "m + h",
        model="m",
        harness="h",
        harness_version="hv1-0123456789ab",
        reasoning_budget="high",
    )
    agent = server.sessions[out.data["session_id"]]["body"]["agent"]
    assert agent["harness_version"] == "hv1-0123456789ab"
    assert agent["reasoning_budget"] == "high"


def test_start_without_agent_ignores_harness_version(client, server, tmp_path, spawned):
    out = mcp.tool_start_match(
        _ctx(client, tmp_path, spawned), "m + h", harness_version="hv1-x"
    )
    assert "agent" not in server.sessions[out.data["session_id"]]["body"]
    assert "warning" in out.data


def test_start_strips_a_blank_harness_version(client, server, tmp_path, spawned):
    out = mcp.tool_start_match(
        _ctx(client, tmp_path, spawned), "m + h", model="m", harness_version="   "
    )
    agent = server.sessions[out.data["session_id"]]["body"]["agent"]
    assert agent.get("harness_version") is None


def test_end_reports_usage_and_refuses_a_bad_one_before_sending(
    client, server, tmp_path, spawned
):
    ctx = _ctx(client, tmp_path, spawned)
    sid = _start(ctx)
    _frame(ctx, sid)
    ends = lambda: [r for r in server.requests if r.url.path.endswith("/end")]  # noqa: E731
    bad = mcp.tool_end(ctx, sid, {"input_tokens": "many"})
    assert bad.data["accepted"] is False and bad.data["code"] == "bad_request"
    assert ends() == []
    assert mcp.tool_end(ctx, sid, {"calls": 1, "output_tokens": 7}).data["ending"]
    assert json.loads(ends()[-1].content) == {"usage": {"calls": 1, "output_tokens": 7}}
