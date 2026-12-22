"""The real-time tool loop (``aubg.harness.realtime_tools``): an agent CLI that
plays through tools, in the realtime setting.

A fake agent CLI (``converse`` only, as the codex, claude-code and antigravity
adapters), a fake clock and an in-memory stream that keeps sending frames for
as long as the client reads, whatever the agent does. No model is called.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import itertools
import json
import re
import threading
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

pytest.importorskip("av")  # the real-time harness decodes video with PyAV
pytest.importorskip("PIL")

from aubg.adapters.base import (  # noqa: E402
    AdapterError,
    AdapterFatal,
    AssistantTurn,
    ConverseInput,
    ModelTurn,
    ToolCall,
    ToolResult,
    ToolResultsTurn,
    UserTurn,
)
from aubg.harness import HarnessConfig, run_session  # noqa: E402
from aubg.harness import zero_shot as zs  # noqa: E402
from aubg.harness.loop import RunSummary  # noqa: E402
from aubg.harness.realtime_tools import RealtimeToolHarness  # noqa: E402
from aubg.harness.version import HARNESS_VERSION, REFERENCE_RULES  # noqa: E402
from aubg.realtime import Frame, RealtimeClient, StreamError, _StreamTiming  # noqa: E402
from aubg.store import RunStore  # noqa: E402
from aubg.wire.models import RealtimeRules, Setting, Usage  # noqa: E402
from aubg.wire.stream import (  # noqa: E402
    MEDIA_VIDEO,
    StreamActAck,
    StreamActRefused,
    pack_media,
)

JPEG = b"\xff\xd8\xff\xe0" + b"fake-jpeg-body" + b"\xff\xd9"
NAME = f"harness-{HARNESS_VERSION}-rt-tools-frames-ccskill"
_TICK = re.compile(r"Frame at tick (\d+)")


class FakeClock:
    """The session clock advances explicitly, including during fake back-off."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class MemStream:
    """An in-memory stream endpoint (``connect`` is the harness's connector).

    ``hello``, then one video frame per tick, a tick every ``frame_s`` real
    seconds, for as long as the client reads: the game never waits. Each act
    gets an ack naming ``end_tick`` (or ``act_refused`` ``refuse_code`` when its
    reasoning says ``refuse``; ``not_playing`` also ends the game server-side
    while the stream stays open). ``action_end`` plays real-time version 2: an act
    decided on a frame before the playing chunk's end is refused
    ``act_in_flight``. ``ended`` follows ``end_after`` acts, an ``end``, or tick
    ``end_at``.
    """

    def __init__(
        self,
        rules: dict[str, Any],
        *,
        action_end: bool = False,
        end_after: int = 99,
        end_at: int | None = None,
        frame_s: float = 0.001,
    ) -> None:
        self.rules = rules
        self.action_end = action_end
        self.end_after = end_after
        self.end_at = end_at
        self.frame_s = frame_s
        self.tick = 0
        self.chunk_end = 0
        self.acts: list[dict[str, Any]] = []
        self.ended = False
        #: The client's ``end`` messages, as sent.
        self.ends: list[dict[str, Any]] = []
        self.on_end: Any = None
        #: Real seconds before an ack is sent (a slow network), and ticks the
        #: server applies an act later than the tick after it arrived.
        self.ack_delay_s = 0.0
        self.apply_lag = 0
        self.refuse_code = "unknown_key"
        #: Messages the client has taken, and which of them was a refusal.
        self.taken = 0
        self.refusal_taken: int | None = None
        self.closed = False
        self._q: asyncio.Queue[str | bytes] | None = None

    async def connect(self, url: str, headers: dict[str, str]) -> MemStream:
        self._q = asyncio.Queue()
        hello = {
            "type": "hello",
            "session_id": "sess-1",
            "server_time": "2026-12-03T00:00:00Z",
            "start_tick": self.tick,
            "rules": self.rules,
        }
        self._q.put_nowait(json.dumps(hello))
        return self

    async def recv(self) -> str | bytes:
        assert self._q is not None
        while True:
            if self.closed:
                raise OSError("the stream was closed")
            if not self._q.empty():
                item = self._q.get_nowait()
                self.taken += 1
                if isinstance(item, str) and '"act_refused"' in item:
                    self.refusal_taken = self.taken
                return item
            await asyncio.sleep(self.frame_s)
            if not self._q.empty() or self.ended:
                continue
            self.tick += 1
            if self.end_at is not None and self.tick >= self.end_at:
                self._end("died")
                continue
            self.taken += 1
            return pack_media(
                MEDIA_VIDEO, self.tick, JPEG + self.tick.to_bytes(4, "big")
            )

    async def send(self, message: str | bytes) -> None:
        msg = json.loads(message)
        if msg["type"] == "end":
            # As the gate: only ``agent_timeout`` is read from an end.
            self.ends.append(msg)
            timed_out = msg.get("reason") == "agent_timeout"
            self._end("agent_timeout" if timed_out else "participant_end")
        elif msg["type"] == "act":
            self.acts.append(msg)
            self._answer(msg)
            if len(self.acts) >= self.end_after:
                self._end("died")

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True

    def _put(self, msg: dict[str, Any]) -> None:
        assert self._q is not None
        self._q.put_nowait(json.dumps(msg))

    def _answer(self, msg: dict[str, Any]) -> None:
        if msg["reasoning"].endswith("refuse"):
            refusal = {
                "type": "act_refused",
                "act_id": msg["act_id"],
                "code": self.refuse_code,
                "detail": "key 'Q' is not in rules.keys",
            }
            if self.refuse_code == "not_playing" and self.on_end is not None:
                self.on_end("died")
            self._reply(refusal)
            return
        if self.action_end and msg["seen_tick"] < self.chunk_end:
            self._put(
                {
                    "type": "act_refused",
                    "act_id": msg["act_id"],
                    "code": "act_in_flight",
                    "detail": f"the previous act plays until tick {self.chunk_end}",
                    "end_tick": self.chunk_end,
                }
            )
            return
        applied = self.tick + 1 + self.apply_lag
        steps = sum(e.get("repeat", 1) for e in msg["chunk"])
        if self.action_end:
            self.chunk_end = applied + steps
        ack = {
            "type": "act_ack",
            "act_id": msg["act_id"],
            "seen_tick": msg["seen_tick"],
            "received_tick": self.tick,
            "applied_tick": applied,
            "delay_ms": (applied - msg["seen_tick"]) * 50.0,
            "end_tick": applied + steps,
        }
        self._reply(ack)

    def _reply(self, msg: dict[str, Any]) -> None:
        if self.ack_delay_s:
            loop = asyncio.get_running_loop()
            loop.call_later(self.ack_delay_s, self._put, msg)
        else:
            self._put(msg)

    def _end(self, reason: str) -> None:
        if self.ended:
            return
        self.ended = True
        if self.on_end is not None:
            self.on_end(reason)
        self._put({"type": "ended", "state": "done", "reason": reason})


class RealtimeHttp:
    """Turns the conftest HTTP fake into a realtime one."""

    def __init__(self, server: Any, rules: dict[str, Any]) -> None:
        self.server = server
        server.rules = rules
        plain = server.view

        def view(sid: str) -> dict[str, Any]:
            s = server.sessions[sid]
            if s["state"] == "queued" and s.setdefault("views", 0) >= 1:
                s["state"] = "playing"
            s["views"] = s.get("views", 0) + 1
            return {**plain(sid), "setting": "realtime", "region": "seoul"}

        server.view = view

    def end(self, reason: str) -> None:
        for s in self.server.sessions.values():
            s["state"], s["reason"] = "done", reason


class FakeAgent:
    """An agent CLI adapter as the harness sees it: tools only, one session per
    game. ``script(agent, input, call_index)`` returns the turn or raises."""

    name = "claude-code"
    provider = "anthropic"
    model = "claude-fake"
    accepts_audio = False
    harness_wrapper = "ccskill"
    plays_decide = False

    def __init__(self, script: Any, clock: FakeClock | None = None) -> None:
        self.script = script
        self.clock = clock
        self.inputs: list[ConverseInput] = []
        #: The newest turn of each call, as it was then (the harness keeps
        #: appending to the same list).
        self.lasts: list[Any] = []
        #: The frame tick each call was shown last (None: no new frame).
        self.shown: list[int | None] = []
        self.bound: tuple[str, str] | None = None
        self.stream: MemStream | None = None

    def bind_session(self, sid: str, version: str) -> None:
        self.bound = (sid, version)

    def decide(self, inp: Any) -> Any:
        raise AdapterError("the claude-code adapter plays the zero-shot harness only")

    def converse(self, inp: ConverseInput) -> ModelTurn:
        last = inp.turns[-1]
        if isinstance(last, UserTurn):
            text = last.text
        elif isinstance(last, ToolResultsTurn):
            text = last.results[-1].text
        else:
            text = ""
        m = _TICK.search(text)
        self.inputs.append(inp)
        self.lasts.append(copy.deepcopy(last))
        self.shown.append(int(m.group(1)) if m else None)
        return self.script(self, inp, len(self.inputs) - 1)

    def think(self, ticks: int, seconds: float) -> None:
        """Think while the game goes on: until ``ticks`` more frames were
        streamed, and ``seconds`` on the session clock."""
        assert self.stream is not None
        start = self.stream.tick
        deadline = time.monotonic() + 5
        while self.stream.tick < start + ticks and time.monotonic() < deadline:
            time.sleep(0.001)
        if self.clock is not None:
            self.clock.now += seconds


