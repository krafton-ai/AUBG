"""The local session trace contract, including the adapter reader boundary."""

import json
from hashlib import sha256

import pytest
from pydantic import ValidationError

from aubg.adapters.agent_trace import AgentTrace, CodexReader
from aubg.adapters.base import ConverseInput, ToolResult, ToolResultsTurn
from aubg.adapters.scripted import ScriptedAdapter
from aubg.harness.trace import HarnessTrace
from aubg.trace import TraceRow, redact_trace

BASE = {
    "schema": "aubg-trace/1",
    "session_id": "sess-1",
    "track_id": "track1",
    "seq": 1,
    "t_utc": "2026-12-15T00:00:00Z",
    "t_mono_ms": 10,
    "stream": "harness",
    "kind": "start",
}


@pytest.mark.parametrize(
    ("key", "bad"),
    [
        ("schema", "aubg-trace/0"),
        ("session_id", "../other"),
        ("track_id", "t1"),
        ("seq", 0),
        ("seq", True),
        ("t_utc", "2026-12-15T12:00:00+01:00"),
        ("t_utc", "now"),
        ("t_mono_ms", -1),
        ("stream", "internal"),
        ("kind", "raw"),
        ("obs_ref", "not-digits"),
        ("frame_tick", -1),
        ("act_id", "a/b"),
        ("image_sha256", "f" * 63),
        ("audio_sha256", "z" * 64),
        ("bytes", b"data"),
        ("text", "z" * 4001),
        ("tool", 1),
        ("arguments", 1),
        ("arguments", {"nested": ["z" * 4001]}),
        ("chunk", [{"other": 1}]),
        ("timing", {"model_s": "one"}),
        ("tokens", {"input_tokens": -1}),
        ("dropped", [1]),
        ("output", "data"),
    ],
)
def test_invalid_field(key, bad):
    row = BASE.copy()
    if key == "frame_tick":
        row["track_id"] = "track2"
    if key in ("image_sha256", "audio_sha256", "bytes"):
        row.update(stream="model_input", kind="observation", bytes=4)
        row["audio_sha256" if key == "audio_sha256" else "image_sha256"] = "a" * 64
    TraceRow.model_validate(row)
    with pytest.raises(ValidationError):
        TraceRow.model_validate({**row, key: bad})


@pytest.mark.parametrize("key", BASE)
def test_envelope_is_required(key):
    with pytest.raises(ValidationError):
        TraceRow.model_validate({k: v for k, v in BASE.items() if k != key})


def test_trace_redaction_order():
    secret_mail = "sk" + "-" + "a" * 18 + "@example.org"
    text = "x" * (4999 - len(secret_mail)) + " " + secret_mail
    args = {
        "contact": ["name@example.org " + "z" * 5000, text],
        "phone": "212-555-0199",
        "api_key": "unmarked",
    }
    row = redact_trace({"tool": "name@example.org", "text": text, "arguments": args})
    assert "text" not in row and row["tool"] == "[email]"
    assert row["dropped"] == ["text", "arguments.contact[1]", "arguments.api_key"]
    assert row["arguments"] == {
        "contact": ["[email] " + "z" * 3992],
        "phone": "[phone]",
    }
    assert args["contact"][1] == text
    assert redact_trace({"text": "x" * 3997 + " a@b.org"})["text"].endswith(" [e")


def test_secret_argument_names_never_escape_through_paths():
    secret = "agk_" + "a" * 20 + "_key"
    row = redact_trace({"arguments": {"service_KEYS": "value", secret: "value"}})
    assert row == {
        "arguments": {},
        "dropped": ["arguments.service_KEYS", "arguments.<redacted>"],
    }


