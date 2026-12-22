"""The zero-shot sample harness: prompt, act tool, version, loop and adapters."""

from __future__ import annotations

import io
import json
import re
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from aubg.adapters.anthropic import AnthropicAdapter
from aubg.adapters.base import (
    AdapterError,
    AdapterFatal,
    AssistantTurn,
    ConverseInput,
    ImageInput,
    ToolCall,
    ToolResult,
    ToolResultsTurn,
    UserTurn,
)
from aubg.adapters.openai import OpenAIAdapter
from aubg.adapters.openai_compat import OpenAICompatAdapter
from aubg.adapters.scripted import ScriptedAdapter
from aubg.cli import main
from aubg.harness import HarnessConfig, HarnessCrashed, run_session
from aubg.harness import zero_shot as zs
from aubg.harness.prompt import json_harness_version, realtime_harness_version
from aubg.harness.tool_loop import ZeroShotHarness
from aubg.harness.version import HARNESS_VERSION, REFERENCE_RULES
from aubg.media import have_pillow
from aubg.progress import PlayProgress
from aubg.progress import logger as progress_logger
from aubg.store import RunStore
from aubg.wire.models import Rules, Setting, Usage

VERSION_RE = re.compile(r"^harness-\d+(-[a-z0-9]+)*$")


# ------------------------------------------------------------------ prompt


def test_prompt_states_the_benchmark_rules_and_nothing_else(rules):
    text = zs.system_prompt(rules, zs.ZeroShotSettings())
    for fact in (
        "Sanhok map against 99 bots",
        "survive as long as you can",
        "steps of 50 ms",
        "110 seconds per decision",
        "More than 15 missed decisions in a row end the match.",
        "2,400 seconds of game time or 6 hours of wall time",
        "1024x576",
        "decision_seconds_left",
        "|dx| <= 512, |dy| <= 128",
        "at most 16,384 UTF-8 bytes",
        f"Keys ({len(rules.keys)} names)",
        "LeftAlt with Tab, Escape or Space, or LeftControl with Escape",
        "security violation",
    ):
        assert fact in text, fact
    # No strategy, no memory protocol, no answer format or example action.
    for absent in ("long chunks", "notes", "JSON", '"repeat": ', "Read them"):
        assert absent not in text, absent
    assert "the chunk's sound (32 kHz stereo)" in text  # sent by default
    assert "contact sheet" not in text  # off by default
    sheet = zs.system_prompt(rules, zs.ZeroShotSettings(send_sheet=True))
    assert "up to 16 evenly sampled frames" in sheet
    quiet = zs.system_prompt(rules, zs.ZeroShotSettings(send_audio=False))
    assert "sound" not in quiet


def test_prompt_uses_the_session_wall_cap_including_an_earlier_cut(rules):
    for cap, words in ((28800, "8 hours"), (600, "600 seconds")):
        actual = rules.model_copy(update={"wall_cap_s": cap})
        text = zs.system_prompt(actual, zs.ZeroShotSettings())
        assert f"{words} of wall time" in text
        assert "6 hours of wall time" not in text


def test_prompt_follows_what_the_harness_sends_and_what_the_server_takes(
    rules_dict_factory,
):
    rules = Rules.model_validate(
        rules_dict_factory(keys=[k for k in REFERENCE_RULES.keys if k != "Escape"])
    )
    text = zs.system_prompt(
        rules, zs.ZeroShotSettings(send_sheet=False, send_audio=True)
    )
    assert "contact sheet" not in text
    assert "the chunk's sound (32 kHz stereo)" in text
    assert "Escape opens the game menu" not in text
    assert "LeftAlt with Tab or Space." not in text  # Tab and Space only
    assert "LeftAlt with Tab or Space" in text


def test_act_tool_takes_a_chunk_and_an_optional_reasoning(rules, rules_dict_factory):
    tool = zs.act_tool(rules)
    assert tool.name == "act"
    schema = tool.input_schema
    assert schema["required"] == ["chunk"]
    assert set(schema["properties"]) == {"chunk", "reasoning"}
    desc = schema["properties"]["chunk"]["description"]
    # The server's floor is 5 here: 1 step may be sent and is padded.
    assert "the sum of repeat must be 1..200" in desc
    assert "shorter than 5 steps is followed by no-input steps" in desc
    one = Rules.model_validate(rules_dict_factory(steps_per_act=[1, 200]))
    desc1 = zs.act_tool(one).input_schema["properties"]["chunk"]["description"]
    assert desc1 == "Steps of 50 ms; the sum of repeat must be 1..200."


# ----------------------------------------------------------------- version


