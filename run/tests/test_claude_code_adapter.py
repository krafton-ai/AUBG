"""The Claude Code adapter (``aubg play --adapter claude-code``) against a fake CLI.

The fake ``claude`` speaks the part of Claude Code's stream-json protocol the
adapter uses: it starts the MCP server the adapter's config names (the relay
back to the adapter), streams scripted model samplings, calls the harness's
tools through MCP and answers an interrupt. It records what it was sent, so the
tests check the adapter's side without Claude Code, a login or a network.
"""

from __future__ import annotations

import base64
import gzip
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from aubg.adapters import claude_code
from aubg.adapters.base import (
    AdapterError,
    AdapterFatal,
    ConverseInput,
    ImageInput,
    ToolResult,
    ToolResultsTurn,
    ToolSpec,
    UserTurn,
    get_adapter,
)
from aubg.adapters.claude_code import (
    SKILL_NAME,
    ClaudeCodeAdapter,
    redact_images,
    skill_text,
)
from aubg.cli import main
from aubg.harness import HarnessConfig
from aubg.harness.tool_loop import ZeroShotHarness
from aubg.harness.version import HARNESS_VERSION


@pytest.fixture
def tmp_path(socket_tmp_path):
    return socket_tmp_path


FAKE = r"""
import json, os, queue, subprocess, sys, threading
RECORD = {record!r}
PLAN = {plan!r}
INIT_EXTRA = {init_extra!r}

def rec(kind, body):
    with open(RECORD, "a") as f:
        f.write(json.dumps({{"kind": kind, "body": body}}) + "\n")

def out(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()

argv = sys.argv[1:]
rec("argv", argv)
rec("cwd", os.getcwd())
rec("env", {{k: v for k, v in os.environ.items()
            if k.startswith(("CLAUDE", "ANTHROPIC_", "OPENAI_", "GEMINI_", "GOOGLE_",
                             "AWS_", "AUBG_", "MCP_"))}})
config = json.load(open(argv[argv.index("--mcp-config") + 1]))["mcpServers"]["aubg"]
mcp = subprocess.Popen([config["command"], *config["args"]], stdin=subprocess.PIPE,
                       stdout=subprocess.PIPE, text=True, bufsize=1)
ids = iter(range(1, 1000))

def mcp_call(method, params=None, notify=False):
    msg = {{"jsonrpc": "2.0", "method": method}}
    if params is not None:
        msg["params"] = params
    if not notify:
        msg["id"] = next(ids)
    mcp.stdin.write(json.dumps(msg) + "\n")
    mcp.stdin.flush()
    if notify:
        return None
    return msg["id"]

def mcp_answer(rid):
    while True:
        msg = json.loads(mcp.stdout.readline())
        if msg.get("id") == rid:
            return msg

rid = mcp_call("server/discover", {{}})
rec("discover", mcp_answer(rid))
rid = mcp_call("initialize", {{"protocolVersion": "2025-11-25", "capabilities": {{}}}})
rec("initialize", mcp_answer(rid))
mcp_call("notifications/initialized", notify=True)
rid = mcp_call("tools/list")
tools = mcp_answer(rid)["result"]["tools"]
rec("tools", tools)

inbox = queue.Queue()
def read_stdin():
    for line in sys.stdin:
        inbox.put(json.loads(line))
    inbox.put(None)
threading.Thread(target=read_stdin, daemon=True).start()

home = os.environ["CLAUDE_CONFIG_DIR"]
try:  # the sign-in Claude Code starts with
    rec("sign_in", json.load(open(os.path.join(home, ".credentials.json")))
        ["claudeAiOauth"]["accessToken"])
except (OSError, ValueError, KeyError):
    rec("sign_in", None)
skills = sorted(os.listdir(os.path.join(home, "skills")))
samplings = iter(range(1, 1000))
turns = iter(PLAN)

def init():
    out({{"type": "system", "subtype": "init", "skills": skills,
          "tools": ["Bash", "Read"] + ["mcp__aubg__" + t["name"] for t in tools],
          "mcp_servers": [{{"name": "aubg", "status": "connected"}}],
          "apiKeySource": "none", **INIT_EXTRA}})

def sampling(step):
    k = next(samplings)
    mid = "msg_%d" % k
    start = {{"input_tokens": 100 * k, "cache_read_input_tokens": 1000,
              "cache_creation_input_tokens": 10, "output_tokens": 1}}
    out({{"type": "stream_event", "event": {{"type": "message_start",
          "message": {{"id": mid, "usage": start}}}}}})
    def block(b):
        out({{"type": "assistant", "message": {{"id": mid, "content": [b], "usage": start}}}})
    if step.get("thinking"):
        block({{"type": "thinking", "thinking": step["thinking"], "signature": "s"}})
    if step.get("text"):
        block({{"type": "text", "text": step["text"]}})
    def stop():
        out({{"type": "stream_event", "event": {{"type": "message_delta",
              "usage": {{"output_tokens": 20}}}}}})
        out({{"type": "stream_event", "event": {{"type": "message_stop"}}}})
    if step.get("call"):
        name, args = step["call"]
        use_id = "toolu_%d" % k
        block({{"type": "tool_use", "id": use_id, "name": "mcp__aubg__" + name,
                "input": args}})
        rid = mcp_call("tools/call", {{"name": name, "arguments": args,
                                      "_meta": {{"claudecode/toolUseId": use_id}}}})
        stop()  # the sampling ends after the tool call was made
        answer = mcp_answer(rid)
        rec("tool_answer", answer)
        out({{"type": "user", "message": {{"role": "user", "content": [
            {{"type": "tool_result", "tool_use_id": use_id,
              "content": answer["result"]["content"]}}]}}}})
    elif step.get("hang"):
        while True:
            msg = inbox.get()
            rec("in", msg)
            if msg and msg.get("type") == "control_request":
                out({{"type": "control_response", "response": {{"subtype": "success",
                      "request_id": msg["request_id"]}}}})
                out({{"type": "user", "message": {{"role": "user", "content": [
                    {{"type": "text", "text": "[Request interrupted by user]"}}]}}}})
                return "interrupted"
    else:
        stop()
    return None

while True:
    msg = inbox.get()
    if msg is None:
        break
    rec("in", msg)
    if msg.get("type") != "user":
        continue
    init()
    content = msg["message"]["content"]
    if content == "/{skill}":
        rec("skill", open(os.path.join(home, "skills", "{skill}", "SKILL.md")).read())
        steps = [{{"text": "Ready."}}]
    else:
        steps = next(turns)
    ended = None
    for step in steps:
        ended = sampling(step)
        if ended:
            break
    if ended == "interrupted":
        out({{"type": "result", "subtype": "error_during_execution", "is_error": True}})
    else:
        out({{"type": "result", "subtype": "success", "is_error": False, "result": "ok"}})
"""


