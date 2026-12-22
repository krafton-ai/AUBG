"""Cold-start progress survives the SDK, MCP, both play styles and local watch."""

import asyncio
import io

import pytest

from aubg.adapters.scripted import ScriptedAdapter
from aubg.harness import HarnessConfig, run_session
from aubg.harness.loop import RunSummary
from aubg.harness.realtime import RealtimeHarness
from aubg.mcp.server import ToolContext, tool_observe, tool_start_match, tool_status
from aubg.progress import PlayProgress, logger, machine_start_words
from aubg.watch.state import progress
from aubg.wire.models import MachineStart, ObservationNone, SessionState

START = MachineStart(
    since="2026-11-27T01:00:00Z", elapsed_s=130, typical_s=480, samples=3
)


def test_watch_and_missing_history_are_explicit(client):
    sid = client.start("queue test", client_token="cold-client-0001").session_id
    view = client.session(sid).model_copy(update={"machine_start": START})
    words = progress(view)["words"]
    assert "Queued, number 1" in words
    assert "2:10 elapsed" in words and "8:00" in words and "not an ETA" in words
    unknown = machine_start_words(
        START.model_copy(update={"typical_s": None, "samples": 0})
    )
    assert "about 12 minutes" in unknown and "typically" not in unknown
    assert (
        "machine"
        not in progress(view.model_copy(update={"state": SessionState.playing}))[
            "words"
        ]
    )


def test_mcp_start_status_and_observe_keep_the_same_session(
    client, monkeypatch, tmp_path
):
    session = client.session
    monkeypatch.setattr(
        client,
        "session",
        lambda sid: session(sid).model_copy(update={"machine_start": START}),
    )
    ctx = ToolContext(client, runs_root=tmp_path)
    created = tool_start_match(ctx, "queue test", client_token="cold-mcp-0001")
    assert created.data["machine_start"] == START.model_dump(mode="json")
    sid = created.data["session_id"]
    assert tool_status(ctx, sid).data["session"]["machine_start"]["elapsed_s"] == 130
    monkeypatch.setattr(
        client,
        "observe",
        lambda *args, **kw: ObservationNone(state="queued", machine_start=START),
    )
    waiting = tool_observe(ctx, sid, max_wait_s=0)
    assert waiting.data["machine_start"]["typical_s"] == 480
    assert waiting.data["waiting"]


@pytest.mark.parametrize("style", ["json", "zero-shot"])
def test_paused_play_reports_machine_start_without_extra_api_poll(
    client, monkeypatch, tmp_path, style
):
    observe = client.observe
    first = True

    def cold_once(*args, **kwargs):
        nonlocal first
        if first:
            first = False
            return ObservationNone(state="queued", machine_start=START)
        return observe(*args, **kwargs)

    monkeypatch.setattr(client, "observe", cold_once)
    sink = io.StringIO()
    handler = PlayProgress(stream=sink)
    logger.addHandler(handler)
    try:
        run_session(
            client,
            ScriptedAdapter(),
            HarnessConfig(label="cold", style=style, runs_root=tmp_path),
        )
    finally:
        logger.removeHandler(handler)
        handler.close()
    assert "A game machine is starting for this queue (2:10 elapsed)" in sink.getvalue()


def test_realtime_progress_appears_when_wake_starts_without_a_state_change(
    client, monkeypatch, tmp_path
):
    sid = client.start("cold", client_token="cold-realtime-0001").session_id
    view = client.session(sid)
    replies = iter(
        [
            view,
            view.model_copy(update={"machine_start": START}),
            view.model_copy(update={"state": SessionState.playing}),
        ]
    )
    monkeypatch.setattr(client, "session", lambda sid: next(replies))

    async def no_sleep(_seconds):
        return None

    harness = RealtimeHarness(
        client,
        ScriptedAdapter(),
        HarnessConfig(label="cold", runs_root=tmp_path),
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
    assert "2:10 elapsed" in sink.getvalue()
    assert handler.phase == "Waiting for the first frame."