def test_only_tool_inputs_reach_the_trace(trace_dir, trace_lines):
    for _ in range(2):
        writer = AgentTrace(
            adapter="codex", model="test", effort=None, reader=CodexReader()
        )
        writer.bind("sess-1", track_id="track1")
        for item in [
            {
                "type": "commandExecution",
                "command": "ls",
                "stdout": "private",
                "aggregatedOutput": "private",
                "stderr": "private",
            },
            {"type": "fileChange", "changes": [{"path": "f", "diff": "private"}]},
        ]:
            writer.observe({"method": "item/completed", "params": {"item": item}})
        writer.close()
    rows = trace_lines()
    assert [r["seq"] for r in rows] == list(range(1, 9))
    assert [r["tool"] for r in rows if "tool" in r] == [
        "commandExecution",
        "fileChange",
    ] * 2
    assert "private" not in json.dumps(rows)
    assert (trace_dir / "sess-1.jsonl").stat().st_mode & 0o777 == 0o600


def test_file_audio_is_hashed_only_at_the_model_boundary(trace_lines):
    trace = HarnessTrace(ScriptedAdapter(), True)
    trace.writer.bind("sess-1", track_id="track1")
    trace.sound_file(b"audio data", "sound/a.wav")
    trace.request(
        ConverseInput(
            "system",
            [],
            [
                ToolResultsTurn(
                    [
                        ToolResult("1", "act", "Sound file: sound/a.wav."),
                        ToolResult("2", "shell", "private"),
                    ]
                )
            ],
        ),
        obs_ref="000001",
    )
    trace.sound_file(b"never shown", "sound/b.wav")
    trace.writer.close()
    rows = trace_lines()
    assert [r["audio_sha256"] for r in rows if "audio_sha256" in r] == [
        sha256(b"audio data").hexdigest()
    ]
    assert "private" not in json.dumps(rows)


def test_each_result_traces_the_sound_file_it_names(trace_lines):
    # Two act results in one turn, each naming its own sound file, reach one
    # call.
    trace = HarnessTrace(ScriptedAdapter(), True)
    trace.writer.bind("sess-1", track_id="track2")
    trace.sound_file(b"first sound", "sound/realtime-1-5.wav")
    trace.sound_file(b"second sound", "sound/realtime-6-9.wav")
    trace.request(
        ConverseInput(
            "system",
            [],
            [
                ToolResultsTurn(
                    [
                        ToolResult("1", "act", "Sound file: sound/realtime-1-5.wav."),
                        ToolResult("2", "act", "Sound file: sound/realtime-6-9.wav."),
                    ]
                )
            ],
        ),
        frame_tick=9,
    )
    trace.writer.close()
    rows = trace_lines()
    assert [r["kind"] for r in rows if r["stream"] == "model_input"] == [
        "prompt",
        "prompt",
        "observation",
        "prompt",
        "observation",
    ]
    assert [r["audio_sha256"] for r in rows if "audio_sha256" in r] == [
        sha256(b"first sound").hexdigest(),
        sha256(b"second sound").hexdigest(),
    ]


def test_resume_never_mixes_formats_or_appends_to_a_torn_line(trace_dir):
    path = trace_dir / "sess-1.jsonl"
    for before in (b'{"kind":"start"}\n', json.dumps(BASE).encode()):
        path.write_bytes(before)
        writer = AgentTrace(
            adapter="codex", model="test", effort=None, reader=CodexReader()
        )
        writer.bind("sess-1", track_id="track1")
        writer.close()
        assert path.read_bytes() == before


def test_trace_disabled_for_non_cli_game(client, tmp_path, trace_dir):
    from aubg.harness import HarnessConfig, run_session

    run_session(
        client,
        ScriptedAdapter(),
        HarnessConfig(label="test", runs_root=tmp_path, trace=False),
    )
    assert not list(trace_dir.iterdir())


def test_a_label_before_a_credential_in_a_key_is_still_redacted():
    # The first match ("i_key") is a label; the credential after it is not.
    secret = "api_key:" + "sk-" + "a" * 20
    row = redact_trace({"arguments": {secret: "value", "api_key": "value"}})
    assert row == {
        "arguments": {},
        "dropped": ["arguments.<redacted>", "arguments.api_key"],
    }