def _fake_claude(
    tmp_path: Path, plan: list, init_extra: dict | None = None
) -> tuple[Path, Path]:
    record = tmp_path / "record.jsonl"
    script = tmp_path / "fake-claude"
    script.write_text(
        f"#!{sys.executable}\n"
        + FAKE.format(
            record=str(record),
            plan=plan,
            init_extra=init_extra or {},
            skill=SKILL_NAME,
        )
    )
    script.chmod(0o755)
    return script, record


def _records(record: Path, kind: str) -> list:
    return [
        r["body"]
        for r in map(json.loads, record.read_text().splitlines())
        if r["kind"] == kind
    ]


EXPIRES = 1_800_000_000_000


def _login(tmp_path: Path) -> Path:
    login = tmp_path / "login"
    login.mkdir(exist_ok=True)
    (login / ".credentials.json").write_text(
        json.dumps(
            {
                "claudeAiOauth": {"accessToken": "tok-1", "expiresAt": EXPIRES},
                "mcpOAuth": {"other-server": {"accessToken": "not-for-the-game"}},
            }
        )
    )
    return login


def _adapter(tmp_path: Path, **kw) -> ClaudeCodeAdapter:
    kw.setdefault("sandbox", False)
    kw.setdefault("effort", "high")
    return ClaudeCodeAdapter(
        "claude-test",
        login_home=_login(tmp_path),
        games_dir=tmp_path / "games",
        **kw,
    )


ACT = ToolSpec(
    "act",
    "Play keys and mouse.",
    {"type": "object", "properties": {"chunk": {"type": "array"}}},
)
FRAME = ImageInput(b"\x89PNG frame", "image/png", "Decision frame:")
CHUNK = {"chunk": [{"keys": ["w"], "repeat": 20}]}


