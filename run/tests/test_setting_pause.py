"""A paused setting is said in words: the wire fields, local watch, real-time play, MCP."""

import asyncio
import io

from aubg.adapters.scripted import ScriptedAdapter
from aubg.harness import HarnessConfig
from aubg.harness.loop import RunSummary
from aubg.harness.realtime import RealtimeHarness
from aubg.mcp.server import ToolContext, tool_status
from aubg.progress import PlayProgress, logger
from aubg.watch.state import progress
from aubg.wire.models import (
    MachineStart,
    Maintenance,
    Me,
    SessionState,
    SessionView,
    Setting,
    SettingPause,
)

WORDS = "Real-time games are paused for an environment update."
PAUSE = SettingPause(
    setting=Setting.realtime, since="2026-12-02T00:40:00Z", message=WORDS
)


def test_the_fields_are_optional_so_an_older_server_still_parses(client):
    sid = client.start("pause test", client_token="pause-client-0001").session_id
    view = client.session(sid)
    assert view.paused is None
    me = client.me()
    assert me.maintenance is None or me.maintenance.paused in (None, [])
    older = {"active": False, "ends_at": None, "daily": None, "note": None}
    assert Maintenance.model_validate(older).paused is None
    newer = Maintenance.model_validate(
        {**older, "paused": [PAUSE.model_dump(mode="json")], "later_field": 1}
    )
    assert newer.paused == [PAUSE]
    raw = view.model_dump(mode="json") | {"paused": PAUSE.model_dump(mode="json")}
    assert SessionView.model_validate(raw).paused == PAUSE
    assert Me.model_validate(
        me.model_dump(mode="json") | {"maintenance": newer.model_dump(mode="json")}
    ).maintenance.paused == [PAUSE]


def test_watch_says_why_a_queued_game_waits(client):
    sid = client.start("pause test", client_token="pause-client-0002").session_id
    view = client.session(sid).model_copy(update={"paused": PAUSE})
    words = progress(view)["words"]
    assert words == f"Queued, number 1 in line. {WORDS}"
    start = MachineStart(since="2026-12-02T00:40:00Z", elapsed_s=70)
    both = progress(view.model_copy(update={"machine_start": start}))["words"]
    assert f"{WORDS[:-1]}. A game machine is starting" in both
    assert ".." not in both
    assert WORDS not in progress(view.model_copy(update={"paused": None}))["words"]


def test_realtime_play_prints_the_pause_while_it_waits_and_again_when_it_lifts(
    client, monkeypatch, tmp_path
):
    sid = client.start("pause", client_token="pause-realtime-0001").session_id
    view = client.session(sid)
    replies = iter(
        [
            view.model_copy(update={"paused": PAUSE}),
            view.model_copy(update={"paused": PAUSE}),
            view,
            view.model_copy(update={"state": SessionState.playing}),
        ]
    )
    monkeypatch.setattr(client, "session", lambda sid: next(replies))

    async def no_sleep(_seconds):
        return None

    harness = RealtimeHarness(
        client,
        ScriptedAdapter(),
        HarnessConfig(label="pause", runs_root=tmp_path),
        sleep=no_sleep,
    )
    sink = io.StringIO()
    handler = PlayProgress(stream=sink)
    logger.addHandler(handler)
    try:
        result = asyncio.run(harness._wait_playing(sid, RunSummary(sid)))
    finally:
        logger.removeHandler(handler)
        handler.close()
    assert result.state is SessionState.playing
    lines = sink.getvalue().splitlines()
    paused = [line for line in lines if WORDS in line]
    assert len(paused) == 1  # said once while it waits, not on every poll
    assert paused[0].endswith(f"{WORDS} Server state: queued.")
    # The pause lifted: the line after it says the game is waiting again.
    after = lines[lines.index(paused[0]) + 1]
    assert "Waiting for the first frame. Server state: queued." in after
    assert handler.phase == "Waiting for the first frame."


def test_mcp_status_carries_the_pause(client, monkeypatch, tmp_path):
    session = client.session
    monkeypatch.setattr(
        client,
        "session",
        lambda sid: session(sid).model_copy(update={"paused": PAUSE}),
    )
    sid = client.start("pause test", client_token="pause-mcp-0001").session_id
    ctx = ToolContext(client, runs_root=tmp_path)
    data = tool_status(ctx, sid).data
    assert data["session"]["paused"] == PAUSE.model_dump(mode="json")
