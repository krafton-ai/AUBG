"""The agent CLIs' per-game trace (``~/.cache/aubg/traces/<session_id>.jsonl``).

Whole games through the fake Codex, Claude Code and Antigravity programs are in
each adapter's test file. The ``trace_dir`` fixture (conftest) points the trace
folder at a test folder.
"""

from __future__ import annotations

import gzip
import json
import os
import stat
from pathlib import Path

import pytest

from aubg.adapters import AdapterError, agent_trace
from aubg.adapters.agent_trace import (
    AgentTrace,
    AntigravityReader,
    ClaudeCodeReader,
    CodexReader,
    TraceReader,
    copy_session_log,
    keep_log_enabled,
    prune,
    screen,
)
from aubg.cli import main

CHUNK = {"chunk": [{"keys": ["w"], "repeat": 20}]}

#: Credential-shaped values a trace must never hold (all fake, and put together
#: here so this file itself holds no key shape).
FILLER = "ABCDEFGHIJKLMNOPQRSTUVWX"
SECRETS = {
    "cloud key id": "AK" + "IA" + FILLER[:16],
    "session key id": "AS" + "IA" + FILLER[:16],
    "model key": "sk" + "-proj-" + FILLER.lower(),
    "gateway key": "gk" + "-live-" + FILLER.lower(),
    "participant key": "ag" + "k_" + FILLER.lower(),
    "claim token": "ac" + "l_" + FILLER.lower(),
    "bearer": "Authorization: Bearer abc.def.ghi",
    "token name": "export GITHUB_TOKEN=abc",
    "key name": "echo $AUBG_API_KEY",
    "password": "mysql --password hunter2",
    "login file": "cat ~/.codex/auth.json",
    "google key": "AI" + "za" + FILLER + FILLER[:12],
    "refresh token": "1" + "//0" + FILLER.lower(),
    "basic auth": "Authorization: Basic " + FILLER,
    "auth header": "curl -H 'authorization: x' https://example.com",
    "cookie header": "curl -H 'Cookie: sid=abc' https://example.com",
    "password in url": "git clone https://me:" + "pw@example.com/r.git",
    "curl user": "curl -u me:" + "pw https://example.com",
}


def _lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text("utf-8").splitlines()]


# ------------------------------------------------------------------ screening


@pytest.mark.parametrize("what", sorted(SECRETS))
def test_a_value_shaped_like_a_credential_is_dropped(what):
    dropped: list[str] = []
    out = screen(
        {"name": "shell", "arguments": {"command": SECRETS[what], "cwd": "/w"}},
        "",
        dropped,
    )
    assert out == {"name": "shell", "arguments": {"cwd": "/w"}}
    assert dropped == ["arguments.command"]


def test_a_field_named_like_a_credential_is_dropped_whatever_it_holds():
    dropped: list[str] = []
    out = screen(
        {
            "api_key": "x",
            "refresh_token": "y",
            "Authorization": "z",
            "cookie": "c",
            "password": "p",
            "keys": ["w"],
            "chunk": [{"keys": ["LeftShift", "w"], "repeat": 5}],
        },
        "args",
        dropped,
    )
    assert out == {"keys": ["w"], "chunk": [{"keys": ["LeftShift", "w"], "repeat": 5}]}
    assert sorted(dropped) == [
        "args.Authorization",
        "args.api_key",
        "args.cookie",
        "args.password",
        "args.refresh_token",
    ]


@pytest.mark.parametrize(
    "text",
    [
        "Basic strategy: loot first, then fight.",
        "The bearer of bad news.",
        "Press w and LeftShift to sprint.",
        "https://example.com/page?q=1",
    ],
)
def test_ordinary_text_is_kept(text):
    dropped: list[str] = []
    assert screen({"text": text}, "", dropped) == {"text": text}
    assert dropped == []


def test_a_key_shaped_like_a_credential_is_not_named_in_dropped():
    dropped: list[str] = []
    key = "gh" + "p_" + FILLER
    assert screen({"args": {key: 1, "ok": 2}}, "", dropped) == {"args": {"ok": 2}}
    assert dropped == ["args.<redacted>"]