@pytest.mark.parametrize("model", ["claude-server", None])
def test_reported_model_comes_only_from_init(tmp_path, model):
    ad = _adapter(tmp_path)
    try:
        assert ad.reported_model is None and not ad.init_seen
        ad._check_init({"model": model} if model else {})
        assert ad.reported_model == model and ad.init_seen
    finally:
        ad.close()


def test_claude_code_plays_with_its_own_prompt_and_the_harness_prompt_as_a_skill(
    tmp_path, monkeypatch
):
    plan = [
        [
            {"thinking": "Looking at the frame", "call": ["act", CHUNK]},
            {"text": "Done."},
        ]
    ]
    script, record = _fake_claude(tmp_path, plan)
    for key in (
        "AUBG_API_KEY",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_BASE_URL",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "AWS_SECRET_ACCESS_KEY",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDECODE",
    ):
        monkeypatch.setenv(key, "not-for-the-game")
    log = tmp_path / "trace.log"
    ad = _adapter(tmp_path, claude_bin=str(script), log_path=log)
    game_dir = ad.workdir.parent
    turns: list = [UserTurn("Decision frame. decision_seconds_left: 110", [FRAME])]
    try:
        first = ad.converse(ConverseInput("THE RULES", [ACT], turns, timeout_s=60))
        assert [(c.name, c.arguments) for c in first.assistant.tool_calls] == [
            ("act", CHUNK)
        ]
        assert first.assistant.tool_calls[0].id == "toolu_2"
        assert first.reasoning == "Looking at the frame"
        assert first.reasoning_kind.value == "summary"
        # The skill's sampling and the act's: each counted once, the act's
        # final output count included although it came after the tool call.
        u = first.usage
        assert u is not None and u.billing == "subscription" and u.calls == 2
        assert u.input_tokens == 100 + 200 + 2 * 1000 + 2 * 10
        assert (u.cached_input_tokens, u.cache_write_input_tokens) == (2000, 20)
        assert u.output_tokens == 40 and u.provider == "anthropic"

        turns.append(first.assistant)
        result = ToolResult("toolu_2", "act", "Played 20 steps.", images=[FRAME])
        turns.append(ToolResultsTurn([result]))
        second = ad.converse(ConverseInput("THE RULES", [ACT], turns, timeout_s=60))
        assert second.assistant.tool_calls == [] and second.assistant.text == "Done."
        assert second.usage is not None and second.usage.calls == 1
        assert second.usage.input_tokens == 300 + 1000 + 10
        assert second.usage.output_tokens == 20
    finally:
        ad.close()

    # The prompt is a skill, unchanged, invoked by the first message alone.
    assert _records(record, "skill") == [skill_text("THE RULES")]
    users = [m for m in _records(record, "in") if m.get("type") == "user"]
    assert users[0]["message"]["content"] == f"/{SKILL_NAME}"
    frame_msg = users[1]["message"]["content"]
    assert [c["type"] for c in frame_msg] == ["text", "text", "image"]
    assert frame_msg[2]["source"]["data"] == base64.b64encode(FRAME.data).decode()
    # The harness's tools are MCP tools, and an image result is MCP image content.
    assert [t["name"] for t in _records(record, "tools")[0]] == ["act"]
    assert "error" in _records(record, "discover")[0]
    answer = _records(record, "tool_answer")[0]["result"]
    assert answer["isError"] is False
    assert answer["content"] == [
        {"type": "text", "text": "Played 20 steps."},
        {"type": "text", "text": "Decision frame:"},
        {
            "type": "image",
            "data": base64.b64encode(FRAME.data).decode(),
            "mimeType": "image/png",
        },
    ]
    # The process: its own Claude Code folder, the work folder, no key.
    env = _records(record, "env")[0]
    assert env == {
        "CLAUDE_CONFIG_DIR": str(game_dir / "home"),
        "MCP_TOOL_TIMEOUT": str(6 * 3600 * 1000),
    }
    assert _records(record, "cwd") == [str(game_dir / "work")]
    argv = _records(record, "argv")[0]
    assert argv[argv.index("--effort") + 1] == "high"
    assert argv[argv.index("--model") + 1] == "claude-test"
    # The trace log has every message, with images as size and hash.
    text = log.read_text()
    assert base64.b64encode(FRAME.data).decode() not in text
    assert "omitted,bytes=10,sha256=" in text and "tools/call" in text
    assert not game_dir.exists()