def test_version_names_the_harness_not_the_server():
    s = zs.ZeroShotSettings()
    v = zs.harness_version(s)
    assert VERSION_RE.match(v) and zs.harness_version(zs.ZeroShotSettings()) == v
    for changed in (
        zs.ZeroShotSettings(send_sheet=True),
        zs.ZeroShotSettings(send_audio=False),
        zs.ZeroShotSettings(keep_image_messages=4),
        zs.ZeroShotSettings(max_refusals=2),
    ):
        assert zs.harness_version(changed) != v
    j = json_harness_version(
        send_sheet=True, send_audio=False, decision_margin_s=15.0, max_refusals=3
    )
    assert j == f"harness-{HARNESS_VERSION}-json"
    assert realtime_harness_version(send_audio=False) == f"harness-{HARNESS_VERSION}-rt"


# -------------------------------------------------------------------- loop


def _last_results(inp: ConverseInput) -> list[ToolResult]:
    for turn in reversed(inp.turns):
        if isinstance(turn, ToolResultsTurn):
            return turn.results
        if isinstance(turn, UserTurn):
            return []
    return []


def test_the_refusal_that_ends_a_decision_says_it_ended(
    server_factory, make_client, tmp_path
):
    """Harness 10, option (B), as on the real-time track: the max_refusals-th
    refusal's result says the decision has ended, never that it is still open."""
    seen: list[ConverseInput] = []

    def script(inp: ConverseInput, i: int) -> dict[str, Any]:
        seen.append(inp)
        if i < 3:
            return {"chunk": [{"keys": ["NotAKey"], "repeat": 5}]}
        return {"chunk": [{"keys": ["w"], "repeat": 40}]}

    server = server_factory(frames=3, miss_unanswered=True)
    summary = run_session(
        make_client(server),
        ScriptedAdapter(script),
        HarnessConfig(label="zs", runs_root=tmp_path),
    )
    assert summary.refusals == 3 and summary.missed == 1 and server.misses == 1
    first, second = _last_results(seen[1]), _last_results(seen[2])
    for (result,) in (first, second):
        assert "this decision is still open" in result.text
    third = seen[3].turns[-2]
    assert isinstance(third, ToolResultsTurn)
    assert zs.DECISION_ENDED in third.results[0].text
    assert "still open" not in third.results[0].text


def test_zero_shot_game_end_to_end(client, server, tmp_path):
    def script(inp: ConverseInput, i: int) -> dict[str, Any]:
        if i == 0:
            return {"chunk": [{"keys": ["f"], "repeat": 1}], "reasoning": "jump out"}
        if i == 1:  # a turn over the cap is refused, not split
            return {"chunk": [{"dx": 1500, "repeat": 2}]}
        if i == 2:
            (refused,) = _last_results(inp)
            assert refused.is_error and "mouse_cap" in refused.text
            assert "decision_seconds_left" in refused.text
            return {"chunk": [{"dx": 500, "repeat": 6}]}
        return {"chunk": [{"keys": ["w"], "repeat": 40}], "thinking": "keep moving"}

    adapter = ScriptedAdapter(script)
    summary = run_session(
        client, adapter, HarnessConfig(label="zs", runs_root=tmp_path)
    )
    assert summary.acts == 3 and summary.refusals == 1 and summary.missed == 0
    sent = [json.loads(b) for b in server.act_bodies]
    # 1 step is padded to the server's floor of 5 with no input.
    assert sum(e.get("repeat", 1) for e in sent[0]["chunk"]) == 5
    assert sent[0]["chunk"][0]["keys"] == ["f"] and sent[0]["chunk"][0]["repeat"] == 1
    assert sent[0]["reasoning"] == "jump out"
    assert sent[0]["reasoning_kind"] == "self_report"
    # No reasoning anywhere: the act carries none.
    assert sent[1]["reasoning"] == "" and "reasoning_kind" not in sent[1]
    # The provider's reasoning summary wins over the argument.
    assert sent[2]["reasoning"] == "keep moving"
    assert sent[2]["reasoning_kind"] == "summary"
    # The agent declared the harness and its version.
    agent = server.sessions[summary.session_id]["body"]["agent"]
    assert agent["harness"] == "aubg-sample-harness"
    assert VERSION_RE.match(agent["harness_version"])
    # One conversation: the first message holds the frame; each act result
    # holds the contact sheet and the next frame.
    first = adapter.converse_calls[0]
    assert isinstance(first.turns[0], UserTurn) and len(first.turns[0].images) == 1
    assert "decision_seconds_left: 110" in first.turns[0].text
    (played,) = _last_results(adapter.converse_calls[1])
    assert [i.label for i in played.images] == [zs.FRAME_LABEL]  # no sheet
    # The chunk's sound comes with the act result, not with the first frame.
    assert played.audio_wav and played.audio_wav.startswith(b"RIFF")
    assert first.turns[0].audio_wav is None
    assert "the chunk's sound" in first.system
    assert played.text.startswith("The act played 5 steps. Next decision frame.")
    assert adapter.converse_calls[-1].tools[0].name == "act"
    rows = RunStore(summary.session_id, tmp_path).read_jsonl("acts.jsonl")
    acts = [a for a in rows if a.get("type") != "delivery"]
    assert [a.get("rounds") for a in acts] == [1, 2, 1]
    # One delivery row per played act: the frames it gave the model.
    delivered = [a for a in rows if a.get("type") == "delivery"]
    # The third act ends the game: no next decision frame, no delivery.
    assert [r["obs_id"] for r in delivered] == [a["obs_id"] for a in acts[:2]]
    # This server lists no step frames although every frame was asked for:
    # each step the act played before the decision frame is missing. The
    # model gets JPEG with Pillow installed and the PNG itself without it.
    codec = "jpeg" if have_pillow() else "png"
    assert [
        (r["codec"], r["source_codec"], r["delivered_indices"], r["missing_frames"])
        for r in delivered
    ] == [
        (codec, "png", [20], [11, 12, 13, 14]),
        (codec, "png", [30], [21, 22, 23, 24, 25]),
    ]