def test_long_text_and_long_lists_are_cut():
    dropped: list[str] = []
    out = screen(
        {"text": "a" * (agent_trace.MAX_TEXT + 5), "items": list(range(400))},
        "",
        dropped,
    )
    assert out["text"].endswith("...[5 more characters]")
    assert len(out["items"]) == agent_trace.MAX_ITEMS + 1
    assert dropped == []


# ---------------------------------------------------------------- the file


class _Echo(TraceReader):
    def __call__(self, msg):
        return [msg]

    def flush(self):
        return [{"kind": "message", "text": "held"}]


def test_records_wait_for_the_session_then_go_to_its_private_file(tmp_path):
    root = tmp_path / "traces"
    tr = AgentTrace(
        adapter="codex",
        model="m",
        effort="low",
        reader=_Echo(),
        root=root,
        clock=lambda: 0.0,
    )
    tr.observe({"kind": "message", "text": "before the game was named"})
    assert not root.exists()
    tr.bind("sess-1", "harness-6-x")
    tr.observe({"kind": "tool_call", "name": "shell", "arguments": {"c": "ls"}})
    tr.close()
    path = root / "sess-1.jsonl"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    lines = _lines(path)
    assert [r["kind"] for r in lines] == ["start", "message", "tool_call", "message"]
    assert lines[0] == {
        "t": "1970-01-01T00:00:00.000+00:00",
        "kind": "start",
        "session_id": "sess-1",
        "adapter": "codex",
        "model": "m",
        "effort": "low",
        "harness_version": "harness-6-x",
        "client_version": agent_trace.__version__,
    }
    assert lines[-1]["text"] == "held"


def test_a_resumed_game_appends_to_its_file(trace_dir):
    for _ in range(2):
        tr = AgentTrace(adapter="codex", model="m", effort=None, reader=_Echo())
        tr.bind("s1")
        tr.close()
    assert [r["kind"] for r in _lines(trace_dir / "s1.jsonl")] == [
        "start",
        "message",
    ] * 2


@pytest.mark.parametrize("value", ["off", "OFF", "0", "false", "no"])
def test_aubg_trace_off_turns_it_off(trace_dir, monkeypatch, value):
    monkeypatch.setenv("AUBG_TRACE", value)
    tr = AgentTrace(adapter="codex", model="m", effort=None, reader=_Echo())
    tr.bind("s1")
    tr.observe({"kind": "message", "text": "x"})
    tr.close()
    assert not tr.on and list(trace_dir.iterdir()) == []


def test_the_flag_wins_over_the_environment(trace_dir, monkeypatch):
    monkeypatch.setenv("AUBG_TRACE", "off")
    assert AgentTrace(adapter="a", model="m", effort=None, reader=_Echo(), on=True).on
    monkeypatch.setenv("AUBG_TRACE", "on")
    assert not AgentTrace(
        adapter="a", model="m", effort=None, reader=_Echo(), on=False
    ).on


def test_a_trace_that_cannot_be_written_never_stops_the_game(tmp_path, capsys):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("")
    tr = AgentTrace(
        adapter="codex", model="m", effort=None, reader=_Echo(), root=blocker / "t"
    )
    tr.bind("s1")
    tr.observe({"kind": "message", "text": "x"})
    tr.close()
    assert not tr.on
    assert "agent trace off for this game" in capsys.readouterr().err


class _Boom(TraceReader):
    def __call__(self, msg):
        raise RuntimeError("cannot read this")


def test_nothing_the_trace_does_reaches_the_game(trace_dir, capsys):
    # A reader that fails, and text with half an emoji (a lone surrogate,
    # which cannot be encoded as UTF-8): neither raises into the adapter.
    boom = AgentTrace(adapter="codex", model="m", effort=None, reader=_Boom())
    boom.bind("s1")
    boom.observe({"kind": "message"})
    assert not boom.on and "cannot read this" in capsys.readouterr().err
    tr = AgentTrace(adapter="codex", model="m", effort=None, reader=_Echo())
    tr.observe({"kind": "message", "text": "half \ud83d"})
    tr.bind("s2")
    tr.observe({"kind": "message", "text": "and \ud83d again"})
    tr.close()
    assert [r.get("text") for r in _lines(trace_dir / "s2.jsonl")] == [
        None,
        "half \ud83d",
        "and \ud83d again",
        "held",
    ]