_ids = itertools.count()


def act(chunk: list[dict[str, Any]] | None = None, reasoning: str = "go") -> ModelTurn:
    call = ToolCall(
        f"call-{next(_ids)}",
        zs.ACT_TOOL,
        {"chunk": chunk or [{"keys": ["w"], "repeat": 5}], "reasoning": reasoning},
    )
    return ModelTurn(
        AssistantTurn("", [call]),
        reasoning="Looking at the frame.",
        usage=Usage(
            provider="anthropic",
            model="claude-fake",
            calls=1,
            input_tokens=100,
            output_tokens=20,
            billing="subscription",
        ),
    )


def no_act() -> ModelTurn:
    return ModelTurn(AssistantTurn("I will wait.", []))


def realtime_rules(rules_dict_factory: Any, action_end: bool) -> dict[str, Any]:
    rt: dict[str, Any] = {
        "video_codec": "jpeg",
        "audio_codec": "none",
        "ping_interval_s": 5,
    }
    if action_end:
        rt.update(version=2, act_rule="action_end")
    return rules_dict_factory(setting="realtime", realtime=rt)


def _play(
    make_client: Any,
    server_factory: Any,
    rules_dict_factory: Any,
    tmp_path: Any,
    script: Any,
    *,
    action_end: bool = True,
    stream: dict[str, Any] | None = None,
    **cfg: Any,
) -> tuple[Any, MemStream, FakeAgent, list[float], RealtimeToolHarness, Any]:
    server = server_factory()
    rules = realtime_rules(rules_dict_factory, action_end)
    ms = MemStream(rules, action_end=action_end, **(stream or {}))
    ms.on_end = RealtimeHttp(server, rules).end
    clock = FakeClock()
    agent = FakeAgent(script, clock)
    agent.stream = ms
    config = HarnessConfig(
        label="fake agent",
        runs_root=tmp_path,
        setting=Setting.realtime,
        realtime_start_poll_s=0.0,
        **cfg,
    )
    sleeps: list[float] = []

    async def sleep(s: float) -> None:
        sleeps.append(s)
        clock.now += s

    h = RealtimeToolHarness(
        make_client(server), agent, config, clock=clock, sleep=sleep, connect=ms.connect
    )
    summary = asyncio.run(asyncio.wait_for(h.run_async(), timeout=20))
    return summary, ms, agent, sleeps, h, server


def _rows(tmp_path: Any, sid: str, kind: str) -> list[dict[str, Any]]:
    return [
        r for r in RunStore(sid, tmp_path).read_jsonl("acts.jsonl") if r["type"] == kind
    ]


# ------------------------------------------------------------------- playing


@pytest.mark.parametrize("action_end", [True, False])
def test_a_slow_agent_acts_on_the_newest_frame_while_frames_keep_flowing(
    make_client, server_factory, rules_dict_factory, tmp_path, action_end
):
    def script(agent: FakeAgent, inp: ConverseInput, i: int) -> ModelTurn:
        agent.think(ticks=30, seconds=40.0)  # 30 frames go by while it thinks
        return act(reasoning=f"act {i}")

    summary, ms, agent, sleeps, _, server = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        script,
        action_end=action_end,
        max_acts=3,
    )
    assert summary.acts == 3 and summary.errors == []
    assert summary.fallbacks == 0 and summary.refusals == 0 and summary.missed == 0
    assert summary.result is not None and summary.result.reason == "participant_end"
    # Each act names the frame the agent was shown; the frames that went by
    # while it thought were skipped and the next look is the newest frame.
    seen = [a["seen_tick"] for a in ms.acts]
    assert seen == agent.shown[:3]
    for before, after in itertools.pairwise(seen):
        assert after >= before + 30
    # Nothing waits on purpose (0 s: the start poll); the game never did.
    assert [s for s in sleeps if s] == []
    # The agent's time per act, from the session clock (40 s each).
    rows = _rows(tmp_path, summary.session_id, "act")
    assert [r["timing"]["model_s"] for r in rows] == [40.0, 40.0, 40.0]
    for r in rows:
        t = r["timing"]
        stamps = [
            t[k]
            for k in ("obs_received_s", "model_request_s", "model_end_s", "act_sent_s")
        ]
        assert stamps == sorted(stamps)
    assert all("timing" not in a for a in ms.acts)  # local only
    # Each act result carries the next frame as an image.
    second = agent.lasts[1]
    assert isinstance(second, ToolResultsTurn)
    result = second.results[0]
    assert result.text.startswith("The act plays 5 steps from tick")
    assert [i.mime for i in result.images] == ["image/jpeg"]
    assert result.images[0].label == zs.FRAME_LABEL and not result.is_error
    # The prompt is the zero-shot one in its real-time wording; the game is
    # declared as that harness, and the agent's trace is filed under it.
    system = agent.inputs[0].system
    assert "does NOT wait" in system and "decision_seconds_left" in system
    assert zs.seconds_left(agent.inputs[0].timeout_s) in agent.lasts[0].text
    assert zs.seconds_left(agent.inputs[1].timeout_s) in result.text
    assert ("plays to its end" in system) is action_end
    assert [t.name for t in agent.inputs[0].tools] == [zs.ACT_TOOL, zs.FRAMES_TOOL]
    assert agent.inputs[0].tools[1] == zs.frames_tool()
    created = server.sessions[summary.session_id]["body"]
    assert created["agent"]["harness_version"] == NAME
    assert agent.bound == (summary.session_id, NAME)
    # The subscription usage goes with the act it led to.
    assert ms.acts[0]["usage"]["billing"] == "subscription"
    assert "Looking at the frame." in ms.acts[0]["reasoning"]
    assert "act 0" in ms.acts[0]["reasoning"]


def test_model_calls_include_a_successful_frames_only_turn(
    make_client, server_factory, rules_dict_factory, tmp_path, monkeypatch
):
    timing = _StreamTiming()
    monkeypatch.setattr(RealtimeClient, "_timing", timing)

    def script(agent, inp, i):
        agent.clock.now += i + 1
        if i == 1:
            show = ToolCall("show", "frames", {"steps": [agent.shown[1] - 1]})
            return ModelTurn(AssistantTurn("", [show]))
        if i == 2:
            result = agent.lasts[-1].results[0]
            assert not result.is_error and len(result.images) == 1
        return act()

    summary, ms, agent, _, _, _ = _play(
        make_client, server_factory, rules_dict_factory, tmp_path, script, max_acts=2
    )
    assert summary.acts == 2 and not summary.errors and summary.refusals == 0
    assert len(agent.inputs) == len(timing.calls) == 3
    assert [c.response - c.request for c in timing.calls] == [1, 2, 3]
    assert [c.act_ids for c in timing.calls] == [
        [ms.acts[0]["act_id"]],
        [],
        [ms.acts[1]["act_id"]],
    ]
    assert len(timing.sends) == 2
    assert [r[2] for r in timing.receipts] == [True, True]