def test_a_turn_without_an_act_sends_nothing(server_factory, make_client, tmp_path):
    server = server_factory(frames=3, miss_unanswered=True)
    client = make_client(server)

    def script(inp: ConverseInput, i: int) -> dict[str, Any]:
        if i == 0:
            return {"end_turn": True, "text": "looking around"}
        return {"chunk": [{"keys": ["w"], "repeat": 5}]}

    adapter = ScriptedAdapter(script)
    summary = run_session(client, adapter, HarnessConfig(label="m", runs_root=tmp_path))
    assert summary.missed == 1 and server.misses == 1
    sent = [json.loads(b) for b in server.act_bodies]
    assert [b["obs_id"] for b in sent] == ["000002", "000003"]
    second = adapter.converse_calls[1].turns
    assert isinstance(second[1], AssistantTurn) and not second[1].tool_calls
    assert isinstance(second[2], UserTurn)
    assert second[2].text.startswith("No act was sent for the previous frame")
    log = RunStore(summary.session_id, tmp_path).read_jsonl("acts.jsonl")
    assert log[0] == {"obs_id": "000001", "missed": True, "rounds": 1, "sent": False}


def test_a_failed_model_call_is_named_once_and_missed(
    server_factory, make_client, tmp_path
):
    # A provider that stops answering (a usage limit, a 429) leaves only missed
    # decisions on the server: aubg play names each distinct error once.
    server = server_factory(frames=4, miss_unanswered=True)
    client = make_client(server)
    errors = ["Individual quota reached", "rate limited", "Individual quota reached"]

    def script(inp: ConverseInput, i: int) -> dict[str, Any]:
        if i < len(errors):
            raise AdapterError(errors[i])
        return {"chunk": [{"keys": ["w"], "repeat": 5}]}

    sink = io.StringIO()
    handler = PlayProgress(stream=sink)
    progress_logger.addHandler(handler)
    try:
        summary = run_session(
            client,
            ScriptedAdapter(script),
            HarnessConfig(label="m", runs_root=tmp_path),
        )
    finally:
        progress_logger.removeHandler(handler)
    text = sink.getvalue()
    assert text.count("Model call failed: Individual quota reached") == 1
    assert text.count("Model call failed: rate limited") == 1
    assert summary.missed == 3 and server.misses == 3 and summary.fallbacks == 3
    log = RunStore(summary.session_id, tmp_path).read_jsonl("acts.jsonl")
    assert [r.get("model_error") for r in log[:5:2]] == errors


def test_an_agent_that_cannot_play_on_ends_the_game_as_failed(
    server_factory, make_client, tmp_path
):
    # As on the real-time track: once the agent's CLI exited with no restart
    # left, no decision is missed into the server's limit; the game is ended.
    server = server_factory(frames=6, miss_unanswered=True)
    client = make_client(server)
    gone = "agy exited (exit code 3); no restart left (1/1 used); ending the game as failed"

    def script(inp: ConverseInput, i: int) -> dict[str, Any]:
        if i == 0:
            return {"chunk": [{"keys": ["w"], "repeat": 5}]}
        raise AdapterFatal(gone)

    adapter = ScriptedAdapter(script)
    summary = run_session(client, adapter, HarnessConfig(label="m", runs_root=tmp_path))
    assert summary.acts == 1 and summary.missed == 0 and summary.fallbacks == 0
    assert summary.errors == [gone] and summary.agent_failed
    assert len(adapter.converse_calls) == 2 and server.misses == 0
    assert summary.result is not None
    assert summary.result.reason.value == "participant_end"
    log = RunStore(summary.session_id, tmp_path).read_jsonl("acts.jsonl")
    assert not any("model_error" in r or r.get("missed") for r in log)