def test_a_session_id_the_run_folder_refuses_turns_the_trace_off(trace_dir, capsys):
    tr = AgentTrace(adapter="codex", model="m", effort=None, reader=_Echo())
    tr.bind("../escape")
    tr.observe({"kind": "message", "text": "x"})
    tr.close()
    assert not tr.on and list(trace_dir.iterdir()) == []
    assert "bad session id" in capsys.readouterr().err


def test_nothing_is_traced_after_close(trace_dir):
    tr = AgentTrace(adapter="codex", model="m", effort=None, reader=_Echo())
    tr.bind("s1")
    tr.close()
    tr.observe({"kind": "message", "text": "late"})
    assert [r["kind"] for r in _lines(trace_dir / "s1.jsonl")] == ["start", "message"]


def test_login_values_are_long_strings_that_are_not_dates(tmp_path):
    login = tmp_path / "login.json"
    login.write_text(
        json.dumps(
            {
                "token": {"access_token": "a" * 20, "token_type": "Bearer"},
                "expiry": "2026-12-02T10:00:00.5+09:00",
                "auth_method": "consumer",
                "scopes": ["user:inference", "x" * 16],
            }
        )
    )
    assert agent_trace.login_values(login) == {"a" * 20, "x" * 16}
    (tmp_path / "plain").write_text("  " + "z" * 30 + "\n")
    assert agent_trace.login_values(tmp_path / "plain") == {"z" * 30}
    assert agent_trace.login_values(tmp_path / "missing") == frozenset()


def test_a_refreshed_login_is_screened_too(trace_dir):
    login = trace_dir.parent / "login.json"
    login.write_text(json.dumps({"refresh": "first-" + "1" * 12}))
    tr = AgentTrace(
        adapter="codex", model="m", effort=None, reader=_Echo(), login_files=[login]
    )
    tr.bind("s1")
    login.write_text(json.dumps({"refresh": "second-" + "2" * 12}))
    os.utime(login, (1, 1))  # a new modification time, whatever the clock
    tr.observe({"kind": "message", "text": "echo second-" + "2" * 12})
    tr.observe({"kind": "message", "text": "the first-" + "1" * 12})
    tr.close()
    lines = _lines(trace_dir / "s1.jsonl")
    assert [r.get("text") for r in lines] == [
        None,
        None,
        "the first-" + "1" * 12,
        "held",
    ]
    assert lines[1]["dropped"] == ["text"]


def test_the_participant_key_is_never_written(trace_dir, monkeypatch):
    monkeypatch.setenv("AUBG_API_KEY", "plain-key-value-123")
    tr = AgentTrace(adapter="codex", model="m", effort=None, reader=_Echo())
    tr.bind("s1")
    tr.observe({"kind": "message", "text": "it is plain-key-value-123"})
    tr.close()
    assert "plain-key-value-123" not in (trace_dir / "s1.jsonl").read_text()


@pytest.mark.parametrize("secret", ["served-model-credential", "secret7"])
def test_model_key_is_screened_in_trace_and_kept_session(tmp_path, trace_dir, secret):
    home = _home_with_logs(tmp_path)
    (home / "projects/w/a.jsonl").write_text(json.dumps({"text": secret}))
    tr = AgentTrace(
        adapter="codex",
        model="m",
        effort=None,
        reader=_Echo(),
        keep_log=True,
        redact=[secret],
    )
    tr.bind("s1")
    tr.observe({"kind": "message", "text": f"provider echoed {secret}"})
    tr.close()
    tr.keep_harness_log(home, ["projects/**/*.jsonl"])
    assert secret not in (trace_dir / "s1.jsonl").read_text()
    kept = trace_dir / "s1/harness/projects/w/a.jsonl.gz"
    assert json.loads(gzip.decompress(kept.read_bytes())) == {"text": "<redacted>"}


def test_a_linked_trace_folder_is_neither_written_nor_pruned(tmp_path, capsys):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    old = elsewhere / "keep.jsonl"
    old.write_text("{}\n")
    os.utime(old, (0, 0))
    link = tmp_path / "traces"
    link.symlink_to(elsewhere)
    assert prune(link) == 0 and old.exists()
    tr = AgentTrace(adapter="codex", model="m", effort=None, reader=_Echo(), root=link)
    tr.bind("s1")
    tr.close()
    assert sorted(p.name for p in elsewhere.iterdir()) == ["keep.jsonl"]
    assert "is a link" in capsys.readouterr().err