@pytest.mark.parametrize("track_id", ["track1", None])
def test_held_records_keep_the_time_they_arrived(trace_lines, track_id):
    now = [1_000_000.0]
    writer = AgentTrace(
        adapter="codex",
        model="test",
        effort=None,
        reader=CodexReader(),
        clock=lambda: now[0],
    )
    item = {"type": "commandExecution", "command": "ls"}
    writer.observe({"method": "item/completed", "params": {"item": item}})
    now[0] += 60
    writer.bind("sess-1", track_id=track_id)
    writer.close()
    rows = trace_lines()
    stamp = "t_utc" if track_id else "t"
    times = {r["kind"]: r[stamp] for r in rows}
    assert times["tool_call"].startswith("1970-01-12T13:46:40")
    assert times["start"].startswith("1970-01-12T13:47:40")
    if track_id:
        mono = {r["kind"]: r["t_mono_ms"] for r in rows}
        assert mono["tool_call"] <= mono["start"]


def test_held_rows_keep_their_monotonic_time(trace_lines, monkeypatch):
    from aubg.adapters import agent_trace

    mono = [5_000_000_000]
    monkeypatch.setattr(agent_trace.time, "monotonic_ns", lambda: mono[0])
    writer = AgentTrace(
        adapter="codex", model="test", effort=None, reader=CodexReader()
    )
    item = {"type": "commandExecution", "command": "ls"}
    writer.observe({"method": "item/completed", "params": {"item": item}})
    mono[0] += 60_000_000_000
    writer.bind("sess-1", track_id="track1")
    writer.close()
    got = {r["kind"]: r["t_mono_ms"] for r in trace_lines()}
    assert got["tool_call"] == 5_000 and got["start"] == 65_000


@pytest.mark.parametrize(
    ("row", "kind"),
    [
        # Paused rows: their events are traced where they happen.
        ({"obs_id": "000001", "error": "bad_act", "detail": "no"}, None),
        ({"obs_id": "000001", "step": 1, "reasoning": "r", "chunk": []}, None),
        # The tool harness's failed call and miss.
        ({"obs_id": "000001", "model_error": "unavailable"}, "failed_call"),
        ({"obs_id": "000001", "missed": True, "rounds": 0}, "no_act"),
        # Real-time rows: each type row is its event's only source.
        (
            {
                "type": "act",
                "act_id": "a1",
                "seen_tick": 3,
                "reasoning": "r",
                "chunk": [{}],
            },
            "act",
        ),
        ({"type": "ack", "act_id": "a1"}, "ack"),
        ({"type": "refused", "act_id": "a1", "detail": "late"}, "refusal"),
        ({"type": "failed_call", "seen_tick": 3}, "failed_call"),
        ({"type": "no_act", "seen_tick": 3, "refused": "bad_chunk"}, "refusal"),
        ({"type": "no_act", "seen_tick": 3, "rounds": 2, "expired": True}, "no_act"),
        ({"type": "no_act", "seen_tick": 3, "refused_out": 3}, "no_act"),
        ({"type": "audio_window", "first_tick": 1, "last_tick": 2}, None),
    ],
)
def test_each_row_traces_at_most_its_one_event(tmp_path, trace_lines, row, kind):
    from aubg.harness.trace import SessionStore

    trace = HarnessTrace(ScriptedAdapter(), True)
    trace.writer.bind("sess-1", track_id="track2" if "type" in row else "track1")
    SessionStore("sess-1", tmp_path, trace).log_act(row)
    assert trace.writer.on
    trace.writer.close()
    kinds = [r["kind"] for r in trace_lines()]
    assert kinds == ["start", *([kind] if kind else []), "end"]


@pytest.mark.parametrize("on", [True, False])
def test_a_failed_trace_step_never_stops_the_game(tmp_path, trace_dir, on, capsys):
    from aubg.harness.trace import SessionStore

    trace = HarnessTrace(ScriptedAdapter(), on)
    trace.writer.bind("sess-1", track_id="track1")
    store = SessionStore("sess-1", tmp_path, trace)
    # Rows the trace mapping does not expect: an act without its reasoning and
    # usage the model cannot read. The compatibility rows are still written.
    store.log_act({"type": "act", "seen_tick": 3})
    store.log_usage({"obs_id": "000001", "input_tokens": "many"})
    assert len(store.read_jsonl("acts.jsonl")) == 1
    assert len(store.read_jsonl("usage.jsonl")) == 1
    assert trace.writer.on is False
    assert ("agent trace off" in capsys.readouterr().err) is on