def test_a_new_message_while_a_turn_is_open_interrupts_it(tmp_path):
    plan = [
        [{"call": ["act", CHUNK]}, {"thinking": "Still thinking", "hang": True}],
        [{"thinking": "A new frame", "call": ["act", CHUNK]}],
    ]
    script, record = _fake_claude(tmp_path, plan)
    ad = _adapter(tmp_path, claude_bin=str(script))
    turns: list = [UserTurn("Decision frame.", [FRAME])]
    try:
        first = ad.converse(ConverseInput("RULES", [ACT], turns, timeout_s=60))
        call = first.assistant.tool_calls[0]
        turns.append(first.assistant)
        # The act was refused and the decision ran out: the harness answers the
        # call and shows the next frame as a new message.
        turns.append(ToolResultsTurn([ToolResult(call.id, "act", "No.", [], True)]))
        turns.append(UserTurn("Missed. Decision frame.", [FRAME]))
        second = ad.converse(ConverseInput("RULES", [ACT], turns, timeout_s=60))
        assert [c.name for c in second.assistant.tool_calls] == ["act"]
        assert second.reasoning == "A new frame"
        # The interrupted sampling counts with the next act.
        assert second.usage is not None and second.usage.calls == 2
    finally:
        ad.close()
    sent = [m for m in _records(record, "in")]
    kinds = [m.get("type") for m in sent]
    assert kinds == ["user", "user", "control_request", "user"]
    assert sent[2]["request"] == {"subtype": "interrupt"}
    assert sent[3]["message"]["content"][0]["text"] == "Missed. Decision frame."
    answers = _records(record, "tool_answer")
    assert answers[0]["result"] == {
        "content": [{"type": "text", "text": "No."}],
        "isError": True,
    }


def test_only_the_claude_sign_in_is_copied_in_and_a_refreshed_one_goes_back(
    tmp_path,
):
    ad = _adapter(tmp_path)
    game_login = ad.workdir.parent / "home" / ".credentials.json"
    assert json.loads(game_login.read_text()) == {
        "claudeAiOauth": {"accessToken": "tok-1", "expiresAt": EXPIRES}
    }
    assert game_login.stat().st_mode & 0o777 == 0o600
    refreshed = {"accessToken": "tok-2", "expiresAt": EXPIRES + 1}
    game_login.write_text(json.dumps({"claudeAiOauth": refreshed}))
    ad.close()
    main_login = tmp_path / "login" / ".credentials.json"
    after = json.loads(main_login.read_text())
    assert after["claudeAiOauth"] == refreshed
    assert after["mcpOAuth"] == {"other-server": {"accessToken": "not-for-the-game"}}
    assert main_login.stat().st_mode & 0o777 == 0o600
    old = json.loads((tmp_path / "login" / ".credentials.json.bak-aubg").read_text())
    assert old["claudeAiOauth"]["accessToken"] == "tok-1"


def test_an_unchanged_sign_in_is_left_alone(tmp_path):
    ad = _adapter(tmp_path)
    ad.close()
    assert not (tmp_path / "login" / ".credentials.json.bak-aubg").exists()