def test_traces_older_than_30_days_are_pruned(trace_dir):
    now = 1_800_000_000.0
    old, new, other = (trace_dir / n for n in ("old.jsonl", "new.jsonl", "notes.txt"))
    for f in (old, new, other):
        f.write_text("{}\n")
    os.utime(old, (now - 31 * 86400, now - 31 * 86400))
    os.utime(new, (now - 29 * 86400, now - 29 * 86400))
    os.utime(other, (now - 90 * 86400, now - 90 * 86400))
    assert prune(now=now) == 1
    assert sorted(p.name for p in trace_dir.iterdir()) == ["new.jsonl", "notes.txt"]
    assert prune(trace_dir / "missing") == 0


# ---------------------------------------------------------------- readers


def test_codex_items_become_calls_searches_and_text():
    r = CodexReader()
    msgs = [
        {"method": "item/completed", "params": {"item": {"type": "reasoning"}}},
        {
            "method": "item/completed",
            "params": {
                "item": {
                    "type": "webSearch",
                    "id": "ws-1",
                    "query": "pubg sanhok loot spots",
                    "action": {"type": "search", "query": "pubg sanhok loot spots"},
                    "results": [{"title": "Sanhok guide", "url": "https://e.x/a"}],
                }
            },
        },
        {
            "method": "item/completed",
            "params": {
                "item": {
                    "type": "commandExecution",
                    "id": "c-1",
                    "command": "ls sound",
                    "cwd": "/w",
                    "exitCode": 0,
                    "aggregatedOutput": "0-19.wav",
                    "status": "completed",
                }
            },
        },
        {
            "method": "item/completed",
            "params": {
                "item": {
                    "type": "fileChange",
                    "id": "f-1",
                    "changes": [{"path": "/w/n.md", "kind": "add", "diff": "+x"}],
                }
            },
        },
        {
            "id": 7,
            "method": "item/tool/call",
            "params": {"callId": "c", "tool": "act", "arguments": CHUNK},
        },
        {
            "method": "item/completed",
            "params": {"item": {"type": "dynamicToolCall", "tool": "act"}},
        },
        {
            "method": "item/completed",
            "params": {"item": {"type": "agentMessage", "text": "Moving north."}},
        },
    ]
    out = [rec for m in msgs for rec in r(m)]
    assert out == [
        {
            "kind": "web_search",
            "query": "pubg sanhok loot spots",
            "action": {"type": "search", "query": "pubg sanhok loot spots"},
            "results": [{"url": "https://e.x/a", "title": "Sanhok guide"}],
        },
        {
            "kind": "tool_call",
            "source": "agent",
            "name": "commandExecution",
            "arguments": {"command": "ls sound", "cwd": "/w", "exitCode": 0},
        },
        {
            "kind": "tool_call",
            "source": "agent",
            "name": "fileChange",
            "arguments": {"changes": [{"path": "/w/n.md", "kind": "add"}]},
        },
        {"kind": "tool_call", "source": "harness", "name": "act", "arguments": CHUNK},
        {"kind": "message", "text": "Moving north."},
    ]


def test_claude_code_web_searches_carry_their_query_and_result_links():
    r = ClaudeCodeReader("mcp__aubg__")
    use = {
        "type": "assistant",
        "message": {
            "id": "m1",
            "content": [
                {"type": "text", "text": "Let me check."},
                {
                    "type": "tool_use",
                    "id": "tu-1",
                    "name": "WebSearch",
                    "input": {"query": "pubg red zone"},
                },
                {
                    "type": "tool_use",
                    "id": "tu-2",
                    "name": "Bash",
                    "input": {"command": "ls"},
                },
                {
                    "type": "tool_use",
                    "id": "tu-3",
                    "name": "mcp__aubg__act",
                    "input": CHUNK,
                },
            ],
        },
    }
    result = {
        "type": "user",
        "message": {
            "content": [{"type": "tool_result", "tool_use_id": "tu-1", "content": "…"}]
        },
        "tool_use_result": {
            "query": "pubg red zone",
            "results": [
                {
                    "tool_use_id": "x",
                    "content": [{"title": "Red zone", "url": "https://e.x/r"}],
                }
            ],
        },
    }
    assert r(use) + r(result) == [
        {"kind": "message", "text": "Let me check."},
        {"kind": "web_search", "call_id": "tu-1", "query": "pubg red zone"},
        {
            "kind": "tool_call",
            "source": "agent",
            "name": "Bash",
            "arguments": {"command": "ls"},
        },
        {"kind": "tool_call", "source": "harness", "name": "act", "arguments": CHUNK},
        {
            "kind": "web_search_result",
            "call_id": "tu-1",
            "query": "pubg red zone",
            "results": [{"url": "https://e.x/r", "title": "Red zone"}],
        },
    ]