@pytest.mark.parametrize(
    ("step_frames", "offered"),
    [("all", "the tools are act and frames"), ("sheet_last", "the only tool is act")],
)
def test_old_images_are_dropped_and_unknown_tools_answered(
    client, server, tmp_path, step_frames, offered
):
    def script(inp: ConverseInput, i: int) -> dict[str, Any]:
        if i == 0:
            return {"tool_calls": [{"name": "look", "arguments": {}}]}
        return {"chunk": [{"keys": ["w"], "repeat": 5}]}

    adapter = ScriptedAdapter(script)
    cfg = HarnessConfig(
        label="t", runs_root=tmp_path, keep_image_messages=1, step_frames=step_frames
    )
    summary = run_session(client, adapter, cfg)
    assert summary.acts == 3
    (unknown,) = _last_results(adapter.converse_calls[1])
    assert unknown.is_error and unknown.text == f"There is no tool 'look'; {offered}."
    last = adapter.converse_calls[-1].turns
    first = last[0]
    assert isinstance(first, UserTurn) and first.images == []
    assert first.text.endswith(zs.IMAGES_REMOVED)
    assert len(_last_results(adapter.converse_calls[-1])[0].images) == 1
    older = [
        r
        for t in last
        if isinstance(t, ToolResultsTurn)
        for r in t.results
        if r.text.startswith("The act played")
    ]
    assert older[0].audio_wav is None and older[-1].audio_wav is not None


def test_sound_is_sent_only_where_the_provider_takes_it(client, tmp_path):
    from aubg.harness.tool_loop import ZeroShotHarness

    def on(adapter, **cfg):
        h = ZeroShotHarness(client, adapter, HarnessConfig(label="a", **cfg))
        return h.settings().send_audio

    fake = SimpleNamespace(messages=SimpleNamespace(create=None))
    assert on(ScriptedAdapter()) is True
    assert on(ScriptedAdapter(), send_audio=False) is False
    assert on(AnthropicAdapter("claude-test", client=fake)) is False
    assert zs.harness_version(zs.ZeroShotSettings(send_audio=False)) != (
        zs.harness_version(zs.ZeroShotSettings())
    )


def test_cli_play_defaults_to_zero_shot_and_keeps_json(
    server, client, tmp_path, capsys
):
    def play(*extra):
        code = main(
            ["--runs-dir", str(tmp_path), "play", "--adapter", "scripted", *extra],
            client_factory=lambda _: client,
        )
        out = json.loads(capsys.readouterr().out)
        sid = out["session_id"]
        server.sessions[sid]["state"] = "done"  # let the next game start
        return code, server.sessions[sid]["body"]["agent"]["harness_version"]

    code, version = play()
    assert code == 0 and VERSION_RE.match(version)
    code, version = play("--harness-style", "json")
    assert code == 0 and version.startswith(f"harness-{HARNESS_VERSION}-json")


# ---------------------------------------------------------------- adapters


WAV = b"RIFF0000WAVEfmt "
IMG = ImageInput(b"\xff\xd8jpeg", "image/jpeg", "Decision frame:")


def _conversation() -> list[Any]:
    call = ToolCall("call-1", "act", {"chunk": [{"keys": ["w"], "repeat": 5}]})
    return [
        UserTurn("Decision frame. decision_seconds_left: 110", [IMG]),
        AssistantTurn("", [call], raw=None),
        ToolResultsTurn(
            [
                ToolResult(
                    "call-1", "act", "The act played 5 steps.", [IMG], audio_wav=WAV
                )
            ]
        ),
    ]