def test_the_sign_in_follows_the_login_folder_at_the_start_and_each_decision(
    tmp_path,
):
    plan = [[{"call": ["act", CHUNK]}, {"text": "Done."}]]
    script, record = _fake_claude(tmp_path, plan)
    ad = _adapter(tmp_path, claude_bin=str(script))
    game_login = ad.workdir.parent / "home" / ".credentials.json"
    main_login = tmp_path / "login" / ".credentials.json"
    # While the game waited for its first frame, the sign-in was refreshed
    # elsewhere (which spends the copy's refresh token): Claude Code starts on
    # the newer one.
    data = json.loads(main_login.read_text())
    data["claudeAiOauth"] = {"accessToken": "tok-2", "expiresAt": EXPIRES + 1}
    main_login.write_text(json.dumps(data))
    turns: list = [UserTurn("Decision frame.", [FRAME])]
    try:
        first = ad.converse(ConverseInput("RULES", [ACT], turns, timeout_s=60))
        assert _records(record, "sign_in") == ["tok-2"]
        # Claude Code refreshes during the game: the next decision copies it
        # back, before the game ends.
        refreshed = {"accessToken": "tok-3", "expiresAt": EXPIRES + 2}
        game_login.write_text(json.dumps({"claudeAiOauth": refreshed}))
        turns.append(first.assistant)
        result = ToolResult(first.assistant.tool_calls[0].id, "act", "Played.")
        turns.append(ToolResultsTurn([result]))
        ad.converse(ConverseInput("RULES", [ACT], turns, timeout_s=60))
        after = json.loads(main_login.read_text())
        assert after["claudeAiOauth"] == refreshed
        assert after["mcpOAuth"] == {
            "other-server": {"accessToken": "not-for-the-game"}
        }
        # A sign-in in the login folder without the subscription scope is
        # never taken in.
        data = json.loads(main_login.read_text())
        data["claudeAiOauth"] = {
            "accessToken": "console",
            "expiresAt": EXPIRES + 3,
            "scopes": ["org:create_api_key"],
        }
        main_login.write_text(json.dumps(data))
        ad._sync_login()
        assert json.loads(game_login.read_text()) == {"claudeAiOauth": refreshed}
    finally:
        ad.close()


def _changed_after_its_first_read(monkeypatch, path: Path, sign_in: dict) -> None:
    """After its first read, ``path`` holds ``sign_in``: a refresh lands
    between two reads."""
    real = claude_code._sign_in
    done: list = []

    def read(p: Path, root: Path | None = None):
        got = real(p, root)
        if p == path and not done:
            done.append(p)
            data = json.loads(p.read_text())
            data["claudeAiOauth"] = sign_in
            p.write_text(json.dumps(data))
        return got

    monkeypatch.setattr(claude_code, "_sign_in", read)


def test_the_sign_in_copied_is_the_one_compared(tmp_path, monkeypatch):
    ad = _adapter(tmp_path)
    game_login = ad.workdir.parent / "home" / ".credentials.json"
    main_login = tmp_path / "login" / ".credentials.json"
    game = {"accessToken": "tok-game", "expiresAt": EXPIRES + 5}
    game_login.write_text(json.dumps({"claudeAiOauth": game}))
    data = json.loads(main_login.read_text())
    data["claudeAiOauth"] = {"accessToken": "tok-old", "expiresAt": EXPIRES + 3}
    main_login.write_text(json.dumps(data))
    newest = {"accessToken": "tok-newest", "expiresAt": EXPIRES + 9}
    try:
        # The login folder is refreshed between reading its sign-in and its
        # expiry: the older sign-in that was read never replaces the game's.
        _changed_after_its_first_read(monkeypatch, main_login, newest)
        ad._sync_login()
        assert json.loads(game_login.read_text()) == {"claudeAiOauth": game}
        assert json.loads(main_login.read_text())["claudeAiOauth"] == newest
        # Claude Code refreshes its own copy while it is being copied back:
        # the older sign-in that was read never replaces the login folder's.
        monkeypatch.undo()
        game_login.write_text(
            json.dumps({"claudeAiOauth": dict(game, expiresAt=EXPIRES + 6)})
        )
        later = {"accessToken": "tok-later", "expiresAt": EXPIRES + 20}
        _changed_after_its_first_read(monkeypatch, game_login, later)
        ad._copy_login_back()
        assert json.loads(main_login.read_text())["claudeAiOauth"] == newest
    finally:
        monkeypatch.undo()
        ad.close()


def test_a_planted_login_link_is_never_copied_back(tmp_path):
    """Review round 10: the agent can write its game home. A link it leaves at
    the game's login (to another login, or /proc) is never read by the trusted
    adapter, so nothing outside the game reaches the team login."""
    ad = _adapter(tmp_path)
    game_login = ad.workdir.parent / "home" / ".credentials.json"
    main_login = tmp_path / "login" / ".credentials.json"
    personal = tmp_path / "personal" / ".credentials.json"
    personal.parent.mkdir()
    newer = {"accessToken": "tok-personal", "expiresAt": EXPIRES + 100}
    personal.write_text(json.dumps({"claudeAiOauth": newer}))
    before = main_login.read_text()
    try:
        game_login.unlink()
        game_login.symlink_to(personal)
        ad._copy_login_back()
        ad._sync_login()
        assert main_login.read_text() == before
    finally:
        ad.close()
    assert main_login.read_text() == before
    assert "tok-personal" not in "".join(
        p.read_text() for p in main_login.parent.iterdir() if p.is_file()
    )