@pytest.mark.parametrize("observe", [False, True])
def test_frames_read_the_last_played_act_without_advancing_the_decision(
    make_client, server_factory, rules_dict_factory, tmp_path, observe, monkeypatch
):
    timing = _StreamTiming()
    if observe:
        monkeypatch.setattr(RealtimeClient, "_timing", timing)

    def frames(*steps: int) -> ModelTurn:
        call = ToolCall("show", "frames", {"steps": list(steps)})
        return ModelTurn(AssistantTurn("", [call]))

    def script(agent: FakeAgent, inp: ConverseInput, i: int) -> ModelTurn:
        if i == 0:
            return frames(1)
        # One budget per decision: each call gets what is left of it, and the
        # stamp says so.
        text = agent.lasts[-1].results[0].text
        assert text.endswith(zs.seconds_left(inp.timeout_s))
        # The act at i == 1 ends the first decision; the second starts at
        # i == 2 and spends 2 s before its frames call, so its later calls
        # (i == 3 to 7) have 121 s of its 123 s left. The act refused at
        # i == 5 plays nothing and keeps the decision open, as on the paused
        # track: its later calls share the same budget.
        assert inp.timeout_s == (123 if i <= 2 else 121), (i, inp.timeout_s)
        if i == 1:
            assert zs.NO_FRAMES["before_act"] in agent.lasts[-1].results[0].text
            return act()
        result = agent.lasts[-1].results[0]
        end = agent.shown[2]
        assert end is not None
        if i == 2:
            assert f"steps {end - 4} to {end - 1}" in result.text
            assert result.images[0].data == JPEG + end.to_bytes(4, "big")
            assert agent.clock is not None
            agent.clock.now += 2
            return frames(end - 1, end - 4)
        if i == 3:
            assert result.call_id == "show" and not result.is_error
            assert [im.data for im in result.images] == [
                JPEG + tick.to_bytes(4, "big") for tick in (end - 1, end - 4)
            ]
            assert [im.label for im in result.images] == [
                f"Frame s{end - 1}:",
                f"Frame s{end - 4}:",
            ]
            assert result.text.count("2,000 ms ago") == 2
            return frames(end - 1, end)
        if i == 4:
            assert result.is_error and not result.images
            assert f"not {end}." in result.text
            return frames(*range(zs.MAX_FRAMES_PER_CALL + 1))
        if i == 5:
            assert result.is_error and "steps is a list" in result.text
            return act(reasoning="refuse")
        if i == 6:
            assert result.is_error
            return frames(end - 2)
        assert i == 7
        assert result.images[0].data == JPEG + (end - 2).to_bytes(4, "big")
        return act()

    summary, ms, agent, _, _, _ = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        script,
        max_acts=2,
        realtime_turn_timeout_s=123,
    )
    assert summary.acts == 2
    assert ms.acts[1]["seen_tick"] == agent.shown[2]
    if observe:
        assert len(agent.inputs) == len(timing.calls) == 8
        assert [i for i, c in enumerate(timing.calls) if c.act_ids] == [1, 5, 7]
        assert [key for key, _ in timing.sends] == [a["act_id"] for a in ms.acts]
        assert [r[2] for r in timing.receipts] == [True, False, True]


def test_frame_play_time_uses_the_exact_live_tick_rate(client):
    rules = REFERENCE_RULES.model_copy(
        update={"realtime": RealtimeRules(version=7, tick_hz=30, tick_ms=33)}
    )
    h = RealtimeToolHarness(client, FakeAgent(None), HarnessConfig(label="time"))
    frame = Frame(72_000, JPEG, "jpeg", h.clock())
    assert "about 2,400 s of play" in h._frame_text(rules, frame)


def test_only_received_steps_before_the_decision_are_available(client):
    h = RealtimeToolHarness(client, FakeAgent(None), HarnessConfig(label="t"))
    ack = StreamActAck(
        act_id="chunk", seen_tick=2, received_tick=9, applied_tick=10, delay_ms=400
    )

    def frame(tick: int) -> Frame:
        return Frame(tick, JPEG, "jpeg", h.clock())

    # No explicit end_tick on older servers. Tick 12 was lost.
    received = [frame(t) for t in (9, 10, 11, 13, 14, 15)]
    assert h._keep_act_frames(ack, 4, received, received[-1]).tick == 14
    assert list(h._act_frames) == [11, 13]
    assert "steps 11, 13." in zs.available_frames_text(h._act_frames)
    # A replace decision taken mid-chunk and a one-step act have no history.
    assert h._keep_act_frames(ack, 4, received[:3], received[2]).tick == 11
    assert h._act_frames == {}
    assert h._keep_act_frames(ack, 1, received, received[-1]).tick == 11
    assert h._act_frames == {}


def test_each_played_act_logs_the_frames_it_gave_and_those_the_stream_dropped(
    client,
):
    """The real-time tool harness's delivery row, built as the paused one: the
    decision frame and the kept intermediate frames, with the act's frames
    the stream dropped missing."""
    ack = StreamActAck(
        act_id="a",
        seen_tick=2,
        received_tick=9,
        applied_tick=10,
        end_tick=14,
        delay_ms=400,
    )
    rtc = SimpleNamespace(codec="h264")

    def delivery(h, receipt, ticks, latest):
        store = Mock()
        received = [Frame(t, JPEG, "jpeg", h.clock()) for t in ticks]
        latest = Frame(latest, JPEG, "jpeg", h.clock())
        decision = latest
        if isinstance(receipt, StreamActAck) and h.cfg.step_frames == "all":
            decision = h._keep_act_frames(receipt, 4, received, latest)
        images = RealtimeToolHarness._frame_images(decision)
        result = ToolResult("c", "act", "", images)
        h._log_delivery(store, rtc, "a", receipt, 4, decision, result)
        (row,) = [c.args[0] for c in store.log_act.call_args_list]
        assert row["type"] == "delivery" and row["act_id"] == "a"
        assert (row["codec"], row["source_codec"]) == ("jpeg", "h264")
        return row["delivered_indices"], row["missing_frames"]

    every = RealtimeToolHarness(client, FakeAgent(None), HarnessConfig(label="t"))
    assert every.cfg.step_frames == "all"
    assert delivery(every, ack, (10, 11, 12, 13, 14, 15), 15) == ([11, 12, 13, 14], [])
    # Tick 12 was dropped before the reader kept it.
    assert delivery(every, ack, (11, 13, 14), 15) == ([11, 13, 14], [12])
    # The end frame was dropped: a later frame decides, the end is missing.
    assert delivery(every, ack, (11, 12, 13, 15), 15) == ([11, 12, 13, 15], [14])
    # No receipt: the act's interval, and so what it owed, is unknown.
    every._act_frames = {}
    assert delivery(every, None, (11, 12), 12) == ([12], None)
    last = RealtimeToolHarness(
        client,
        FakeAgent(None),
        HarnessConfig(label="t", step_frames="sheet_last"),
    )
    assert delivery(last, ack, (11, 12, 13, 14), 14) == ([14], [])
    # Without step frames the act owes only its decision frame, as paused:
    # a later decision frame does not make the end frame missing.
    assert delivery(last, ack, (11, 12, 13, 14), 16) == ([16], [])


def test_a_fast_agent_under_action_end_looks_again_where_each_chunk_ends(
    make_client, server_factory, rules_dict_factory, tmp_path
):
    summary, ms, agent, _, _, _ = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        lambda agent, inp, i: act([{"keys": ["w"], "repeat": 7}]),
        max_acts=4,
    )
    assert summary.acts == 4 and summary.refusals == 0 and summary.fallbacks == 0
    acks = _rows(tmp_path, summary.session_id, "ack")
    ends = [a["end_tick"] for a in acks]
    seen = [a["seen_tick"] for a in ms.acts]
    # No decision is spent on a frame from mid-chunk: each look is at or after
    # the tick the previous chunk ends on.
    for end, nxt in zip(ends, seen[1:], strict=False):
        assert nxt >= end
    text = agent.lasts[1].results[0].text  # type: ignore[union-attr]
    assert f"to tick {ends[0]}." in text


def test_a_fast_agent_under_replace_looks_at_any_newer_frame(
    make_client, server_factory, rules_dict_factory, tmp_path
):
    summary, ms, _, _, _, _ = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        lambda agent, inp, i: act([{"keys": ["w"], "repeat": 50}]),
        action_end=False,
        max_acts=3,
    )
    seen = [a["seen_tick"] for a in ms.acts]
    assert summary.acts == 3 and summary.refusals == 0
    assert seen == sorted(set(seen))
    # It did not wait for the 50-step chunks to end.
    assert seen[-1] - seen[0] < 100


# ------------------------------------------------------------------ failures


def test_failed_turns_send_nothing_and_back_off_before_the_newest_frame(
    make_client, server_factory, rules_dict_factory, tmp_path, trace_dir
):
    def script(agent: FakeAgent, inp: ConverseInput, i: int) -> ModelTurn:
        if i == 0:  # a slow failure, still inside the decision's 110 s
            agent.clock.now += 100.0  # type: ignore[union-attr]
            raise AdapterError("the model did not answer in time")
        if i == 1:  # failing at once
            raise AdapterError("the model did not answer in time")
        if i == 2:
            raise AdapterError("claude exited: login expired")
        return act()

    summary, ms, agent, sleeps, h, _ = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        script,
        stream={"frame_s": 0.0},
        max_acts=1,
    )
    assert summary.acts == 1 and summary.fallbacks == 1 and summary.missed == 0
    assert [inp.timeout_s for inp in agent.inputs] == [110, 10, 9, 7]
    assert summary.errors == []
    # The slow failure already waited; then 1.0 and 2.0 s (doubling, as the
    # real-time harness waits after a failed call).
    assert [s for s in sleeps if s] == [1.0, 2.0]
    # Each distinct error is reported once.
    assert h._adapter_errors == {
        "the model did not answer in time",
        "claude exited: login expired",
    }
    # After each failure the newest frame comes in a new message.
    for last in agent.lasts[1:]:
        assert isinstance(last, UserTurn)
        assert last.text.startswith(zs.REALTIME_FAILED)
    assert agent.shown == sorted(agent.shown)  # type: ignore[type-var]
    assert ms.acts[0]["seen_tick"] == agent.shown[-1]
    failed = _rows(tmp_path, summary.session_id, "failed_call")
    assert [r["seen_tick"] for r in failed] == agent.shown[:-1]
    # Each call's history still holds the failed calls' messages: the trace
    # gives the system prompt once and each message one prompt and one image,
    # at the tick it was shown.
    (path,) = trace_dir.glob("*.jsonl")
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    images = [
        r["frame_tick"]
        for r in rows
        if r["kind"] == "observation" and "image_sha256" in r
    ]
    assert images == agent.shown
    assert sum(r["kind"] == "prompt" for r in rows) == 1 + len(agent.shown)
    assert _rows(tmp_path, summary.session_id, "no_act") == []