def test_claude_code_server_side_searches_carry_their_query():
    r = ClaudeCodeReader("mcp__aubg__")
    blocks = [
        {"type": "server_tool_use", "id": "st-1", "name": "web_search",
         "input": {"query": "pubg vehicles"}},
        {"type": "web_search_tool_result", "tool_use_id": "st-1",
         "content": [{"type": "web_search_result", "title": "Cars",
                      "url": "https://example.com/v"}]},
    ]  # fmt: skip
    out = r({"type": "assistant", "message": {"content": blocks}})
    assert out == [
        {"kind": "web_search", "call_id": "st-1", "query": "pubg vehicles"},
        {
            "kind": "web_search_result",
            "call_id": "st-1",
            "query": "pubg vehicles",
            "results": [{"url": "https://example.com/v", "title": "Cars"}],
        },
    ]


def _update(**u):
    return {"method": "session/update", "params": {"update": u}}


def test_antigravity_text_parts_are_joined_and_searches_kept():
    r = AntigravityReader("mcp_aubg_")
    msgs = [
        _update(sessionUpdate="agent_message_chunk", content={"text": "Head "}),
        _update(sessionUpdate="agent_message_chunk", content={"text": "east."}),
        _update(
            sessionUpdate="tool_call",
            toolCallId="tc-1",
            name="search_web",
            rawInput={"query": "best drop"},
        ),
        _update(
            sessionUpdate="tool_call_update",
            toolCallId="tc-1",
            status="completed",
            content=[
                {"type": "resource_link", "uri": "https://e.x/d", "name": "Drops"}
            ],
        ),
        _update(
            sessionUpdate="tool_call",
            toolCallId="tc-2",
            name="mcp_aubg_act",
            rawInput=CHUNK,
        ),  # fmt: skip
        _update(sessionUpdate="agent_message_chunk", content={"text": "Done."}),
    ]
    out = [rec for m in msgs for rec in r(m)] + r.flush()
    assert out == [
        {"kind": "message", "text": "Head east."},
        {"kind": "web_search", "call_id": "tc-1", "query": "best drop"},
        {
            "kind": "web_search_result",
            "call_id": "tc-1",
            "query": "best drop",
            "results": [{"url": "https://e.x/d", "title": "Drops"}],
        },
        {"kind": "tool_call", "source": "harness", "name": "act", "arguments": CHUNK},
        {"kind": "message", "text": "Done."},
    ]


def test_antigravity_mcp_calls_named_by_their_title_are_harness_calls():
    # agy 1.5.26 names an MCP tool call call_mcp_tool, titled "MCP Tool <tool>".
    # Only a title naming a tool of the game's own list is a harness call, the
    # same rule the adapter's permission gate uses.
    r = AntigravityReader("mcp_aubg_", lambda: {"act"})
    msgs = [
        _update(
            sessionUpdate="tool_call",
            toolCallId="tc-1",
            name="call_mcp_tool",
            title="MCP Tool act",
            rawInput=CHUNK,
        ),
        _update(sessionUpdate="tool_call", toolCallId="tc-2", name="call_mcp_tool"),
        _update(
            sessionUpdate="tool_call",
            toolCallId="tc-3",
            name="call_mcp_tool",
            title="MCP Tool other",
        ),
        _update(
            sessionUpdate="tool_call",
            toolCallId="tc-4",
            name="call_mcp_tool",
            title="MCP Tool act ",
        ),
    ]
    out = [rec for m in msgs for rec in r(m)]
    agent = {"kind": "tool_call", "source": "agent", "name": "call_mcp_tool"}
    assert out == [
        {"kind": "tool_call", "source": "harness", "name": "act", "arguments": CHUNK},
        {**agent, "arguments": None},
        {**agent, "arguments": None},
        {**agent, "arguments": None},
    ]
    # Without the game's tool list, no title is taken.
    plain = AntigravityReader("mcp_aubg_")
    assert plain(msgs[0])[0]["source"] == "agent"