def test_an_api_key_is_never_used(tmp_path):
    console = tmp_path / "console"
    console.mkdir()
    (console / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"scopes": ["org:create_api_key"]}})
    )
    with pytest.raises(AdapterError, match="not a Claude subscription sign-in"):
        ClaudeCodeAdapter("claude-test", login_home=console, games_dir=tmp_path / "g")
    # Claude Code says it would use a key: the process is stopped before its
    # first request, and every later call fails the same way.
    script, record = _fake_claude(
        tmp_path, [[{"text": "x"}]], {"apiKeySource": "ANTHROPIC_API_KEY"}
    )
    ad = _adapter(tmp_path, claude_bin=str(script))
    turns: list = [UserTurn("Decision frame.", [FRAME])]
    try:
        for _ in range(2):
            with pytest.raises(AdapterFatal, match="subscription only"):
                ad.converse(ConverseInput("RULES", [ACT], turns, timeout_s=60))
    finally:
        ad.close()
    assert [m.get("type") for m in _records(record, "in")] == ["user"]


@pytest.mark.parametrize(
    ("init_extra", "said"),
    [
        ({"skills": []}, "does not list the"),
        (
            {"mcp_servers": [{"name": "aubg", "status": "failed"}]},
            "tool server is failed",
        ),
        ({"mcp_servers": []}, "tool server is missing"),
    ],
)
def test_a_setup_claude_cannot_play_with_ends_the_game(tmp_path, init_extra, said):
    # Harness 10: a setup the agent cannot play with for the whole
    # game ends it as failed on both tracks, instead of a missed decision each turn.
    script, record = _fake_claude(tmp_path, [[{"text": "x"}]], init_extra)
    ad = _adapter(tmp_path, claude_bin=str(script))
    turns: list = [UserTurn("Decision frame.", [FRAME])]
    try:
        for _ in range(2):
            with pytest.raises(AdapterFatal, match=said):
                ad.converse(ConverseInput("RULES", [ACT], turns, timeout_s=60))
    finally:
        ad.close()
    assert [m.get("type") for m in _records(record, "in")] == ["user"]


def test_claude_code_s_own_error_is_named_when_it_exits(tmp_path):
    script = tmp_path / "failing-claude"
    script.write_text(
        f"#!{sys.executable}\nimport sys\n"
        "sys.stderr.write('There is an issue with the selected model.\\n')\n"
        "sys.exit(1)\n"
    )
    script.chmod(0o755)
    ad = _adapter(tmp_path, claude_bin=str(script))
    try:
        with pytest.raises(AdapterFatal, match="claude exited: There is an issue"):
            ad.converse(
                ConverseInput("RULES", [ACT], [UserTurn("Frame.")], timeout_s=60)
            )
        # Harness 10: claude is not started again in a game, so its exit ends
        # the game (both tracks); a later turn gets the same fatal error.
        with pytest.raises(AdapterFatal, match="ending the game as failed"):
            ad.converse(
                ConverseInput(
                    "RULES", [ACT], [UserTurn("Frame."), UserTurn("Next.")], 60
                )
            )
    finally:
        ad.close()


def test_no_login_or_an_unknown_effort_is_refused(tmp_path, monkeypatch):
    with pytest.raises(AdapterError, match="claude auth login"):
        ClaudeCodeAdapter(
            "claude-test", login_home=tmp_path / "none", games_dir=tmp_path / "g"
        )
    with pytest.raises(AdapterError, match="low, medium, high, xhigh, max"):
        _adapter(tmp_path, effort="extreme")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "nowhere"))
    with pytest.raises(SystemExit, match="claude auth login"):
        main(
            ["play", "--adapter", "claude-code", "--model", "claude-test"],
            client_factory=lambda args: SimpleNamespace(close=lambda: None),
        )
    with pytest.raises(SystemExit, match="needs --model"):
        main(
            ["play", "--adapter", "claude-code"],
            client_factory=lambda args: SimpleNamespace(close=lambda: None),
        )