def test_failure_keeps_the_deadline_and_the_decisions_usage_on_its_act(
    make_client, server_factory, rules_dict_factory, tmp_path
):
    def script(agent: FakeAgent, inp: ConverseInput, i: int) -> ModelTurn:
        assert agent.clock is not None
        if i == 0:
            turn = act([{"keys": ["NotAKey"], "repeat": 5}])
            turn.usage = Usage(calls=1, input_tokens=777)
            return turn
        if i == 1:
            agent.clock.now += 0.25
            raise AdapterError("temporary failure")
        return act()

    summary, ms, agent, sleeps, _, _ = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        script,
        stream={"frame_s": 0.0},
        max_acts=1,
    )
    assert [s for s in sleeps if s] == [0.25]
    assert agent.inputs[2].timeout_s == 109.5
    assert agent.lasts[2].text.startswith(zs.REALTIME_FAILED)
    assert agent.shown[2] > agent.shown[1]
    assert (summary.acts, summary.missed, summary.fallbacks) == (1, 0, 1)
    # The refused call before the failure rides the retry's act, as calls of
    # one decision do when no failure sits between them.
    assert ms.acts[0]["usage"]["input_tokens"] == 877
    store = RunStore(summary.session_id, tmp_path)
    unsent = [r for r in store.read_jsonl("usage.jsonl") if r.get("unsent")]
    assert unsent == []


def test_three_failed_calls_exhaust_one_decision_during_backoff(
    make_client, server_factory, rules_dict_factory, tmp_path
):
    def script(agent: FakeAgent, inp: ConverseInput, i: int) -> ModelTurn:
        if i < 3:
            raise AdapterError("temporary failure")
        return act()

    summary, ms, agent, sleeps, _, _ = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        script,
        stream={"frame_s": 0.0},
        max_acts=1,
        realtime_turn_timeout_s=2.0,
    )
    assert [inp.timeout_s for inp in agent.inputs] == [2, 1.5, 0.5, 2]
    assert [s for s in sleeps if s] == [0.5, 1.0, 0.5]
    assert (summary.acts, summary.missed, summary.fallbacks) == (1, 1, 1)
    assert len(_rows(tmp_path, summary.session_id, "failed_call")) == 3
    (row,) = _rows(tmp_path, summary.session_id, "no_act")
    assert row["expired"] is True and row["failed"] is True
    assert row["seen_tick"] == agent.shown[2]
    assert ms.acts[0]["seen_tick"] == agent.shown[3]


def test_a_decision_that_runs_out_of_its_budget_is_missed_without_backoff(
    make_client, server_factory, rules_dict_factory, tmp_path
):
    def script(agent: FakeAgent, inp: ConverseInput, i: int) -> ModelTurn:
        assert agent.clock is not None
        if i == 0:  # the adapter stops the call at the decision's deadline
            assert inp.timeout_s == zs.REALTIME_TURN_BUDGET_S
            agent.clock.now += inp.timeout_s
            raise AdapterError("the model did not answer in time")
        if i == 1:  # a new decision: a fresh budget; an act that comes too late
            assert inp.timeout_s == zs.REALTIME_TURN_BUDGET_S
            agent.clock.now += zs.REALTIME_TURN_BUDGET_S + 1
            return act()
        # i == 2: the late act of decision 2 was not sent; this is decision 3,
        # with its own budget.
        assert inp.timeout_s == zs.REALTIME_TURN_BUDGET_S
        agent.think(ticks=3, seconds=1.0)
        return act()

    summary, ms, agent, sleeps, _, _ = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        script,
        max_acts=1,
    )
    assert len(agent.inputs) == 3
    # Two missed decisions (the late act sent nothing), no failed call and
    # no backoff wait.
    assert summary.acts == 1 and summary.missed == 2 and summary.fallbacks == 0
    assert not [s for s in sleeps if s]
    expired = _rows(tmp_path, summary.session_id, "no_act")
    assert len(expired) == 2 and all(r["expired"] for r in expired)
    assert all("failed" not in r for r in expired)
    # Each missed decision ends with the newest frame in a new message.
    assert isinstance(agent.lasts[1], UserTurn) and isinstance(agent.lasts[2], UserTurn)
    assert agent.lasts[2].text.startswith(zs.REALTIME_FAILED)


def test_an_agent_that_cannot_play_on_ends_the_game_as_failed(
    make_client, server_factory, rules_dict_factory, tmp_path
):
    gone = "agy exited (exit code 3); no restart left (1/1 used); ending the game as failed"

    def script(agent: FakeAgent, inp: ConverseInput, i: int) -> ModelTurn:
        if i == 0:
            agent.think(ticks=3, seconds=1.0)
            return act()
        agent.restarts = 1  # type: ignore[attr-defined]  # agy started again once
        raise AdapterFatal(gone)

    summary, ms, agent, sleeps, h, server = _play(
        make_client, server_factory, rules_dict_factory, tmp_path, script
    )
    # Ended at once: no failed turns, no back-off, the game ended by the client.
    assert summary.acts == 1 and summary.fallbacks == 0
    assert summary.errors == [gone] and summary.agent_failed
    assert summary.agent_restarts == 1  # the adapter's count, read as the game ended
    assert len(agent.inputs) == 2 and ms.ended and not [s for s in sleeps if s]
    assert all(s["reason"] == "participant_end" for s in server.sessions.values())
    assert _rows(tmp_path, summary.session_id, "no_act") == []


def test_an_agent_that_cannot_start_ends_the_game_before_any_act(
    make_client, server_factory, rules_dict_factory, tmp_path
):
    # An adapter may refuse on its first call, once the game has left the
    # queue and before its agent starts: the game ends with no act sent.
    refused = "the agent cannot start this game; ending it before any act"

    def script(agent: FakeAgent, inp: ConverseInput, i: int) -> ModelTurn:
        raise AdapterFatal(refused)

    summary, ms, agent, sleeps, h, server = _play(
        make_client, server_factory, rules_dict_factory, tmp_path, script
    )
    assert summary.acts == 0 and ms.acts == [] and summary.fallbacks == 0
    assert summary.errors == [refused] and summary.agent_failed
    assert len(agent.inputs) == 1 and ms.ended and not [s for s in sleeps if s]
    assert all(s["reason"] == "participant_end" for s in server.sessions.values())


# ------------------------------------------------- missed decisions in a row


def _no_input_turn(agent: FakeAgent, i: int) -> ModelTurn:
    """Alternate a turn without an act, an adapter timeout and a late act."""
    assert agent.clock is not None
    kind = i % 3
    if kind == 0:
        return no_act()
    if kind == 1:
        agent.clock.now += zs.REALTIME_TURN_BUDGET_S
        raise AdapterError("the model did not answer in time")
    agent.clock.now += zs.REALTIME_TURN_BUDGET_S + 1
    return act()  # too late: not sent


def test_more_missed_decisions_in_a_row_than_the_rule_allows_end_as_agent_timeout(
    make_client, server_factory, rules_dict_factory, tmp_path
):
    # The paused server ends a game after more than max_misses_in_row (15)
    # missed decisions in a row; a game that never waits sees acts, not
    # decisions, so the harness counts them the same way and ends it so.
    summary, ms, agent, _, h, server = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        lambda agent, inp, i: _no_input_turn(agent, i),
    )
    assert len(agent.inputs) == 16 and summary.missed == 16 and summary.acts == 0
    assert ms.acts == [] and ms.ends == [{"type": "end", "reason": "agent_timeout"}]
    assert all(s["reason"] == "agent_timeout" for s in server.sessions.values())
    assert summary.errors == [] and not summary.agent_failed
    assert len(_rows(tmp_path, summary.session_id, "no_act")) == 16