# ------------------------------------------------------------------ command


def test_play_passes_the_trace_switch_and_prunes_at_start(
    client, tmp_path, trace_dir, monkeypatch
):
    old = trace_dir / "old.jsonl"
    old.write_text("{}\n")
    os.utime(old, (0, 0))
    seen: list[dict] = []

    def fake_get_adapter(name, **kw):
        seen.append(kw)
        raise AdapterError("stop here")

    monkeypatch.setattr("aubg.adapters.get_adapter", fake_get_adapter)
    runs = [
        ("codex", "--no-trace"),
        ("codex", "--trace"),
        ("codex",),
        ("anthropic", "--no-trace"),
    ]
    for adapter, *flag in runs:
        with pytest.raises(SystemExit):
            main(
                ["--runs-dir", str(tmp_path), "play", "--adapter", adapter,
                 "--model", "m", *flag],
                client_factory=lambda args: client,
            )  # fmt: skip
    assert [kw.get("trace", "not given") for kw in seen] == [
        False,
        True,
        None,
        "not given",  # only the agent CLIs take it
    ]
    assert not old.exists()


# ------------------------------------------------------------ session log copy
def _home_with_logs(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / "projects" / "w").mkdir(parents=True)
    (home / "projects" / "w" / "a.jsonl").write_text('{"turn": 1}\n')
    (home / "projects" / "w" / "b.jsonl").write_text('{"turn": 2}\n')
    (home / "projects" / "w" / "notes.txt").write_text("not a log\n")
    return home


def test_keeping_the_session_log_is_off_unless_asked(monkeypatch):
    assert keep_log_enabled() is False
    monkeypatch.setenv(agent_trace.KEEP_LOG_ENV, "on")
    assert keep_log_enabled() is True
    assert keep_log_enabled(False) is False


def test_the_session_log_copy_takes_only_matching_files_with_a_manifest(tmp_path):
    home = _home_with_logs(tmp_path)
    dest = tmp_path / "kept"
    man = copy_session_log([(home, ["projects/**/*.jsonl"])], dest)
    assert sorted(k["path"] for k in man["kept"]) == [
        "projects/w/a.jsonl",
        "projects/w/b.jsonl",
    ]
    a = dest / "projects" / "w" / "a.jsonl.gz"
    assert gzip.decompress(a.read_bytes()) == b'{"turn": 1}\n'
    assert not list(dest.rglob("notes.txt*"))
    assert json.loads((dest / "kept.json").read_text())["bytes"] == man["bytes"]
    assert stat.S_IMODE(a.stat().st_mode) == 0o600


def test_the_session_log_copy_compresses_and_never_drops_a_big_file(tmp_path):
    home = _home_with_logs(tmp_path)
    big = b'{"output": "' + b"x" * 4_000_000 + b'"}\n'
    (home / "projects" / "w" / "a.jsonl").write_bytes(big)
    dest = tmp_path / "kept"
    man = copy_session_log([(home, ["projects/**/*.jsonl"])], dest)
    entry = next(k for k in man["kept"] if k["path"] == "projects/w/a.jsonl")
    assert entry["bytes"] == len(big) and entry["gz_bytes"] < len(big) // 100
    assert gzip.decompress((dest / "projects/w/a.jsonl.gz").read_bytes()) == big


def test_the_session_log_copy_never_takes_links_or_logins(
    tmp_path,
):
    home = _home_with_logs(tmp_path)
    secret = tmp_path / "secret.jsonl"
    secret.write_text("outside the game folder\n")
    (home / "projects" / "w" / "link.jsonl").symlink_to(secret)
    (home / "projects" / "linked").symlink_to(tmp_path, target_is_directory=True)
    (home / "projects" / "w" / "auth.json").write_text("{}")
    dest = tmp_path / "kept"
    man = copy_session_log(
        [(home, ["projects/**/*.jsonl", "projects/**/*.json"])], dest
    )
    why = {s["path"]: s["why"] for s in man["skipped"]}
    assert why["projects/w/link.jsonl"] == "link or not a regular file"
    assert why["projects/w/auth.json"] == "login file"
    assert sorted(k["path"] for k in man["kept"]) == [
        "projects/w/a.jsonl",
        "projects/w/b.jsonl",
    ]
    assert b"outside the game folder" not in b"".join(
        gzip.decompress(p.read_bytes()) for p in dest.rglob("*.gz")
    )