def test_the_command_keeps_claude_code_itself_and_the_sandbox_hides_credentials(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".claude-other").mkdir()
    (tmp_path / ".claude.json").write_text("{}")
    (tmp_path / ".netrc").write_text("machine example")
    ad = _adapter(tmp_path, sandbox=True, claude_bin="claude")
    try:
        argv = ad.argv()
        settings = ad.settings()
        mcp = ad.mcp_config()
    finally:
        ad.close()
    cmd = argv[argv.index("claude") :]
    game = ad.workdir.parent

    def after(flag: str) -> str:
        return cmd[cmd.index(flag) + 1]

    assert cmd[:8] == [
        "claude",
        "-p",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
    ]
    assert after("--effort") == "high"
    assert after("--setting-sources") == "user"
    assert after("--settings") == str(game / "ctl" / "settings.json")
    assert after("--mcp-config") == str(game / "ctl" / "mcp.json")
    assert "--strict-mcp-config" in cmd and "--no-session-persistence" in cmd
    assert after("--tools") == "Bash,Read,Edit,Write,WebSearch"
    assert after("--permission-mode") == "dontAsk"
    assert "--system-prompt" not in cmd and "--disable-slash-commands" not in cmd
    # No hooks, no auto memory; writes only in the work folder.
    assert settings["disableAllHooks"] is True
    assert settings["autoMemoryEnabled"] is False
    # Thinking comes back as summaries: without this, every thinking block is empty.
    assert settings["showThinkingSummaries"] is True
    allow = settings["permissions"]["allow"]
    assert f"Write(/{game / 'work'}/**)" in allow
    assert "mcp__aubg__act" in allow and "WebFetch" not in allow
    assert {"Agent", "WebFetch"} <= set(settings["permissions"]["deny"])
    server = mcp["mcpServers"]["aubg"]
    assert server["args"][-1] == str(game / "ctl" / "mcp.sock")
    assert server["args"][1].endswith("mcp_relay.py")

    box = argv[: argv.index("claude")]
    assert box[:5] == ["bwrap", "--die-with-parent", "--ro-bind", "/", "/"]
    assert "--unshare-net" not in box  # Claude Code needs its model's API

    def pair(path: Path) -> list[str]:
        i = box.index(str(path))
        return box[i - 1 : i + 1] if box[i - 1] == "--tmpfs" else box[i - 2 : i + 1]

    assert pair(tmp_path / ".ssh") == ["--tmpfs", str(tmp_path / ".ssh")]
    assert pair(tmp_path / ".claude-other") == [
        "--tmpfs",
        str(tmp_path / ".claude-other"),
    ]
    assert pair(tmp_path / ".claude.json") == [
        "--ro-bind",
        "/dev/null",
        str(tmp_path / ".claude.json"),
    ]
    assert pair(tmp_path / ".netrc")[:2] == ["--ro-bind", "/dev/null"]
    assert ["--tmpfs", "/tmp"] == box[box.index("/tmp") - 1 : box.index("/tmp") + 1]
    # The login folder and other games are hidden; this game's folders are bound
    # back: its Claude Code folder and work folder writable, the rest read-only.
    assert pair(tmp_path / "login") == ["--tmpfs", str(tmp_path / "login")]
    assert box.index(str(tmp_path / "games")) < box.index(str(game / "home"))
    for d, how in (
        (game / "home", "--bind"),
        (game / "work", "--bind"),
        (game / "home" / "skills", "--ro-bind"),
        (game / "home" / "settings.json", "--ro-bind"),
        (game / "ctl", "--ro-bind"),
    ):
        i = box.index(str(d))
        assert box[i - 1 : i + 2] == [how, str(d), str(d)]
    assert box[-2:] == ["--chdir", str(game / "work")]


def test_web_search_can_be_turned_off(tmp_path):
    ad = _adapter(tmp_path, web_search=False)
    try:
        cmd = ad.command()
        assert cmd[cmd.index("--tools") + 1] == "Bash,Read,Edit,Write"
        assert "WebSearch" in ad.settings()["permissions"]["deny"]
    finally:
        ad.close()