def test_an_agent_whose_every_call_is_refused_its_login_ends_as_agent_timeout(
    make_client, server_factory, rules_dict_factory, tmp_path
):
    # The outage lasts sixteen whole budgets, even with immediate failures.
    def script(agent: FakeAgent, inp: ConverseInput, i: int) -> ModelTurn:
        raise AdapterError("codex turn failed: 401 Unauthorized")

    summary, ms, agent, sleeps, _, server = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        script,
        stream={"frame_s": 0.0},
    )
    budget = zs.REALTIME_TURN_BUDGET_S
    assert sum(sleeps) == 16 * budget and max(sleeps) == 5.0
    assert sum(inp.timeout_s == budget for inp in agent.inputs) == 16
    assert len(agent.inputs) > 16 and summary.fallbacks == summary.missed == 16
    assert len(_rows(tmp_path, summary.session_id, "failed_call")) == len(agent.inputs)
    misses = _rows(tmp_path, summary.session_id, "no_act")
    assert len(misses) == 16 and all(r["failed"] and r["expired"] for r in misses)
    assert ms.ends == [{"type": "end", "reason": "agent_timeout"}]
    assert all(s["reason"] == "agent_timeout" for s in server.sessions.values())


def test_a_played_act_starts_the_count_again(
    make_client, server_factory, rules_dict_factory, tmp_path
):
    # 15 missed decisions, an act, 15 more, an act: never more than 15 in a row.
    def script(agent: FakeAgent, inp: ConverseInput, i: int) -> ModelTurn:
        if i in (15, 31):
            agent.think(ticks=3, seconds=1.0)
            return act()
        return _no_input_turn(agent, i if i < 15 else i - 16)

    summary, ms, agent, _, _, server = _play(
        make_client, server_factory, rules_dict_factory, tmp_path, script, max_acts=2
    )
    assert summary.acts == 2 and summary.missed == 30 and len(agent.inputs) == 32
    assert ms.ends == [{"type": "end"}]  # max_acts: the participant's own end
    assert all(s["reason"] == "participant_end" for s in server.sessions.values())


@pytest.mark.parametrize("action_end", [False, True])
def test_max_acts_counts_only_accepted_acts(
    make_client, server_factory, rules_dict_factory, tmp_path, action_end
):
    turns = [act(), act(reasoning="refuse"), act(reasoning="walk")]
    summary, ms, agent, _, _, _ = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        lambda agent, inp, i: turns[i],
        action_end=action_end,
        stream={"frame_s": 0.0},
        max_acts=2,
    )
    assert summary.acts == 2 and summary.refusals == 1
    assert len(ms.acts) == 3 and ms.acts[-1]["reasoning"].endswith("walk")
    assert agent.lasts[2].results[0].is_error
    assert ms.ends == [{"type": "end"}]


def test_a_refused_act_or_a_long_call_is_no_missed_decision(
    make_client, server_factory, rules_dict_factory, tmp_path
):
    # After 15 missed decisions, a refused act keeps the decision open and a
    # call that thinks long but within its time is still the same decision:
    # neither counts, and the act that follows plays.
    def script(agent: FakeAgent, inp: ConverseInput, i: int) -> ModelTurn:
        assert agent.clock is not None
        if i < 15:
            return no_act()
        if i == 15:
            return act([{"keys": ["NotAKey"], "repeat": 5}])  # refused locally
        if i == 16:
            agent.clock.now += zs.REALTIME_TURN_BUDGET_S - 20
            return act(reasoning="refuse")  # refused by the server
        agent.think(ticks=3, seconds=1.0)
        return act(reasoning="walk")

    summary, ms, agent, _, _, server = _play(
        make_client, server_factory, rules_dict_factory, tmp_path, script, max_acts=2
    )
    assert summary.missed == 15 and summary.refusals == 2 and summary.acts == 2
    assert ms.ends == [{"type": "end"}]
    assert all(s["reason"] == "participant_end" for s in server.sessions.values())


def test_a_decision_refused_out_is_one_missed_decision(
    make_client, server_factory, rules_dict_factory, tmp_path
):
    bad = [{"keys": ["NotAKey"], "repeat": 5}]

    def script(agent: FakeAgent, inp: ConverseInput, i: int) -> ModelTurn:
        return no_act() if i < 15 else act(bad)

    summary, ms, agent, _, _, server = _play(
        make_client, server_factory, rules_dict_factory, tmp_path, script
    )
    # 15 turns without an act, then max_refusals (3) refused acts: the 16th.
    assert summary.missed == 16 and summary.refusals == 3 and len(agent.inputs) == 18
    assert ms.ends == [{"type": "end", "reason": "agent_timeout"}]
    rows = _rows(tmp_path, summary.session_id, "no_act")
    assert rows[-1]["refused_out"] == 3


def test_no_act_unknown_tools_and_refused_acts_send_nothing_of_them(
    make_client, server_factory, rules_dict_factory, tmp_path
):
    turns: list[Any] = [
        ModelTurn(AssistantTurn("", [ToolCall("f1", "frames", {"steps": [1]})])),
        no_act(),
        act([{"keys": ["NotAKey"], "repeat": 5}]),  # refused locally
        act(reasoning="refuse"),  # refused by the server
        act(reasoning="walk"),
    ]
    summary, ms, agent, _, _, _ = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        lambda agent, inp, i: turns[i],
        step_frames="sheet_last",
        max_acts=1,
    )
    assert [a["reasoning"].split("\n\n")[-1] for a in ms.acts] == ["refuse", "walk"]
    assert summary.acts == 1 and summary.missed == 1
    # A refusal is a refusal, never a fallback (as on the paused track).
    assert summary.fallbacks == 0 and summary.refusals == 2
    assert [t.name for t in agent.inputs[0].tools] == [zs.ACT_TOOL]
    assert "Frames tool arguments" not in agent.inputs[0].system
    # An unknown tool is answered without a frame and the turn goes on.
    unknown = agent.lasts[1].results[0]  # type: ignore[union-attr]
    assert unknown.is_error
    assert unknown.text == "There is no tool 'frames'; the only tool is act."
    assert unknown.images == [] and agent.shown[1] is None
    # A turn without an act: the newest frame in a new message.
    assert agent.lasts[2].text.startswith(zs.REALTIME_NO_ACT)  # type: ignore[union-attr]
    # Refusals say why and carry the newest frame.
    local = agent.lasts[3].results[0]  # type: ignore[union-attr]
    assert local.is_error and local.text.startswith("Refused (unknown_key)")
    assert local.images and agent.shown[3] is not None
    server = agent.lasts[4].results[0]  # type: ignore[union-attr]
    assert server.is_error and "Nothing of this act plays" in server.text
    assert "this decision is still open" in local.text
    # The unknown tool and no-act turn belong to the missed decision.
    # Only the local refusal and retry go with the first sent act.
    assert [a["usage"]["calls"] for a in ms.acts] == [2, 1]


def test_an_act_that_cannot_be_sent_ends_its_decision_and_says_so(
    make_client, server_factory, rules_dict_factory, tmp_path, monkeypatch
):
    # A send failure is no refusal: the decision ends (a fresh one starts on the
    # frame it carries), so its result must not say the decision is still open.
    real_send = RealtimeClient.send_act
    calls = {"n": 0}

    async def send_act(self: Any, *args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise StreamError("closed", "the stream dropped")
        return await real_send(self, *args, **kwargs)

    monkeypatch.setattr(RealtimeClient, "send_act", send_act)
    turns: list[Any] = [act(reasoning="lost"), act(reasoning="walk")]
    summary, ms, agent, _, _, _ = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        lambda agent, inp, i: turns[i],
        max_acts=1,
    )
    assert [a["reasoning"].split("\n\n")[-1] for a in ms.acts] == ["walk"]
    assert summary.refusals == 0 and "act not sent: closed" in summary.errors
    result = agent.lasts[1].results[0]  # type: ignore[union-attr]
    assert result.is_error
    assert result.text.startswith(zs.realtime_not_sent_text("closed"))
    assert "still open" not in result.text and "decision ended" in result.text


def test_max_refusals_refused_acts_miss_the_decision_as_on_the_paused_track(
    make_client, server_factory, rules_dict_factory, tmp_path
):
    bad = [{"keys": ["NotAKey"], "repeat": 5}]
    turns: list[Any] = [
        act(bad),  # refused locally
        act(reasoning="refuse"),  # refused by the server
        act(bad),  # the third refusal: the decision is missed
        act(reasoning="walk"),
    ]
    inputs: list[ConverseInput] = []

    def script(agent: FakeAgent, inp: ConverseInput, i: int) -> ModelTurn:
        inputs.append(inp)
        return turns[i]

    summary, ms, agent, _, _, _ = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        script,
        max_acts=1,
    )
    assert [a["reasoning"].split("\n\n")[-1] for a in ms.acts] == ["refuse", "walk"]
    assert summary.missed == 1 and summary.refusals == 3 and summary.fallbacks == 0
    # Harness 10, option (B): the third refusal's own result says the decision
    # has ended, as on the paused track, never that it is still open.
    third = [t for t in inputs[3].turns if isinstance(t, ToolResultsTurn)][-1]
    assert zs.DECISION_ENDED in third.results[0].text
    assert "still open" not in third.results[0].text
    # The first two refusals keep the decision open: their results carry the
    # newest frame and say so.
    for i in (1, 2):
        result = agent.lasts[i].results[0]
        assert result.is_error and "this decision is still open" in result.text
    # The third ends it: a missed decision, the newest frame in a new message.
    assert agent.lasts[3].text.startswith(zs.REALTIME_REFUSED_OUT)
    (row,) = [
        r for r in _rows(tmp_path, summary.session_id, "no_act") if "refused_out" in r
    ]
    assert row["refused_out"] == 3 and row["rounds"] == 3 and "expired" not in row