def test_anthropic_converse_round_trip(rules):
    turns = _conversation()
    turns[1].raw = [
        {"type": "thinking", "thinking": "go", "signature": "sig"},
        {"type": "tool_use", "id": "call-1", "name": "act", "input": {"chunk": []}},
    ]
    seen: dict[str, Any] = {}

    def create(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(
            stop_reason="tool_use",
            content=[
                SimpleNamespace(type="thinking", thinking="turn left", signature="s2"),
                SimpleNamespace(
                    type="tool_use",
                    id="call-2",
                    name="act",
                    input={"chunk": [{"dx": -100, "repeat": 5}]},
                ),
            ],
            usage=SimpleNamespace(
                input_tokens=10,
                cache_read_input_tokens=90,
                cache_creation_input_tokens=0,
                output_tokens=20,
            ),
        )

    fake = SimpleNamespace(messages=SimpleNamespace(create=create))
    adapter = AnthropicAdapter("claude-test", client=fake)
    tool = zs.act_tool(rules)
    turn = adapter.converse(ConverseInput("sys", [tool], turns, timeout_s=30))
    assert seen["tool_choice"] == {"type": "auto"}
    assert seen["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert seen["tools"][0]["input_schema"] == tool.input_schema
    msgs = seen["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    assert msgs[1]["content"] == turns[1].raw  # replayed as it came
    result = msgs[2]["content"][0]
    assert result["type"] == "tool_result" and result["tool_use_id"] == "call-1"
    assert [b["type"] for b in result["content"]] == ["text", "text", "image"]
    assert result["cache_control"] == {"type": "ephemeral"}
    assert turn.assistant.tool_calls[0].arguments == {
        "chunk": [{"dx": -100, "repeat": 5}]
    }
    assert turn.reasoning == "turn left"
    assert turn.assistant.raw[0]["signature"] == "s2"
    assert turn.usage.input_tokens == 100 and turn.usage.image_inputs == 2


def test_openai_converse_round_trip(rules):
    turns = _conversation()
    turns[1].raw = [
        {"type": "function_call", "call_id": "call-1", "name": "act", "arguments": "{}"}
    ]
    seen: dict[str, Any] = {}

    def create(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(
            status="completed",
            output=[
                SimpleNamespace(
                    type="reasoning", summary=[SimpleNamespace(text="hmm")]
                ),
                SimpleNamespace(
                    type="function_call",
                    call_id="call-2",
                    name="act",
                    arguments='{"chunk": [{"keys": ["f"], "repeat": 1}]}',
                ),
            ],
            output_text="",
            usage=None,
        )

    adapter = OpenAIAdapter(
        "gpt-test", client=SimpleNamespace(responses=SimpleNamespace(create=create))
    )
    turn = adapter.converse(ConverseInput("sys", [zs.act_tool(rules)], turns))
    assert seen["tool_choice"] == "auto" and seen["tools"][0]["type"] == "function"
    items = seen["input"]
    assert items[0]["role"] == "user" and items[1]["type"] == "function_call"
    assert items[2] == {
        "type": "function_call_output",
        "call_id": "call-1",
        "output": "The act played 5 steps.",
    }
    assert (
        items[3]["role"] == "user" and items[3]["content"][1]["type"] == "input_image"
    )
    assert turn.assistant.tool_calls[0].arguments == {
        "chunk": [{"keys": ["f"], "repeat": 1}]
    }
    assert turn.reasoning == "hmm"


def test_openai_compat_converse_round_trip(rules):
    turns = _conversation()
    turns[1].raw = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call-1",
                "type": "function",
                "function": {"name": "act", "arguments": "{}"},
            }
        ],
    }
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call-2",
                                    "type": "function",
                                    "function": {
                                        "name": "act",
                                        "arguments": "{not json",
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3},
            },
        )

    adapter = OpenAICompatAdapter(
        "open-model",
        base_url="http://model/v1",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    turn = adapter.converse(ConverseInput("sys", [zs.act_tool(rules)], turns))
    roles = [m["role"] for m in seen["messages"]]
    sound = seen["messages"][4]["content"][-1]
    assert sound["type"] == "input_audio" and sound["input_audio"]["format"] == "wav"
    assert roles == ["system", "user", "assistant", "tool", "user"]
    assert seen["messages"][3] == {
        "role": "tool",
        "tool_call_id": "call-1",
        "content": "The act played 5 steps.",
    }
    assert seen["tool_choice"] == "auto"
    (call,) = turn.assistant.tool_calls
    assert call.arguments == {} and call.error and "not JSON" in call.error


def test_the_contact_sheet_is_sent_when_turned_on(client, server, tmp_path):
    adapter = ScriptedAdapter()
    cfg = HarnessConfig(label="s", runs_root=tmp_path, send_sheet=True, max_acts=2)
    run_session(client, adapter, cfg)
    (played,) = _last_results(adapter.converse_calls[1])
    assert [i.label for i in played.images] == [zs.SHEET_LABEL, zs.FRAME_LABEL]
    assert "contact sheet" in adapter.converse_calls[0].system


def test_reasoning_keeps_both_the_summary_and_the_argument(client, server, tmp_path):
    adapter = ScriptedAdapter(
        [
            {
                "chunk": [{"keys": ["w"], "repeat": 5}],
                "reasoning": "head north to the hut",
                "thinking": "**Planning route**",
            }
        ]
    )
    run_session(
        client, adapter, HarnessConfig(label="r", runs_root=tmp_path, max_acts=1)
    )
    sent = json.loads(server.act_bodies[0])
    assert sent["reasoning"] == "**Planning route**\n\nhead north to the hut"
    assert sent["reasoning_kind"] == "summary"


def test_an_agent_that_reads_files_is_told_where_each_acts_sound_is(
    server_factory, make_client, tmp_path
):
    server = server_factory(frames=3)
    client = make_client(server)
    workdir = tmp_path / "agent"
    (workdir / "sound").mkdir(parents=True)
    (workdir / "sound" / "000001-000009.wav").write_bytes(b"an earlier game")

    def script(inp: ConverseInput, i: int) -> dict[str, Any]:
        return {"chunk": [{"keys": ["w"], "repeat": 5}]}

    adapter = ScriptedAdapter(script)
    adapter.accepts_audio = False  # the provider takes no sound
    adapter.workdir = workdir  # but the agent reads files there
    cfg = HarnessConfig(label="s", runs_root=tmp_path / "runs")
    summary = run_session(client, adapter, cfg)
    first = adapter.converse_calls[0]
    assert "the name of a WAV file with the chunk's sound" in first.system
    assert "relative to your working directory" in first.system
    (played,) = _last_results(adapter.converse_calls[1])
    assert "The chunk's sound: sound/000011-000020.wav." in played.text
    assert played.audio_wav is None  # the sound itself is not sent
    files = sorted(p.name for p in (workdir / "sound").glob("*.wav"))
    assert "000001-000009.wav" not in files  # a fresh folder per game
    assert files[0] == "000011-000020.wav"
    assert (workdir / "sound" / files[0]).read_bytes().startswith(b"RIFF")
    agent = server.sessions[summary.session_id]["body"]["agent"]
    assert agent["harness_version"] == f"harness-{HARNESS_VERSION}-soundfile-frames"


def test_sound_files_stay_off_without_a_workdir_or_with_sound_off(
    server_factory, make_client, tmp_path
):
    def settings(**cfg: Any) -> zs.ZeroShotSettings:
        adapter = ScriptedAdapter(lambda inp, i: {})
        adapter.accepts_audio = cfg.pop("accepts_audio", False)
        if "workdir" in cfg:
            adapter.workdir = cfg.pop("workdir")
        h = ZeroShotHarness(
            make_client(server_factory()),
            adapter,
            HarnessConfig(label="s", runs_root=tmp_path, **cfg),
        )
        return h.settings()

    assert settings().sound_files is False  # no workdir: nothing to point at
    assert settings(workdir=tmp_path).sound_files is True
    assert settings(workdir=tmp_path, send_audio=False).sound_files is False
    inline = settings(workdir=tmp_path, accepts_audio=True)
    assert inline.sound_files is False and inline.send_audio is True
    # The prompt names a file only when the files are on.
    assert "WAV file" not in zs.system_prompt(REFERENCE_RULES, settings())


@pytest.mark.parametrize(
    "frame_args", [{}, {"step_frames": None}, {"step_frames": "all"}]
)
def test_with_every_frame_the_model_opens_the_ones_it_wants(
    server_factory, make_client, tmp_path, frame_args
):
    server = server_factory(frames=3, step_frames=True)
    server.rules["steps_per_act"] = [1, 200]  # env 3: a 1-step act is not padded
    client = make_client(server)

    def script(inp: ConverseInput, i: int) -> dict[str, Any]:
        if i == 0:
            return {"tool_calls": [{"name": "frames", "arguments": {"steps": [1]}}]}
        if i == 1:
            (early,) = _last_results(inp)
            assert early.is_error and "no act has played yet" in early.text
            return {"chunk": [{"keys": ["w"], "repeat": 5}]}
        if i == 2:
            return {"tool_calls": [{"name": "frames", "arguments": {"steps": [11]}}]}
        if i == 3:
            (shown,) = _last_results(inp)
            assert not shown.is_error and shown.text.startswith("Frames of steps 11.")
            assert [im.label for im in shown.images] == ["Frame s11:"]
            return {"tool_calls": [{"name": "frames", "arguments": {"steps": [99]}}]}
        if i == 4:
            (refused,) = _last_results(inp)
            assert refused.is_error
            assert "only steps 11 to 14 can be shown" in refused.text
            assert "not 99." in refused.text
            return {"chunk": [{"keys": ["w"], "repeat": 1}]}
        if i == 5:
            (played,) = _last_results(inp)
            assert "This act has no frames for the frames tool." in played.text
            return {"tool_calls": [{"name": "frames", "arguments": {"steps": [21]}}]}
        if i == 6:
            (empty,) = _last_results(inp)
            assert empty.is_error and "had no frames before this decision" in empty.text
        return {"chunk": [{"keys": ["w"], "repeat": 5}]}

    adapter = ScriptedAdapter(script)
    cfg = HarnessConfig(label="f", runs_root=tmp_path, **frame_args)
    summary = run_session(client, adapter, cfg)
    assert summary.acts == 3
    body = server.sessions[summary.session_id]["body"]
    assert body["media"] == {"step_frames": "all"}
    rows = RunStore(summary.session_id, tmp_path).read_jsonl("acts.jsonl")
    assert [
        (r["delivered_indices"], r["missing_frames"])
        for r in rows
        if r.get("type") == "delivery"
    ] == [([11, 12, 13, 14, 20], []), ([30], [])]
    first = adapter.converse_calls[0]
    assert [t.name for t in first.tools] == ["act", "frames"]
    assert "A refused act plays no steps and adds no frames" in first.system
    (played,) = _last_results(adapter.converse_calls[2])
    assert (
        "The frames tool can show steps 11 to 14: this act's frames before the "
        "decision frame." in played.text
    )
    # Frames calls do not end the decision: one act per decision still.
    assert len(server.act_bodies) == 3


def _end_bodies(server: Any) -> list[Any]:
    return [
        json.loads(r.content) if r.content else None
        for r in server.requests
        if r.method == "POST" and r.url.path.endswith("/end")
    ]


def test_the_calls_no_act_carried_go_with_the_end_once_the_game_ended(
    server_factory, make_client, tmp_path
):
    server = server_factory(frames=3, miss_unanswered=True)
    client = make_client(server)

    def script(inp: ConverseInput, i: int) -> dict[str, Any]:
        if i == 0:
            return {"end_turn": True, "text": "looking around"}  # no act: missed
        return {"chunk": [{"keys": ["w"], "repeat": 5}]}

    summary = run_session(
        client, ScriptedAdapter(script), HarnessConfig(label="m", runs_root=tmp_path)
    )
    assert summary.missed == 1 and summary.result is not None
    # The missed turn's call went out on no act: the end reports it, once.
    (body,) = _end_bodies(server)
    assert body == {
        "usage": {
            "provider": "scripted",
            "model": "scripted",
            "calls": 0,
            "usd_estimate": 0.0,
        }
    }
    store = RunStore(summary.session_id, tmp_path)
    assert json.loads((store.dir / "end_usage.json").read_text()) == body
    assert not any("end_usage" in row for row in store.read_jsonl("acts.jsonl"))


@pytest.mark.parametrize("applied", [False, True])
def test_paused_crash_end_includes_only_usage_no_act_carried(
    server_factory, make_client, tmp_path, applied
):
    server = server_factory(frames=5, miss_unanswered=True)
    handle = server.handle

    def lose_reply(request):
        if request.url.path.endswith("/act"):
            if applied:
                handle(request)
            raise httpx.ReadError("lost reply", request=request)
        return handle(request)

    server.handle = lose_reply
    client = make_client(server, max_retries=0)

    class Agent(ScriptedAdapter):
        def converse(self, inp):
            turn = super().converse(inp)
            turn.usage = Usage(calls=1, input_tokens=100 * len(self.converse_calls))
            return turn

    agent = Agent([{"end_turn": True}, {"chunk": [{"repeat": 5}]}])
    with pytest.raises(HarnessCrashed) as caught:
        run_session(client, agent, HarnessConfig(label="m", runs_root=tmp_path))
    summary = caught.value.summary
    assert summary.missed == 1 and summary.crash
    (body,) = _end_bodies(server)
    assert body["crash"]["error"] == "AubgError"
    assert body["usage"] == (
        {"calls": 1, "input_tokens": 100}
        if applied
        else {"calls": 2, "input_tokens": 300}
    )
    rows = RunStore(summary.session_id, tmp_path).read_jsonl("usage.jsonl")
    assert [row["input_tokens"] for row in rows] == [100, 200]
    assert rows[0]["unsent"] and bool(rows[1].get("unsent")) is not applied


def test_a_server_expired_act_does_not_add_a_local_miss(
    server_factory, make_client, tmp_path
):
    server = server_factory(frames=3, miss_unanswered=True)
    handle = server.handle

    def expire_first(request):
        if request.url.path.endswith("/act") and not server.misses:
            return httpx.Response(
                409, json={"code": "obs_expired", "detail": "expired"}
            )
        return handle(request)

    server.handle = expire_first
    summary = run_session(
        make_client(server),
        ScriptedAdapter(),
        HarnessConfig(label="m", runs_root=tmp_path),
    )
    assert server.misses == 1 and summary.missed == 0 and summary.acts == 2


def test_a_game_whose_calls_all_rode_on_acts_sends_no_end_usage(
    client, server, tmp_path
):
    def script(inp: ConverseInput, i: int) -> dict[str, Any]:
        return {"chunk": [{"keys": ["w"], "repeat": 5}]}

    summary = run_session(
        client, ScriptedAdapter(script), HarnessConfig(label="m", runs_root=tmp_path)
    )
    assert summary.missed == 0 and summary.result is not None
    assert _end_bodies(server) == []


def test_the_max_acts_end_stays_plain_and_the_unsent_calls_follow_it(
    server_factory, make_client, tmp_path
):
    server = server_factory(frames=5, miss_unanswered=True)
    client = make_client(server)

    def script(inp: ConverseInput, i: int) -> dict[str, Any]:
        if i == 0:
            return {"end_turn": True}
        return {"chunk": [{"keys": ["w"], "repeat": 5}]}

    summary = run_session(
        client,
        ScriptedAdapter(script),
        HarnessConfig(label="m", runs_root=tmp_path, max_acts=1),
    )
    assert summary.acts == 1
    bodies = _end_bodies(server)
    # The harness's own end is plain, as before; the missed turn's calls follow
    # once the result is in, so a route that refuses the field never stops it.
    assert len(bodies) == 2 and bodies[0] is None
    assert bodies[1]["usage"]["provider"] == "scripted"


def test_a_lessons_file_goes_after_the_rules_and_names_the_version(
    server_factory, make_client, tmp_path
):
    server = server_factory(frames=2)
    client = make_client(server)
    lessons = tmp_path / "lessons.md"
    lessons.write_text("- Loot the first building before moving.\n", "utf-8")
    adapter = ScriptedAdapter(lambda inp, i: {"chunk": [{"keys": ["w"], "repeat": 5}]})
    cfg = HarnessConfig(label="l", runs_root=tmp_path / "runs", lessons_path=lessons)
    summary = run_session(client, adapter, cfg)
    system = adapter.converse_calls[0].system
    rules_end = system.index("Refused input")
    assert system.index("Lessons\n") > rules_end
    assert system.endswith("- Loot the first building before moving.")
    agent = server.sessions[summary.session_id]["body"]["agent"]
    assert agent["harness_version"] == f"harness-{HARNESS_VERSION}-frames-lessons"


def test_an_agent_cli_wrapper_names_itself_and_moves_no_default_pin(
    server_factory, make_client, tmp_path
):
    # An adapter that reaches the model through an agent CLI (harness_wrapper)
    # declares it as a flag of its own; the prompt the harness renders is the same.
    server = server_factory(frames=2)
    client = make_client(server)
    adapter = ScriptedAdapter(lambda inp, i: {"chunk": [{"keys": ["w"], "repeat": 5}]})
    adapter.harness_wrapper = "codex"
    cfg = HarnessConfig(label="w", runs_root=tmp_path / "runs", send_audio=False)
    summary = run_session(client, adapter, cfg)
    agent = server.sessions[summary.session_id]["body"]["agent"]
    assert agent["harness_version"] == f"harness-{HARNESS_VERSION}-nosound-frames-codex"
    plain = zs.ZeroShotSettings(send_audio=False)
    wrapped = zs.ZeroShotSettings(send_audio=False, wrapper="codex")
    assert zs.system_prompt(REFERENCE_RULES, wrapped) == zs.system_prompt(
        REFERENCE_RULES, plain
    )
    assert zs.harness_fingerprint(wrapped) != zs.harness_fingerprint(plain)


def test_lessons_text_is_capped_and_empty_lessons_say_so(rules):
    on = zs.ZeroShotSettings(lessons=True)
    assert zs.system_prompt(rules, on, "").endswith(
        "Lessons\n- Notes you wrote "
        "after your earlier matches of this game. Use them as you judge best.\n"
        "(none yet)"
    )
    long = "é" * zs.LESSONS_MAX_BYTES  # 2 bytes each: cut at a character boundary
    tail = zs.system_prompt(rules, on, long).rsplit("\n", 1)[1]
    assert tail == "é" * (zs.LESSONS_MAX_BYTES // 2)
    # Without the setting the text is never shown, and the default prompt is unchanged.
    off = zs.ZeroShotSettings()
    assert zs.system_prompt(rules, off, "secret") == zs.system_prompt(rules, off)
    assert "Lessons" not in zs.system_prompt(rules, off)


def test_lessons_need_the_paused_zero_shot_harness(client, tmp_path):
    adapter = ScriptedAdapter(lambda inp, i: {})
    for change in ({"style": "json"}, {"setting": Setting.realtime}):
        cfg = HarnessConfig(label="x", lessons_path=tmp_path / "l.md", **change)
        with pytest.raises(ValueError, match="lessons"):
            run_session(client, adapter, cfg)


def test_an_unreadable_lessons_file_fails_before_a_game_starts(
    client, server, tmp_path
):
    adapter = ScriptedAdapter(lambda inp, i: {})
    cfg = HarnessConfig(label="x", lessons_path=tmp_path / "missing.md")
    with pytest.raises(FileNotFoundError):
        run_session(client, adapter, cfg)
    assert server.sessions == {}