def test_claude_code_games_declare_their_own_harness_name(tmp_path):
    ad = get_adapter(
        "claude-code",
        model="claude-test",
        login_home=_login(tmp_path),
        games_dir=tmp_path / "games",
        sandbox=False,
    )
    try:
        assert isinstance(ad, ClaudeCodeAdapter) and ad.effort == "medium"
        harness = ZeroShotHarness(SimpleNamespace(), ad, HarnessConfig(label="t"))
        assert harness.harness_version() == (
            f"harness-{HARNESS_VERSION}-soundfile-frames-ccskill"
        )
        frames = ZeroShotHarness(
            SimpleNamespace(), ad, HarnessConfig(label="t", step_frames="sheet_last")
        )
        assert frames.harness_version() == (
            f"harness-{HARNESS_VERSION}-soundfile-ccskill"
        )
        with pytest.raises(AdapterError, match="zero-shot harness only"):
            ad.decide(SimpleNamespace())  # type: ignore[arg-type]
    finally:
        ad.close()


def test_a_game_through_claude_code_sends_its_reasoning_and_usage(
    tmp_path, run_adapter_game, server, client
):
    plan = [[{"thinking": "Push forward", "call": ["act", CHUNK]}]]
    script, _ = _fake_claude(tmp_path, plan)
    ad = _adapter(tmp_path, claude_bin=str(script))
    try:
        run_adapter_game(client, ad, "cc", max_acts=1)
    finally:
        ad.close()
    assert len(server.act_bodies) == 1
    act = json.loads(server.act_bodies[0])
    assert act["reasoning"] == "Push forward"
    assert act["reasoning_kind"] == "summary"
    assert act["usage"]["billing"] == "subscription"
    assert act["usage"]["calls"] == 2


def test_images_in_the_trace_are_replaced_by_their_size_and_hash():
    data = base64.b64encode(b"abc").decode()
    out = redact_images(
        {
            "content": [
                {"type": "image", "data": data, "mimeType": "image/png"},
                {"type": "image", "source": {"data": data, "media_type": "image/png"}},
                {"type": "text", "data": "kept"},
            ]
        }
    )
    images = out["content"]
    assert images[0]["data"].startswith("omitted,bytes=3,sha256=ba7816bf")
    assert images[1]["source"]["data"] == images[0]["data"]
    assert images[2]["data"] == "kept"


# ------------------------------------------------------------- agent trace


def test_a_game_leaves_its_trace(
    tmp_path, run_adapter_game, server, client, trace_dir, trace_lines
):
    plan = [[{"text": "Pushing.", "call": ["act", CHUNK]}]]
    script, _ = _fake_claude(tmp_path, plan)
    ad = _adapter(tmp_path, claude_bin=str(script))
    game = ad.workdir.parent
    try:
        run_adapter_game(client, ad, "t", max_acts=1)
    finally:
        ad.close()
    assert not game.exists()
    lines = trace_lines()
    assert lines[0]["schema"] == "aubg-trace/1"
    assert [r["text"] for r in lines if r["kind"] == "message"] == [
        "Ready.",
        "Pushing.",
    ]
    calls = [r for r in lines if r["kind"] == "tool_call"]
    assert [(r["tool"], r["arguments"]) for r in calls] == [("act", CHUNK)]
    assert lines[-1]["kind"] == "end"


def test_the_sandbox_hides_the_trace_folder(tmp_path, monkeypatch, trace_dir):
    monkeypatch.setenv("HOME", str(tmp_path))
    ad = _adapter(tmp_path)
    try:
        assert trace_dir in ad._hidden()
    finally:
        ad.close()


def test_a_kept_session_keeps_claude_codes_messages_without_a_session_file(
    tmp_path, trace_dir
):
    ad = _adapter(tmp_path, claude_bin="claude", keep_harness_log=True, sandbox=True)
    game_dir = ad.workdir.parent
    # Nothing the agent can reach changes: still no session file in its folder.
    assert "--no-session-persistence" in ad.argv()
    assert ad._trace_log.file is not None
    log_path = Path(ad._trace_log.file.name)
    assert trace_dir / ".pending" in log_path.parents
    assert game_dir not in log_path.parents
    ad.bind_session("s-se-cc", "harness-test")
    ad._trace_log.write("<", {"type": "assistant", "message": {"content": []}})
    (game_dir / "home" / ".credentials.json").write_text("{}")
    ad.close()
    kept = trace_dir / "s-se-cc" / "harness"
    log = gzip.decompress((kept / "adapter-messages.log.gz").read_bytes())
    assert b'"type": "assistant"' in log
    assert {p.name for p in kept.iterdir()} == {"adapter-messages.log.gz", "kept.json"}
    assert not game_dir.exists()