def test_a_call_after_a_result_and_a_new_message_traces_both_inputs(
    make_client, server_factory, rules_dict_factory, tmp_path, trace_dir
):
    # The third refusal's result and the new message after it reach one call,
    # each with its own image.
    bad = [{"keys": ["NotAKey"], "repeat": 5}]
    turns: list[Any] = [act(bad), act(reasoning="refuse"), act(bad), act()]
    calls: list[list[Any]] = []

    def script(agent: FakeAgent, inp: ConverseInput, i: int) -> ModelTurn:
        calls.append(list(inp.turns))  # the list grows after the call
        return turns[i]

    _play(make_client, server_factory, rules_dict_factory, tmp_path, script, max_acts=1)
    result, message = calls[3][-2:]
    assert isinstance(result, ToolResultsTurn) and isinstance(message, UserTurn)
    given = [i.data for i in result.results[0].images + message.images]
    assert len(given) == 2 and given[0] != given[1]
    (path,) = trace_dir.glob("*.jsonl")
    seen = [
        r.get("image_sha256")
        for r in map(json.loads, path.read_text().splitlines())
        if r["kind"] == "observation"
    ]
    assert [seen.count(hashlib.sha256(d).hexdigest()) for d in given] == [1, 1]


def test_a_refused_act_lets_the_next_call_of_the_same_turn_play(
    make_client, server_factory, rules_dict_factory, tmp_path
):
    bad = act([{"keys": ["NotAKey"], "repeat": 5}]).assistant.tool_calls[0]
    walk = act(reasoning="walk").assistant.tool_calls[0]
    late = act(reasoning="late").assistant.tool_calls[0]
    turns: list[Any] = [
        ModelTurn(AssistantTurn("", [bad, walk, late])),
        act(reasoning="next"),
    ]
    summary, ms, agent, _, _, _ = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        lambda agent, inp, i: turns[i],
        max_acts=2,
    )
    assert [a["reasoning"].split("\n\n")[-1] for a in ms.acts] == ["walk", "next"]
    assert summary.refusals == 1 and summary.missed == 0 and summary.fallbacks == 0
    refused, played, ended = agent.lasts[1].results
    assert refused.is_error and refused.text.startswith("Refused (unknown_key)")
    assert not played.is_error
    assert ended.is_error and ended.text.startswith(zs.ALREADY_ENDED)
    # The played act was decided on the frame the refusal showed.
    shown = _TICK.search(refused.text)
    assert shown is not None
    assert ms.acts[0]["seen_tick"] == int(shown.group(1)) != agent.shown[0]


def test_server_refusal_at_deadline_ends_remaining_calls_once(
    make_client, server_factory, rules_dict_factory, tmp_path, monkeypatch
):
    wait_ack = RealtimeClient.wait_ack

    async def delayed_refusal(rtc, act_id, timeout_s):
        answer = await wait_ack(rtc, act_id, timeout_s)
        if isinstance(answer, StreamActRefused):
            rtc._clock.now += 1.0
        return answer

    monkeypatch.setattr(RealtimeClient, "wait_ack", delayed_refusal)
    calls = [
        act(reasoning="refuse").assistant.tool_calls[0],
        act(reasoning="late").assistant.tool_calls[0],
        ToolCall("frames", zs.FRAMES_TOOL, {"steps": [1]}),
    ]

    def script(agent: FakeAgent, inp: ConverseInput, i: int) -> ModelTurn:
        if i == 0:
            assert agent.clock is not None
            agent.clock.now += inp.timeout_s - 1.0
            return ModelTurn(AssistantTurn("", calls))
        return act(reasoning="next")

    summary, ms, agent, _, _, _ = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        script,
        stream={"frame_s": 0.0},
        max_acts=1,
        step_frames="all",
    )
    assert [a["reasoning"].split("\n\n")[-1] for a in ms.acts] == ["refuse", "next"]
    assert (summary.refusals, summary.missed, summary.acts) == (1, 1, 1)
    assert agent.lasts[1].text.startswith(zs.REALTIME_FAILED)
    results = agent.inputs[1].turns[2].results
    assert zs.DECISION_ENDED in results[0].text
    assert [r.text for r in results[1:]] == [zs.ALREADY_ENDED, zs.ALREADY_ENDED]
    assert all(r.is_error for r in results)
    (row,) = _rows(tmp_path, summary.session_id, "no_act")
    assert row["expired"] is True and "refused_out" not in row


def test_calls_after_the_last_allowed_refusal_are_not_carried_out(
    make_client, server_factory, rules_dict_factory, tmp_path
):
    bad = [{"keys": ["NotAKey"], "repeat": 5}]
    calls = [act(bad).assistant.tool_calls[0] for _ in range(3)]
    calls.append(act(reasoning="late").assistant.tool_calls[0])
    seen: list[Any] = []

    def script(agent: FakeAgent, inp: ConverseInput, i: int) -> ModelTurn:
        if i == 0:
            return ModelTurn(AssistantTurn("", calls))
        seen.append(copy.deepcopy(inp.turns[-2]))
        return act(reasoning="walk")

    summary, ms, agent, _, _, _ = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        script,
        max_acts=1,
    )
    assert [a["reasoning"].split("\n\n")[-1] for a in ms.acts] == ["walk"]
    assert summary.refusals == 3 and summary.missed == 1
    results = seen[0].results
    assert [r.text.startswith("Refused (unknown_key)") for r in results[:3]] == [
        True
    ] * 3
    assert results[3].text.startswith(zs.ALREADY_ENDED)
    assert agent.lasts[1].text.startswith(zs.REALTIME_REFUSED_OUT)


def test_an_act_in_flight_refusal_makes_the_next_look_wait_for_its_end(
    make_client, server_factory, rules_dict_factory, tmp_path
):
    """The harness came in while a chunk it does not know of was playing (a
    reconnect): the refusal names the tick to wait for."""

    def script(agent: FakeAgent, inp: ConverseInput, i: int) -> ModelTurn:
        if i == 0:
            assert agent.stream is not None
            agent.stream.chunk_end = agent.stream.tick + 40
        return act()

    summary, ms, agent, _, _, _ = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        script,
        max_acts=2,
    )
    refused = _rows(tmp_path, summary.session_id, "refused")
    assert [r["code"] for r in refused] == ["act_in_flight"]
    assert summary.refusals == 1 and summary.acts == 2
    assert ms.acts[1]["seen_tick"] >= refused[0]["end_tick"]


def test_the_game_ending_while_the_agent_thinks_ends_the_loop_at_once(
    make_client, server_factory, rules_dict_factory, tmp_path
):
    release = threading.Event()

    def script(agent: FakeAgent, inp: ConverseInput, i: int) -> ModelTurn:
        release.wait(10)  # still thinking when the game ends
        return act()

    try:
        t0 = time.monotonic()
        summary, ms, agent, _, _, _ = _play(
            make_client,
            server_factory,
            rules_dict_factory,
            tmp_path,
            script,
            stream={"end_at": 40},
        )
        assert time.monotonic() - t0 < 5
    finally:
        release.set()
    assert summary.acts == 0 and ms.acts == [] and len(agent.inputs) == 1
    assert summary.result is not None and summary.result.reason == "died"


def test_a_late_ack_moves_the_next_look_to_the_real_end_of_the_chunk(
    make_client, server_factory, rules_dict_factory, tmp_path
):
    """Under ``action_end`` an ack that misses its wait leaves the earliest end
    as a guess. The server applied the chunk later than that, and its late ack
    says so: the next look waits for the real end, so no turn is spent on a
    frame from mid-chunk (which the server would refuse ``act_in_flight``)."""

    def script(agent: FakeAgent, inp: ConverseInput, i: int) -> ModelTurn:
        assert agent.stream is not None
        agent.stream.ack_delay_s = 0.005 if i == 0 else 0.0
        agent.stream.apply_lag = 15 if i == 0 else 0
        return act([{"keys": ["w"], "repeat": 20}])

    summary, ms, agent, _, _, _ = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        script,
        max_acts=2,
        realtime_ack_wait_s=0.0,
    )
    acks = {r["act_id"]: r for r in _rows(tmp_path, summary.session_id, "ack")}
    first_end = acks[ms.acts[0]["act_id"]]["end_tick"]
    assert summary.refusals == 0 and summary.acts == 2
    assert ms.acts[1]["seen_tick"] >= first_end
    text = agent.lasts[1].results[0].text
    assert text.startswith("The act plays 20 steps") and f"to tick {first_end}" in text


