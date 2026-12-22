"""``aubg play`` says a waiting game's place in the queue, in every play style."""

import asyncio
import io

import httpx
import pytest

from aubg.adapters.scripted import ScriptedAdapter
from aubg.api import AubgError
from aubg.harness import HarnessConfig, run_session
from aubg.harness.loop import RunSummary
from aubg.harness.realtime import RealtimeHarness
from aubg.mcp.server import TOOL_DESCRIPTIONS
from aubg.progress import PlayProgress, logger, machine_start_words
from aubg.tool_start import WAKING_NEXT
from aubg.wire.models import (
    MachineStart,
    ObservationNone,
    SessionState,
    Setting,
    SettingPause,
)

START = MachineStart(since="2026-12-23T01:00:00Z", elapsed_s=130)
PLAIN = "Waiting for the first frame. Server state: queued."


@pytest.fixture
def lines():
    sink = io.StringIO()
    handler = PlayProgress(stream=sink)
    logger.addHandler(handler)
    yield lambda: sink.getvalue().splitlines()
    logger.removeHandler(handler)
    handler.close()


def _queued(client, monkeypatch, answers, **none):
    """The game stays queued for one observation per answer; each answer changes the
    session the client then reads, or is raised."""
    observe, session = client.observe, client.session
    left = list(answers)
    now = []
    asked = []

    def waiting(*args, **kwargs):
        if left:
            now[:] = [left.pop(0)]
            return ObservationNone(state="queued", **none)
        return observe(*args, **kwargs)

    def peek(sid, **_):
        asked.append(sid)
        (answer,) = now
        if isinstance(answer, Exception):
            raise answer
        return session(sid).model_copy(update={"state": SessionState.queued, **answer})

    monkeypatch.setattr(client, "observe", waiting)
    monkeypatch.setattr(client, "peek", peek)
    return asked


def _play(client, tmp_path, style):
    return run_session(
        client,
        ScriptedAdapter(),
        HarnessConfig(label="queue", style=style, runs_root=tmp_path),
    )


@pytest.mark.parametrize("style", ["json", "zero-shot"])
def test_play_says_the_place_in_the_queue(client, monkeypatch, tmp_path, lines, style):
    asked = _queued(client, monkeypatch, [{"queue_position": 7}, {"queue_position": 2}])
    summary = _play(client, tmp_path, style)
    said = [line.split("] ", 1)[1] for line in lines() if "in line" in line]
    assert list(dict.fromkeys(said)) == [
        "Queued, number 7 in line. Server state: queued.",
        "Queued, number 2 in line. Server state: queued.",
    ]
    assert len(asked) == len(said) and summary.acts > 0


@pytest.mark.parametrize("style", ["json", "zero-shot"])
@pytest.mark.parametrize(
    "answer",
    [
        {"queue_position": None},
        {"state": SessionState.starting, "queue_position": None},
        AubgError(503, "unavailable", "try again"),
        httpx.ConnectError("connection refused"),
    ],
    ids=["no-place", "just-left-the-queue", "server-error", "no-connection"],
)
def test_without_a_place_play_waits_on_with_the_plain_line(
    client, monkeypatch, tmp_path, lines, style, answer
):
    _queued(client, monkeypatch, [answer])
    summary = _play(client, tmp_path, style)
    assert any(line.endswith(PLAIN) for line in lines())
    assert not any("in line" in line for line in lines())
    assert summary.acts > 0 and summary.errors == []


@pytest.mark.parametrize("style", ["json", "zero-shot"])
def test_the_place_stands_with_the_pause_and_the_machine_start(
    client, monkeypatch, tmp_path, lines, style
):
    words = "Games are paused for an update."
    pause = SettingPause(
        setting=Setting.standard, since="2026-12-23T01:00:00Z", message=words
    )
    _queued(
        client,
        monkeypatch,
        [{"queue_position": 3, "paused": pause}],
        machine_start=START,
    )
    _play(client, tmp_path, style)
    said = next(line for line in lines() if "in line" in line)
    assert "Queued, number 3 in line. " + words[:-1] in said
    assert "A game machine is starting for this queue (2:10 elapsed)" in said


def test_the_place_is_asked_only_for_a_terminal_that_shows_it(
    client, monkeypatch, tmp_path
):
    observe = client.observe
    replies = [ObservationNone(state="queued")] * 2
    monkeypatch.setattr(
        client,
        "observe",
        lambda *a, **kw: replies.pop() if replies else observe(*a, **kw),
    )

    def peek(*_args, **_kwargs):
        raise AssertionError("no one reads this place")

    monkeypatch.setattr(client, "peek", peek)
    assert _play(client, tmp_path, "json").acts > 0


def test_real_time_play_says_each_new_place_once(client, monkeypatch, tmp_path, lines):
    sid = client.start("queue", client_token="queue-realtime-0001").session_id
    view = client.session(sid)
    places = [4, 4, 1, None]
    replies = iter(
        [view.model_copy(update={"queue_position": n}) for n in places]
        + [view.model_copy(update={"state": SessionState.playing})]
    )
    monkeypatch.setattr(client, "session", lambda sid: next(replies))

    async def no_sleep(_seconds):
        return None

    harness = RealtimeHarness(
        client,
        ScriptedAdapter(),
        HarnessConfig(label="queue", runs_root=tmp_path),
        sleep=no_sleep,
    )
    asyncio.run(harness._wait_playing(sid, RunSummary(sid)))
    assert [line.split("] ", 1)[1] for line in lines()[1:]] == [
        "Queued, number 4 in line. Server state: queued.",
        "Queued, number 1 in line. Server state: queued.",
        PLAIN,
        "Waiting for the first frame. Server state: playing.",
    ]


def test_a_machine_start_is_not_given_as_the_whole_wait():
    # Never "Cold starts can take about 12 minutes" alone to a game seventh in line.
    assert "games ahead of yours" in machine_start_words(START)
    assert "queue_position" in TOOL_DESCRIPTIONS["start_match"]
    assert "place in the queue" in TOOL_DESCRIPTIONS["start_match"]
    assert "queue" in WAKING_NEXT