def test_this_games_login_values_are_redacted_in_the_copy(tmp_path):
    home = _home_with_logs(tmp_path)
    (home / "projects" / "w" / "a.jsonl").write_text('{"cat": "tok-0123456789"}\n')
    dest = tmp_path / "kept"
    copy_session_log(
        [(home, ["projects/**/*.jsonl"])],
        dest,
        redact={"tok-0123456789"},
    )
    assert gzip.decompress((dest / "projects/w/a.jsonl.gz").read_bytes()) == (
        b'{"cat": "<redacted>"}\n'
    )


def test_the_trace_keeps_the_log_under_its_session_only_when_on(
    tmp_path, trace_dir, capsys
):
    home = _home_with_logs(tmp_path)
    off = AgentTrace(adapter="t", model="m", effort=None, reader=CodexReader())
    off.bind("s-se-1")
    off.keep_harness_log(home, ["projects/**/*.jsonl"])
    assert not (trace_dir / "s-se-1").exists()

    on = AgentTrace(
        adapter="t", model="m", effort=None, reader=CodexReader(), keep_log=True
    )
    on.keep_harness_log(home, ["projects/**/*.jsonl"])  # no session yet: nothing
    assert not any(trace_dir.iterdir()) or not (trace_dir / "s-se-2").exists()
    on.bind("s-se-2")
    on.close()
    on.keep_harness_log(home, ["projects/**/*.jsonl"])
    kept = trace_dir / "s-se-2" / "harness"
    assert (kept / "projects" / "w" / "a.jsonl.gz").exists()
    assert (kept / "kept.json").exists()
    assert stat.S_IMODE((trace_dir / "s-se-2").stat().st_mode) == 0o700
    # The client never prunes a kept game's folder or its trace.
    (trace_dir / "s-se-2.jsonl").write_text("{}\n")
    (trace_dir / "s-se-old.jsonl").write_text("{}\n")
    prune(trace_dir, keep_days=0, now=10**12)
    assert (kept / "kept.json").exists()
    assert (trace_dir / "s-se-2.jsonl").exists()
    assert not (trace_dir / "s-se-old.jsonl").exists()
    assert capsys.readouterr().err == ""


def test_a_session_log_that_cannot_be_kept_never_stops_the_game(
    tmp_path, trace_dir, capsys
):
    home = _home_with_logs(tmp_path)
    (trace_dir / "s-se-3").symlink_to(tmp_path, target_is_directory=True)
    tr = AgentTrace(
        adapter="t", model="m", effort=None, reader=CodexReader(), keep_log=True
    )
    tr.bind("s-se-3")
    tr.keep_harness_log(home, ["projects/**/*.jsonl"])
    assert "agent session log not kept" in capsys.readouterr().err
    assert not (tmp_path / "harness").exists()


def test_the_message_log_waits_in_a_private_pending_folder_then_moves_under_the_session(
    tmp_path, trace_dir
):
    off = AgentTrace(adapter="t", model="m", effort=None, reader=CodexReader())
    assert off.message_log_path(hidden=True) is None
    tr = AgentTrace(
        adapter="t", model="m", effort=None, reader=CodexReader(), keep_log=True
    )
    path = tr.message_log_path(hidden=True)
    assert (
        path is not None and path.parent.parent == trace_dir / agent_trace.PENDING_DIR
    )
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    path.write_text('12:00:00 < {"method": "turn/started"}\n')
    tr.bind("s-se-4")
    tr.keep_harness_log(tmp_path / "gone")  # the game folder may hold nothing
    kept = trace_dir / "s-se-4" / "harness" / f"{agent_trace.MESSAGE_LOG}.gz"
    assert b"turn/started" in gzip.decompress(kept.read_bytes())
    manifest = json.loads((kept.parent / "kept.json").read_text())
    assert manifest["message_log"] == "kept"
    assert not path.parent.exists()