def test_a_lost_ack_is_one_sent_act_never_sent_again(
    make_client, server_factory, rules_dict_factory, tmp_path, monkeypatch
):
    """B13: the server's answer to an act never arrives (lost on the way). The
    act is sent once but never counts as accepted, its result says so, it is
    never written again, and the next decision sends a new act of its own."""
    reply = MemStream._reply
    lost: list[str] = []

    def lose_first(ms: MemStream, msg: dict[str, Any]) -> None:
        if not lost:
            lost.append(msg["act_id"])
            return  # the ack never reaches the client
        reply(ms, msg)

    monkeypatch.setattr(MemStream, "_reply", lose_first)

    def script(agent: FakeAgent, inp: ConverseInput, i: int) -> ModelTurn:
        return act([{"keys": ["w"], "repeat": 5}])

    summary, ms, agent, sleeps, _, _ = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        script,
        max_acts=1,
        realtime_ack_wait_s=0.0,
    )
    ids = [a["act_id"] for a in ms.acts]
    assert len(ids) == 2 and len(set(ids)) == 2 and ids[0] == lost[0]
    assert summary.acts == 1
    assert summary.refusals == 0 and summary.fallbacks == 0 and summary.missed == 0
    assert not [s for s in sleeps if s]  # no failed-call back-off
    text = agent.lasts[1].results[0].text
    assert text.startswith("The act was sent (5 steps); the server had not answered")
    acks = [r["act_id"] for r in _rows(tmp_path, summary.session_id, "ack")]
    assert lost[0] not in acks and ids[1] in acks
    assert _rows(tmp_path, summary.session_id, "no_act") == []


@pytest.mark.parametrize("action_end", [False, True])
@pytest.mark.parametrize("refused", [True, False])
def test_only_acceptance_after_the_result_resets_misses_and_counts_toward_max_acts(
    make_client,
    server_factory,
    rules_dict_factory,
    tmp_path,
    monkeypatch,
    action_end,
    refused,
):
    # Hold the receipt until the agent has already seen the unanswered result.
    # Release it before processing that next turn, without a timing race.
    held = []
    original = RealtimeToolHarness._in_thread

    async def release_after_result(h, rtc, fn):
        turn = await original(h, rtc, fn)
        if held:
            receipt = StreamActRefused if refused else StreamActAck
            rtc._on_ack(receipt.model_validate(held.pop()))
        return turn

    monkeypatch.setattr(MemStream, "_reply", lambda ms, msg: held.append(msg))
    monkeypatch.setattr(RealtimeToolHarness, "_in_thread", release_after_result)

    def script(agent, inp, i):
        if i == 1:
            return act(reasoning="refuse" if refused else "walk")
        assert i <= 16
        return no_act()

    summary, ms, agent, _, _, _ = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        script,
        stream={"frame_s": 0.0},
        action_end=action_end,
        max_acts=1,
        realtime_ack_wait_s=0.0,
    )
    assert "had not answered" in agent.lasts[2].results[0].text
    if not refused:
        assert summary.acts == 1 and summary.refusals == 0
        assert len(ms.acts) == 1 and ms.ends == [{"type": "end"}]
        return
    assert f"tick {agent.shown[1]} was refused (unknown_key)" in agent.lasts[3].text
    assert "was refused" not in agent.lasts[4].text
    assert (summary.acts, summary.refusals, summary.fallbacks) == (0, 1, 0)
    assert summary.missed == 16 and len(ms.acts) == 1
    assert ms.ends == [{"type": "end", "reason": "agent_timeout"}]


def test_refusal_while_waiting_for_the_frame_is_in_the_act_result(
    make_client, server_factory, rules_dict_factory, tmp_path, monkeypatch
):
    async def timeout(rtc, act_id, timeout_s):
        return None

    monkeypatch.setattr(RealtimeClient, "wait_ack", timeout)
    turns = [act(reasoning="refuse"), act()]
    summary, ms, agent, _, _, _ = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        lambda agent, inp, i: turns[i],
        stream={"frame_s": 0.0},
        max_acts=1,
    )
    refused = agent.lasts[1].results[0]
    assert refused.is_error and refused.text.startswith("Refused (unknown_key)")
    assert summary.acts == 1 and summary.refusals == 1 and len(ms.acts) == 2


def test_a_turn_that_completes_as_the_game_ends_keeps_its_usage(
    make_client, server_factory, rules_dict_factory, tmp_path, monkeypatch
):
    """The game ends (an act refused ``not_playing``) while a turn runs, and
    the turn completes before the stream closes: its act is not sent, but the
    usage it reports is logged as unsent rather than lost."""
    pending: tuple[asyncio.AbstractEventLoop, dict[str, Any]] | None = None
    refusal_processed = threading.Event()
    on_ack = RealtimeClient._on_ack

    def hold_reply(ms: MemStream, msg: dict[str, Any]) -> None:
        nonlocal pending
        assert msg["type"] == "act_refused" and msg["code"] == "not_playing"
        pending = asyncio.get_running_loop(), msg

    def processed_ack(rtc: RealtimeClient, msg: Any) -> None:
        on_ack(rtc, msg)
        refusal_processed.set()

    monkeypatch.setattr(MemStream, "_reply", hold_reply)
    monkeypatch.setattr(RealtimeClient, "_on_ack", processed_ack)

    def script(agent: FakeAgent, inp: ConverseInput, i: int) -> ModelTurn:
        ms = agent.stream
        assert ms is not None
        if i == 0:
            ms.refuse_code = "not_playing"
            return act(reasoning="last one, refuse")
        # Release the refusal only once this turn is running. A timed reply
        # can arrive before this turn starts, correctly ending the loop early.
        assert i == 1 and pending is not None
        loop, refusal = pending
        loop.call_soon_threadsafe(ms._put, refusal)
        # The timeout only bounds a broken handshake; processing the real
        # acknowledgement, not elapsed time or another frame, releases us.
        assert refusal_processed.wait(5), "the client did not process the refusal"
        turn = act(reasoning="too late")
        assert turn.usage is not None
        turn.usage.input_tokens = 777
        return turn

    summary, ms, agent, _, _, _ = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        script,
        action_end=False,
        stream={"frame_s": 0.0},
        realtime_ack_wait_s=0.0,
    )
    assert len(agent.inputs) == 2
    assert len(ms.acts) == 1 and ms.acts[0]["reasoning"].endswith("last one, refuse")
    assert summary.acts == 0 and summary.refusals == 1
    rows = RunStore(summary.session_id, tmp_path).read_jsonl("usage.jsonl")
    unsent = [r for r in rows if r.get("unsent")]
    assert [(r["calls"], r["input_tokens"]) for r in unsent] == [(1, 777)]


def test_no_act_usage_goes_with_the_end_once_and_never_with_the_next_act(
    make_client, server_factory, rules_dict_factory, tmp_path
):
    missed = no_act()
    missed.usage = Usage(calls=1, input_tokens=777)
    turns = [missed, act()]
    summary, ms, _, _, h, server = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        lambda agent, inp, i: turns[i],
        stream={"frame_s": 0.0},
        max_acts=1,
    )
    assert ms.acts[0]["usage"]["input_tokens"] == 100
    assert h.ledger.total().input_tokens == 877
    (end,) = [r for r in server.requests if r.url.path.endswith("/end")]
    body = json.loads(end.content)
    assert body == {"usage": {"calls": 1, "input_tokens": 777}}
    store = RunStore(summary.session_id, tmp_path)
    assert json.loads((store.dir / "end_usage.json").read_text()) == body
    assert server.requests.index(end) > next(
        i for i, r in enumerate(server.requests) if r.url.path.endswith("/result")
    )


def test_usage_reported_only_at_a_turn_end_is_kept_when_the_game_ends(
    make_client, server_factory, rules_dict_factory, tmp_path
):
    """An agent that reports usage when its turn ends (antigravity) hands over
    the turn the game's end cut off; it is logged locally, never lost."""
    late: list[str] = []

    def unreported_usage() -> Usage:
        late.append("asked")
        return Usage(provider="google", model="m", calls=2, billing="subscription")

    def script(agent: FakeAgent, inp: ConverseInput, i: int) -> ModelTurn:
        agent.unreported_usage = unreported_usage  # type: ignore[attr-defined]
        return act()

    summary, _, _, _, h, _ = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path,
        script,
        max_acts=1,
    )
    assert late == ["asked"]
    rows = RunStore(summary.session_id, tmp_path).read_jsonl("usage.jsonl")
    unsent = [r for r in rows if r.get("unsent")]
    assert [r["calls"] for r in unsent] == [2]
    store = RunStore(summary.session_id, tmp_path)
    assert json.loads((store.dir / "end_usage.json").read_text())["usage"]["calls"] == 2


# ----------------------------------------------------------- choosing the loop


def test_the_realtime_setting_plays_a_tools_only_adapter_with_this_loop(
    monkeypatch, client
):
    played: list[Any] = []
    summary = RunSummary(session_id="sess-1")
    monkeypatch.setattr(
        "aubg.harness.realtime_tools.run_realtime_tools_session",
        lambda c, a, cfg, clock: played.append((a, cfg)) or summary,
    )
    agent = FakeAgent(lambda *a: act())
    cfg = HarnessConfig(label="t", setting=Setting.realtime, track="t2")
    assert run_session(client, agent, cfg) is summary
    assert played == [(agent, cfg)]


def test_tools_only_adapters_are_still_refused_for_the_json_style(client):
    with pytest.raises(AdapterError, match="cannot play the json harness style"):
        run_session(client, FakeAgent(None), HarnessConfig(label="t", style="json"))

    class Neither:
        name = "nothing"
        provider = "x"
        model = "m"
        plays_decide = False

    with pytest.raises(AdapterError, match="cannot play the realtime setting"):
        run_session(client, Neither(), HarnessConfig(label="t", setting="realtime"))


# -------------------------------------------------------------------- prompt


def _rt_rules(rule: str) -> Any:
    return REFERENCE_RULES.model_copy(
        update={
            "setting": Setting.realtime,
            "realtime": RealtimeRules(
                version=2 if rule == "action_end" else 1, act_rule=rule
            ),
        }
    )


@pytest.mark.parametrize(
    "wrapper", ["codexskill", "codexskill-lean", "ccskill", "agymsg"]
)
@pytest.mark.parametrize("frames", [False, True])
def test_realtime_pcm_delivery_is_explained_with_or_without_frames(wrapper, frames):
    settings = zs.ZeroShotSettings(
        realtime=True,
        wrapper=wrapper,
        frames_tool=frames,
        send_audio=False,
        sound_files=True,
        pcm_chunks=True,
    )
    text = zs.system_prompt(_rt_rules("action_end"), settings)
    assert (
        text.count(
            "An acknowledged act's sound covers only the ticks it played, after "
            "the applied tick through the end tick or the frame tick, whichever "
            "comes first. It skips time spent deciding. Other messages carry "
            "new PCM since the last sound sent. "
            "It may arrive as a WAV attachment or a named WAV file. A partial flag means samples are missing. "
            "Envelope ticks do not prove acoustic alignment."
        )
        == 1
    )


@pytest.mark.parametrize("rule", ["action_end", "replace"])
def test_the_real_time_prompt_keeps_the_zero_shot_act_keys_and_refusals(rule):
    rt = zs.ZeroShotSettings(send_audio=False, realtime=True, wrapper="ccskill")
    paused = zs.ZeroShotSettings(send_audio=False, wrapper="ccskill")
    rt_text = zs.system_prompt(_rt_rules(rule), rt)
    paused_text = zs.system_prompt(REFERENCE_RULES, paused)
    # One path: everything from the act tool's arguments on is the same text.
    tail = paused_text[paused_text.index("Act tool arguments") :]
    assert rt_text.endswith(tail)
    assert rt_text.splitlines()[0] == paused_text.splitlines()[0]
    assert "does NOT wait" in rt_text and "paused" not in rt_text
    assert "decision_seconds_left" not in rt_text
    # The missed-decision rule is the paused one, in the same words.
    missed = (
        "- A decision that ends without an act is a missed decision: no input is "
        "played. More than 15 missed decisions in a row end the match.\n"
    )
    assert missed in rt_text and missed in paused_text
    assert ("plays to its end" in rt_text) is (rule == "action_end")
    assert ("replaces what is" in rt_text) is (rule == "replace")
    # The real-time setting is part of the name and of the fingerprint.
    assert zs.harness_fingerprint(rt) != zs.harness_fingerprint(paused)


def test_one_trace_contract_on_both_tracks(
    server_factory, make_client, rules_dict_factory, tmp_path, trace_dir, monkeypatch
):
    import hashlib

    from aubg.trace import TraceRow

    # Each turn given to the model: its image count when first given (a later
    # call can trim an older turn's images).
    given: dict[int, int] = {}

    def script(agent, inp, i):
        for t in inp.turns:
            if isinstance(t, UserTurn):
                given.setdefault(id(t), len(t.images))
            elif isinstance(t, ToolResultsTurn):
                given.setdefault(
                    id(t),
                    sum(
                        len(r.images) for r in t.results if r.name in ("act", "frames")
                    ),
                )
        if i == 0:
            raise AdapterError("unavailable")
        if i == 1:
            return no_act()
        if i == 2:
            return act([{"dx": 10000}])
        return act(reasoning="test@example.org")

    def read(folder, sid, track):
        rows = [
            json.loads(line)
            for line in (folder / f"{sid}.jsonl").read_text().splitlines()
        ]
        for seq, row in enumerate(rows, 1):
            TraceRow.model_validate(row)
            assert (
                row["session_id"] == sid
                and row["track_id"] == track
                and row["seq"] == seq
            )
            assert row["stream"] != "operator"
        assert rows[0]["kind"] == "start" and rows[-1]["kind"] == "end"
        assert "test@example.org" not in json.dumps(rows)
        return rows

    server = server_factory(frames=3, miss_unanswered=True)
    agent = FakeAgent(script)
    cfg = HarnessConfig(label="test", runs_root=tmp_path / "paused", max_acts=1)
    game = run_session(make_client(server), agent, cfg)
    paused = read(trace_dir, game.session_id, "track1")
    images = [sum(given.values())]
    given.clear()
    legacy = RunStore(game.session_id, cfg.runs_root).read_jsonl("acts.jsonl")
    assert legacy[0] == {"obs_id": "000001", "model_error": "unavailable"}
    assert legacy[1] == {"obs_id": "000001", "missed": True, "rounds": 0, "sent": False}
    assert set(legacy[-1]) == {
        "obs_id",
        "step",
        "reasoning",
        "reasoning_kind",
        "chunk",
        "rounds",
        "refusals",
        "reply_step",
        "done",
        "reason",
        "timing",
        "tokens",
    }
    assert "test@example.org" in legacy[-1]["reasoning"]
    assert (
        next(r for r in paused if r["kind"] == "act")["obs_ref"] == legacy[-1]["obs_id"]
    )
    assert not any("act_id" in r for r in paused)
    rt_dir = trace_dir / "rt"
    monkeypatch.setattr("aubg.adapters.agent_trace.TRACE_DIR", rt_dir)
    game, stream, rt_agent, *_ = _play(
        make_client,
        server_factory,
        rules_dict_factory,
        tmp_path / "rt",
        script,
        max_acts=1,
        stream={"frame_s": 0},
    )
    realtime = read(rt_dir, game.session_id, "track2")
    images.append(sum(given.values()))
    sent = next(r for r in realtime if r["kind"] == "act")
    assert sent["frame_tick"] == stream.acts[0]["seen_tick"]
    assert sent["act_id"] == stream.acts[0]["act_id"]
    for rows, fake in ((paused, agent), (realtime, rt_agent)):
        frame = fake.lasts[0].images[0].data
        obs = next(r for r in rows if r["kind"] == "observation")
        assert obs["image_sha256"] == hashlib.sha256(frame).hexdigest()
        assert obs["bytes"] == len(frame)
        assert {r["kind"] for r in rows} == {
            "start",
            "prompt",
            "observation",
            "tool_call",
            "act",
            "ack",
            "refusal",
            "message",
            "usage",
            "failed_call",
            "no_act",
            "end",
        }
    # One source per event: each failed call, refusal, missed decision, act and
    # ack of this script is traced once. A paused failed call ends its decision
    # (the legacy rows above: model_error, then missed), and the real-time one
    # retries within the budget, so only the paused game has a second miss.
    events = ("failed_call", "refusal", "no_act", "act", "ack")
    counts = [
        {k: sum(r["kind"] == k for r in rows) for k in events}
        for rows in (paused, realtime)
    ]
    once = dict.fromkeys(events, 1)
    assert counts == [{**once, "no_act": 2}, once], counts
    assert sum("missed" in r for r in legacy) == 2
    # A failed call adds no model turn, and the next call still holds its input.
    # Each image given to the model is traced once, never again by a later call.
    assert [
        sum(r["kind"] == "observation" and "image_sha256" in r for r in rows)
        for rows in (paused, realtime)
    ] == images

    def fields(rows):
        return {
            (r["kind"], k)
            for r in rows
            for k in r.keys() - {"obs_ref", "frame_tick", "act_id"}
        }

    assert fields(paused) == fields(realtime)