def test_a_resumed_game_adds_its_part_to_the_kept_session(tmp_path, trace_dir):
    for text in ("first part", "second part"):
        tr = AgentTrace(
            adapter="t", model="m", effort=None, reader=CodexReader(), keep_log=True
        )
        path = tr.message_log_path(hidden=True)
        assert path is not None
        path.write_text(f"{text}\n")
        tr.bind("s-se-5")
        tr.keep_harness_log(tmp_path / "gone")
    harness = trace_dir / "s-se-5" / "harness"
    log = gzip.decompress((harness / f"{agent_trace.MESSAGE_LOG}.gz").read_bytes())
    assert log == b"first part\nsecond part\n"
    manifest = json.loads((harness / "kept.json").read_text())
    assert manifest["parts"] == 2 and manifest["message_log"] == "kept"
    assert [k["path"] for k in manifest["kept"]] == [agent_trace.MESSAGE_LOG] * 2


def test_an_earlier_part_without_its_message_log_stays_named(tmp_path, trace_dir):
    first = AgentTrace(
        adapter="t", model="m", effort=None, reader=CodexReader(), keep_log=True
    )
    assert first.message_log_path(hidden=False) is None
    first.bind("s-se-6")
    first.keep_harness_log(tmp_path)
    second = AgentTrace(
        adapter="t", model="m", effort=None, reader=CodexReader(), keep_log=True
    )
    path = second.message_log_path(hidden=True)
    assert path is not None
    path.write_text("x\n")
    second.bind("s-se-6")
    second.keep_harness_log(tmp_path)
    manifest = json.loads((trace_dir / "s-se-6" / "harness" / "kept.json").read_text())
    assert manifest["message_log"].startswith("not kept: the agent could read")


def test_no_message_log_where_the_agent_could_read_the_trace_folder(trace_dir, capsys):
    tr = AgentTrace(
        adapter="t", model="m", effort=None, reader=CodexReader(), keep_log=True
    )
    assert tr.message_log_path(hidden=False) is None
    assert "agent message log not kept" in capsys.readouterr().err
    assert not (trace_dir / agent_trace.PENDING_DIR).exists()


def test_prune_removes_pending_logs_of_games_that_died_a_day_ago(trace_dir):
    tr = AgentTrace(
        adapter="t", model="m", effort=None, reader=CodexReader(), keep_log=True
    )
    dead = tr.message_log_path(hidden=True)
    assert dead is not None
    dead.write_text("x\n")
    live = AgentTrace(
        adapter="t", model="m", effort=None, reader=CodexReader(), keep_log=True
    ).message_log_path(hidden=True)
    assert live is not None
    live.write_text("y\n")
    old = 10**9
    os.utime(dead, (old, old))
    os.utime(dead.parent, (old, old))
    assert prune(trace_dir, now=old + agent_trace.PENDING_KEEP_S + 1) == 1
    assert not dead.parent.exists() and live.exists()


def test_a_game_that_never_started_keeps_nothing_and_leaves_no_pending_log(
    tmp_path, trace_dir
):
    tr = AgentTrace(
        adapter="t", model="m", effort=None, reader=CodexReader(), keep_log=True
    )
    path = tr.message_log_path(hidden=True)
    assert path is not None
    path.write_text("x\n")
    tr.keep_harness_log(tmp_path)
    assert not path.parent.exists()
    assert [p.name for p in trace_dir.iterdir()] == [agent_trace.PENDING_DIR]


def test_play_passes_the_keep_switch_to_the_agent_clis_only(
    client, tmp_path, monkeypatch
):
    seen: list[dict] = []

    def fake_get_adapter(name, **kw):
        seen.append(kw)
        raise AdapterError("stop here")

    monkeypatch.setattr("aubg.adapters.get_adapter", fake_get_adapter)
    for flag in ("--keep-harness-log", "--no-keep-harness-log", None):
        with pytest.raises(SystemExit):
            main(
                ["--runs-dir", str(tmp_path), "play", "--adapter", "claude-code",
                 "--model", "m", *([flag] if flag else [])],
                client_factory=lambda args: client,
            )  # fmt: skip
    assert [kw["keep_harness_log"] for kw in seen] == [True, False, None]
    with pytest.raises(SystemExit, match="keep-harness-log is a codex"):
        main(
            ["--runs-dir", str(tmp_path), "play", "--adapter", "anthropic",
             "--model", "m", "--keep-harness-log"],
            client_factory=lambda args: client,
        )  # fmt: skip
